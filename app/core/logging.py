"""Configuración básica de logging de la aplicación.

Responsabilidad única: inicializar ``logging.basicConfig`` con un formato
uniforme (timestamp, nivel, logger, mensaje) al arrancar la app desde
``create_app()``. No debe invocarse múltiples veces por proceso idealmente
(``basicConfig`` es no-op si ya hay handlers configurados).
"""
import logging


def configure_logging(level: int = logging.INFO) -> None:
    """Configura el logging raíz con formato y nivel dados.

    Args:
        level: Nivel mínimo de logging (default ``logging.INFO``).
    """
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s - %(message)s",
    )
