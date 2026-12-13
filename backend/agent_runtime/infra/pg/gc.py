"""Unified PostgreSQL data reclamation & durable blob-deletion queue (`PgGcMixin`).

All physical blob deletions (user file delete, thread delete, overwrite supersede, and TTL expiry)
follow ONE mechanism:
  1. Inside the DB transaction that removes/updates business rows, enqueue independent `oss_key`s
     into `pending_blob_deletions`.
  2. Immediately after commit, attempt `_flush_pending_blobs(keys)`:
     - On success (or missing blob — idempotent): remove from `pending_blob_deletions`.
     - On `OSError`: keep in `pending_blob_deletions`, increment `attempts`, record `last_error`,
       and push `next_retry_at` forward with exponential backoff.
  3. Periodic `reap_pending_blob_deletions()` / `reclaim_expired_data()` retries fairly
     (`ORDER BY attempts ASC, next_retry_at ASC, created_at ASC`) so failing items never starve healthy ones.
"""

from __future__ import annotations

import logging
from typing import Dict, Iterable, Optional

from agent_runtime.framework.core.config import env_int
from agent_runtime.infra.pg.base import PgBase
from agent_runtime.infra.pg.runs import cancel_expired_approval


def _default_trace_ttl_days() -> int:
    return env_int("AGENT_TRACE_TTL_DAYS", 30, min_value=0)


def _default_run_ttl_days() -> int:
    return env_int("AGENT_RUN_TTL_DAYS", 0, min_value=0)


class PgBlobQueue(PgBase):
    """Durable deletion queue shared by file, session and expiry operations."""

    def _enqueue_pending_blobs(self, cur, keys: Iterable[Optional[str]]) -> None:
        clean = sorted({k for k in keys if k})
        if not clean:
            return
        cur.execute(
            """INSERT INTO pending_blob_deletions(oss_key)
               SELECT unnest(%s::text[])
               ON CONFLICT (oss_key) DO NOTHING""",
            (clean,),
        )

    @staticmethod
    def _mark_pending_blob_failed(cur, key: str, err_msg: str) -> None:
        cur.execute(
            """UPDATE pending_blob_deletions
               SET attempts = attempts + 1,
                   last_error = %s,
                   next_retry_at = clock_timestamp() + make_interval(
                       secs => LEAST(3600, 5 * power(2, LEAST(attempts, 10)))::double precision
                   )
               WHERE oss_key = %s""",
            (err_msg, key),
        )

    def _delete_blobs(self, keys: Iterable[Optional[str]]) -> tuple[list[str], list[tuple[str, str]]]:
        deleted: list[str] = []
        failed: list[tuple[str, str]] = []
        for key in sorted({k for k in keys if k}):
            try:
                self.oss.delete_object(key)
                deleted.append(key)
            except OSError as exc:
                failed.append((key, str(exc)[:300]))
                logging.getLogger(__name__).warning("Failed to delete blob %s", key, exc_info=True)
        return deleted, failed

    def _flush_pending_blobs(self, keys: Iterable[Optional[str]]) -> int:
        deleted, failed = self._delete_blobs(keys)
        if not deleted and not failed:
            return 0
        with self.transaction() as cur:
            if deleted:
                cur.execute("DELETE FROM pending_blob_deletions WHERE oss_key = ANY(%s)", (deleted,))
            for key, err_msg in failed:
                self._mark_pending_blob_failed(cur, key, err_msg)
        return len(deleted)

    def _rollback_uncommitted_blobs(self, keys: Iterable[Optional[str]]) -> None:
        """Clean up blobs written before a failed DB commit; persist any unlink failures for retry."""
        _, failed = self._delete_blobs(keys)
        if not failed:
            return
        logger = logging.getLogger(__name__)
        try:
            with self.transaction() as cur:
                self._enqueue_pending_blobs(cur, [k for k, _ in failed])
                for key, err_msg in failed:
                    self._mark_pending_blob_failed(cur, key, err_msg)
        except Exception:
            record_orphan = getattr(self.oss, "record_orphan_blob", None)
            if record_orphan is not None:
                for key, _ in failed:
                    try:
                        record_orphan(key)
                    except OSError:
                        logger.error("Failed to record orphan blob %s to local journal", key, exc_info=True)
            else:
                logger.error("DB unavailable while persisting rolled-back blobs: %s", [k for k, _ in failed], exc_info=True)

    def reap_pending_blob_deletions(self, *, limit: int = 200) -> int:
        """Retry persisted blob deletions (importing local orphan spool via claim -> DB commit -> ack)."""
        claim_orphans = getattr(self.oss, "claim_orphan_blobs", None)
        ack_orphans = getattr(self.oss, "ack_orphan_blobs", None)
        if claim_orphans is not None and ack_orphans is not None:
            try:
                claimed = claim_orphans(limit=limit)
                if claimed:
                    tokens = [token for token, _ in claimed]
                    keys = [key for _, key in claimed]
                    with self.transaction() as cur:
                        self._enqueue_pending_blobs(cur, keys)
                    # Only acknowledge local spool entries AFTER the DB transaction has committed.
                    ack_orphans(tokens)
            except Exception:
                logging.getLogger(__name__).warning("Failed to import local orphan-blob spool; retained for retry", exc_info=True)
        rows = self.rows(
            """SELECT oss_key FROM pending_blob_deletions
               WHERE next_retry_at <= clock_timestamp()
               ORDER BY attempts ASC, next_retry_at ASC, created_at ASC
               LIMIT %s""",
            (max(1, int(limit)),),
        )
        if not rows:
            return 0
        return self._flush_pending_blobs([r["oss_key"] for r in rows])


