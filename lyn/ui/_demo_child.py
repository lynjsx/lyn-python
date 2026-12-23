"""The process that runs a UI component's demo for Lyn Studio: started by lyn/ui/studio.py, never imported.

    python -I -B _demo_child.py <folder that holds the lyn package> <the demo's own folder> <folder of the browser runtime>

A demo is somebody else's code. This process has none of the app's environment, limits on time and memory, and can't write
a file any more when the demo's code runs. What else keeps it in depends on the system:

- macOS: the system's sandbox (lyn/ui/studio.py): no network, no other programs, no files but Python's, Lyn's and its own;
- Linux: a filter of the kernel (`_filter_system_calls`): no network, no other processes, no writing, renaming or removing;
  and its Landlock (`_only_read`, since 5.13): no files but the same. What this process is replaced with has both too.
  Where the kernel or a container has no such thing, the demo isn't run;
- both: the audit hook of `_confine` as a second line. A hook is Python's own check, and code written to break out of it
  can, so it is never the only one: on other systems demos aren't run.

The answer is one line of JSON on the standard output: {"html"} or {"error"}.
"""

from __future__ import annotations

import html
import importlib.util
import json
import os
import re
import struct
import sys
from typing import Any, Callable

SECONDS = 10
NO_SANDBOX = (
    "This demo isn't run here: it is code from somebody else's repository, and this system has no sandbox for it. Read its "
    "source instead. Demos run on macOS, and on Linux 5.13 or later (x86-64 and ARM64) with Landlock and seccomp."
)
_REFUSED = (
    "socket.connect", "socket.bind", "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.sendto",
    "socket.sendmsg", "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.forkpty", "os.kill",
    "os.killpg", "os.startfile", "pty.spawn", "webbrowser.open", "os.putenv", "os.mkdir", "os.remove", "os.rename", "os.rmdir",
    "os.link", "os.symlink", "os.chmod", "os.chown", "os.truncate", "os.utime", "os.setxattr", "os.mkfifo", "shutil.rmtree",
    "shutil.move", "shutil.copyfile", "sqlite3.connect", "sqlite3.enable_load_extension", "sqlite3.load_extension", "mmap.__new__",
)  # fmt: skip


def _limits(file_bytes: int = 0) -> None:
    try:
        import resource
    except ImportError:  # Windows
        return
    # No byte can be written to a file, but the answer goes through a pipe
    wanted = [(resource.RLIMIT_CPU, SECONDS), (resource.RLIMIT_FSIZE, file_bytes), (resource.RLIMIT_CORE, 0)]
    if sys.platform.startswith("linux"):
        wanted.append((resource.RLIMIT_AS, 1 << 30))
    for what, most in wanted:
        try:
            resource.setrlimit(what, (most, most))
        except (OSError, ValueError):
            pass


# --- Linux: system calls a render never needs, by their numbers -------------------------------------------------------

# machine: (its name for the kernel, the number of open or None, that of openat, the refused ones: sockets, new processes,
# signals, changes of files and of their names, and what reaches into other processes or makes code out of data)
_CALLS: dict[str, tuple[int, int | None, int, tuple[int, ...]]] = {
    "x86_64": (0xC000003E, 2, 257, (
        41, 42, 44, 46, 49, 50, 53, 56, 57, 58, 62, 76, 82, 83, 84, 85, 86, 87, 88, 90, 91, 92, 93, 94, 101, 132, 133, 165, 188,
        189, 200, 234, 235, 258, 259, 260, 263, 264, 265, 266, 268, 272, 280, 298, 308, 310, 311, 316, 319, 321, 322, 323, 424, 425,
        434, 438, 452,
    )),
    "aarch64": (0xC00000B7, None, 56, (
        5, 6, 33, 34, 35, 36, 37, 38, 40, 45, 52, 53, 54, 55, 88, 97, 117, 129, 130, 131, 198, 199, 200, 201, 203, 206, 211, 220,
        241, 268, 270, 271, 276, 279, 280, 281, 282, 424, 425, 434, 438, 452,
    )),
}  # fmt: skip
_NOT_THERE = (435, 437)  # clone3, openat2: what they are to do is where a filter can't look, so there are none
_ALLOW, _DENY, _MISSING, _KILL = 0x7FFF0000, 0x00050000 | 1, 0x00050000 | 38, 0x80000000
_TO_WRITE = 0o1 | 0o2 | 0o100 | 0o1000 | 0o20000000  # O_WRONLY, O_RDWR, O_CREAT, O_TRUNC, O_TMPFILE


