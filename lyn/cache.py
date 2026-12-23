"""Zero-dependency Cache with MemoryStore, FileStore, and pure-Python TCP RESP2 RedisStore."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import random
import re
import socket
import threading
import time
from itertools import islice
from typing import Any, Callable, Iterator

from ._fs import FileLock, make_private_dir, write_private

# Keys that keep something refused (a logged-out session, a used nonce): `flush()` leaves them, or clearing the cache
# would let it back in.
PROTECTED_PREFIXES = ("lyn:revoked-session:", "lyn:session-cutoff:", "lyn:nonce:", "lyn:rate:")
# Those that say which sign-ins were ended. One that is there and can't be read counts: the sign-in is refused.
ENDED_PREFIXES = ("lyn:revoked-session:", "lyn:session-cutoff:")


log = logging.getLogger("lyn")


def _size_of(value: Any) -> int:
    try:
        return len(json.dumps(value, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return 0


class MemoryStore:
    PRUNE_ABOVE = 1024

    def __init__(self) -> None:
        self._data: dict[str, tuple[Any, float | None]] = {}
        self._lock = threading.Lock()
        self._next_prune = 0.0

    def _prune(self) -> None:
        # Expired entries nobody asks for again (nonces, per-visitor keys) would otherwise stay for good.
        now = time.time()
        if len(self._data) > self.PRUNE_ABOVE and now >= self._next_prune:
            self._next_prune = now + 30.0
            for k in [k for k, (_, exp) in self._data.items() if exp is not None and now > exp]:
                del self._data[k]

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
            self._prune()
            exp = time.time() + float(ttl) if ttl is not None else None
            self._data[str(key)] = (value, exp)
            return value

    def add(self, key: str, value: Any, *, ttl: float | None = None) -> bool:
        """Stores `value` only if `key` isn't set, in one step. False when it was."""
        with self._lock:
            self._prune()
            entry = self._data.get(str(key))
            if entry is not None and (entry[1] is None or time.time() <= entry[1]):
                return False
            self._data[str(key)] = (value, time.time() + float(ttl) if ttl is not None else None)
            return True

    def remember(self, key: str, fn: Callable[[], Any], *, ttl: float | None = None) -> Any:
        val = self.get(key)
        if val is not None:
            return val
        return self.put(key, fn(), ttl=ttl)

    def increment(self, key: str, by: int = 1, *, ttl: float | None = None) -> int:
        with self._lock:
            self._prune()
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

    def entries(self, limit: int = 200) -> list[dict[str, Any]]:
        """The live keys (never their values), for Lyn Studio's Cache view: `{"key", "bytes", "expiresAt"}`."""
        now = time.time()
        with self._lock:
            items = [(k, v, exp) for k, (v, exp) in self._data.items() if exp is None or exp >= now]
        out = []
        for k, v, exp in items[: max(0, int(limit))]:
            out.append({"key": k, "bytes": _size_of(v), "expiresAt": int(exp) if exp is not None else None})
        return out

    def forget(self, key: str) -> bool:
        with self._lock:
            self._data.pop(str(key), None)
        return True

    def forget_if(self, key: str, value: Any) -> bool:
        """Removes the key only while it has this value, in one step: a lock that is still the caller's own."""
        with self._lock:
            entry = self._data.get(str(key))
            if entry is None or entry[0] != value or (entry[1] is not None and time.time() > entry[1]):
                return False
            del self._data[str(key)]
            return True

    def flush(self) -> bool:
        with self._lock:
            self._data = {k: v for k, v in self._data.items() if k.startswith(PROTECTED_PREFIXES)}
        return True


