"""PostgreSQL and object-store repository mixin for tool-output spills and versioned workspace files.

Lifecycle reclamation and durable blob deletion live in `gc.py` (`PgGcMixin`).
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import hashlib
import time
from typing import Any, List, Optional, Tuple, TYPE_CHECKING

from agent_runtime.framework.core.config import env_int, uid
from agent_runtime.framework.core.contracts import ToolOutputBlob, WorkspaceFileRecord
from agent_runtime.framework.core.contracts.artifacts import MAX_FILES_PER_THREAD, StorageQuotaExceeded

if TYPE_CHECKING:
    from agent_runtime.framework.core.storage import ObjectStoreProtocol

_REFERENCED_UPLOAD = """EXISTS (
    SELECT 1 FROM session_messages m WHERE m.thread_id=v.thread_id AND (
        m.metadata->'attachment_hashes'->>v.logical_path = v.sha256 OR
        m.metadata->'written_file' = jsonb_build_object('path', v.logical_path, 'sha256', v.sha256) OR
        m.metadata->'visuals' @> jsonb_build_array(jsonb_build_object(
            'path', v.logical_path, 'sha256', v.sha256))
    )
)"""

_ACTIVE_RUN_EXISTS = """EXISTS (
    SELECT 1 FROM agent_runs r
    WHERE r.thread_id = %s AND r.status IN ('running', 'paused')
)"""

_WORKSPACE_COLUMNS = """thread_id,logical_path,version,oss_key,sha256,size_bytes,
    content_type,updated_by,extracted_oss_key,extracted_chars,updated_at,expires_at"""


def _default_output_ttl_sec() -> int:
    return env_int("AGENT_TOOL_OUTPUT_TTL_SEC", 86400, min_value=60)


def _default_file_ttl_sec() -> int:
    return env_int("AGENT_FILE_TTL_DAYS", 30, min_value=0) * 86400


def _max_user_storage_bytes() -> int:
    return env_int("AGENT_MAX_USER_STORAGE_BYTES", 200 * 1024 * 1024, min_value=0)


def _max_total_storage_bytes() -> int:
    return env_int("AGENT_MAX_TOTAL_STORAGE_BYTES", 2 * 1024 * 1024 * 1024, min_value=0)


def _iso_or_none(value) -> Optional[str]:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


class PgArtifactsMixin:
    """Tool output spills and versioned workspace files with quota & TTL enforcement."""

    if TYPE_CHECKING:
        oss: ObjectStoreProtocol
        transaction: Any
        rows: Any
        _enqueue_pending_blobs: Any
        _flush_pending_blobs: Any
        _rollback_uncommitted_blobs: Any

    def save_tool_output(self, ctx, tool_name, full_text, preview, ttl_sec: Optional[int] = None) -> ToolOutputBlob:
        effective_ttl = _default_output_ttl_sec() if ttl_sec is None else max(1, int(ttl_sec))
        raw_len = len(full_text.encode("utf-8"))
        check_disk = getattr(self.oss, "check_disk_space", None)
        if check_disk is not None:
            check_disk(raw_len)
        ref = uid("out")
        obj = f"outputs/{ref}.txt"
        self.oss.put_text(obj, full_text)
        expires = time.time() + effective_ttl
        try:
            with self.transaction() as cur:
                cur.execute(
                    """INSERT INTO tool_outputs(ref_id,resource_owner,tool_name,
                          preview,total_chars,expires_at,oss_key,thread_id)
                       VALUES (%s,%s,%s,%s,%s,to_timestamp(%s),%s,
                               (SELECT thread_id FROM runtime_traces WHERE trace_id=%s))""",
                    (
                        ref,
                        ctx.auth_scope.user_id,
                        tool_name,
                        preview,
                        len(full_text),
                        expires,
                        obj,
                        ctx.trace_id,
                    ),
                )
        except Exception:
            self._rollback_uncommitted_blobs([obj])
            raise
        return ToolOutputBlob(
            ref,
            ctx.auth_scope.user_id,
            tool_name,
            preview,
            len(full_text),
            expires,
            oss_key=obj,
        )

    def _acquire_quota_lock(self, cur, actor_id: str) -> None:
        """Serialize cross-thread quota checks atomically using transaction-scoped PG advisory locks.

        Lock order is strictly global -> user (before any agent_threads row lock) to prevent deadlocks.
        """
        if _max_total_storage_bytes() > 0:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('agent_runtime:storage_quota:global'))")
        elif _max_user_storage_bytes() > 0:
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtext('agent_runtime:storage_quota:user:' || %s))",
                (actor_id,),
            )

    def _check_storage_quotas(self, cur, actor_id: str, incoming_bytes: int, *, replaced_bytes: int = 0) -> None:
        user_limit = _max_user_storage_bytes()
        if user_limit > 0:
            cur.execute(
                """SELECT
                       COALESCE((SELECT SUM(size_bytes) FROM workspace_files WHERE updated_by=%s), 0)
                     + COALESCE((SELECT SUM(size_bytes) FROM workspace_upload_versions WHERE updated_by=%s), 0)""",
                (actor_id, actor_id),
            )
            used_by_user = max(0, int(cur.fetchone()[0] or 0) - replaced_bytes)
            if used_by_user + incoming_bytes > user_limit:
                raise StorageQuotaExceeded(
                    f"用户存储空间配额不足（已用 {used_by_user} B / 上限 {user_limit} B）",
                    code="quota_exceeded",
                    status_code=507,
                )
        total_limit = _max_total_storage_bytes()
        if total_limit > 0:
            cur.execute(
                """SELECT
                       COALESCE((SELECT SUM(size_bytes) FROM workspace_files), 0)
                     + COALESCE((SELECT SUM(size_bytes) FROM workspace_upload_versions), 0)"""
            )
            used_total = max(0, int(cur.fetchone()[0] or 0) - replaced_bytes)
            if used_total + incoming_bytes > total_limit:
                raise StorageQuotaExceeded(
                    f"全局存储空间配额不足（已用 {used_total} B / 上限 {total_limit} B）",
                    code="quota_exceeded",
                    status_code=507,
                )

    def read_tool_output_page(self, ctx, ref_id, offset=0, limit=4000) -> Tuple[Optional[str], Optional[str]]:
        if type(offset) is not int or offset < 0 or type(limit) is not int or limit < 1:
            return None, "invalid_page"
        with self.transaction() as cur:
            # Hold FOR SHARE until oss.get_text finishes so concurrent reap_expired_outputs (SKIP LOCKED) cannot unlink it.
            cur.execute(
                """SELECT oss_key, total_chars FROM tool_outputs
                   WHERE ref_id=%s AND resource_owner=%s AND expires_at>now()
                   FOR SHARE""",
                (ref_id, ctx.auth_scope.user_id),
            )
            row = cur.fetchone()
            if not row or not row[0]:
                return None, "output_not_found"
            oss_key, total_chars = row[0], int(row[1] or 0)
            if offset >= total_chars:
                return (
                    f"[tool_output ref_id={ref_id} chars={total_chars}..{total_chars}/{total_chars} has_more=false EOF]",
                    None,
                )
            full_text = self.oss.get_text(oss_key)
        actual_total = len(full_text)
        if offset >= actual_total:
            return (
                f"[tool_output ref_id={ref_id} chars={actual_total}..{actual_total}/{actual_total} has_more=false EOF]",
                None,
            )
        end = min(offset + min(limit, 8000), actual_total)
        chunk = full_text[offset:end]
        if end < actual_total:
            header = f"[tool_output ref_id={ref_id} chars={offset}..{end}/{actual_total} has_more=true next_offset={end}]"
        else:
            header = f"[tool_output ref_id={ref_id} chars={offset}..{end}/{actual_total} has_more=false]"
        return f"{header}\n{chunk}", None

    def write_workspace_file(
        self,
        thread_id: str,
        logical_path: str,
        content: str,
        *,
        actor_id: str,
        content_type: str = "text/plain; charset=utf-8",
        run_id: Optional[str] = None,
        ttl_sec: Optional[int] = None,
    ) -> WorkspaceFileRecord:
        raw = content.encode("utf-8")
        return self.write_workspace_binary(
            thread_id,
            logical_path,
            raw,
            run_id=run_id,
            extracted_text=content,
            is_binary=False,
            actor_id=actor_id,
            content_type=content_type,
            ttl_sec=ttl_sec,
        )

    def write_workspace_binary(
        self,
        thread_id: str,
        logical_path: str,
        raw_bytes: bytes,
        *,
        extracted_text: str,
        is_binary: bool,
        actor_id: str,
        content_type: str = "application/octet-stream",
        max_files_per_thread: int = MAX_FILES_PER_THREAD,
        expected_thread_created_at: Optional[datetime] = None,
        run_id: Optional[str] = None,
        ttl_sec: Optional[int] = None,
    ) -> WorkspaceFileRecord:
        incoming_disk_bytes = len(raw_bytes) + (len(extracted_text.encode("utf-8")) if is_binary else 0)
        check_disk = getattr(self.oss, "check_disk_space", None)
        if check_disk is not None:
            check_disk(incoming_disk_bytes)

        digest = hashlib.sha256(raw_bytes).hexdigest()
        # Fast pre-check per-thread count and storage quotas before writing blobs to disk
        with self.transaction() as cur:
            cur.execute(
                "SELECT size_bytes, sha256 FROM workspace_files WHERE thread_id=%s AND logical_path=%s",
                (thread_id, logical_path),
            )
            existing_pre = cur.fetchone()
            if existing_pre is None:
                cur.execute(
                    "SELECT count(*) FROM workspace_files WHERE thread_id=%s",
                    (thread_id,),
                )
                if int(cur.fetchone()[0]) >= max_files_per_thread:
                    raise ValueError(f"单会话工作区文件数已达上限（{max_files_per_thread} 个）")
            pre_replaced = int(existing_pre[0]) if (existing_pre and existing_pre[1] == digest) else 0
            self._check_storage_quotas(cur, actor_id, len(raw_bytes), replaced_bytes=pre_replaced)

        effective_ttl_sec = _default_file_ttl_sec() if ttl_sec is None else max(0, int(ttl_sec))
        oss_key = f"workspaces/{thread_id}/blobs/{uid('wf')}"
        extracted_oss_key = f"{oss_key}.extracted.txt" if is_binary else oss_key
        extracted_chars = len(extracted_text)
        superseded_keys: set[str] = set()
        try:
            self.oss.put_bytes(oss_key, raw_bytes)
            if is_binary:
                self.oss.put_text(extracted_oss_key, extracted_text)
            with self.transaction() as cur:
                # Canonical lock order: quota advisory lock -> agent_threads -> workspace_files -> versions.
                self._acquire_quota_lock(cur, actor_id)
                cur.execute("SELECT actor_id, created_at FROM agent_threads WHERE thread_id=%s FOR UPDATE", (thread_id,))
                thread = cur.fetchone()
                if thread is None or thread[0] != actor_id or (expected_thread_created_at is not None and thread[1] != expected_thread_created_at):
                    raise LookupError("对话不存在")
                if run_id is not None:
                    cur.execute(
                        "SELECT 1 FROM agent_runs WHERE run_id=%s AND thread_id=%s AND actor_id=%s AND status='running' FOR SHARE",
                        (run_id, thread_id, actor_id),
                    )
                    if cur.fetchone() is None:
                        raise LookupError("原运行已结束或会话已删除")
                cur.execute(
                    "SELECT oss_key, extracted_oss_key, sha256, size_bytes FROM workspace_files WHERE thread_id=%s AND logical_path=%s FOR UPDATE",
                    (thread_id, logical_path),
                )
                prev = cur.fetchone()
                replaced_bytes = 0
                if prev is None:
                    cur.execute(
                        "SELECT count(*) FROM workspace_files WHERE thread_id=%s",
                        (thread_id,),
                    )
                    if int(cur.fetchone()[0]) >= max_files_per_thread:
                        raise ValueError(f"单会话工作区文件数已达上限（{max_files_per_thread} 个）")
                else:
                    replaced_bytes = int(prev[3] or 0)
                    superseded_keys = {key for key in prev[:2] if key}
                    cur.execute(
                        f"""INSERT INTO workspace_upload_versions ({_WORKSPACE_COLUMNS})
                           SELECT {_WORKSPACE_COLUMNS} FROM workspace_files
                           WHERE thread_id=%s AND logical_path=%s
                           ON CONFLICT (thread_id,logical_path,sha256) DO NOTHING""",
                        (thread_id, logical_path),
                    )
                    if cur.rowcount:
                        superseded_keys.clear()
                    if logical_path.startswith("uploads/"):
                        # Keep the previous draft for a second tab and every revision used in history.
                        cur.execute(
                            f"""DELETE FROM workspace_upload_versions v
                               WHERE v.thread_id=%s AND v.logical_path=%s AND v.sha256<>%s
                                 AND NOT {_REFERENCED_UPLOAD}
                               RETURNING oss_key, extracted_oss_key""",
                            (thread_id, logical_path, prev[2]),
                        )
                        superseded_keys.update(key for row in cur.fetchall() for key in row if key)
                self._check_storage_quotas(cur, actor_id, len(raw_bytes), replaced_bytes=replaced_bytes)
                cur.execute(
                    """INSERT INTO workspace_files
                       (thread_id,logical_path,version,oss_key,sha256,size_bytes,
                        content_type,updated_by,extracted_oss_key,extracted_chars,
                        updated_at,expires_at)
                       VALUES (%s,%s,1,%s,%s,%s,%s,%s,%s,%s,now(),
                               CASE WHEN %s > 0 THEN now() + make_interval(secs => %s) ELSE NULL END)
                       ON CONFLICT (thread_id,logical_path) DO UPDATE SET
                       version=workspace_files.version + 1, oss_key=EXCLUDED.oss_key,
                       sha256=EXCLUDED.sha256, size_bytes=EXCLUDED.size_bytes,
                       content_type=EXCLUDED.content_type, updated_by=EXCLUDED.updated_by,
                       extracted_oss_key=EXCLUDED.extracted_oss_key,
                       extracted_chars=EXCLUDED.extracted_chars,
                       updated_at=now(),
                       expires_at=EXCLUDED.expires_at
                       RETURNING version, expires_at""",
                    (
                        thread_id,
                        logical_path,
                        oss_key,
                        digest,
                        len(raw_bytes),
                        content_type,
                        actor_id,
                        extracted_oss_key,
                        extracted_chars,
                        effective_ttl_sec,
                        effective_ttl_sec,
                    ),
                )
                row_ret = cur.fetchone()
                version = int(row_ret[0])
                expires_at = _iso_or_none(row_ret[1])
                superseded_keys.difference_update({oss_key, extracted_oss_key})
                if superseded_keys:
                    self._enqueue_pending_blobs(cur, superseded_keys)
        except Exception:
            self._rollback_uncommitted_blobs([oss_key, extracted_oss_key])
            raise

        if superseded_keys:
            self._flush_pending_blobs(superseded_keys)

        return WorkspaceFileRecord(
            thread_id=thread_id,
            logical_path=logical_path,
            version=version,
            oss_key=oss_key,
            sha256=digest,
            size_bytes=len(raw_bytes),
            content_type=content_type,
            updated_by=actor_id,
            extracted_oss_key=extracted_oss_key,
            extracted_chars=extracted_chars,
            expires_at=expires_at,
            expired=False,
        )

    @contextmanager
    def _workspace_record(self, thread_id: str, logical_path: str, sha256: Optional[str]):
        columns = """thread_id,logical_path,version,oss_key,sha256,size_bytes,
                     content_type,updated_by,extracted_oss_key,extracted_chars,
                     expires_at,(expires_at IS NOT NULL AND expires_at <= now()) AS raw_expired"""
        with self.transaction() as cur:
            # Overwrite, deletion, and GC all lock these rows before retiring any blob keys.
            cur.execute(
                f"""SELECT {columns} FROM workspace_files
                    WHERE thread_id=%s AND logical_path=%s FOR SHARE""",
                (thread_id, logical_path),
            )
            row = cur.fetchone()
            if row and sha256 and row[4] != sha256:
                cur.execute(
                    f"""SELECT {columns} FROM workspace_upload_versions
                        WHERE thread_id=%s AND logical_path=%s AND sha256=%s
                        FOR SHARE""",
                    (thread_id, logical_path, sha256),
                )
                row = cur.fetchone()
            if not row:
                yield None, "file_not_found"
                return
            raw_expired = bool(row[11])
            is_expired = False
            if raw_expired:
                cur.execute(f"SELECT 1 WHERE {_ACTIVE_RUN_EXISTS}", (thread_id,))
                is_expired = cur.fetchone() is None
            record = WorkspaceFileRecord(
                thread_id=row[0],
                logical_path=row[1],
                version=row[2],
                oss_key=row[3],
                sha256=row[4],
                size_bytes=row[5],
                content_type=row[6],
                updated_by=row[7],
                extracted_oss_key=row[8],
                extracted_chars=row[9],
                expires_at=_iso_or_none(row[10]),
                expired=is_expired,
            )
            if is_expired:
                yield record, "file_expired"
                return
            yield record, None

    def read_workspace_file(
        self, thread_id: str, logical_path: str, *, sha256: Optional[str] = None
    ) -> Tuple[Optional[str], Optional[WorkspaceFileRecord], Optional[str]]:
        with self._workspace_record(thread_id, logical_path, sha256) as (rec, err):
            if err or rec is None:
                return None, rec, err or "file_not_found"
            text_key = rec.extracted_oss_key or rec.oss_key
            return self.oss.get_text(text_key), rec, None

    def workspace_pdf_page_count(self, record: WorkspaceFileRecord) -> int:
        from agent_runtime.infra.vision import pdf_page_count

        raw, _, error = self.read_workspace_bytes(record.thread_id, record.logical_path, sha256=record.sha256)
        if error or raw is None:
            raise FileNotFoundError(record.logical_path)
        return pdf_page_count(raw)

    def read_workspace_bytes(
        self, thread_id: str, logical_path: str, *, sha256: Optional[str] = None
    ) -> Tuple[Optional[bytes], Optional[WorkspaceFileRecord], Optional[str]]:
        with self._workspace_record(thread_id, logical_path, sha256) as (rec, err):
            if err or rec is None:
                return None, rec, err or "file_not_found"
            return self.oss.get_bytes(rec.oss_key), rec, None

    def list_workspace_files(self, thread_id: str) -> List[WorkspaceFileRecord]:
        rows = self.rows(
            """SELECT wf.thread_id,wf.logical_path,wf.version,wf.oss_key,wf.sha256,wf.size_bytes,
                      wf.content_type,wf.updated_by,wf.extracted_oss_key,wf.extracted_chars,
                      wf.expires_at,
                      (wf.expires_at IS NOT NULL AND wf.expires_at <= now()
                       AND NOT EXISTS (
                           SELECT 1 FROM agent_runs r
                           WHERE r.thread_id = wf.thread_id AND r.status IN ('running', 'paused')
                       )) AS expired
               FROM workspace_files wf
               WHERE wf.thread_id=%s
               ORDER BY wf.logical_path""",
            (thread_id,),
        )
        return [
            WorkspaceFileRecord(
                thread_id=r["thread_id"],
                logical_path=r["logical_path"],
                version=r["version"],
                oss_key=r["oss_key"],
                sha256=r["sha256"],
                size_bytes=r["size_bytes"],
                content_type=r["content_type"],
                updated_by=r["updated_by"],
                extracted_oss_key=r["extracted_oss_key"],
                extracted_chars=r["extracted_chars"],
                expires_at=_iso_or_none(r["expires_at"]),
                expired=bool(r["expired"]),
            )
            for r in rows
        ]

    def delete_workspace_file(
        self, thread_id: str, logical_path: str, *, draft_sha256: Optional[str] = None
    ) -> None:
        with self.transaction() as cur:
            cur.execute("SELECT thread_id FROM agent_threads WHERE thread_id=%s FOR UPDATE", (thread_id,))
            if draft_sha256 is not None:
                # Removing a draft may only reclaim a single unreferenced upload.
                cur.execute(
                    f"""SELECT 1 FROM workspace_files v WHERE thread_id=%s AND logical_path=%s
                        AND version=1 AND sha256=%s AND NOT {_REFERENCED_UPLOAD}""",
                    (thread_id, logical_path, draft_sha256),
                )
                if not cur.fetchone():
                    return
            cur.execute(
                """SELECT oss_key, extracted_oss_key FROM workspace_files
                   WHERE thread_id=%s AND logical_path=%s
                   FOR UPDATE""",
                (thread_id, logical_path),
            )
            row = cur.fetchone()
            if not row:
                raise LookupError("文件不存在")
            cur.execute(
                """SELECT oss_key, extracted_oss_key FROM workspace_upload_versions
                   WHERE thread_id=%s AND logical_path=%s
                   FOR UPDATE""",
                (thread_id, logical_path),
            )
            archived = cur.fetchall()
            keys = {key for pair in [row, *archived] for key in pair if key}
            self._enqueue_pending_blobs(cur, keys)
            cur.execute(
                "DELETE FROM workspace_files WHERE thread_id=%s AND logical_path=%s",
                (thread_id, logical_path),
            )
        if keys:
            self._flush_pending_blobs(keys)