def _filter_program(machine: str) -> bytes:
    """The filter as the kernel takes it: (code, jump if so, jump if not, value) for each step."""
    audit, open_, openat, refused = _CALLS[machine]
    load, equal, any_bit, at_least, answer = 0x20, 0x15, 0x45, 0x35, 0x06
    steps = [(load, 0, 0, 4), (equal, 1, 0, audit), (answer, 0, 0, _KILL), (load, 0, 0, 0)]
    if machine == "x86_64":
        steps += [(at_least, 0, 1, 0x40000000), (answer, 0, 0, _DENY)]  # the same calls by other numbers (x32)
    for number in refused:
        steps += [(equal, 0, 1, number), (answer, 0, 0, _DENY)]
    for number in _NOT_THERE:
        steps += [(equal, 0, 1, number), (answer, 0, 0, _MISSING)]
    for call, argument in ((open_, 1), (openat, 2)):
        if call is not None:
            steps += [(equal, 0, 4, call), (load, 0, 0, 16 + 8 * argument), (any_bit, 0, 1, _TO_WRITE), (answer, 0, 0, _DENY),
                      (answer, 0, 0, _ALLOW)]  # fmt: skip
    return b"".join(struct.pack("=HBBI", *step) for step in [*steps, (answer, 0, 0, _ALLOW)])


