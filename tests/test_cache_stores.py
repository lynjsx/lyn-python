"""The cache's stores: what Studio lists and clears, and Redis, on a small server of this file's own.

LYN_TEST_REDIS="host:port" runs the Redis tests against that server too (its keys start with lyntest).
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import socketserver
import tempfile
import threading
import time
import unittest
from typing import Any

from lyn import Cache


class SmallRedis(socketserver.ThreadingTCPServer):
    """The commands that RedisStore uses for plain keys, as Redis answers them."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Client)
        self.data: dict[str, tuple[str, float | None]] = {}
        self.lock = threading.Lock()

    def answer(self, name: str, *args: str) -> Any:
        with self.lock:
            self.data = {k: v for k, v in self.data.items() if v[1] is None or v[1] > time.time()}
            found = self.data.get(args[0]) if args else None
            if name == "SET":
                ends = time.time() + int(args[args.index("PX") + 1]) / 1000 if "PX" in args else None
                if "NX" in args and found:
                    return None
                self.data[args[0]] = (args[1], ends)
                return "OK"
            if name == "GET":
                return found[0] if found else None
            if name == "DEL":
                return sum(self.data.pop(k, None) is not None for k in args)
            if name == "STRLEN":
                return RuntimeError("WRONGTYPE") if args[0].endswith("list") else len(found[0].encode()) if found else 0
            if name == "PTTL":
                return -2 if not found else -1 if found[1] is None else int((found[1] - time.time()) * 1000)
            if name == "EVAL":  # forget_if()
                return self.data.pop(args[2], None) is not None and 1 if self.data.get(args[2], ("",))[0] == args[3] else 0
            if name == "SCAN":  # two keys at a time, and one of them twice
                pattern = re.sub(r"\\(.)", lambda m: f"[{m[1]}]" if m[1] in "*?[" else m[1], args[2])
                keys = sorted(self.data)
                at = int(args[0])
                part = keys[max(0, at - 1) : at + 2]
                return [str(at + 2) if at + 2 < len(keys) else "0", [k for k in part if fnmatch.fnmatchcase(k, pattern)]]
            raise AssertionError(name)


class _Client(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        while (line := self.rfile.readline()).startswith(b"*"):
            parts = []
            for _ in range(int(line[1:])):
                size = int(self.rfile.readline()[1:])
                parts.append(self.rfile.read(size + 2)[:-2].decode())
            self.wfile.write(self.encoded(self.server.answer(*parts)))  # type: ignore[attr-defined]

    def encoded(self, value: Any) -> bytes:
        if value is None:
            return b"$-1\r\n"
        if isinstance(value, RuntimeError):
            return f"-{value}\r\n".encode()
        if isinstance(value, int):
            return b":%d\r\n" % value
        if isinstance(value, list):
            return b"*%d\r\n" % len(value) + b"".join(map(self.encoded, value))
        return b"$%d\r\n%s\r\n" % (len(value.encode()), value.encode())


class RedisStoreTest(unittest.TestCase):
    def store(self, prefix: str) -> Any:
        if not hasattr(self, "server"):
            self.server = SmallRedis()
            threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
            self.addCleanup(self.server.server_close)
            self.addCleanup(self.server.shutdown)
        return Cache.RedisStore(port=self.server.server_address[1], prefix=prefix)

    def test_it_lists_and_clears_its_own_keys_only(self) -> None:
        # (as patterns, the first prefix would name the second one's keys too)
        store, other = self.store("lyntest[a*]?:"), self.store("lyntesta:")
        self.addCleanup(store.flush)
        self.addCleanup(other.flush)
        for n in range(6):
            store.put(f"page {n}", "é" * n)
        store.put("ends", 1, ttl=50)
        store.put("*", [1])
        store.command("SET", "lyntest[a*]?:live:cursor", "5")
        self.addCleanup(store.command, "DEL", "lyntest[a*]?:live:cursor", "lyntest[a*]?:lyn:nonce:x")
        store.put("lyn:nonce:x", 1)
        other.put("theirs", 2)
        listed = {e["key"]: e for e in store.entries()}
        self.assertEqual(sorted(listed), ["*", "ends", "lyn:nonce:x", *(f"page {n}" for n in range(6))])
        self.assertEqual((listed["page 2"]["bytes"], listed["page 2"]["expiresAt"]), (len(json.dumps("éé")), None))
        self.assertAlmostEqual(listed["ends"]["expiresAt"], time.time() + 50, delta=3)
        self.assertEqual((len(store.entries(3)), store.entries(0)), (3, []))
        self.assertTrue(store.flush())
        self.assertEqual([e["key"] for e in store.entries()], ["lyn:nonce:x"])  # a used nonce stays used
        self.assertEqual((other.get("theirs"), store.command("GET", "lyntest[a*]?:live:cursor")), (2, "5"))

    def test_a_key_is_removed_only_while_it_has_the_value(self) -> None:
        store = self.store("lyntest:")
        self.addCleanup(store.forget, "lock")
        store.put("lock", "é mine")
        self.assertEqual((store.forget_if("lock", "other"), store.get("lock")), (False, "é mine"))
        self.assertEqual((store.forget_if("lock", "é mine"), store.get("lock"), store.forget_if("lock", "é mine")), (True, None, False))

    def test_an_entry_that_can_t_be_told_of(self) -> None:
        store = self.store("lyntest:")
        self.addCleanup(store.command, "DEL", "lyntest:a list")
        self.put_a_list(store)
        self.assertEqual(store.entries(), [{"key": "a list", "bytes": 0, "expiresAt": None}])
        with self.assertRaises(RuntimeError):
            store.command("STRLEN", "lyntest:a list")

    def put_a_list(self, store: Any) -> None:
        store.put("a list", 1)


@unittest.skipUnless(os.environ.get("LYN_TEST_REDIS"), "LYN_TEST_REDIS isn't set")
class RedisServerTest(RedisStoreTest):
    def store(self, prefix: str) -> Any:
        host, _, port = os.environ["LYN_TEST_REDIS"].partition(":")
        return Cache.RedisStore(host=host, port=int(port or 6379), prefix=prefix)

    def put_a_list(self, store: Any) -> None:
        store.command("RPUSH", "lyntest:a list", "x")


class FileStoreTest(unittest.TestCase):
    def test_what_isn_t_listed(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            store = Cache.FileStore(folder)
            store.put("there", 1)
            store.put("ended", 1, ttl=-1)
            for name, text in (("old", '{"value": 1, "expires_at": null}'), ("broken", "{"), ("odd", "[1]")):  # (the first: an older version's)
                with open(os.path.join(folder, name + ".cache"), "w", encoding="utf-8") as fh:
                    fh.write(text)
            with open(os.path.join(folder, "other.txt"), "w", encoding="utf-8") as fh:
                fh.write('{"key": "other", "value": 1, "expires_at": null}')
            self.assertEqual([e["key"] for e in store.entries()], ["there"])
            store.put("there too", 1)
            self.assertEqual([len(store.entries(limit)) for limit in (5, 1, 0)], [2, 1, 0])
            memory = Cache.MemoryStore()
            memory.put("there", 1)
            memory.put("ended", 1, ttl=-1)
            self.assertEqual([e["key"] for e in memory.entries()], ["there"])


if __name__ == "__main__":
    unittest.main()