class FileStore:
    PRUNE_EVERY = 60.0  # seconds
    PRUNE_FILES = 2000  # files looked at in one go

    def __init__(self, directory: str) -> None:
        self._dir = os.path.abspath(str(directory))
        make_private_dir(self._dir)
        self._lock = FileLock(os.path.join(self._dir, ".lock"))
        self._next_prune = time.monotonic() + self.PRUNE_EVERY

    def _file_for(self, key: str) -> str:
        digest = hashlib.sha1(str(key).encode("utf-8")).hexdigest()
        return os.path.join(self._dir, f"{digest}.cache")

    def get(self, key: str) -> Any:
        path = self._file_for(key)
        payload = self._read(path)
        if payload is not None and self._expired(payload):
            with self._lock:
                # Read again: another process may have stored a fresh value in between.
                payload = self._read(path)
                if payload is not None and self._expired(payload):
                    self._remove(path)
                    return None
        value = None if payload is None else payload.get("value")
        if value is None and str(key).startswith(ENDED_PREFIXES) and self._is_there(path):
            log.error("Sign-ins are refused, because %s says which were ended and can't be read", path)
            return math.inf  # later than any of them was made
        return value

    @staticmethod
    def _is_there(path: str) -> bool:
        try:
            os.stat(path)
        except FileNotFoundError:
            return False
        except OSError:
            pass  # (in a folder that this user may not enter, say)
        return True

    @staticmethod
    def _read(path: str) -> dict[str, Any] | None:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            return payload if isinstance(payload, dict) else None
        except (OSError, ValueError):
            return None

    @staticmethod
    def _expired(payload: dict[str, Any]) -> bool:
        exp = payload.get("expires_at")
        return exp is not None and time.time() > float(exp)

    @staticmethod
    def _remove(path: str) -> None:
        try:
            os.remove(path)
        except OSError:
            pass

    def _write(self, key: str, value: Any, ttl: float | None) -> None:
        # (the key too: the file's name is its hash, and Lyn Studio's Cache view lists keys)
        payload = {"key": str(key), "value": value, "expires_at": time.time() + float(ttl) if ttl is not None else None}
        if str(key).startswith(PROTECTED_PREFIXES):
            payload["keep"] = True  # the file's name is a hash, and flush() must know
        write_private(self._file_for(key), json.dumps(payload))
        if time.monotonic() >= self._next_prune:
            self._next_prune = time.monotonic() + self.PRUNE_EVERY
            self._prune()

    def _prune(self) -> None:
        # Expired entries nobody reads again (nonces, rate limit counts) would fill the disk.
        names = [n for n in os.listdir(self._dir) if n.endswith(".cache")]
        for name in random.sample(names, min(len(names), self.PRUNE_FILES)):
            path = os.path.join(self._dir, name)
            payload = self._read(path)
            # A minute's grace: the file can't be one that another process is just about to count on.
            if payload is not None and payload.get("expires_at") is not None and time.time() > float(payload["expires_at"]) + 60:
                self._remove(path)

    def put(self, key: str, value: Any, *, ttl: float | None = None) -> Any:
        self._write(key, value, ttl)
        return value

    def entries(self, limit: int = 200) -> list[dict[str, Any]]:
        """The live keys (never their values), for Lyn Studio's Cache view. Files written before keys were kept in
        them are left out."""
        out: list[dict[str, Any]] = []
        for name in sorted(os.listdir(self._dir)):
            if len(out) >= max(0, int(limit)):
                break
            if not name.endswith(".cache"):
                continue
            path = os.path.join(self._dir, name)
            payload = self._read(path)
            if payload is None or not isinstance(payload.get("key"), str) or self._expired(payload):
                continue
            exp = payload.get("expires_at")
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
            out.append({"key": payload["key"], "bytes": size, "expiresAt": int(exp) if exp is not None else None})
        return out

    def add(self, key: str, value: Any, *, ttl: float | None = None) -> bool:
        """Stores `value` only if `key` isn't set, in one step across processes. False when it was."""
        with self._lock:
            payload = self._read(self._file_for(key))
            if payload is not None and not self._expired(payload):
                return False
            self._write(key, value, ttl)
            return True

    def remember(self, key: str, fn: Callable[[], Any], *, ttl: float | None = None) -> Any:
        val = self.get(key)
        if val is not None:
            return val
        return self.put(key, fn(), ttl=ttl)

    def increment(self, key: str, by: int = 1, *, ttl: float | None = None) -> int:
        with self._lock:
            payload = self._read(self._file_for(key))
            live = payload is not None and not self._expired(payload)
            cur = int((payload.get("value") if live else 0) or 0) + int(by)
            self._write(key, cur, ttl)
            return cur

    def forget(self, key: str) -> bool:
        self._remove(self._file_for(key))
        return True

    def forget_if(self, key: str, value: Any) -> bool:
        """Removes the key only while it has this value, in one step across processes."""
        path = self._file_for(key)
        with self._lock:
            payload = self._read(path)
            if payload is None or self._expired(payload) or payload.get("value") != value:
                return False
            self._remove(path)
            return True

    def flush(self) -> bool:
        for fn in os.listdir(self._dir):
            path = os.path.join(self._dir, fn)
            if fn.endswith(".cache"):
                payload = self._read(path)
                if payload is None or not payload.get("keep") or self._expired(payload):
                    self._remove(path)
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

    @property
    def prefix(self) -> str:
        return self._prefix

    def get(self, key: str) -> Any:
        raw = self.command("GET", f"{self._prefix}{key}")
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return raw

    def put(self, key: str, value: Any, *, ttl: float | None = None) -> Any:
        k, encoded = f"{self._prefix}{key}", json.dumps(value)
        if ttl is None:
            self.command("SET", k, encoded)
        elif float(ttl) <= 0:
            self.command("DEL", k)
        else:
            self.command("SET", k, encoded, "PX", self._millis(ttl))
        return value

    @staticmethod
    def _millis(ttl: float) -> str:
        return str(max(1, int(float(ttl) * 1000)))

    def add(self, key: str, value: Any, *, ttl: float | None = None) -> bool:
        """Stores `value` only if `key` isn't set, in one step. False when it was."""
        if ttl is not None and float(ttl) <= 0:
            return self.get(key) is None
        expiry = ["PX", self._millis(ttl)] if ttl is not None else []
        return self.command("SET", f"{self._prefix}{key}", json.dumps(value), "NX", *expiry) is not None

    def remember(self, key: str, fn: Callable[[], Any], *, ttl: float | None = None) -> Any:
        val = self.get(key)
        if val is not None:
            return val
        return self.put(key, fn(), ttl=ttl)

    def increment(self, key: str, by: int = 1, *, ttl: float | None = None) -> int:
        k = f"{self._prefix}{key}"
        res = int(self.command("INCRBY", k, str(int(by))))
        if ttl is not None:
            self.command("PEXPIRE", k, self._millis(ttl))
        return res

    def forget(self, key: str) -> bool:
        self.command("DEL", f"{self._prefix}{key}")
        return True

    def forget_if(self, key: str, value: Any) -> bool:
        """Removes the key only while it has this value, in one step."""
        script = "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end return 0"
        return bool(self.command("EVAL", script, "1", f"{self._prefix}{key}", json.dumps(value)))

    def _keys(self) -> Iterator[str]:
        """The names of the cache's entries, some at a time. (Live events have two keys here too, which aren't.)"""
        pattern = re.sub(r"([\\*?\[\]^-])", r"\\\1", self._prefix) + "*"
        own = (f"{self._prefix}live:cursor", f"{self._prefix}live:events")
        at, seen = "0", set()
        while True:
            at, found = self.command("SCAN", at, "MATCH", pattern, "COUNT", "1000")
            for key in found:
                if key not in seen and key not in own:
                    seen.add(key)  # (SCAN may give one twice)
                    yield key[len(self._prefix) :]
            if str(at) == "0":
                return

    def entries(self, limit: int = 200) -> list[dict[str, Any]]:
        """The live keys (never their values), for Lyn Studio's Cache view: `{"key", "bytes", "expiresAt"}`."""
        keys = list(islice(self._keys(), max(0, int(limit))))
        told = self._commands([[name, f"{self._prefix}{key}"] for key in keys for name in ("STRLEN", "PTTL")], errors=True)
        out = []
        for key, size, left in zip(keys, told[::2], told[1::2]):
            if left == -2:
                continue  # it has ended since
            ends = int(time.time() + left / 1000) if isinstance(left, int) and left >= 0 else None
            out.append({"key": key, "bytes": size if isinstance(size, int) else 0, "expiresAt": ends})
        return out

    def flush(self) -> bool:
        """Removes this cache's keys, not the whole database: other apps, and other things, may use it too."""
        keys = [f"{self._prefix}{key}" for key in self._keys() if not key.startswith(PROTECTED_PREFIXES)]
        for i in range(0, len(keys), 1000):
            self.command("DEL", *keys[i : i + 1000])
        return True

    def command(self, *parts: str) -> Any:
        return self._commands([list(parts)])[0]

    def _commands(self, commands: list[list[str]], *, errors: bool = False) -> list[Any]:
        """Several commands on one connection. `errors`: one that Redis refuses has its error as the answer."""
        out: list[Any] = []
        with socket.create_connection((self._host, self._port), timeout=self._timeout) as sock:
            rf = sock.makefile("rb")
            if self._password:
                self._send_resp(sock, ["AUTH", self._password])
                self._read_resp(rf)
            for parts in commands:
                self._send_resp(sock, [str(p) for p in parts])
                try:
                    out.append(self._read_resp(rf))
                except RuntimeError as exc:
                    if not errors:
                        raise
                    out.append(exc)
        return out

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
        if not line.endswith(b"\n"):
            # Not None: that reads as "no such key", and a session revoked in Redis would count as valid.
            raise ConnectionError("Redis closed the connection before answering")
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
            data = rf.read(length + 2)
            if len(data) < length + 2:
                raise ConnectionError("Redis closed the connection before answering")
            data = data[:length]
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
    def add(cls, key: str, val: Any, *, ttl: float | None = None) -> bool:
        """Stores `val` only if `key` isn't set, in one step: True for exactly one of several callers (a single-use
        token, a lock). In every process when the store is shared (file, Redis)."""
        return cls.store().add(key, val, ttl=ttl)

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
    def forget_if(cls, key: str, val: Any) -> bool:
        """Removes a key only while it has this value: who took a lock with `add(key, mark)` gives back that one, not one
        that another process has taken since it ended. False when there was nothing to remove."""
        store = cls.store()
        if hasattr(store, "forget_if"):
            return bool(store.forget_if(key, val))
        if store.get(key) != val:  # (an app's own store, in two steps)
            return False
        return bool(store.forget(key))

    @classmethod
    def _limit_key(cls, key: str, per: float) -> str:
        window = max(1, int(per))
        return f"lyn:rate:{hashlib.sha256(str(key).encode('utf-8', 'replace')).hexdigest()[:32]}:{int(time.time()) // window}"

    @classmethod
    def within_limit(cls, key: str, limit: int, per: float) -> bool | None:
        """Counts a hit in a store that processes share, and says if there were at most `limit` in this window of `per`
        seconds. None when the store isn't shared or doesn't answer: then the caller's own count has to do."""
        store = cls.store()
        if isinstance(store, MemoryStore) or not hasattr(store, "increment"):
            return None
        try:
            return int(store.increment(cls._limit_key(key, per), ttl=2 * max(1, int(per)))) <= int(limit)
        except Exception as exc:
            log.warning("rate limits are counted per process: the cache store failed (%s)", type(exc).__name__)
            return None

    @classmethod
    def clear_limit(cls, key: str, per: float) -> None:
        if not isinstance(cls.store(), MemoryStore):
            try:
                cls.store().forget(cls._limit_key(key, per))
            except Exception:
                pass

    @classmethod
    def flush(cls) -> bool:
        return cls.store().flush()

    @classmethod
    def reset(cls) -> None:
        cls._store = MemoryStore()
