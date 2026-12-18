"""`lynpy serve --split`: a process for each `@service("name")` of the app, on this machine, and the app itself in front of
them. A service that stops is started again; all of them stop with the app."""

from __future__ import annotations

import logging
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .service import Service, ServiceError

log = logging.getLogger("lyn")
# The folder that holds the `lyn` package, so that the child processes run this very copy of it
PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@dataclass
class Node:
    service: str
    port: int
    process: "subprocess.Popen[bytes] | None" = field(default=None, repr=False)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class Split:
    """`Split(target, ["billing"], replicas=2).start()`, and `stop()` when done. `port=` is the first port to use (free
    ones when None), `args=` more options for each process's `lynpy serve`."""

    RESTART_DELAY = 1.0

    def __init__(
        self, target: str, services: list[str], *, replicas: int = 1, port: int | None = None, args: list[str] | None = None
    ) -> None:
        self.target = os.path.abspath(target)
        self.args = list(args or [])
        # A secret of this run only, unless the app has one: nothing else on the machine can call the services
        self.secret = Service.secret() or secrets.token_hex(32)
        count = len(services) * max(1, int(replicas))
        ports = iter(range(port, port + count) if port else self._free_ports(count))
        self.nodes = [Node(service=name, port=next(ports)) for name in services for _ in range(max(1, int(replicas)))]
        self._stopping = threading.Event()
        self._watchers: list[threading.Thread] = []

    def start(self, *, wait: float = 30.0) -> Split:
        try:
            for node in self.nodes:
                self._spawn(node)
            deadline = time.monotonic() + wait
            for node in self.nodes:
                self._await(node, deadline)
        except BaseException:
            self.stop()
            raise
        for node in self.nodes:
            watcher = threading.Thread(target=self._keep_running, args=(node,), daemon=True, name=f"lyn-split-{node.port}")
            watcher.start()
            self._watchers.append(watcher)
        for name in dict.fromkeys(n.service for n in self.nodes):
            Service.register(name, [n.url for n in self.nodes if n.service == name], secret=self.secret)
        return self

    def stop(self) -> None:
        self._stopping.set()
        for watcher in self._watchers:
            watcher.join(timeout=5.0)  # so that none of them starts a process after this
        running = [n.process for n in self.nodes if n.process is not None and n.process.poll() is None]
        for proc in running:
            proc.terminate()
        deadline = time.monotonic() + 5.0
        for proc in running:
            try:
                proc.wait(timeout=max(0.05, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def _spawn(self, node: Node) -> None:
        env = {
            **os.environ,
            "LYN_SPLIT_ROLE": node.service,
            "LYN_SERVICE_SECRET": self.secret,
            "LYN_SPLIT_PARENT": str(os.getpid()),
            "PYTHONPATH": os.pathsep.join(p for p in (PACKAGE_ROOT, os.environ.get("PYTHONPATH", "")) if p),
        }
        command = [sys.executable, "-m", "lyn", "serve", self.target, "--host=127.0.0.1", f"--port={node.port}",
                   f"--split={node.service}", *self.args]
        node.process = subprocess.Popen(command, env=env)

    def _await(self, node: Node, deadline: float) -> None:
        while True:
            if node.process is None or node.process.poll() is not None:
                raise ServiceError(f"The {node.service} service stopped while starting (its own message is above)")
            try:
                socket.create_connection(("127.0.0.1", node.port), timeout=1.0).close()
                return
            except OSError:
                if time.monotonic() > deadline:
                    raise ServiceError(f"The {node.service} service doesn't answer on port {node.port}") from None
                time.sleep(0.05)

    def _keep_running(self, node: Node) -> None:
        while not self._stopping.wait(0.2):
            if node.process is not None and node.process.poll() is None:
                continue
            log.warning("The %s service stopped: starting it again", node.service)
            if self._stopping.wait(self.RESTART_DELAY):
                return
            self._spawn(node)

    @staticmethod
    def _free_ports(count: int) -> list[int]:
        taken = [socket.create_server(("127.0.0.1", 0)) for _ in range(count)]
        try:
            return [s.getsockname()[1] for s in taken]
        finally:
            for s in taken:
                s.close()


def follow_parent() -> None:
    """In a service's process: ends it when the app that started it is gone (killed, so it couldn't stop its services)."""
    parent = os.environ.get("LYN_SPLIT_PARENT", "")
    if not parent.isdigit() or not hasattr(os, "getppid"):
        return

    def watch() -> None:
        while os.getppid() == int(parent):
            time.sleep(1.0)
        os._exit(0)

    threading.Thread(target=watch, daemon=True, name="lyn-split-parent").start()


def stop_on_signals() -> None:
    """Makes SIGTERM end the process as Ctrl+C does, so that `finally` blocks (and Split.stop()) run."""

    def interrupt(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, interrupt)
