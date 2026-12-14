"""Core PostgreSQL transaction, span persistence, and schema bootstrap base."""

from __future__ import annotations

from contextlib import contextmanager
from importlib.resources import files
import json
from typing import Any, List, Optional

from agent_runtime.framework.core.contracts import SpanRecord
from agent_runtime.framework.core.storage import ObjectStoreProtocol


class PgBase:
    """Base PostgreSQL adapter with managed ConnectionPool, dict queries, spans, and bootstrap."""

    oss: ObjectStoreProtocol

    def __init__(self, dsn: str):
        try:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
        except ModuleNotFoundError as exc:
            if exc.name not in ("psycopg", "psycopg.rows", "psycopg_pool"):
                raise
            raise ImportError('PgOssStore 需要 PostgreSQL 驱动，请安装 "agent-runtime[postgres]"') from exc
        self._dict_row = dict_row
        self._pool_type = ConnectionPool
        self.dsn = dsn
        self._pool: Optional[Any] = None

    def open_pool(self, *, min_size: int = 2, max_size: int = 16) -> None:
        if self._pool is not None:
            return
        pool = self._pool_type(self.dsn, min_size=min_size, max_size=max_size, open=True)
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
            cur.row_factory = self._dict_row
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
        schema = files("agent_runtime.infra.pg").joinpath("sql").joinpath("001_init_pg_schema.sql")
        with self.transaction() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('agent_runtime.schema'))")
            cur.execute(schema.read_text(encoding="utf-8"), prepare=False)
        self.oss.check_available()
