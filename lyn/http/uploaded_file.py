"""Multipart uploaded file wrapper with size, MIME, and extension validation."""

from __future__ import annotations

import os
import re
import secrets
from typing import Iterable

from ..errors import RpcError

# Types whose content would run script if the file were served from the app's own origin.
ACTIVE_TYPES = frozenset({"text/html", "image/svg+xml", "application/xhtml+xml", "text/xml", "application/xml"})
_EXT_FOR_TYPE = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "application/pdf": "pdf",
    "application/zip": "zip",
    "video/mp4": "mp4",
    "image/svg+xml": "svg",
    "text/html": "html",
    "text/plain": "txt",
}
_HTML_START_RE = re.compile(rb"^\s*<(?:!doctype\s+html|html|head|body|script|iframe|svg|\?xml)\b", re.IGNORECASE)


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
        # The client's name, reduced to a bare file name: no directories (either slash), no control characters.
        base = re.split(r"[\\/]", str(filename or ""))[-1]
        base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip().lstrip(".") or "upload.bin"
        self.filename = base[:255]
        self.content_type = content_type or "application/octet-stream"
        self.content = content if isinstance(content, (bytes, bytearray)) else str(content).encode("utf-8")

    @property
    def size(self) -> int:
        return len(self.content)

    @property
    def extension(self) -> str:
        _, ext = os.path.splitext(self.filename)
        return ext.lstrip(".").lower()

    @property
    def detected_type(self) -> str | None:
        """The MIME type the content itself shows (magic bytes), or None when it can't be told.

        Unlike `content_type`, which is whatever the client wrote, this can't be chosen by the uploader.
        """
        c = bytes(self.content[:512])
        if c.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if c.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if c.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if len(c) >= 12 and c.startswith(b"RIFF") and c[8:12] == b"WEBP":
            return "image/webp"
        if c.startswith(b"%PDF-"):
            return "application/pdf"
        if c.startswith(b"PK\x03\x04"):
            return "application/zip"
        if len(c) >= 12 and c[4:8] == b"ftyp":
            return "video/mp4"
        head = c.lstrip(b"\xef\xbb\xbf")
        if _HTML_START_RE.match(head):
            return "image/svg+xml" if re.search(rb"<svg\b", head, re.IGNORECASE) and not re.search(rb"<html\b", head, re.IGNORECASE) else "text/html"
        if c and b"\x00" not in c:
            try:
                c.decode("utf-8")
            except UnicodeDecodeError:
                # A multibyte character cut at the 512-byte mark is still text.
                try:
                    c[:-3].decode("utf-8")
                except UnicodeDecodeError:
                    return None
            if re.search(rb"<(?:script|iframe|object|embed|svg|html)\b|\bon[a-z]+\s*=", c, re.IGNORECASE):
                return "text/html"
            return "text/plain"
        return None

    def safe_name(self) -> str:
        """A random file name to store this upload under, with an extension that fits its detected content."""
        ext = _EXT_FOR_TYPE.get(self.detected_type or "", "") or "bin"
        return f"{secrets.token_hex(16)}.{ext}"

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

            def is_allowed(mt: str) -> bool:
                return mt in allowed or any(t.endswith("/*") and mt.startswith(t[:-1]) for t in allowed)

            declared = self.content_type.split(";", 1)[0].strip().lower()
            detected = self.detected_type
            if not is_allowed(declared):
                raise RpcError(f"Unsupported file content type '{self.content_type}'", 415)
            # The content must agree: a file whose bytes say HTML is refused even when sent as image/png.
            if detected is not None and not is_allowed(detected):
                raise RpcError(f"File content is '{detected}', not an allowed type", 415)
            # Declared as an image (other than SVG, which is text), the bytes must be a known image format: a text
            # file sent as image/png is refused even when text/plain is allowed too.
            if declared.startswith("image/") and declared != "image/svg+xml" and not (
                detected is not None and detected.startswith("image/") and detected != "image/svg+xml"
            ):
                raise RpcError("File content is not a recognized image", 415)
            if detected in ACTIVE_TYPES and detected not in allowed:
                raise RpcError(f"File content is '{detected}', which is refused unless allowed by name", 415)
        if extensions is not None:
            exts = {e.lstrip(".").lower() for e in extensions}
            if self.extension not in exts:
                raise RpcError(f"Unsupported file extension '.{self.extension}'", 415)
        return self

    def store(self, dir: str = "uploads", *, disk: str = "local") -> str:
        """Stores the file on a Storage disk as `<dir>/<safe_name()>` and returns its key."""
        from ..storage import Storage

        return Storage.store(self, dir, disk=disk)

    def save_to(self, path: str) -> str:
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(self.content)
        return path
