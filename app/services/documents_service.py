"""Gestion documental institucional: carga, versionado, descarga, indexacion y
desactivacion de documentos PDF.

Responsabilidades:

- Validar que el archivo sea PDF (MIME, magic bytes y limite de 50 MB).
- Almacenar el binario en Supabase Storage bajo el prefijo institucional
  `{institucion_id}/documents/{uuid}{ext}` y persistir documento y version en
  Supabase.
- Indexar la version (chunks + embeddings) cuando `embeddings_enabled` esta ON,
  o extraer texto localmente solo para trazabilidad/log cuando esta OFF.
- Listar/obtener documentos aislados por institucion (platform admin ve todas),
  descargar el PDF de la version activa y reindexar versiones activas.
- Desactivar documentos con soft-delete (`activo=false`), sin borrado fisico, y
  auditar acciones de gestion (`DOC_UPLOAD`, `DOC_VERSION`, `DOC_DEACTIVATE`,
  `DOC_REINDEX`) via `record_action`.

Invariantes que no deben romperse:

- Aislamiento por institucion: un documento/categoria de otra institucion se
  trata como inexistente (404/403 segun endpoint); nunca exponer rutas de
  storage como URLs publicas.
- El versionado es acumulativo: cada carga nueva crea una `documento_version`
  y el documento conserva todas sus versiones; la version activa se resuelve
  por `es_version_activa` y, si ninguna lo esta, por mayor `numero_version`.
- Los fallos de indexacion/extraccion se loguean pero NO revierten la carga ya
  persistida (la version queda creada para reindexar despues).
- Toda accion de gestion deja registro de auditoria con accion, entidad e id.
"""
from __future__ import annotations

import logging
import os
import uuid
from typing import Optional

from app.core.config import settings
from app.core.security import AuthContext
from app.integrations.pdf_extractor import extract_text_from_pdf
from fastapi import HTTPException
from app.repositories.documents_repository import DocumentsRepository
from app.repositories.storage_repository import StorageRepository
from app.repositories.users_repository import UsersRepository
from app.services.indexing_service import IndexingService

logger = logging.getLogger(__name__)


def _log_audit_action(
    action: str,
    auth: AuthContext,
    detalle: Optional[str] = None,
    *,
    entidad: Optional[str] = None,
    entidad_id: Optional[object] = None,
    antes: Optional[dict] = None,
    despues: Optional[dict] = None,
) -> None:
    """Atajo para registrar una accion de gestion en auditoria.

    Importa `record_action` de forma diferida (evita import circular con el
    servicio de auditoria). Propaga `auth`, accion `DOC_*`, entidad/entidad_id y
    snapshots `antes`/`despues` (tomados por `AuditContextMiddleware` para IP/UA).
    """
    from app.services.audit_service import record_action

    record_action(
        action,
        auth,
        entidad=entidad,
        entidad_id=entidad_id,
        antes=antes,
        despues=despues,
        detalle=detalle,
    )



def _validate_pdf(file_bytes: bytes, content_type: Optional[str]) -> None:
    """Valida MIME y magic-bytes de PDF + tamaño máximo (50 MB).

    Lanza HTTPException 400 si el content_type no es PDF o faltan los magic
    bytes `%PDF`; 413 si supera 50 MB.
    """
    if content_type not in ("application/pdf", "application/x-pdf"):
        raise HTTPException(status_code=400, detail="Only PDF documents are allowed")
    max_size = 50 * 1024 * 1024  # 50 MB
    if len(file_bytes) > max_size:
        raise HTTPException(status_code=413, detail="File too large (max 50MB)")
    if not file_bytes[:4] == b"%PDF":
        raise HTTPException(status_code=400, detail="Invalid PDF file (magic bytes)")


