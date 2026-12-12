"""Small database adapter for local SQLite and shared PostgreSQL deployments."""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path


class HybridRow(tuple):
    """A database row supporting both numeric and named column access."""
    def __new__(cls, values, columns):
        item=super().__new__(cls,values)
        item._columns=tuple(columns)
        item._lookup={name:index for index,name in enumerate(columns)}
        return item

    def __getitem__(self,key):
        return super().__getitem__(self._lookup[key] if isinstance(key,str) else key)

    def keys(self):
        return self._columns


class CursorAdapter:
    def __init__(self,cursor):
        self.cursor=cursor
        self.description=cursor.description
        self.rowcount=cursor.rowcount
        self.columns=[column.name if hasattr(column,"name") else column[0] for column in (cursor.description or [])]

    def _row(self,row):
        return None if row is None else HybridRow(row,self.columns)

    def fetchone(self):
        return self._row(self.cursor.fetchone())

    def fetchall(self):
        return [self._row(row) for row in self.cursor.fetchall()]


class DatabaseConnection:
    def __init__(self,connection,dialect):
        self.connection=connection
        self.dialect=dialect
        self._total_changes=0

    @property
    def total_changes(self):
        return self.connection.total_changes if self.dialect=="sqlite" else self._total_changes

    def _adapt(self,sql):
        if self.dialect=="sqlite":
            return sql
        statement=sql.strip()
        if statement.upper().startswith("PRAGMA "):
            return "SELECT 1 WHERE FALSE"
        ignored=statement.upper().startswith("INSERT OR IGNORE INTO")
        statement=re.sub(r"^INSERT\s+OR\s+IGNORE\s+INTO", "INSERT INTO", statement, flags=re.IGNORECASE)
        statement=re.sub(r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT", "SERIAL PRIMARY KEY", statement, flags=re.IGNORECASE)
        statement=re.sub(r"DEFAULT\s+CURRENT_DATE\b", "DEFAULT to_char(CURRENT_DATE, 'YYYY-MM-DD')", statement, flags=re.IGNORECASE)
        statement=re.sub(r"DEFAULT\s+CURRENT_TIMESTAMP\b", "DEFAULT to_char(CURRENT_TIMESTAMP, 'YYYY-MM-DD HH24:MI:SS.US')", statement, flags=re.IGNORECASE)
        statement=statement.replace("date('now','localtime')", "to_char(CURRENT_DATE, 'YYYY-MM-DD')")
        statement=statement.replace("datetime('now','-15 minutes')", "CURRENT_TIMESTAMP - INTERVAL '15 minutes'")
        statement=statement.replace("?", "%s")
        if ignored and "ON CONFLICT" not in statement.upper():
            statement=statement.rstrip(";")+" ON CONFLICT DO NOTHING"
        return statement

    def execute(self,sql,params=()):
        if self.dialect=="sqlite":
            return self.connection.execute(sql,params)
        cursor=self.connection.execute(self._adapt(sql),tuple(params))
        if cursor.rowcount>0:
            self._total_changes+=cursor.rowcount
        return CursorAdapter(cursor)

    def executemany(self,sql,params):
        if self.dialect=="sqlite":
            return self.connection.executemany(sql,params)
        cursor=self.connection.cursor()
        cursor.executemany(self._adapt(sql),list(params))
        if cursor.rowcount>0:
            self._total_changes+=cursor.rowcount
        return CursorAdapter(cursor)

    def executescript(self,script):
        if self.dialect=="sqlite":
            return self.connection.executescript(script)
        cursor=None
        for statement in script.split(";"):
            if statement.strip():
                cursor=self.execute(statement)
        return cursor

    def create_schema(self,name):
        if self.dialect!="postgresql":
            return
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*",name):
            raise ValueError("Invalid PostgreSQL schema name.")
        from psycopg import sql
        self.connection.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(name)))

    def lock_row(self, table, row_id):
        """Serialize competing inventory checkouts on PostgreSQL."""
        if self.dialect != "postgresql":
            return
        if table not in {"books", "members"}:
            raise ValueError("Unsupported row lock target.")
        self.connection.execute(f'SELECT id FROM "{table}" WHERE id=%s FOR UPDATE', (row_id,))

    def __enter__(self):
        return self

    def __exit__(self,exception_type,exception,traceback):
        try:
            if exception_type is None:
                self.connection.commit()
            else:
                self.connection.rollback()
        finally:
            self.connection.close()


def open_connection(database_url: str = "", sqlite_path: Path | str | None = None, schema: str = "public") -> DatabaseConnection:
    """Open an organization-scoped connection; PostgreSQL schemas isolate libraries."""
    if database_url:
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*",schema):
            raise ValueError("Invalid PostgreSQL schema name.")
        import psycopg
        connection=psycopg.connect(database_url)
        connection.execute(f'SET search_path TO "{schema}", public')
        return DatabaseConnection(connection,"postgresql")
    if sqlite_path is None:
        raise ValueError("A SQLite path or PostgreSQL URL is required.")
    connection=sqlite3.connect(sqlite_path,timeout=20)
    connection.row_factory=sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    return DatabaseConnection(connection,"sqlite")

