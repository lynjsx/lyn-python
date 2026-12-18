"""Zero-dependency File Storage: LocalDisk (with HMAC temp URLs) + pure-Python AWS SigV4 S3Disk."""

from __future__ import annotations

import hashlib
import hmac
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

from ._fs import DIR_MODE, FILE_MODE, make_private_dir, write_private


class LocalDisk:
    def __init__(
        self,
        *,
        root: str,
        public_prefix: str = "/uploads",
        secret: str | None = None,
        file_mode: int = FILE_MODE,
        dir_mode: int = DIR_MODE,
    ) -> None:
        # The real path, so a symlinked root still contains its own files (see _safe_path).
        self.root = os.path.realpath(os.path.abspath(str(root)))
        self.public_prefix = str(public_prefix).rstrip("/")
        # None: a key derived from the app secret (Auth.derived_key("storage")), looked up when a URL is signed.
        self._secret = secret or None
        # New files are 0600 and new folders 0700 by default: pass file_mode=0o644, dir_mode=0o755 when another
        # user (say, a web server) serves them.
        self.file_mode = int(file_mode)
        self.dir_mode = int(dir_mode)
        make_private_dir(self.root, self.dir_mode)

    def _signing_key(self) -> bytes:
        from .auth import Auth

        if self._secret:
            return hmac.new(self._secret.encode("utf-8"), b"lyn:storage", hashlib.sha256).digest()
        return Auth.derived_key("storage")

    def put(self, key: str, content: bytes | str | Any) -> str:
        path = self._safe_path(key)
        make_private_dir(os.path.dirname(path), self.dir_mode)
        if hasattr(content, "content") and isinstance(content.content, (bytes, bytearray)):
            data = bytes(content.content)
        elif isinstance(content, (bytes, bytearray)):
            data = bytes(content)
        else:
            data = str(content).encode("utf-8")
        write_private(path, data, self.file_mode)
        return str(key)

    def get(self, key: str) -> bytes | None:
        path = self._safe_path(key)
        if not os.path.isfile(path):
            return None
        with open(path, "rb") as fh:
            return fh.read()

    def exists(self, key: str) -> bool:
        return os.path.isfile(self._safe_path(key))

    def delete(self, key: str) -> bool:
        path = self._safe_path(key)
        if os.path.isfile(path):
            os.remove(path)
        return True

    def list(self, prefix: str = "") -> list[str]:
        base = self._safe_path(prefix)
        if not os.path.isdir(base):
            return []
        found: list[str] = []
        for dirpath, _, filenames in os.walk(base):
            for fn in filenames:
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, self.root).replace(os.sep, "/")
                found.append(rel)
        return sorted(found)

    def url(self, key: str) -> str:
        clean = str(key).lstrip("/")
        return f"{self.public_prefix}/{clean}"

    def signed_url(self, key: str, *, expires: int = 3600) -> str:
        exp = int(time.time()) + int(expires)
        clean = str(key).lstrip("/")
        sig = hmac.new(self._signing_key(), f"{clean}:{exp}".encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{self.url(clean)}?expires={exp}&sig={sig}"

    def verify_signed_url(self, key: str, expires: int | str, sig: str) -> bool:
        try:
            exp = int(expires)
        except (TypeError, ValueError):
            return False
        if time.time() > exp:
            return False
        clean = str(key).lstrip("/")
        expected = hmac.new(self._signing_key(), f"{clean}:{exp}".encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected.encode("ascii"), str(sig).encode("utf-8"))

    def _safe_path(self, key: str) -> str:
        clean = str(key).replace("\\", "/").lstrip("/")
        if "\x00" in clean:
            raise ValueError("NUL byte in storage key")
        if ".." in clean.split("/"):
            raise ValueError("Path traversal not allowed")
        full = os.path.abspath(os.path.join(self.root, clean))
        if full != self.root and not full.startswith(self.root + os.sep):
            raise ValueError("Path escapes storage root")
        # A symlink inside the root must not lead out of it.
        real = os.path.realpath(full)
        if real != self.root and not real.startswith(self.root + os.sep):
            raise ValueError("Path escapes storage root")
        return full


class S3Disk:
    """Pure-Python AWS Signature V4 S3 / Cloudflare R2 / MinIO client (zero boto3 required)."""

    def __init__(
        self,
        *,
        bucket: str,
        access_key: str,
        secret_key: str,
        region: str = "auto",
        endpoint: str | None = None,
        path_style: bool | None = None,
    ) -> None:
        self.bucket = str(bucket)
        self._access_key = str(access_key)
        self._secret_key = str(secret_key)
        self.region = str(region)
        # The bucket is the first part of the path (`endpoint/bucket/key`) on a custom endpoint, as R2 and MinIO have
        # it, and part of the host name on AWS. path_style= chooses; an endpoint that names the bucket keeps its URL.
        if path_style is None:
            path_style = bool(endpoint) and not self._names_bucket(str(endpoint))
        self.path_style = bool(path_style)
        host = f"s3.{self.region}.amazonaws.com" if self.path_style else f"{self.bucket}.s3.{self.region}.amazonaws.com"
        self.endpoint = (endpoint or f"https://{host}").rstrip("/")
        self._base = f"{self.endpoint}/{self._uri_encode(self.bucket)}" if self.path_style else self.endpoint

    def _names_bucket(self, endpoint: str) -> bool:
        parsed = urllib.parse.urlsplit(endpoint)
        return parsed.path.rstrip("/").endswith(f"/{self.bucket}") or (parsed.hostname or "").startswith(
            f"{self.bucket.lower()}."
        )

    def signed_url(
        self,
        key: str,
        *,
        method: str = "GET",
        expires: int = 3600,
        now: datetime | None = None,
    ) -> str:
        dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = dt.strftime("%Y%m%d")
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        full_url = f"{self._base}/{self._encode_key(key)}"
        parsed = urllib.parse.urlparse(full_url)
        host = parsed.netloc

        query = {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": f"{self._access_key}/{scope}",
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(int(expires)),
            "X-Amz-SignedHeaders": "host",
        }
        canonical_qs = "&".join(f"{self._uri_encode(k)}={self._uri_encode(query[k])}" for k in sorted(query))
        canonical_req = "\n".join(
            [method.upper(), parsed.path, canonical_qs, f"host:{host}\n", "host", "UNSIGNED-PAYLOAD"]
        )
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                scope,
                hashlib.sha256(canonical_req.encode("utf-8")).hexdigest(),
            ]
        )
        sig = hmac.new(self._signing_key(date_stamp), string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{full_url}?{canonical_qs}&X-Amz-Signature={sig}"

    def put(self, key: str, content: bytes | str, *, content_type: str = "application/octet-stream") -> str:
        data = bytes(content) if isinstance(content, (bytes, bytearray)) else str(content).encode("utf-8")
        url = self.signed_url(key, method="PUT", expires=300)
        req = urllib.request.Request(url, data=data, method="PUT", headers={"Content-Type": content_type})
        with urllib.request.urlopen(req, timeout=15) as res:
            if res.status < 200 or res.status >= 300:
                raise RuntimeError(f"S3 PUT failed (HTTP {res.status})")
        return str(key)

    def get(self, key: str) -> bytes | None:
        url = self.signed_url(key, method="GET", expires=300)
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as res:
                return res.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise RuntimeError(f"S3 GET failed (HTTP {exc.code})") from exc

    def delete(self, key: str) -> bool:
        url = self.signed_url(key, method="DELETE", expires=300)
        req = urllib.request.Request(url, method="DELETE")
        try:
            with urllib.request.urlopen(req, timeout=15) as res:
                return 200 <= res.status < 300
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return True
            return False

    def _signing_key(self, date_stamp: str) -> bytes:
        k_date = hmac.new(f"AWS4{self._secret_key}".encode("utf-8"), date_stamp.encode("utf-8"), hashlib.sha256).digest()
        k_region = hmac.new(k_date, self.region.encode("utf-8"), hashlib.sha256).digest()
        k_service = hmac.new(k_region, b"s3", hashlib.sha256).digest()
        return hmac.new(k_service, b"aws4_request", hashlib.sha256).digest()

    def _encode_key(self, key: str) -> str:
        clean = str(key).lstrip("/")
        # `.` and `..` segments would be resolved by the server (another bucket or object); NUL is never a key.
        if "\x00" in clean or any(seg in (".", "..") for seg in clean.split("/")):
            raise ValueError(f"Invalid S3 object key {key!r}")
        return "/".join(self._uri_encode(seg) for seg in clean.split("/"))

    @staticmethod
    def _uri_encode(s: str) -> str:
        return urllib.parse.quote(str(s), safe="-_.~")


class Storage:
    LocalDisk = LocalDisk
    S3Disk = S3Disk

    _disks: dict[str, Any] = {}

    @classmethod
    def register(cls, name: str, disk: Any) -> Any:
        cls._disks[str(name)] = disk
        return disk

    @classmethod
    def disk(cls, name: str = "local") -> Any:
        key = str(name)
        if key not in cls._disks:
            raise KeyError(f"Storage disk '{key}' not registered")
        return cls._disks[key]

    @classmethod
    def reset(cls) -> None:
        cls._disks = {}
