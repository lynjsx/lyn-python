"""Zero-dependency File Storage: LocalDisk (with HMAC temp URLs) + pure-Python AWS SigV4 S3Disk."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any
from xml.etree import ElementTree

from ._fs import DIR_MODE, FILE_MODE, make_private_dir, write_private


def _content_bytes(content: Any) -> bytes:
    """The bytes to store: of an UploadedFile, bytes, or text."""
    if hasattr(content, "content") and isinstance(content.content, (bytes, bytearray)):
        return bytes(content.content)
    return bytes(content) if isinstance(content, (bytes, bytearray)) else str(content).encode("utf-8")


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
        write_private(path, _content_bytes(content), self.file_mode)
        return str(key)

    def get(self, key: str) -> bytes | None:
        path = self._safe_path(key)
        if not os.path.isfile(path):
            return None
        with open(path, "rb") as fh:
            return fh.read()

    def exists(self, key: str) -> bool:
        return os.path.isfile(self._safe_path(key))

    def size(self, key: str) -> int | None:
        """The file's size in bytes, or None when there is none."""
        path = self._safe_path(key)
        return os.path.getsize(path) if os.path.isfile(path) else None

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
        return self._presign(method, f"{self._base}/{self._encode_key(key)}", expires=expires, now=now)

    def _presign(
        self, method: str, full_url: str, *, query: dict[str, str] | None = None, expires: int = 300, now: datetime | None = None
    ) -> str:
        dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = dt.strftime("%Y%m%d")
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        parsed = urllib.parse.urlparse(full_url)
        host = parsed.netloc

        query = {
            **(query or {}),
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

    def put(self, key: str, content: bytes | str | Any, *, content_type: str | None = None) -> str:
        """Stores bytes, text or an UploadedFile, which is sent with the type its content shows unless one is given."""
        ctype = content_type or getattr(content, "detected_type", None) or "application/octet-stream"
        url = self.signed_url(key, method="PUT", expires=300)
        req = urllib.request.Request(url, data=_content_bytes(content), method="PUT", headers={"Content-Type": ctype})
        with urllib.request.urlopen(req, timeout=15) as res:
            if res.status < 200 or res.status >= 300:
                raise RuntimeError(f"S3 PUT failed (HTTP {res.status})")
        return str(key)

    def exists(self, key: str) -> bool:
        return self.size(key) is not None

    def size(self, key: str) -> int | None:
        """The object's size in bytes, or None when there is none."""
        req = urllib.request.Request(self.signed_url(key, method="HEAD", expires=300), method="HEAD")
        try:
            with urllib.request.urlopen(req, timeout=15) as res:
                return int(res.headers.get("Content-Length") or 0)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise RuntimeError(f"S3 HEAD failed (HTTP {exc.code})") from exc

    def list(self, prefix: str = "") -> list[str]:
        """The keys in a folder (`docs` is `docs/...`, never `docs2/...`) and those below it, sorted; "" is all of them."""
        folder = str(prefix).strip("/")
        self._encode_key(folder)  # refuses `..`
        found: list[str] = []
        query = {"list-type": "2", "encoding-type": "url", "prefix": f"{folder}/" if folder else ""}
        bucket_url = self._base if self.path_style else f"{self._base}/"
        while True:
            url = self._presign("GET", bucket_url, query=query)
            try:
                with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=15) as res:
                    root = ElementTree.fromstring(res.read())
            except urllib.error.HTTPError as exc:
                raise RuntimeError(f"S3 LIST failed (HTTP {exc.code})") from exc
            names = {el.tag.rpartition("}")[2]: el.text for el in root}
            found += [urllib.parse.unquote_plus(el.text or "") for el in root.iterfind("{*}Contents/{*}Key")]
            token = names.get("NextContinuationToken")
            if names.get("IsTruncated") != "true" or not token:
                return sorted(found)
            query["continuation-token"] = token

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

    # Where App serves the files that temporary_url() links to
    FILES_PATH = "/_lyn/files"

    _disks: dict[str, Any] = {}

    @classmethod
    def store(cls, file: Any, dir: str = "uploads", *, disk: str = "local") -> str:
        """Stores an UploadedFile (or bytes) in a folder under a random name and returns the key. The extension comes
        from the content, never from the name the visitor sent."""
        name = file.safe_name() if hasattr(file, "safe_name") else f"{secrets.token_hex(16)}.bin"
        folder = str(dir).strip("/")
        return str(cls.disk(disk).put(f"{folder}/{name}" if folder else name, file))

    @classmethod
    def temporary_url(cls, key: str, *, disk: str = "local", expires: int = 3600) -> str:
        """A link to a stored file that stops working after `expires` seconds: a presigned URL for S3, and one that the
        app answers itself (`/_lyn/files/...`) for a local disk."""
        target = cls.disk(disk)
        if not isinstance(target, LocalDisk):
            return str(target.signed_url(key, expires=expires))
        clean = str(key).lstrip("/")
        target._safe_path(clean)
        until = int(time.time()) + int(expires)
        path = urllib.parse.quote(f"{disk}/{clean}", safe="/-_.~")
        return f"{cls.FILES_PATH}/{path}?expires={until}&sig={cls._file_signature(target, disk, clean, until)}"

    @classmethod
    def signed_file(cls, path: str, query: dict[str, str]) -> tuple[str, bytes] | None:
        """(key, content) of the file a temporary_url() path names, or None: a wrong signature, too late, no such file."""
        name, _, key = path[len(cls.FILES_PATH) + 1 :].partition("/")
        disk, until = cls._disks.get(name), query.get("expires", "")
        if not isinstance(disk, LocalDisk) or not key or not re.fullmatch(r"[0-9]{1,12}", until) or time.time() > int(until):
            return None
        expected = cls._file_signature(disk, name, key, int(until))
        if not hmac.compare_digest(expected.encode("ascii"), query.get("sig", "").encode("utf-8")):
            return None
        try:
            data = disk.get(key)
        except ValueError:
            return None
        return None if data is None else (key, data)

    @staticmethod
    def _file_signature(disk: LocalDisk, name: str, key: str, until: int) -> str:
        message = f"lyn-file\0{name}\0{key}\0{until}".encode("utf-8")
        return hmac.new(disk._signing_key(), message, hashlib.sha256).hexdigest()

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
