"""Read-only database access for SQLite and Postgres."""

from __future__ import annotations

import datetime as dt
import decimal
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from .catalog import PLACEHOLDER_RE


class QueryTimeout(RuntimeError):
    pass


def _jsonable(value: Any) -> Any:
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (dt.date, dt.datetime, dt.time)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(bytes(value))} bytes>"
    return value


class Database:
    """Opens a fresh read-only connection for each query. Simple, and safe for a low-traffic tool server."""

    def __init__(self, url: str):
        self.url = url
        if url.startswith("sqlite:///"):
            self.kind = "sqlite"
            self.path = Path(url[len("sqlite:///") :])
            if not self.path.exists():
                raise FileNotFoundError(f"SQLite database not found: {self.path}")
        elif url.startswith(("postgresql://", "postgres://")):
            self.kind = "postgres"
        else:
            raise ValueError("database URL must start with sqlite:/// or postgresql://")

    def run(self, sql: str, params: dict[str, Any], max_rows: int, timeout_seconds: float) -> dict[str, Any]:
        if self.kind == "sqlite":
            columns, rows, truncated = self._run_sqlite(sql, params, max_rows, timeout_seconds)
        else:
            columns, rows, truncated = self._run_postgres(sql, params, max_rows, timeout_seconds)
        return {
            "columns": columns,
            "rows": [{c: _jsonable(v) for c, v in zip(columns, r)} for r in rows],
            "row_count": len(rows),
            "truncated": truncated,
        }

    def _run_sqlite(self, sql, params, max_rows, timeout_seconds):
        # mode=ro opens the file read-only; query_only blocks writes even through attached DBs.
        conn = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True)
        deadline = time.monotonic() + timeout_seconds
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
        try:
            conn.execute("PRAGMA query_only = ON")
            cur = conn.execute(sql, params)
            columns = [d[0] for d in cur.description or []]
            rows = cur.fetchmany(max_rows + 1)
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc):
                raise QueryTimeout(f"query exceeded {timeout_seconds}s") from None
            raise
        finally:
            conn.close()
        return columns, rows[:max_rows], len(rows) > max_rows

    def _run_postgres(self, sql, params, max_rows, timeout_seconds):
        try:
            import psycopg
        except ImportError:  # pragma: no cover
            raise RuntimeError("Postgres support needs: pip install 'mcp-query-catalog[postgres]'") from None

        # psycopg uses %(name)s placeholders, so escape literal % and convert :name.
        pg_sql = PLACEHOLDER_RE.sub(r"%(\1)s", sql.replace("%", "%%"))
        with psycopg.connect(self.url, autocommit=False) as conn:
            conn.read_only = True
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('statement_timeout', %s, true)", (str(int(timeout_seconds * 1000)),))
                try:
                    cur.execute(pg_sql, params)
                except psycopg.errors.QueryCanceled:
                    raise QueryTimeout(f"query exceeded {timeout_seconds}s") from None
                columns = [d.name for d in cur.description or []]
                rows = cur.fetchmany(max_rows + 1)
            conn.rollback()
        return columns, rows[:max_rows], len(rows) > max_rows
