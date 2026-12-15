"""Zero-dependency Cache with MemoryStore, FileStore, and pure-Python TCP RESP2 RedisStore."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
import time
from typing import Any, Callable


class MemoryStore:
    def __init__(self) -> None:
        self._data: dict[str, tuple[Any, float | None]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Any:
        with self._lock:
            entry = self._data.get(str(key))
            if entry is None:
                return None
            val, exp = entry
            if exp is not None and time.time() > exp:
                self._data.pop(str(key), None)
                return None
            return val

    def put(self, key: str, value: Any, *, ttl: float | None = None) -> Any:
        with self._lock:
            exp = time.time() + float(ttl) if ttl is not None else None
            self._data[str(key)] = (value, exp)
            return value

    def remember(self, key: str, fn: Callable[[], Any], *, ttl: float | None = None) -> Any:
        val = self.get(key)
        if val is not None:
            return val
        return self.put(key, fn(), ttl=ttl)

    def increment(self, key: str, by: int = 1, *, ttl: float | None = None) -> int:
        with self._lock:
            k = str(key)
            entry = self._data.get(k)
            cur_val = 0
            cur_exp = None
            if entry is not None:
                if entry[1] is None or time.time() <= entry[1]:
                    cur_val = int(entry[0] or 0)
                    cur_exp = entry[1]
            nxt = cur_val + int(by)
            exp = time.time() + float(ttl) if ttl is not None else cur_exp
            self._data[k] = (nxt, exp)
            return nxt

    def forget(self, key: str) -> bool:
        with self._lock:
            self._data.pop(str(key), None)
        return True

    def flush(self) -> bool:
        with self._lock:
            self._data.clear()
        return True


class FileStore:
    def __init__(self, directory: str) -> None:
        self._dir = os.path.abspath(str(directory))
        os.makedirs(self._dir, exist_ok=True)

    def _file_for(self, key: str) -> str:
        digest = hashlib.sha1(str(key).encode("utf-8")).hexdigest()
        return os.path.join(self._dir, f"{digest}.cache")

    def get(self, key: str) -> Any:
        path = self._file_for(key)
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            exp = payload.get("expires_at")
            if exp is not None and time.time() > float(exp):
                try:
                    os.remove(path)
                except OSError:
                    pass
                return None
            return payload.get("value")
        except Exception:
            return None

    def put(self, key: str, value: Any, *, ttl: float | None = None) -> Any:
        exp = time.time() + float(ttl) if ttl is not None else None
        with open(self._file_for(key), "w", encoding="utf-8") as fh:
            json.dump({"value": value, "expires_at": exp}, fh)
        return value

    def remember(self, key: str, fn: Callable[[], Any], *, ttl: float | None = None) -> Any:
        val = self.get(key)
        if val is not None:
            return val
        return self.put(key, fn(), ttl=ttl)

    def increment(self, key: str, by: int = 1, *, ttl: float | None = None) -> int:
        cur = int(self.get(key) or 0) + int(by)
        self.put(key, cur, ttl=ttl)
        return cur

    def forget(self, key: str) -> bool:
        path = self._file_for(key)
        if os.path.isfile(path):
            os.remove(path)
        return True

    def flush(self) -> bool:
        for fn in os.listdir(self._dir):
            if fn.endswith(".cache"):
                try:
                    os.remove(os.path.join(self._dir, fn))
                except OSError:
                    pass
        return True


class RedisStore:
    """Pure-Python TCP RESP2 Redis client — zero `redis` package dependency."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 6379,
        password: str | None = None,
        prefix: str = "lyn:",
        timeout: float = 2.0,
    ) -> None:
        self._host = host
        self._port = int(port)
        self._password = password
        self._prefix = prefix
        self._timeout = float(timeout)

    def get(self, key: str) -> Any:
        raw = self.command("GET", f"{self._prefix}{key}")
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return raw

    def put(self, key: str, value: Any, *, ttl: float | None = None) -> Any:
        encoded = json.dumps(value)
        if ttl is not None and int(ttl) > 0:
            self.command("SETEX", f"{self._prefix}{key}", str(int(ttl)), encoded)
        else:
            self.command("SET", f"{self._prefix}{key}", encoded)
        return value

    def remember(self, key: str, fn: Callable[[], Any], *, ttl: float | None = None) -> Any:
        val = self.get(key)
        if val is not None:
            return val
        return self.put(key, fn(), ttl=ttl)

    def increment(self, key: str, by: int = 1, *, ttl: float | None = None) -> int:
        k = f"{self._prefix}{key}"
        res = int(self.command("INCRBY", k, str(int(by))))
        if ttl is not None and int(ttl) > 0:
            self.command("EXPIRE", k, str(int(ttl)))
        return res

    def forget(self, key: str) -> bool:
        self.command("DEL", f"{self._prefix}{key}")
        return True

    def command(self, *parts: str) -> Any:
        with socket.create_connection((self._host, self._port), timeout=self._timeout) as sock:
            rf = sock.makefile("rb")
            if self._password:
                self._send_resp(sock, ["AUTH", self._password])
                self._read_resp(rf)
            self._send_resp(sock, [str(p) for p in parts])
            return self._read_resp(rf)

    @staticmethod
    def _send_resp(sock: socket.socket, args: list[str]) -> None:
        buf = bytearray(f"*{len(args)}\r\n".encode("utf-8"))
        for a in args:
            b = a.encode("utf-8")
            buf.extend(f"${len(b)}\r\n".encode("utf-8"))
            buf.extend(b)
            buf.extend(b"\r\n")
        sock.sendall(buf)

    @classmethod
    def _read_resp(cls, rf: Any) -> Any:
        line = rf.readline()
        if not line:
            return None
        prefix = chr(line[0])
        body = line[1:].rstrip(b"\r\n").decode("utf-8", errors="replace")
        if prefix == "+":
            return body
        if prefix == "-":
            raise RuntimeError(f"Redis error: {body}")
        if prefix == ":":
            return int(body)
        if prefix == "$":
            length = int(body)
            if length < 0:
                return None
            data = rf.read(length)
            rf.read(2)
            return data.decode("utf-8", errors="replace")
        if prefix == "*":
            cnt = int(body)
            if cnt < 0:
                return None
            return [cls._read_resp(rf) for _ in range(cnt)]
        return body


class Cache:
    MemoryStore = MemoryStore
    FileStore = FileStore
    RedisStore = RedisStore

    _store: Any = None

    @classmethod
    def store(cls) -> Any:
        if cls._store is None:
            cls._store = MemoryStore()
        return cls._store

    @classmethod
    def use(cls, custom_store: Any) -> None:
        cls._store = custom_store

    @classmethod
    def get(cls, key: str) -> Any:
        return cls.store().get(key)

    @classmethod
    def put(cls, key: str, val: Any, *, ttl: float | None = None) -> Any:
        return cls.store().put(key, val, ttl=ttl)

    @classmethod
    def remember(cls, key: str, fn: Callable[[], Any], *, ttl: float | None = None) -> Any:
        return cls.store().remember(key, fn, ttl=ttl)

    @classmethod
    def increment(cls, key: str, by: int = 1, *, ttl: float | None = None) -> int:
        return cls.store().increment(key, by, ttl=ttl)

    @classmethod
    def forget(cls, key: str) -> bool:
        return cls.store().forget(key)

    @classmethod
    def flush(cls) -> bool:
        return cls.store().flush()

    @classmethod
    def reset(cls) -> None:
        cls._store = MemoryStore()
