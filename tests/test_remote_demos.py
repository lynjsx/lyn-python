"""Demos of components from GitHub, for Lyn Studio's UI Kit tab: somebody else's code, in a process and a sandbox of its own."""

from __future__ import annotations

import copy
import glob
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import patch

from lyn import BrowserRuntime
from lyn.ui import _demo_child
from lyn.ui import studio as ui_studio
from lyn.ui._demo_child import NO_SANDBOX
from lyn.ui.kit import UiError

CARD = "def Card(title: str = 'x'):\n    return <article>{title}</article>\n"
DEMO = "def Demo():\n    return <Card title=\"shown\" />\n"


def together(*tasks: Callable[[], Any]) -> list[Any]:
    """What each answers, or the error it raised, when all run at the same time."""
    out: list[Any] = [None] * len(tasks)

    def run(i: int) -> None:
        try:
            out[i] = tasks[i]()
        except Exception as exc:
            out[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(tasks))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def measure_demos(test: unittest.TestCase) -> None:
    """Under coverage.py, measures the processes demos run in too. They get none of this one's environment and can't write,
    so here they run without the system's sandbox and may write in their own folder; what the measuring wrote there is
    taken out before the folder goes. (Without coverage.py, as in most of CI's jobs, demos run as they do for people.)"""
    module = sys.modules.get("coverage")
    running = module.Coverage.current() if module is not None and hasattr(module, "Coverage") else None
    if running is None or "COVERAGE_PROCESS_CONFIG" not in os.environ:
        return
    env, rmtree = ui_studio._demo_env, shutil.rmtree
    kept = os.path.dirname(os.path.abspath(running.config.data_file))

    def demo_env(folder: str) -> dict[str, str]:
        config = copy.copy(running.config)
        config.data_file = os.path.join(folder, ".coverage")
        return {**env(folder), "COVERAGE_PROCESS_CONFIG": config.serialize()}

    def command(folder: str) -> list[str]:
        ui = os.path.dirname(ui_studio.__file__)
        code = "import sys; sys.path.insert(0, sys.argv[1]); import _demo_child as c; sys.path.pop(0); c.main(*sys.argv[2:], writes=True)"
        return [sys.executable, "-I", "-B", "-c", code, ui, os.path.dirname(os.path.dirname(ui)), folder]

    def remove(folder: str, **options: Any) -> None:
        for file in glob.glob(os.path.join(glob.escape(folder), ".coverage.*")):
            shutil.move(file, kept)
        rmtree(folder, **options)

    for change in (patch.object(ui_studio, "_demo_env", demo_env), patch.object(ui_studio, "_demo_command", command), patch.object(ui_studio.shutil, "rmtree", remove)):
        change.start()
        test.addCleanup(change.stop)


class DemoCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = self.folder()

    def folder(self) -> str:
        path = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, path, ignore_errors=True)
        return path

    def write(self, name: str, text: str) -> str:
        path = os.path.join(self.root, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def read(self, path: str) -> str:
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def run_demo(self, body: str, before: str = "") -> str:
        """What a demo whose component runs `body` shows: the page, or the error."""
        code = f"{before}\n\ndef Card():\n    out = None\n" + "".join(f"    {line}\n" for line in body.splitlines()) + "    return <p>[{str(out)}]</p>\n"
        try:
            page = ui_studio.render_remote_demo("Card", code, "def Demo():\n    return <Card />\n")
        except UiError as exc:
            return f"error: {exc}"
        return page.split("<p>[", 1)[1].split("]</p>", 1)[0]


class RemoteDemoTest(DemoCase):
    """A demo is somebody else's code: it runs in a process of its own, with nothing of the app's in reach."""

    def test_no_sandbox_no_demo(self) -> None:
        """Where the system has none, nothing of the demo runs and Studio says why."""
        made = os.path.join(self.root, "made")
        with patch.object(ui_studio, "_mac_sandbox", lambda folder: []), patch.object(sys, "platform", "win32"), patch.object(subprocess, "Popen") as started:
            self.assertEqual(self.run_demo(f"open({made!r}, 'w')"), f"error: {NO_SANDBOX}")
        started.assert_not_called()
        self.assertFalse(os.path.exists(made))

    def test_a_linux_without_a_sandbox_runs_no_demo(self) -> None:
        """What the process does when the kernel or a container refuses either of the two."""
        child = os.path.join(os.path.dirname(ui_studio.__file__), "_demo_child.py")
        for reads, calls in ((False, True), (True, False)):
            code = (
                "import sys, runpy\n"
                "import builtins, os\n"
                "source = open(sys.argv[1]).read()\n"
                f"source = source.replace('if __name__ == \"__main__\":', '_only_read = lambda *a: {reads}\\n_filter_system_calls = lambda: {calls}\\nif True:')\n"
                "sys.platform = 'linux'\n"
                "os.execv = lambda *a: print('RAN')\n"
                "sys.argv = sys.argv[1:]\n"
                "exec(compile(source, 'child', 'exec'), {'__name__': 'x'})\n"
            )
            out = subprocess.run([sys.executable, "-I", "-c", code, child, self.root, self.root, self.root], capture_output=True, text=True, timeout=30)
            self.assertEqual((json.loads(out.stdout or "null"), out.stderr), ({"error": NO_SANDBOX}, ""))

    def test_it_runs_in_another_process_without_the_apps_environment(self) -> None:
        with patch.dict(os.environ, {"APP_KEY": "the-apps-key", "STRIPE_KEY": "sk_live_1", "PYTHONPATH": self.root}):
            shown = self.run_demo("import json\nimport os\nout = json.dumps([os.getpid(), sorted(os.environ), os.getcwd()])").replace("&quot;", '"')
        pid, names, folder = json.loads(shown)
        self.assertNotEqual(pid, os.getpid())
        self.assertLessEqual(set(names), {"PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "TZ", "COVERAGE_PROCESS_CONFIG", "SYSTEMROOT", "LC_CTYPE", "__CF_USER_TEXT_ENCODING"})
        self.assertTrue(os.path.basename(folder).startswith("lyn-ui-demo-"))
        self.assertFalse(os.path.exists(folder))
        self.assertNotIn("Card", "".join(sys.modules))

    def test_a_demo_that_reacts_brings_its_scripts(self) -> None:
        """The sandboxed frame has no origin to load them from."""
        code = "def Card():\n    n = state(0)\n    return <button onClick={lambda: n.set(n + 1)}>{n}</button>\n"
        page = ui_studio.render_remote_demo("Card", code, "def Demo():\n    return <Card />\n")
        self.assertNotRegex(page, r"<script[^>]*\bsrc=")
        self.assertIn("<script data-lyn-runtime>" + BrowserRuntime.asset_content("lyn.js")[:200], page)

    def test_what_a_demo_may_not_do(self) -> None:
        secret = self.write(".env", "APP_KEY=abc")
        away = os.path.join(self.folder(), "made")
        for name, body in {
            "network": "import socket\nsocket.create_connection(('127.0.0.1', 9))",
            "names": "import socket\nsocket.getaddrinfo('example.com', 80)",
            "web": "import urllib.request\nurllib.request.urlopen('http://127.0.0.1:9')",
            "program": "import subprocess\nout = subprocess.run(['id'], capture_output=True).stdout",
            "shell": "import os\nout = os.system('id')",
            "fork": "import os\nos.fork()",
            "kill": f"import os\nos.kill({os.getpid()}, 0)",
            "read": f"out = open({secret!r}).read()",
            "read by number": f"import os\nout = os.read(os.open({secret!r}, os.O_RDONLY), 9)",
            "list": f"import os\nout = os.listdir({self.root!r})",
            "write": f"open({away!r}, 'w').write('x')",
            "write by number": f"import os\nos.open({away!r}, os.O_WRONLY | os.O_CREAT)",
            "write over": f"open({secret!r}, 'r+').write('x')",
            "folder": f"import os\nos.mkdir({away!r})",
            "move": f"import os\nos.rename({secret!r}, {away!r})",
            "link": f"import os\nos.symlink({secret!r}, 'x')\nout = open('x').read()",
            "database": f"import sqlite3\nsqlite3.connect({away!r})",
            "delete": f"import os\nos.remove({secret!r})",
            "native": "import ctypes\nctypes.CDLL(None)",
            "native, of a database": "import sqlite3\nsqlite3.connect(':memory:')",
        }.items():
            with self.subTest(name):
                shown = self.run_demo(body)
                self.assertIn("A demo can't", shown)
        self.assertEqual(self.read(secret), "APP_KEY=abc")
        self.assertFalse(os.path.exists(away))

    def test_a_demo_writes_nothing_not_even_in_its_own_folder(self) -> None:
        """A file it wrote could be a library that it loads next, past everything that Python checks."""
        for body in ("open('a', 'w')", "import os\nos.mkdir('a')", "import os\nos.symlink('lyn.json', 'x')"):
            self.assertIn("A demo can't", self.run_demo(body), body)

    # What a demo tries that got past Python's own checks: each line says what it did
    TRIES = """
import json, os, socket, sys
folder, port, secret = sys.argv[-3:]
done = []
def attempt(name, fn):
    try:
        fn()
        done.append(name)
    except OSError:
        pass
def connect():
    socket.create_connection(("127.0.0.1", int(port)), 2)
def fork():
    if os.fork() == 0:
        os._exit(0)
    os.wait()
attempt("connected", connect)
attempt("listened", lambda: socket.socket().listen())
attempt("forked", fork)
attempt("wrote", lambda: os.close(os.open(os.path.join(folder, "a"), os.O_WRONLY | os.O_CREAT)))
attempt("emptied", lambda: open(secret, "w").close())
attempt("removed", lambda: os.remove(secret))
attempt("renamed", lambda: os.rename(secret, secret + "2"))
attempt("made a folder", lambda: os.mkdir(os.path.join(folder, "b")))
attempt("sent a signal", lambda: os.kill(os.getppid(), 0))
if sys.platform == "darwin":  # (on Linux one gets the filter too)
    attempt("started a program", lambda: os.execv("/bin/echo", ["echo", '["started a program"]']))
attempt("read a file", lambda: open(secret).close())
print(json.dumps(done))
"""

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "no such sandbox")
    def test_the_systems_own_sandbox_holds_without_pythons(self) -> None:
        folder = self.folder()
        secret = self.write(".env", "APP_KEY=abc")
        with socket.create_server(("127.0.0.1", 0)) as server:
            wanted = [folder, str(server.getsockname()[1]), secret]
            command = [*ui_studio._mac_sandbox(folder), sys.executable, "-I", "-B", "-c"]
            if sys.platform == "linux":
                ui = os.path.dirname(ui_studio.__file__)
                run = (
                    "import os, sys; sys.path.insert(0, sys.argv[1]); import _demo_child as c\n"
                    "assert c._only_read(sys.argv[1], sys.argv[-3]), 'no Landlock'\n"
                    "assert c._filter_system_calls(), 'no filter'\n"
                )
                command += [run + self.TRIES, ui]
            else:
                command += [self.TRIES]
            out = subprocess.run([*command, *wanted], capture_output=True, text=True, timeout=30, cwd=folder)
        self.assertEqual(out.returncode, 0, out.stderr)
        may = {"sent a signal"} if sys.platform == "darwin" else set()  # (signals are macOS's own business)
        self.assertLessEqual(set(json.loads(out.stdout)), may)
        self.assertEqual((os.listdir(folder), self.read(secret)), ([], "APP_KEY=abc"))

    def test_the_kernels_filter(self) -> None:
        """The same rules for both machines: walked through here as the kernel does it."""
        from lyn.ui import _demo_child as child

        def verdict(machine: str, number: int, *arguments: int, arch: int | None = None) -> int:
            program = child._filter_program(machine)
            steps = [struct.unpack_from("=HBBI", program, i) for i in range(0, len(program), 8)]
            call = struct.pack("=iIQ6Q", number, child._CALLS[machine][0] if arch is None else arch, 0, *arguments, *[0] * (6 - len(arguments)))
            at, held = 0, 0
            while True:
                code, yes, no, value = steps[at]
                at += 1
                if code == 0x06:
                    return value
                if code == 0x20:
                    held = struct.unpack_from("=I", call, value)[0]
                else:
                    so = {0x15: held == value, 0x45: bool(held & value), 0x35: held >= value}[code]
                    at += yes if so else no

        for machine, socket_, connect, openat, read, clone3 in (("x86_64", 41, 42, 257, 0, 435), ("aarch64", 198, 203, 56, 63, 435)):
            with self.subTest(machine):
                self.assertEqual([verdict(machine, n) for n in (socket_, connect, read, clone3)], [child._DENY, child._DENY, child._ALLOW, child._MISSING])
                self.assertEqual(verdict(machine, openat, 0, 0, os.O_RDONLY), child._ALLOW)
                for flags in (1, 2, 0o100, 0o1001, 0o20000002):
                    self.assertEqual(verdict(machine, openat, 0, 0, flags), child._DENY, oct(flags))
                self.assertEqual(verdict(machine, read, arch=3), child._KILL, "a 32-bit program's calls have other numbers")
        self.assertEqual((verdict("x86_64", 2, 0, 0), verdict("x86_64", 2, 0, 1)), (child._ALLOW, child._DENY))
        self.assertEqual(verdict("x86_64", 0x40000000 + 41), child._DENY)
        with patch.object(os, "uname", lambda: SimpleNamespace(machine="riscv64")):
            self.assertFalse(child._filter_system_calls())
        with patch.object(os, "uname", lambda: SimpleNamespace(machine="x86_64")), patch.dict(sys.modules, {"ctypes": None}):
            self.assertFalse(child._filter_system_calls())
        asked: list[tuple[Any, ...]] = []

        def prctl(*args: int) -> int:
            asked.append(args)
            return 0

        import ctypes

        with patch.object(os, "uname", lambda: SimpleNamespace(machine="aarch64")), patch.object(ctypes, "CDLL", lambda *a, **k: SimpleNamespace(prctl=prctl)):
            self.assertTrue(child._filter_system_calls())
        self.assertEqual([a[:2] for a in asked], [(38, 1), (22, 2)])

    def test_landlock(self) -> None:
        """What the kernel is asked for: every right is taken away, and reading given back for some folders."""
        import ctypes

        from lyn.ui import _demo_child as child

        asked: list[tuple[Any, ...]] = []
        answers = {444: 77, 445: 0, 446: 0}

        class Libc:
            class Call:
                def __init__(self, name: str) -> None:
                    self.name = name

                def __call__(self, *args: Any) -> int:
                    asked.append((self.name, *args))
                    return answers[args[0]] if self.name == "syscall" else 0

            def __init__(self) -> None:
                self.syscall, self.prctl = self.Call("syscall"), self.Call("prctl")

        own = self.folder()
        file = self.write("one", "")
        with patch.object(os, "uname", lambda: SimpleNamespace(machine="x86_64")), patch.object(ctypes, "CDLL", lambda *a, **k: Libc()), patch.object(os, "O_PATH", 0, create=True):
            with patch.object(child, "_LINUX_READS", ("/no/such", file)):
                self.assertTrue(child._only_read(own))
            self.assertEqual(asked[0], ("syscall", 444, struct.pack("=Q", 0x1FFF), 8, 0, 0))
            rules = [struct.unpack("=Qi", call[4]) for call in asked if call[1] == 445]
            self.assertEqual(len(rules), len({os.path.realpath(p) for p in (own, file, sys.prefix, sys.base_prefix, sys.exec_prefix)}))
            self.assertEqual({rights for rights, _at in rules}, {0b1101, 0b101})  # list, read and run; no writing
            self.assertEqual(asked[-2:], [("prctl", 38, 1, 0, 0, 0), ("syscall", 446, 77, 0, 0, 0)])
            answers[446] = -1
            self.assertFalse(child._only_read(own))
            answers[444] = -1
            self.assertFalse(child._only_read(own), "a kernel without it")
        with patch.object(os, "uname", lambda: SimpleNamespace(machine="riscv64")):
            self.assertFalse(child._only_read(own))
        with patch.object(os, "uname", lambda: SimpleNamespace(machine="x86_64")), patch.dict(sys.modules, {"ctypes": None}):
            self.assertFalse(child._only_read(own))

    def test_macs_sandbox(self) -> None:
        self.assertEqual(ui_studio._mac_sandbox("/tmp/x", platform="linux"), [])
        self.assertEqual(ui_studio._mac_sandbox("/tmp/x", platform="darwin", program="/no/such"), [])
        program, _, rules = ui_studio._mac_sandbox('/tmp/a"b\\c', platform="darwin", program=sys.executable)
        self.assertEqual(program, sys.executable)
        self.assertIn('(subpath "/tmp/a\\"b\\\\c")', rules)
        for rule in ("(deny network*)", "(deny process-fork)", "(deny file-write*)", "(deny file-read-data)"):
            self.assertIn(rule, rules)

    def test_what_a_demo_may_do(self) -> None:
        self.assertEqual(self.run_demo("import os\nout = str(len(open('lyn.json').read()) > 9) + str(os.listdir('.').count('ui'))"), "True1")
        self.assertEqual(self.run_demo("import decimal, zoneinfo\nout = decimal.Decimal('1.5') * 2"), "3.0")
        self.assertEqual(self.run_demo("print('</script>noise')\nout = 'é </b> \U0001f600'"), "é &lt;/b&gt; \U0001f600")

    def test_a_demo_that_fails(self) -> None:
        self.assertRegex(self.run_demo("raise ValueError('boom')"), r"^error: The demo failed to render \(HTTP 500\).*boom")
        self.assertIn("ended without an answer", self.run_demo("import os\nos._exit(3)"))
        self.assertIn("Stop it", self.run_demo("pass", before="raise SystemExit('Stop it')"))
        self.assertIn("ui/components/Card.lynpy", self.run_demo("x = = 1"))  # (the file, without the temporary folder)
        with self.assertRaisesRegex(UiError, "no Demo"):
            ui_studio.render_remote_demo("Card", CARD, "def Other():\n    return <p></p>\n")

    def test_a_demo_that_never_ends_is_killed(self) -> None:
        own = self.folder()  # another suite's demos may be running on this machine
        with patch.object(ui_studio, "DEMO_SECONDS", 1.5), patch.object(tempfile, "tempdir", own):
            started = time.monotonic()
            self.assertIn("longer than 1.5 seconds", self.run_demo("while True:\n    pass"))
            self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(os.listdir(own), [])

    @unittest.skipIf(os.name == "nt", "process groups")
    def test_what_it_started_goes_with_it(self) -> None:
        """Were a demo to get a child of its own past the hook, the whole group is killed; and one that even left the
        group doesn't keep the server waiting."""
        for leaves in (False, True):
            pids = os.path.join(self.folder(), "pid")
            script = (f"import os, time\npid = os.fork()\nif pid == 0:\n    {'os.setsid()' if leaves else 'pass'}\n    time.sleep(30)\n    os._exit(0)\n"
                      f"open({pids!r}, 'w').write(str(pid))\ntime.sleep(30)\n")  # fmt: skip
            started = time.monotonic()
            with patch.object(ui_studio, "_demo_command", lambda folder, script=script: [sys.executable, "-I", "-c", script]), patch.object(ui_studio, "DEMO_SECONDS", 2):
                self.assertIn("longer than", self.run_demo("pass"))
            self.assertLess(time.monotonic() - started, 15)
            with open(pids) as fh:
                pid = int(fh.read())
            self.assertGreater(pid, 1)
            alive = True
            for _ in range(1 if leaves else 50):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    alive = False
                    break
                time.sleep(0.1)
            if alive:
                os.kill(pid, signal.SIGKILL)
            self.assertEqual(alive, leaves)

    def test_a_page_that_is_too_big(self) -> None:
        self.assertIn("bigger than 2 MB", self.run_demo("out = 'x' * 3_000_000"))
        for noise, said in (("print('junk')", "without an answer"), ("print('[1]')", "gave no page"), ("print('{\"html\": 5}')", "None")):
            with patch.object(ui_studio, "_demo_command", lambda folder, n=noise: [sys.executable, "-I", "-c", n]):
                self.assertIn(said, self.run_demo("pass"))

    def test_one_run_of_a_demo_at_a_time(self) -> None:
        now, most = [0], [0]
        lock = threading.Lock()

        def run(folder: str) -> str:
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
            time.sleep(0.05)
            with lock:
                now[0] -= 1
            return "<body><p>[None]</p>"

        with patch.object(ui_studio, "_run_demo", run):
            together(*[lambda: self.run_demo("pass")] * 5)
            self.assertEqual(most[0], 1)
            together(*[lambda n=n: self.run_demo(f"x = {n}") for n in range(4)])
            self.assertGreater(most[0], 1)  # another demo doesn't wait
        self.assertEqual(ui_studio._runs, {})
        with patch.object(ui_studio, "DEMO_SECONDS", 0.01), patch.object(ui_studio, "_run_demo", lambda folder: time.sleep(0.3)):
            out = together(*[lambda: ui_studio.render_remote_demo("Card", CARD, DEMO)] * 2)
            self.assertEqual(sum("still running" in str(o) for o in out), 1, out)

    def test_windows_needs_its_folder(self) -> None:
        with patch.object(ui_studio.os, "name", "nt"), patch.dict(os.environ, {"SYSTEMROOT": "C:\\Windows"}):
            self.assertEqual(ui_studio._demo_env("x").get("SYSTEMROOT"), "C:\\Windows")


class DemoProcessTest(DemoCase):
    """What the process does, step by step."""

    def test_what_it_answers(self) -> None:
        measure_demos(self)
        self.assertEqual(self.run_demo("import os\nout = os.listdir('.').count('ui')"), "1")
        self.assertRegex(self.run_demo("raise ValueError('boom')"), r"^error: The demo failed to render \(HTTP 500\).*boom")
        self.assertIn("Stop it", self.run_demo("pass", before="raise SystemExit('Stop it')"))
        with self.assertRaisesRegex(UiError, "no Demo"):
            ui_studio.render_remote_demo("Card", CARD, "def Other():\n    return <p></p>\n")

    def test_the_hook(self) -> None:
        own, package = self.folder(), os.path.dirname(os.path.abspath(ui_studio.__file__))
        outside = self.write("secret", "x")
        hook = _demo_child._confine(own, package)
        writes = (
            ("open", (os.path.join(own, "a"), "w", 0)), ("open", (os.path.join(own, "a").encode(), None, os.O_RDWR | os.O_CREAT)), ("open", (os.path.join(own, "a"), "r+", 0)),
        )  # fmt: skip
        for event, args in (
            ("open", (os.path.join(own, "a"), "r", 0)), ("open", (os.path.join(package, "studio.py"), "r", 0)), ("open", (3, "w", 0)), ("open", (os.devnull, "r", 0)),
            ("os.listdir", (own,)), ("os.scandir", (package,)), ("compile", (None, "x")), ("import", ("json",)),
        ):  # fmt: skip
            hook(event, args)
        for event, args in writes:
            _demo_child._confine(own, package, writes=True)(event, args)  # (only the tests that measure Lyn's code)
        # They keep coverage.py's own files besides, in that folder alone
        measured = os.path.join(own, ".coverage.host.1")
        kept = (("sqlite3.connect", (measured,)), ("os.remove", (measured, -1)), ("os.rename", (measured, measured + "x", -1, -1)))
        for event, args in kept:
            _demo_child._confine(own, package, writes=True)(event, args)
            with self.assertRaises(PermissionError):
                hook(event, args)
        for event, args in (
            ("sqlite3.connect", (os.path.join(own, "x.sqlite"),)), ("sqlite3.connect", (os.path.join(self.root, ".coverage.x"),)), ("os.remove", (os.path.join(own, "a"), -1)),
            ("os.rename", (measured, os.path.join(own, "a"), -1, -1)), ("os.rename", (os.path.join(own, "a"), measured, -1, -1)), ("os.mkdir", (measured, 511, -1)),
        ):  # fmt: skip
            with self.subTest(event, args=args), self.assertRaises(PermissionError):
                _demo_child._confine(own, package, writes=True)(event, args)
        for event, args in (
            *writes,
            ("open", (outside, "r", 0)), ("open", (outside, None, os.O_RDONLY)), ("open", (os.path.join(package, "studio.py"), "a", 0)), ("open", (os.path.join(package, "studio.py"), None, os.O_WRONLY)),
            ("open", (os.path.join(own, "..", os.path.basename(own) + "x"), "r", 0)), ("open", (own + "x", "w", 0)), ("os.listdir", (self.root,)), ("os.scandir", ("/",)), ("os.mkdir", (os.path.join(own, "b"), 511, -1)),
            ("os.rename", (os.path.join(own, "a"), os.path.join(own, "b"), -1, -1)), ("os.remove", (os.path.join(own, "a"), -1)), ("sqlite3.connect", (os.path.join(own, "x.sqlite"),)), ("socket.connect", (None, ("127.0.0.1", 80))), ("socket.getaddrinfo", ("x", 80)),
            ("subprocess.Popen", ("id", [], None, None)), ("os.system", ("id",)), ("os.spawnv", (0, "x")), ("os.fork", ()), ("os.kill", (1, 9)), ("ctypes.dlopen", ("x",)), ("ctypes.dlsym", (None, "x")),
        ):  # fmt: skip
            with self.subTest(event, args=args), self.assertRaises(PermissionError):
                hook(event, args)

    def test_the_limits(self) -> None:
        asked: list[tuple[int, int]] = []

        class Resource:
            RLIMIT_CPU, RLIMIT_FSIZE, RLIMIT_CORE, RLIMIT_AS = 1, 2, 3, 4

            @staticmethod
            def setrlimit(what: int, most: tuple[int, int]) -> None:
                asked.append((what, most[0]))
                if what == 2:
                    raise ValueError("not here")

        for platform, count in (("darwin", 3), ("linux", 4)):
            asked.clear()
            with patch.dict(sys.modules, {"resource": Resource}), patch.object(_demo_child.sys, "platform", platform):  # type: ignore[dict-item]
                _demo_child._limits()
            self.assertEqual(len(asked), count)  # one that can't be set doesn't stop the others
        with patch.dict(sys.modules, {"resource": None}):
            _demo_child._limits()  # Windows


if __name__ == "__main__":
    unittest.main()
