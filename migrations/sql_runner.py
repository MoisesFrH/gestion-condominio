"""Ejecuta archivos .sql de migrations/sql dentro de una migración de Alembic."""

from pathlib import Path

from alembic import op

SQL_DIR = Path(__file__).parent / "sql"


def is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def run_sql_file(name: str) -> None:
    """Solo en PostgreSQL. En SQLite (desarrollo) estas capas extra no existen."""
    if not is_postgres():
        return
    sql = (SQL_DIR / name).read_text(encoding="utf-8")
    # Se envía directamente por el driver (psycopg) sin parámetros, para que
    # '%', '$$' y '::' lleguen tal cual. Usa la misma conexión y transacción.
    op.get_bind().connection.driver_connection.execute(sql)
