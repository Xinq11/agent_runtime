"""Local, atomic storage for immutable artifact versions."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile
from uuid import uuid4

from agent_runtime.framework.core.config import env_int
from agent_runtime.framework.core.contracts.artifacts import StorageQuotaExceeded


def _min_free_disk_bytes() -> int:
    return env_int("AGENT_MIN_FREE_DISK_BYTES", 100 * 1024 * 1024, min_value=0)


class LocalFileStore:
    def __init__(self, root: str | Path | None = None):
        resolved_root: str | Path = root if root is not None else (os.getenv("AGENT_DATA_DIR") or ".agent_data")
        self.root = Path(resolved_root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def check_available(self) -> None:
        if not self.root.is_dir() or not os.access(self.root, os.R_OK | os.W_OK | os.X_OK):
            raise OSError(f"Artifact directory unavailable: {self.root}")

    def check_disk_space(self, incoming_bytes: int = 0) -> None:
        min_free = _min_free_disk_bytes()
        if min_free <= 0:
            return
        free = shutil.disk_usage(self.root).free
        if free - max(0, int(incoming_bytes)) < min_free:
            raise StorageQuotaExceeded(
                f"磁盘剩余空间不足（低于低水位保护 {min_free // (1024 * 1024)} MiB），已拒绝写入",
                code="disk_low_water",
                status_code=507,
            )

    def _path(self, key: str) -> Path:
        relative = Path(key)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError("Expected a relative artifact path")
        path = (self.root / relative).resolve()
        if path == self.root or not path.is_relative_to(self.root):
            raise ValueError("Artifact path escapes storage directory")
        return path

    def put_bytes(self, key: str, data: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(data)
                stream.close()
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)

    def put_text(self, key: str, text: str) -> None:
        self.put_bytes(key, text.encode("utf-8"))

    def get_bytes(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def get_text(self, key: str) -> str:
        return self.get_bytes(key).decode("utf-8")

    def delete_object(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def _orphan_dir(self) -> Path:
        spool = self.root / ".orphan_blobs"
        spool.mkdir(parents=True, exist_ok=True)
        return spool

    def record_orphan_blob(self, key: str) -> None:
        """Atomically persist one orphan blob key as an independent spool file (fsync + rename).

        Each record uses a unique filename so concurrent appends and in-flight GC batches
        never overwrite or lose each other.
        """
        spool = self._orphan_dir()
        target = spool / f"{uuid4().hex}.orphan"
        with NamedTemporaryFile("w", encoding="utf-8", dir=spool, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(key)
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)

    def claim_orphan_blobs(self, limit: int = 200) -> list[tuple[str, str]]:
        """Read up to `limit` spool entries as `(token, oss_key)` WITHOUT deleting them."""
        spool = self.root / ".orphan_blobs"
        if not spool.is_dir():
            return []
        claimed: list[tuple[str, str]] = []
        for entry in sorted(spool.iterdir()):
            if len(claimed) >= max(1, int(limit)):
                break
            if not entry.name.endswith(".orphan") or not entry.is_file():
                continue
            try:
                key = entry.read_text(encoding="utf-8").strip()
            except FileNotFoundError:
                continue
            if key:
                claimed.append((entry.name, key))
            else:
                entry.unlink(missing_ok=True)
        return claimed

    def ack_orphan_blobs(self, tokens: list[str]) -> None:
        """Delete ONLY the acknowledged spool tokens after DB enqueue has committed."""
        spool = self.root / ".orphan_blobs"
        if not spool.is_dir():
            return
        for token in tokens:
            if not token.endswith(".orphan") or "/" in token or "\\" in token or ".." in token:
                continue
            (spool / token).unlink(missing_ok=True)