def _filter_system_calls() -> bool:
    """Gives this process, and what it becomes with exec, the filter for good. False where there is none: another
    machine, or a kernel or container that doesn't let it."""
    machine = os.uname().machine
    if machine not in _CALLS or sys.maxsize < 2**32:
        return False
    try:
        import ctypes

        program = _filter_program(machine)
        steps = ctypes.create_string_buffer(program, len(program))
        header = ctypes.create_string_buffer(struct.pack("@HP", len(program) // 8, ctypes.addressof(steps)))
        prctl = ctypes.CDLL(None, use_errno=True).prctl
        prctl.argtypes, prctl.restype = [ctypes.c_int, *[ctypes.c_ulong] * 4], ctypes.c_int
        no_new_rights, filter_calls = (38, 1, 0, 0, 0), (22, 2, ctypes.addressof(header), 0, 0)
        return prctl(*no_new_rights) == 0 and prctl(*filter_calls) == 0
    except (ImportError, OSError, AttributeError):
        return False


# Landlock's rights that all its versions know: the first 13, from executing to making links
_ALL_RIGHTS, _TO_READ, _TO_LIST = (1 << 13) - 1, 1 << 0 | 1 << 2, 1 << 3
_CREATE_RULES, _ADD_RULE, _OBEY = 444, 445, 446  # system calls, with the same number on every machine in _CALLS
_LINUX_READS = ("/usr", "/lib", "/lib64", "/bin", "/opt", "/nix/store", "/home/linuxbrew/.linuxbrew", "/etc/ld.so.cache", "/etc/localtime", "/dev/null", "/dev/urandom")


def _only_read(*folders: str) -> bool:
    """Gives this process, and what it becomes with exec, only these folders and those of Python and the system to read,
    for good, and none to write. False where the kernel has no Landlock, or a container keeps it out."""
    if os.uname().machine not in _CALLS:
        return False
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall.argtypes, libc.syscall.restype = [ctypes.c_long, *[ctypes.c_void_p] * 4], ctypes.c_long
        libc.prctl.argtypes, libc.prctl.restype = [ctypes.c_int, *[ctypes.c_ulong] * 4], ctypes.c_int
        rules = libc.syscall(_CREATE_RULES, struct.pack("=Q", _ALL_RIGHTS), 8, 0, 0)
        if rules < 0:
            return False
        for path in {os.path.realpath(p) for p in (*folders, sys.prefix, sys.base_prefix, sys.exec_prefix, *_LINUX_READS) if os.path.exists(p)}:
            at = os.open(path, os.O_PATH | os.O_CLOEXEC)  # type: ignore[attr-defined]  # (only Linux has it)
            rights = _TO_READ | _TO_LIST if os.path.isdir(path) else _TO_READ
            libc.syscall(_ADD_RULE, rules, 1, struct.pack("=Qi", rights, at), 0)
            os.close(at)
        return libc.prctl(38, 1, 0, 0, 0) == 0 and libc.syscall(_OBEY, rules, 0, 0, 0) == 0
    except (ImportError, OSError, AttributeError):
        return False


def _confine(own: str, package: str, *more: str, writes: bool = False) -> Callable[[str, tuple[Any, ...]], None]:
    """The audit hook under which this process reads its own folder, Python's libraries, Lyn and the folders in `more`,
    writes nothing (`writes`: its own folder), and neither talks to the network nor starts programs."""
    here = os.path.realpath(own)
    readable = [here, os.path.realpath(package), *(os.path.realpath(p) for p in {sys.prefix, sys.base_prefix, sys.exec_prefix})]
    readable += [os.path.realpath(p) for p in sys.path if p and os.path.basename(os.path.normpath(p)) != "lyn"]
    readable = [p for p in readable if p != os.path.dirname(os.path.realpath(package))] + ["/usr/share/zoneinfo", "/dev/null", "/dev/urandom"]
    readable += [os.path.realpath(p) for p in more]

    def inside(path: Any, folders: list[str]) -> bool:
        if isinstance(path, int):
            return True  # a file this process has open already
        real = os.path.realpath(os.fsdecode(path) if path else ".")
        return any(real == f or real.startswith(f.rstrip(os.sep) + os.sep) for f in folders)

    def hook(event: str, args: tuple[Any, ...]) -> None:
        if writes and event in ("sqlite3.connect", "os.remove", "os.rename"):  # what coverage.py keeps, and nothing else
            files = args[: 2 if event == "os.rename" else 1]
            if all(os.path.basename(str(f)).startswith(".coverage.") and inside(f, [here]) for f in files):
                return
        if event in _REFUSED or event.startswith(("os.spawn", "ctypes.")):
            raise PermissionError(f"A demo can't use {event}")
        if event == "open":
            path, mode, flags = args
            to_write = bool(set(str(mode or "")) & set("wax+")) if mode else bool((flags or 0) & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
            if not inside(path, readable) or (to_write and not isinstance(path, int) and not (writes and inside(path, [here]))):
                raise PermissionError(f"A demo can't open {os.path.basename(os.fsdecode(path))}{' to write' if to_write else ''}")
        elif event in ("os.listdir", "os.scandir") and not inside(args[0], readable):
            raise PermissionError("A demo can't list other folders")

    return hook


def _render(folder: str) -> str:
    from lyn.http.app import App
    from lyn.http.request import Request

    app = App.from_config(folder)
    if "Demo" not in app.project.components:
        raise LookupError("The demo file has no Demo() component")
    res = app.handle(Request.build(method="GET", path="/demo", headers={"host": "127.0.0.1"}))
    if res.status != 200:
        shown = re.search(r"<pre[^>]*>(.*?)</pre>", res.body_string, re.S)
        text = html.unescape(re.sub(r"<[^>]+>", "", shown.group(1) if shown else res.body_string)).strip()
        raise RuntimeError(f"The demo failed to render (HTTP {res.status}): {text[:500]}")
    return res.body_string


def main(root: str, folder: str, *, writes: bool = False) -> None:
    """`writes`: the demo may write in its own folder (for the tests that measure what of Lyn a demo runs)."""
    # What the demo prints must not get into the answer. (The standard error is /dev/null, open already.)
    answer = os.dup(1)
    os.dup2(2, 1)
    _limits((16 << 20) if writes else 0)
    sys.path.insert(0, root)
    if (made := importlib.util.spec_from_file_location("lyn", os.path.join(root, "lyn", "__init__.py"))) and made.loader:
        # Not found through the path: that lists the folder Lyn is in, which Linux refuses here
        sys.modules["lyn"] = package = importlib.util.module_from_spec(made)
        made.loader.exec_module(package)
    import lyn.http.app  # noqa: F401 (before the folder of an app that vendors lyn stops being readable)
    from lyn.runtime.browser_runtime import DIST_DIR  # in a checkout of Lyn it isn't in the package's folder

    sys.addaudithook(_confine(folder, os.path.join(root, "lyn"), DIST_DIR, writes=writes))  # stays for good
    try:
        out = {"html": _render(folder)}
    except BaseException as exc:
        out = {"error": (f"{exc}" or type(exc).__name__).replace(folder + os.sep, "")}
    data = json.dumps(out).encode("ascii")
    while data:
        data = data[os.write(answer, data) :]


if __name__ == "__main__":
    if sys.platform.startswith("linux") and len(sys.argv) == 4:
        # Both need ctypes, which reaches everything in a process, so they are set in one that then becomes another
        if not (_only_read(os.path.join(sys.argv[1], "lyn"), *sys.argv[2:]) and _filter_system_calls()):
            print(json.dumps({"error": NO_SANDBOX}))
            sys.exit(0)
        os.execv(sys.executable, [sys.executable, "-I", "-B", *sys.argv, "filtered"])
    main(sys.argv[1], sys.argv[2])
