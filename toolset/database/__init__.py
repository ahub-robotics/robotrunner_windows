"""Consultas SQL directas (PostgreSQL, MySQL/MariaDB, SQL Server, SQLite) con credenciales por referencia."""
from .client import DatabaseError, DatabaseSettings, execute, query
from .executor import DatabaseExecutor

__all__ = ["DatabaseError", "DatabaseExecutor", "DatabaseSettings", "execute", "query"]
