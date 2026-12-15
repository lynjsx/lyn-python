"""Multipart uploaded file wrapper with size, MIME, and extension validation."""

from __future__ import annotations

import os
from typing import Iterable

from ..errors import RpcError


class UploadedFile:
    def __init__(
        self,
        *,
        field_name: str,
        filename: str,
        content_type: str = "application/octet-stream",
        content: bytes = b"",
    ) -> None:
        self.field_name = field_name
        self.filename = os.path.basename(filename or "upload.bin")
        self.content_type = content_type or "application/octet-stream"
        self.content = content if isinstance(content, (bytes, bytearray)) else str(content).encode("utf-8")

    @property
    def size(self) -> int:
        return len(self.content)

    @property
    def extension(self) -> str:
        _, ext = os.path.splitext(self.filename)
        return ext.lstrip(".").lower()

    def text(self, encoding: str = "utf-8") -> str:
        return self.content.decode(encoding, errors="replace")

    def validate(
        self,
        *,
        max_bytes: int | None = None,
        allowed_types: Iterable[str] | None = None,
        extensions: Iterable[str] | None = None,
    ) -> UploadedFile:
        if max_bytes is not None and self.size > max_bytes:
            raise RpcError(f"File '{self.filename}' exceeds maximum size of {max_bytes} bytes", 413)
        if allowed_types is not None:
            allowed = {t.lower() for t in allowed_types}
            ct = self.content_type.split(";", 1)[0].strip().lower()
            ok = ct in allowed or any(t.endswith("/*") and ct.startswith(t[:-1]) for t in allowed)
            if not ok:
                raise RpcError(f"Unsupported file content type '{self.content_type}'", 415)
        if extensions is not None:
            exts = {e.lstrip(".").lower() for e in extensions}
            if self.extension not in exts:
                raise RpcError(f"Unsupported file extension '.{self.extension}'", 415)
        return self

    def save_to(self, path: str) -> str:
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(self.content)
        return path
