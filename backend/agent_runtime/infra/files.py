"""Local, atomic storage for immutable artifact versions."""

from __future__ import annotations

import os
from pathlib import Path
from tempfile import NamedTemporaryFile


class LocalFileStore:
    def __init__(self, root: str | Path | None = None):
        self.root = Path(root or os.getenv("AGENT_DATA_DIR", ".agent_data")).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def check_available(self) -> None:
        if not self.root.is_dir() or not os.access(self.root, os.R_OK | os.W_OK | os.X_OK):
            raise OSError(f"Artifact directory unavailable: {self.root}")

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