class PgGcMixin(PgBlobQueue):
    """Bounded lifecycle reapers for the runtime storage."""

    def reap_expired_approvals(self, *, limit: int) -> int:
        # Serialize with decisions on the run row and recheck expiry under the lock.
        with self.transaction() as cur:
            cur.execute(
                """SELECT r.run_id, a.review_id FROM agent_runs r
                   JOIN tool_approvals a ON a.run_id=r.run_id AND a.review_id=r.resume_review_id
                   WHERE r.status='paused' AND a.decision='pending' AND a.expires_at<=now()
                   ORDER BY a.expires_at LIMIT %s FOR UPDATE OF r SKIP LOCKED""",
                (max(1, int(limit)),),
            )
            return sum(cancel_expired_approval(cur, *row) for row in cur.fetchall())

    def reap_expired_outputs(self, *, limit: int = 200) -> int:
        """Delete expired `tool_outputs` rows and enqueue their blobs into `pending_blob_deletions`."""
        with self.transaction() as cur:
            cur.execute(
                """SELECT ref_id, oss_key FROM tool_outputs
                   WHERE expires_at <= now()
                   ORDER BY expires_at ASC LIMIT %s
                   FOR UPDATE SKIP LOCKED""",
                (max(1, int(limit)),),
            )
            expired = cur.fetchall()
            if not expired:
                return 0
            ref_ids = [r[0] for r in expired]
            keys = [r[1] for r in expired if r[1]]
            self._enqueue_pending_blobs(cur, keys)
            cur.execute("DELETE FROM tool_outputs WHERE ref_id = ANY(%s)", (ref_ids,))
            reaped = cur.rowcount
        if keys:
            self._flush_pending_blobs(keys)
        return reaped

    def reap_expired_workspace_files(self, *, limit: int = 100) -> int:
        """Reap expired `workspace_files` (protecting active runs & in-flight readers via SKIP LOCKED)."""
        all_keys: set[str] = set()
        reaped = 0
        with self.transaction() as cur:
            cur.execute(
                """SELECT wf.thread_id, wf.logical_path, wf.oss_key, wf.extracted_oss_key
                   FROM workspace_files wf
                   WHERE wf.expires_at IS NOT NULL AND wf.expires_at <= now()
                     AND NOT EXISTS (
                         SELECT 1 FROM agent_runs r
                         WHERE r.thread_id = wf.thread_id AND r.status IN ('running', 'paused')
                     )
                   ORDER BY wf.expires_at ASC
                   LIMIT %s
                   FOR UPDATE OF wf SKIP LOCKED""",
                (max(1, int(limit)),),
            )
            candidates = cur.fetchall()
            if not candidates:
                return 0
            for thread_id, logical_path, oss_key, extracted_oss_key in candidates:
                cur.execute(
                    "SELECT oss_key, extracted_oss_key FROM workspace_upload_versions WHERE thread_id=%s AND logical_path=%s",
                    (thread_id, logical_path),
                )
                archived = cur.fetchall()
                all_keys.update(k for pair in [(oss_key, extracted_oss_key), *archived] for k in pair if k)
                cur.execute(
                    "DELETE FROM workspace_files WHERE thread_id=%s AND logical_path=%s",
                    (thread_id, logical_path),
                )
                reaped += cur.rowcount
            self._enqueue_pending_blobs(cur, all_keys)
        if all_keys:
            self._flush_pending_blobs(all_keys)
        return reaped

    def reap_expired_upload_versions(self, *, limit: int = 100) -> int:
        """Independently reap expired historical versions in `workspace_upload_versions` while protecting active runs & readers."""
        all_keys: set[str] = set()
        reaped = 0
        with self.transaction() as cur:
            cur.execute(
                """SELECT v.thread_id, v.logical_path, v.sha256, v.oss_key, v.extracted_oss_key
                   FROM workspace_upload_versions v
                   WHERE v.expires_at IS NOT NULL AND v.expires_at <= now()
                     AND NOT EXISTS (
                         SELECT 1 FROM agent_runs r
                         WHERE r.thread_id = v.thread_id AND r.status IN ('running', 'paused')
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM workspace_files wf
                         WHERE wf.thread_id = v.thread_id
                           AND wf.logical_path = v.logical_path
                           AND (
                               wf.oss_key IN (v.oss_key, v.extracted_oss_key)
                               OR wf.extracted_oss_key IN (v.oss_key, v.extracted_oss_key)
                           )
                     )
                   ORDER BY v.expires_at ASC
                   LIMIT %s
                   FOR UPDATE OF v SKIP LOCKED""",
                (max(1, int(limit)),),
            )
            candidates = cur.fetchall()
            if not candidates:
                return 0
            for thread_id, logical_path, sha256, oss_key, extracted_oss_key in candidates:
                all_keys.update(k for k in (oss_key, extracted_oss_key) if k)
                cur.execute(
                    "DELETE FROM workspace_upload_versions WHERE thread_id=%s AND logical_path=%s AND sha256=%s",
                    (thread_id, logical_path, sha256),
                )
                reaped += cur.rowcount
            self._enqueue_pending_blobs(cur, all_keys)
        if all_keys:
            self._flush_pending_blobs(all_keys)
        return reaped

    def reap_expired_runs(self, *, ttl_days: Optional[int] = None, limit: int = 500) -> int:
        """Remove old terminal `agent_runs` rows beyond retention window (disabled when ttl_days=0)."""
        effective_days = _default_run_ttl_days() if ttl_days is None else max(0, int(ttl_days))
        if effective_days <= 0:
            return 0
        with self.transaction() as cur:
            cur.execute(
                """DELETE FROM agent_runs
                   WHERE run_id IN (
                       SELECT run_id FROM agent_runs
                       WHERE status IN ('completed', 'cancelled', 'failed')
                         AND updated_at < now() - make_interval(days => %s)
                       ORDER BY updated_at ASC
                       LIMIT %s
                   )""",
                (effective_days, max(1, int(limit))),
            )
            return cur.rowcount

    def reap_expired_traces(self, *, ttl_days: Optional[int] = None, limit: int = 500) -> int:
        """Remove old `runtime_traces` and `agent_spans` beyond retention window for idle threads."""
        effective_days = _default_trace_ttl_days() if ttl_days is None else max(0, int(ttl_days))
        if effective_days <= 0:
            return 0
        with self.transaction() as cur:
            cur.execute(
                """SELECT rt.trace_id
                   FROM runtime_traces rt
                   WHERE rt.created_at < now() - make_interval(days => %s)
                     AND NOT EXISTS (
                         SELECT 1 FROM agent_runs r
                         WHERE r.thread_id = rt.thread_id AND r.status IN ('running', 'paused')
                     )
                   ORDER BY rt.created_at ASC
                   LIMIT %s""",
                (effective_days, max(1, int(limit))),
            )
            trace_ids = [row[0] for row in cur.fetchall()]
            if not trace_ids:
                return 0
            cur.execute("DELETE FROM agent_spans WHERE trace_id = ANY(%s)", (trace_ids,))
            cur.execute("DELETE FROM runtime_traces WHERE trace_id = ANY(%s)", (trace_ids,))
            return cur.rowcount

    def reclaim_expired_data(
        self,
        *,
        batch_size: int = 100,
        trace_ttl_days: Optional[int] = None,
        run_ttl_days: Optional[int] = None,
    ) -> Dict[str, int]:
        """Run one bounded reclamation pass across outputs, workspace files, historical versions, pending blobs, and history."""
        return {
            "approvals": self.reap_expired_approvals(limit=batch_size),
            "tool_outputs": self.reap_expired_outputs(limit=batch_size),
            "workspace_files": self.reap_expired_workspace_files(limit=batch_size),
            "upload_versions": self.reap_expired_upload_versions(limit=batch_size),
            "pending_blobs": self.reap_pending_blob_deletions(limit=batch_size),
            "traces": self.reap_expired_traces(ttl_days=trace_ttl_days, limit=batch_size),
            "runs": self.reap_expired_runs(ttl_days=run_ttl_days, limit=batch_size),
        }
