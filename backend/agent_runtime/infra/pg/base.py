"""Core PostgreSQL transaction, span persistence, and schema bootstrap base."""

from __future__ import annotations

from contextlib import contextmanager
from importlib.resources import files
import json
import os
from typing import Any, List, Optional

from psycopg import sql
from psycopg.rows import dict_row

from agent_runtime.framework.core.contracts import SpanRecord


class PgBase:
    """Base PostgreSQL adapter with managed ConnectionPool, dict queries, spans, and bootstrap."""

    def __init__(self, dsn: str):
        self.dsn = dsn
        self._pool: Optional[Any] = None

    def open_pool(self, *, min_size: int = 2, max_size: int = 16) -> None:
        if self._pool is not None:
            return
        from psycopg_pool import ConnectionPool

        pool = ConnectionPool(self.dsn, min_size=min_size, max_size=max_size, open=True)
        self._pool = pool

    def close_pool(self) -> None:
        if self._pool is not None:
            self._pool.close()
            self._pool = None

    @contextmanager
    def transaction(self):
        if self._pool is not None:
            with self._pool.connection() as connection:
                with connection.transaction():
                    with connection.cursor() as cursor:
                        yield cursor
            return

        import psycopg

        with psycopg.connect(self.dsn) as connection:
            with connection.cursor() as cursor:
                yield cursor

    def rows(self, query: str, args=()):
        with self.transaction() as cur:
            cur.row_factory = dict_row
            cur.execute(query, args)
            return cur.fetchall()

    def save_span(self, span: SpanRecord) -> None:
        with self.transaction() as cursor:
            cursor.execute(
                """INSERT INTO agent_spans
                   (trace_id,span_id,parent_span_id,service_name,operation_name,
                    start_ms,duration_ms,status,attributes)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                   ON CONFLICT (trace_id,span_id) DO UPDATE SET
                   duration_ms=EXCLUDED.duration_ms, status=EXCLUDED.status,
                   attributes=EXCLUDED.attributes""",
                (
                    span.trace_id,
                    span.span_id,
                    span.parent_span_id,
                    span.service_name,
                    span.operation_name,
                    span.start_ms,
                    span.duration_ms,
                    span.status,
                    json.dumps(span.attributes),
                ),
            )

    def list_spans(self, trace_id: str) -> List[SpanRecord]:
        with self.transaction() as cursor:
            cursor.execute(
                """SELECT trace_id,span_id,parent_span_id,service_name,operation_name,
                          start_ms,duration_ms,status,attributes
                   FROM agent_spans WHERE trace_id=%s ORDER BY start_ms,span_id""",
                (trace_id,),
            )
            return [SpanRecord(*row) for row in cursor.fetchall()]

    def bootstrap(self) -> None:
        sql_pkg = files("agent_runtime.infra.pg").joinpath("sql")
        with self.transaction() as cur:
            cur.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                       version text PRIMARY KEY,
                       applied_at timestamptz NOT NULL DEFAULT now()
                   )"""
            )
            cur.execute("SELECT version FROM schema_migrations")
            applied = {row[0] for row in cur.fetchall()}
            for fname in ("001_init_pg_schema.sql",):
                if fname in applied:
                    continue
                mig = sql_pkg.joinpath(fname)
                if not mig.is_file():
                    raise FileNotFoundError(f"Missing packaged SQL migration: {fname}")
                cur.execute(mig.read_text(encoding="utf-8"), prepare=False)
                cur.execute(
                    "INSERT INTO schema_migrations(version) VALUES (%s) ON CONFLICT DO NOTHING",
                    (fname,),
                )
            grafana_pw = os.getenv("GRAFANA_PG_PASSWORD", "").strip()
            if grafana_pw:
                cur.execute(
                    """SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname='grafana_reader')
                              AND EXISTS(SELECT 1 FROM pg_roles WHERE rolname=current_user
                                         AND (rolsuper OR rolcreaterole))"""
                )
                if cur.fetchone()[0]:
                    cur.execute(
                        sql.SQL("ALTER ROLE grafana_reader PASSWORD {}").format(
                            sql.Literal(grafana_pw)
                        )
                    )
        self.oss.head_bucket()
