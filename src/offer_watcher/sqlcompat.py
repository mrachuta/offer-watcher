"""SQL dialect compatibility helpers."""
import sqlite3


def supports_returning(conn) -> bool:
    """UPDATE/DELETE/INSERT ... RETURNING needs SQLite >= 3.35; PostgreSQL always has it."""
    if conn.dialect.name != 'sqlite':
        return True
    return sqlite3.sqlite_version_info >= (3, 35, 0)