class DocumentsService:
    """Servicio de gestion documental con aislamiento institucional.

    Inyecta repositorios (documentos, storage, usuarios) opcionalmente para
    pruebas; por defecto usa las implementaciones reales de Supabase Storage y
    Supabase DB.
    """

    def __init__(
        self,
        documents_repository: Optional[DocumentsRepository] = None,
        storage_repository: Optional[StorageRepository] = None,
        users_repository: Optional[UsersRepository] = None,
    ) -> None:
        self.documents_repository = documents_repository or DocumentsRepository()
        self.storage_repository = storage_repository or StorageRepository()
        self.users_repository = users_repository or UsersRepository()

    def upload_document(
        self,
        auth: AuthContext,
        file_bytes: bytes,
        filename: Optional[str],
        content_type: Optional[str],
        titulo: str,
        descripcion: Optional[str],
        categoria_id: Optional[int],
        codigo_documento: Optional[str],
    ) -> tuple[dict, dict]:
        """Sube un PDF nuevo creando documento y su primera version.

        Etapas: alta de usuario, validacion de institucion, validacion PDF,
        validacion de que la categoria pertenece a la institucion (403 si no),
        upload a Storage con path institucional unico, creacion de documento y
        version, indexacion/extraccion (no fatal) y auditoria DOC_UPLOAD.

        Retorna (documento, version). Lanza HTTPException 403 si el usuario no
        tiene institucion o la categoria es ajena; 400/413 por validacion PDF.
        """
        self.users_repository.get_or_create_user(auth)
        if auth.institucion_id is None and not auth.is_platform_admin:
            raise HTTPException(status_code=403, detail="Institution membership required")
        # Validación de uploads (seguridad)
        _validate_pdf(file_bytes, content_type)
        # Validación de institución para categoría (FASE C)
        if categoria_id is not None:
            from app.repositories.categories_repository import CategoriesRepository
            cat_repo = CategoriesRepository()
            cat = cat_repo.get_by_id(categoria_id, auth.institucion_id)
            if not cat:
                raise HTTPException(status_code=403, detail="Category does not belong to institution")
        # Extension conservada solo como sufijo del path; el nombre real es uuid.
        ext = os.path.splitext(filename or "")[1] or ".pdf"
        # Prefijo institucional obligatorio para aislamiento en Storage.
        storage_path = f"{auth.institucion_id}/documents/{uuid.uuid4().hex}{ext}"
        ruta_archivo = self.storage_repository.upload_document(
            path=storage_path,
            content=file_bytes,
            content_type=content_type,
        )
        document = self.documents_repository.create_document(
            categoria_id=categoria_id,
            codigo_documento=codigo_documento,
            titulo=titulo,
            descripcion=descripcion,
            institucion_id=auth.institucion_id,
        )
        version = self.documents_repository.create_document_version(
            documento_id=document["id"],
            ruta_archivo=ruta_archivo,
            cargado_por_external_auth_id=auth.external_auth_id,
            original_filename=filename,
            mime_type=content_type,
            file_size_bytes=len(file_bytes),
        )
        # Indexacion/extraccion best-effort: nunca revierte la carga persistida.
        self._index_or_extract(document["id"], version["id"], file_bytes, filename)
        _log_audit_action(
            "DOC_UPLOAD",
            auth,
            f"documento_id={document['id']} version_id={version['id']} titulo={titulo}",
            entidad="documento",
            entidad_id=document["id"],
            despues={"titulo": titulo, "version_id": version["id"], "categoria_id": document.get("categoria_id")},
        )
        return document, version

    def list_documents(self, auth: AuthContext) -> list[tuple[dict, Optional[dict]]]:
        """Lista documentos visibles para el usuario con su version activa.

        Admin institucional ve solo su institucion; platform admin ve todas
        (`institution_id=None`). Retorna pares (documento, version_activa_o_None);
        la version activa se resuelve con `_active_version`.
        """
        institution_id = None if auth.is_platform_admin else auth.institucion_id
        documents = self.documents_repository.list_documents(institucion_id=institution_id)
        return [(document, _active_version(document.get("documento_versiones") or [])) for document in documents]

    def get_document(self, documento_id: int, auth: AuthContext) -> Optional[tuple[dict, list[dict]]]:
        """Obtiene un documento con todas sus versiones aislado por institucion.

        Retorna None si no existe o pertenece a otra institucion (la ruta responde
        404). El resultado es (documento, lista_de_versiones).
        """
        document = self.documents_repository.get_document_by_id(documento_id, institucion_id=auth.institucion_id)
        if not document:
            return None
        versions = document.get("documento_versiones") or []
        return document, versions

    def download_original(self, documento_id: int, auth: AuthContext) -> Optional[tuple[bytes, str, str, str]]:
        """Descarga el PDF original de la versión activa del documento (aislado por institución).

        Returns: (bytes, original_filename, mime_type, ruta_archivo) o None si el documento
        no pertenece a la institución o no tiene versión activa.
        Si el download de Storage falla se loguea warning y retorna None (la ruta
        responde 404, sin exponer el error interno).
        """
        document = self.documents_repository.get_document_by_id(documento_id, institucion_id=auth.institucion_id)
        if not document:
            return None
        version = _active_version(document.get("documento_versiones") or [])
        if not version:
            return None
        try:
            content = self.storage_repository.download_document(version["ruta_archivo"])
        except Exception:
            logger.warning(
                "Download failed documento_id=%s version_id=%s path=%s",
                documento_id,
                version.get("id"),
                version.get("ruta_archivo"),
            )
            return None
        filename = version.get("original_filename") or f"documento_{documento_id}.pdf"
        mime_type = version.get("mime_type") or "application/pdf"
        return content, filename, mime_type, version["ruta_archivo"]

    def deactivate_document(self, documento_id: int, auth: AuthContext) -> Optional[tuple[dict, Optional[dict]]]:
        """Desactiva (soft-delete) un documento de la institucion del admin.

        Marca `activo=false` via repositorio (no borra filas ni archivos de
        Storage), registra auditoria DOC_DEACTIVATE con antes/despues y retorna
        (documento, version_activa) o None si no existe/es de otra institucion.
        """
        doc = self.documents_repository.deactivate_document(documento_id, institucion_id=auth.institucion_id)
        if not doc:
            return None
        document = self.documents_repository.get_document_by_id(documento_id, institucion_id=auth.institucion_id)
        versions = document.get("documento_versiones") or [] if document else []
        _log_audit_action(
            "DOC_DEACTIVATE",
            auth,
            f"documento_id={documento_id}",
            entidad="documento",
            entidad_id=documento_id,
            antes={"activo": True},
            despues={"activo": False},
        )
        return document, _active_version(versions)

    def upload_new_version(
        self,
        documento_id: int,
        auth: AuthContext,
        file_bytes: bytes,
        filename: Optional[str],
        content_type: Optional[str],
    ) -> tuple[dict, dict]:
        """Agrega una nueva version PDF a un documento existente.

        Verifica existencia y pertenencia institucional (404 en ambos casos para
        no revelar recursos ajenos; platform admin puede versionar cualquiera),
        valida el PDF, sube el archivo con path institucional unico, crea la
        nueva `documento_version` (las anteriores se conservan), indexa/extrae
        best-effort y audita DOC_VERSION.

        Retorna (documento, version_nueva). Lanza HTTPException 404 si el
        documento no existe o es de otra institucion; 400/413 por validacion PDF.
        """
        document = self.documents_repository.get_document_by_id(documento_id, institucion_id=auth.institucion_id)
        if not document:
            raise HTTPException(status_code=404, detail="Document not found")
        # Regla 404: si el documento pertenece a otra institución, no existe para este admin
        if document.get("institucion_id") != auth.institucion_id and not auth.is_platform_admin:
            raise HTTPException(status_code=404, detail="Document belongs to another institution")
        self.users_repository.get_or_create_user(auth)
        _validate_pdf(file_bytes, content_type)
        ext = os.path.splitext(filename or "")[1] or ".pdf"
        storage_path = f"{auth.institucion_id}/documents/{uuid.uuid4().hex}{ext}"
        ruta_archivo = self.storage_repository.upload_document(
            path=storage_path,
            content=file_bytes,
            content_type=content_type,
        )
        version = self.documents_repository.create_document_version(
            documento_id=documento_id,
            ruta_archivo=ruta_archivo,
            cargado_por_external_auth_id=auth.external_auth_id,
            original_filename=filename,
            mime_type=content_type,
            file_size_bytes=len(file_bytes),
        )
        self._index_or_extract(documento_id, version["id"], file_bytes, filename, institucion_id=auth.institucion_id)
        _log_audit_action(
            "DOC_VERSION",
            auth,
            f"documento_id={documento_id} version_id={version['id']}",
            entidad="documento",
            entidad_id=documento_id,
            despues={"version_id": version["id"], "filename": filename},
        )
        return document, version

    @staticmethod
    def _index_or_extract(
        documento_id: int,
        version_id: int,
        file_bytes: bytes,
        filename: Optional[str],
        institucion_id: Optional[int] = None,
    ) -> None:
        """Indexa la version con embeddings o extrae texto segun configuracion.

        Con `embeddings_enabled=True` invoca `IndexingService.index_version`
        (chunks + embeddings reales) y loguea resultado/error sin propagar
        excepciones. Con `embeddings_enabled=False` solo hace extraccion local
        de texto para log (`_extract_and_log`). No retorna valor ni lanza:
        cualquier fallo se registra como warning para no romper la carga.
        """
        if not settings.embeddings_enabled:
            DocumentsService._extract_and_log(
                documento_id=documento_id,
                version_id=version_id,
                filename=filename,
                file_bytes=file_bytes,
            )
            return
        try:
            result = IndexingService().index_version(version_id, file_bytes=file_bytes, institucion_id=institucion_id)
        except Exception as exc:
            logger.warning(
                "Indexing failed unexpectedly documento_id=%s version_id=%s filename=%s error=%s",
                documento_id,
                version_id,
                filename,
                exc,
            )
            return
        if not result.ok:
            logger.warning(
                "Indexing error documento_id=%s version_id=%s filename=%s error=%s",
                documento_id,
                version_id,
                filename,
                result.error,
            )
        else:
            logger.info(
                "Indexing done documento_id=%s version_id=%s filename=%s status=%s total_chunks=%s total_tokens=%s model=%s elapsed_ms=%.1f",
                documento_id,
                version_id,
                filename,
                result.status,
                result.total_chunks,
                result.total_tokens,
                result.embedding_model,
                result.elapsed_ms,
            )

    @staticmethod
    def _extract_and_log(
        documento_id: int,
        version_id: int,
        file_bytes: bytes,
        filename: Optional[str],
    ) -> None:
        """Extrae texto del PDF localmente y solo lo loguea (sin persistir).

        Usado cuando embeddings esta deshabilitado para verificar que el PDF es
        legible y detectar escaneados/vacios (`total_chars == 0`). Tragas
        excepciones como warning y no retorna valor.
        """
        try:
            result = extract_text_from_pdf(file_bytes)
        except Exception as exc:
            logger.warning(
                "PDF extraction failed unexpectedly documento_id=%s version_id=%s filename=%s error=%s",
                documento_id,
                version_id,
                filename,
                exc,
            )
            return
        if not result.ok:
            logger.warning(
                "PDF extraction error documento_id=%s version_id=%s filename=%s error=%s",
                documento_id,
                version_id,
                filename,
                result.error,
            )
        elif result.total_chars == 0:
            logger.warning(
                "PDF has no extractable text (scanned/empty) documento_id=%s version_id=%s filename=%s page_count=%s",
                documento_id,
                version_id,
                filename,
                result.page_count,
            )
        else:
            preview = " ".join(page.text for page in result.pages[:1]).strip()
            logger.info(
                "PDF extracted documento_id=%s version_id=%s filename=%s page_count=%s total_chars=%s preview=%r",
                documento_id,
                version_id,
                filename,
                result.page_count,
                result.total_chars,
                preview[:200],
            )

    def reindex(self, documento_id: Optional[int], auth: AuthContext) -> int:
        """Reindexa versiones activas de un documento o de toda la institucion.

        Con `documento_id` reindexa solo ese documento; con None, todas las
        versiones activas visibles (platform admin: todas las instituciones;
        admin institucional: solo su institucion). Retorna la cantidad de
        versiones reindexadas con exito y registra auditoria DOC_REINDEX.
        Efectos secundarios: reemplaza chunks/embeddings via IndexingService.
        """
        institution_id = None if auth.is_platform_admin else auth.institucion_id
        versions = self.documents_repository.list_versions_for_reindex(documento_id, institucion_id=institution_id)
        updated = 0
        for version in versions:
            result = IndexingService().index_version(version["id"], institucion_id=institution_id)
            if result.ok:
                updated += 1
        _log_audit_action(
            "DOC_REINDEX",
            auth,
            f"documento_id={documento_id} actualizadas={updated}",
            entidad="documento",
            entidad_id=documento_id,
            despues={"versiones_actualizadas": updated},
        )
        return updated


def _active_version(versions: list[dict]) -> Optional[dict]:
    """Resuelve la version activa de un documento.

    Prefiere la(s) marcada(s) con `es_version_activa`; si ninguna lo esta, cae a
    la de mayor `numero_version`. En caso de empate toma la primera tras ordenar
    descendente. Retorna None si no hay versiones.
    """
    active = [version for version in versions if version.get("es_version_activa")]
    if active:
        return sorted(active, key=lambda version: version["numero_version"], reverse=True)[0]
    if not versions:
        return None
    return sorted(versions, key=lambda version: version["numero_version"], reverse=True)[0]
