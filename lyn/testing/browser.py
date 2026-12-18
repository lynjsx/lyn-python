"""A headless browser for tests: the app's pages with Lyn's real browser runtime, in Node.js with a small fake DOM (no
package, no Chrome). Clicks and typing run the compiled handlers, and their server calls reach the app.

    with AppTester.from_config(".").browser("/") as page:
        page.fill("input", "Buy milk").click("Add").assert_see("Buy milk")

It has no layout and no CSS: test what a page does here, and how it looks in a real browser.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

from ..http.request import Request
from ..http.response import Response
from ..runtime.browser_runtime import DIST_DIR
from ..runtime.raw_html import RawHtml

if TYPE_CHECKING:
    from .app_tester import AppTester

ORIGIN = "http://localhost"
SESSION = os.path.join(os.path.dirname(os.path.abspath(__file__)), "browser_js", "session.js")
# "#id", ".class", "[attr]" or a tag at the start: a selector. Anything else is the text of a button or link.
_SELECTOR_RE = re.compile(
    r"(?:[#.\[]|(?:a|button|input|select|textarea|form|label|li|ul|ol|tr|td|th|table|div|span|p|section|nav|main|summary|h[1-6])"
    r"(?:[#.\[\s]|$))"
)


class Browser:
    """`timeout` is the seconds one step may take before the page is closed and the test fails."""

    def __init__(self, tester: AppTester, path: str | None = None, *, timeout: float = 20.0) -> None:
        self._tester = tester
        self._timeout = float(timeout)
        self._process: subprocess.Popen[str] | None = None
        self._printed: list[str] = []
        self._state: dict[str, Any] = {}
        self._errors: list[str] = []
        self.status = 0
        if path is not None:
            self.visit(path)

    # --- what a visitor does ---

    def visit(self, path: str) -> Browser:
        """Opens a page the way an address typed in does: a new document, the cookies kept."""
        return self._load_page("GET", urljoin(ORIGIN + "/", path))

    def click(self, target: str, *, text: str | None = None, index: int = 0) -> Browser:
        """`click("Save")` is the button or link with that text; `click("#save")`, or `click(".row button", text="Edit")`,
        is the element a selector finds."""
        if text is not None or _SELECTOR_RE.match(target):
            return self._step("click", selector=target, text=text, index=index)
        return self._step("click", text=target, index=index)

    def fill(self, selector: str, value: Any, *, index: int = 0) -> Browser:
        return self._step("fill", selector=selector, value=str(value), index=index)

    def select(self, selector: str, option: Any, *, index: int = 0) -> Browser:
        return self._step("select", selector=selector, value=str(option), index=index)

    def check(self, selector: str, *, index: int = 0) -> Browser:
        return self._step("check", selector=selector, on=True, index=index)

    def uncheck(self, selector: str, *, index: int = 0) -> Browser:
        return self._step("check", selector=selector, on=False, index=index)

    def submit(self, selector: str = "form", *, index: int = 0) -> Browser:
        return self._step("submit", selector=selector, index=index)

    def press(self, selector: str, key: str, *, index: int = 0) -> Browser:
        return self._step("press", selector=selector, key=key, index=index)

    def drag(self, start: str, to: str) -> Browser:
        """HTML5 drag and drop: dragstart, dragover, drop, dragend."""
        return self._step("drag", selector=start, to=to)

    def back(self) -> Browser:
        return self._step("back")

    def wait(self, seconds: float) -> Browser:
        """For timers of the page's own; a step already waits until its server calls are answered."""
        return self._step("wait", ms=int(seconds * 1000))

    def live(self) -> Browser:
        """Fetches what was published on the page's live() channels since it loaded, as its next poll would."""
        return self._step("live")

    # --- what they see ---

    def all(self, selector: str) -> list[SimpleNamespace]:
        """The elements a selector finds (tags, #ids, .classes, [attributes] and descendants: `table .total`), each with
        `text`, `value`, `checked`, `disabled`, `attributes` and `html`."""
        return [SimpleNamespace(**e) for e in self._ask({"op": "query", "selector": selector})]

    def find(self, selector: str) -> SimpleNamespace:
        found = self.all(selector)
        if not found:
            raise AssertionError(f"No element {selector} on {self.path}")
        return found[0]

    @property
    def path(self) -> str:
        return str(self._state.get("url", ""))

    @property
    def title(self) -> str:
        return str(self._state.get("title", ""))

    @property
    def text(self) -> str:
        """The page's text, without scripts and styles."""
        return str(self._state.get("text", ""))

    @property
    def errors(self) -> list[str]:
        """What went wrong in the page's code, on every page visited."""
        return [*self._errors, *self._state.get("errors", [])]

    def assert_see(self, content: Any) -> Browser:
        return self._assert(str(content) in self.text, f"Expected to see {content!r} on {self.path}. The page says: {self.text[:400]}")

    def assert_dont_see(self, content: Any) -> Browser:
        return self._assert(str(content) not in self.text, f"Expected not to see {content!r} on {self.path}")

    def assert_text(self, selector: str, content: Any) -> Browser:
        text = self.find(selector).text
        return self._assert(str(content) in text, f"Expected {selector} to say {content!r}, it says {text!r}")

    def assert_path(self, expected: str) -> Browser:
        return self._assert(self.path == expected, f"Expected to be on {expected}, not {self.path}")

    def assert_title(self, expected: str) -> Browser:
        return self._assert(expected in self.title, f"Expected the title {expected!r}, not {self.title!r}")

    def assert_no_errors(self) -> Browser:
        return self._assert(not self.errors, f"Errors in the browser: {'; '.join(self.errors)}")

    def _assert(self, holds: bool, message: str) -> Browser:
        if not holds:
            raise AssertionError(message)
        return self

    def close(self) -> None:
        proc, self._process = self._process, None
        if proc is None:
            return
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.close()
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()
        proc.stdout.close()

    def __enter__(self) -> Browser:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # --- the Node side ---

    def _step(self, op: str, **args: Any) -> Browser:
        self._ask({"op": op, **args})
        nav = self._state.get("navigation")
        if nav:
            self._load_page(nav["method"], nav["url"], nav.get("body"))
        return self

    def _load_page(self, method: str, url: str, body: str | None = None) -> Browser:
        """A page load: the request, its redirects, then a new document in a new Node process."""
        headers = {"accept": "text/html"}
        if body is not None:
            headers["content-type"] = "application/x-www-form-urlencoded"
        res, final = self._request(method, url, headers, body)
        self._errors = self.errors
        self.close()
        self._state = {}
        self.status = res.status
        self._start()
        self._ask({"html": self._html_of(res), "url": final})
        return self

    @staticmethod
    def _html_of(res: Response) -> str:
        body = res.body_string
        is_html = res.headers.get("content-type", "").startswith("text/html")
        if is_html and "<html" in body.lower():
            return body
        shown = body if is_html else f"<pre>{RawHtml.escape(body)}</pre>"
        return f"<!DOCTYPE html><html><head><title></title></head><body>{shown}</body></html>"

    def _request(self, method: str, url: str, headers: dict[str, str], body: str | None) -> tuple[Response, str]:
        for _ in range(5):
            parts = urlsplit(url)
            if f"{parts.scheme}://{parts.netloc}" != ORIGIN:
                return Response.text(f"Not this app: {url}", status=404), url
            sent = {"host": "localhost", "sec-fetch-site": "same-origin", **{k.lower(): v for k, v in headers.items()}}
            if method not in ("GET", "HEAD"):
                sent["origin"] = ORIGIN
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            res = self._tester.send(Request.build(method=method, path=path, headers=sent, body=body or ""))
            location = res.headers.get("location")
            if not location or not 300 <= res.status < 400:
                return res, url
            url = urljoin(url, location)
            if res.status not in (307, 308):
                method, body = "GET", None
                headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}
        raise AssertionError(f"Too many redirects, the last one to {url}")

    def _start(self) -> None:
        runtime = os.path.join(DIST_DIR, "lyn.js")
        try:
            proc = subprocess.Popen(
                ["node", SESSION, runtime], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", bufsize=1,
            )
        except FileNotFoundError:
            raise AssertionError("Browser needs Node.js (node) on the PATH") from None
        self._process = proc
        self._printed = printed = []

        def keep() -> None:
            assert proc.stderr is not None
            with proc.stderr as stream:
                printed.extend(stream)

        threading.Thread(target=keep, daemon=True).start()

    def _ask(self, message: dict[str, Any]) -> Any:
        """Sends one message and answers the page's fetches until the step is done."""
        proc = self._process
        if proc is None:
            raise AssertionError("The browser is closed: visit a page first")
        late = threading.Event()

        def give_up() -> None:
            late.set()
            proc.kill()

        timer = threading.Timer(self._timeout, give_up)
        timer.start()
        try:
            self._send(message)
            assert proc.stdout is not None
            for line in proc.stdout:
                msg = json.loads(line)
                if "fetch" in msg:
                    self._answer(msg["fetch"])
                elif msg.get("done"):
                    self._state = msg.get("state") or self._state
                    if msg.get("error"):
                        raise AssertionError(msg["error"])
                    return msg.get("result")
        finally:
            timer.cancel()
        self.close()
        if late.is_set():
            raise AssertionError(f"The browser did not finish a step in {self._timeout:g} s")
        raise AssertionError(f"The browser stopped: {''.join(self._printed)[-600:]}")

    def _answer(self, fetch: dict[str, Any]) -> None:
        res, final = self._request(str(fetch["method"]).upper(), fetch["url"], fetch.get("headers") or {}, fetch.get("body"))
        self._send({
            "answer": fetch["id"], "status": res.status, "headers": dict(res.headers), "url": final, "body": res.body_string,
        })

    def _send(self, message: dict[str, Any]) -> None:
        assert self._process is not None and self._process.stdin is not None
        try:
            self._process.stdin.write(json.dumps(message) + "\n")
            self._process.stdin.flush()
        except OSError:
            pass  # it stopped: _ask() says so when its output ends
