"""Detecta (y opcionalmente elimina) mensajes ASSISTANT huérfanos sin auditoría.

Huérfano = fila en `mensajes` con `rol_mensaje='ASSISTANT'` y `audit_id IS NULL`.
Se generan si un turno falla entre crear el mensaje y crear/enlazar el
`audit_logs` (p. ej. corte de Supabase). Un mensaje huérfano no tiene
trazabilidad de IA y puede duplicar la respuesta en la UI.

Uso (por defecto SOLO muestra, no borra):
    python scripts/cleanup_orphan_messages.py
    python scripts/cleanup_orphan_messages.py --conversation-id 164
    python scripts/cleanup_orphan_messages.py --fix
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.supabase import get_supabase_client  # noqa: E402


def find_orphans(conversation_id: Optional[int] = None) -> list[dict]:
    client = get_supabase_client()
    query = (
        client.table("mensajes")
        .select("id, conversacion_id, external_auth_id, contenido_texto, fecha_envio")
        .eq("rol_mensaje", "ASSISTANT")
        .is_("audit_id", "null")
    )
    if conversation_id is not None:
        query = query.eq("conversacion_id", conversation_id)
    response = query.order("id").execute()
    return list(response.data or [])


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--conversation-id", type=int, default=None)
    parser.add_argument("--fix", action="store_true", help="Elimina los huérfanos listados")
    args = parser.parse_args(argv)

    orphans = find_orphans(args.conversation_id)
    if not orphans:
        print("No hay mensajes ASSISTANT huérfanos (audit_id IS NULL).")
        return 0
    print(f"Encontrados {len(orphans)} mensajes huérfanos:")
    for row in orphans:
        preview = (row.get("contenido_texto") or "")[:80].replace("\n", " ")
        print(
            f"  id={row['id']} conversacion_id={row.get('conversacion_id')} "
            f"fecha={row.get('fecha_envio')} texto={preview!r}"
        )
    if not args.fix:
        print("Modo dry-run: no se eliminó nada. Usá --fix para borrarlos.")
        return 0
    client = get_supabase_client()
    ids = [row["id"] for row in orphans]
    client.table("mensajes").delete().in_("id", ids).execute()
    print(f"Eliminados {len(ids)} mensajes huérfanos: {ids}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
