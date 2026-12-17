"""Comprehensive coverage tests for lyn.http, lyn.runtime, lyn.project, and lyn.testing."""

from __future__ import annotations

import asyncio
import io
import json
import os
import queue
import socket
import tempfile
import time
import unittest
import urllib.request
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from lyn import App, AppTester, Auth, BrowserRuntime, Config, DevServer, Events, LiveHub, Page, Permissions, Project, Queue, Request, Response
from lyn.errors import AuthError, LynError, RpcError, ValidationError
from lyn.http.response import check_header, status_phrase
from lyn.http.uploaded_file import UploadedFile
from lyn.runtime.component_context import ComponentContext
from lyn.runtime.context_store import ContextStore
from lyn.runtime.handler import NOOP
from lyn.runtime.helpers import (
    auth as auth_dec,
    dispatch_job,
    emit_event,
    env as env_fn,
    job_progress,
    live_notify,
    navigate,
    rate_limit,
    raw_html,
    route,
    service,
    validate,
    z_index,
    z_index_next,
    z_index_release,
)
from lyn.runtime.raw_html import RawHtml
from lyn.runtime.server_registry import RateLimiter, ServerRegistry, check_permissions, user_can
from lyn.runtime.z_index import ZIndex
from lyn.service import Service
from lyn.testing.app_tester import LynAssertionError, TestResponse


class HttpAndRuntimeLowLevelCoverageTest(unittest.TestCase):
    def setUp(self) -> None:
        Auth.reset()
        Permissions.reset()
        LiveHub.reset()
        Queue.reset()
        Events.reset()
        Service.reset()
        ContextStore.reset()
        ContextStore.clear_policies()

    def tearDown(self) -> None:
        Auth.reset()
        Permissions.reset()
        LiveHub.reset()
        Queue.reset()
        Events.reset()
        Service.reset()
        ContextStore.reset()
        ContextStore.clear_policies()

    def test_raw_html_handler_zindex_context_page_browser_runtime(self) -> None:
        # handler.py
        self.assertIsNone(NOOP(1, 2, a=3))

        # raw_html.py
        rh = RawHtml("<b>x</b>")
        self.assertEqual(repr(rh), "RawHtml('<b>x</b>')")
        self.assertEqual(RawHtml.attr("style", {"color": None, "margin": "4px"}), ' style="margin:4px"')
        self.assertEqual(RawHtml.attr("data-flag", True), " data-flag")

        # browser_runtime.py
        self.assertIsNone(BrowserRuntime.asset_content("unknown.js"))
        self.assertEqual(BrowserRuntime.py_bundle_for(["does_not_exist_helper"]), "")
        scripts = BrowserRuntime.scripts_for(compiled_files=[], islands=[{"file": "/missing.lynpy"}], spa=False, hot=False)
        self.assertIn("lyn.js", scripts)

        # z_index.py (including uninitialized contextvar paths)
        from lyn.runtime import z_index as z_mod
        tok_z = z_mod._z_store.set(None)
        try:
            ZIndex.release("modal", 1301)  # no-op when None
            self.assertEqual(ZIndex.get("modal", 5), 1305)
            v1 = ZIndex.next("modal")
            self.assertEqual(v1, 1301)
            v2 = ZIndex.next("modal")
            self.assertEqual(v2, 1302)
            ZIndex.release("modal", v2)
            self.assertEqual(ZIndex.next("modal"), 1302)
        finally:
            z_mod._z_store.reset(tok_z)

        # context_store.py (including uninitialized contextvar paths)
        from lyn.runtime import context_store as cs_mod
        ContextStore.define_policy("theme", server_only=False, allow=["light", "dark"])
        self.assertIn("theme", ContextStore._policies)
        ContextStore.clear_policies()
        self.assertEqual(ContextStore._policies, {})

        tok_c = cs_mod._ctx_values.set(None)
        try:
            self.assertEqual(ContextStore.all(), {})
            self.assertEqual(ContextStore.read("k", "dflt"), "dflt")
            cs_mod._ctx_values.set(None)
            self.assertEqual(ContextStore.write("k", "val"), "val")
            self.assertEqual(ContextStore.read("k", "other"), "val")
            self.assertEqual(ContextStore.all(), {"k": "val"})
        finally:
            cs_mod._ctx_values.reset(tok_c)

        # page.py (including uninitialized contextvar path)
        from lyn.runtime import page as p_mod
        tok_p = p_mod._page_state.set(None)
        try:
            self.assertEqual(Page.path(), "/")
            Page.meta("description", "Hello")
            Page.meta("og:title", "World", property_attr=True)
            self.assertEqual(Page.status(201), 201)
            self.assertEqual(Page.status(), 201)
            snap = Page.snapshot()
            self.assertEqual(snap["status"], 201)
            self.assertEqual(len(snap["head"]), 2)
        finally:
            p_mod._page_state.reset(tok_p)

        # component_context.py
        from lyn.runtime import component_context as cc_mod
        tok_i = cc_mod._islands_var.set(None)
        try:
            self.assertEqual(ComponentContext.islands(), [])
        finally:
            cc_mod._islands_var.reset(tok_i)
        self.assertFalse(ComponentContext.json_safe(object()))
        wrapped = ComponentContext.wrap_island("<span>hi</span>", id="i1", component="C", state={}, props={}, live={}, has_root_tag=False)
        self.assertIn('data-pe-id="i1"', str(wrapped))

        def local_comp(class_name: str = "", data_id: str = "", permission: str = ""):
            return f"{class_name}:{data_id}:{permission}"

        def camel_comp(className: str = ""):
            return className

        self.assertEqual(
            ComponentContext.call_component(
                "local_comp",
                {"local_comp": local_comp},
                {"class": "btn", "data-id": "7"},
                permission="p.view",
            ),
            "btn:7:p.view",
        )
        self.assertEqual(ComponentContext.call_component("camel_comp", {"camel_comp": camel_comp}, {"class": "x"}), "x")
        ComponentContext.reset(resolver=None)
        with self.assertRaises(LynError):
            ComponentContext.call_component("MissingComp", {}, {})

    def test_helpers_decorators_and_validate(self) -> None:
        @route("/r", method="POST")
        @auth_dec
        @rate_limit(max=5, per=10)
        @service("billing")
        def f1():
            return 1

        self.assertEqual(f1._lyn_route, {"path": "/r", "methods": ["POST"]})
        self.assertIsNone(f1._lyn_auth)
        self.assertEqual(f1._lyn_rate_limit, {"max": 5, "per": 10})
        self.assertEqual(f1._lyn_service, "billing")

        @auth_dec("admin")
        def f2():
            return 2

        self.assertEqual(f2._lyn_auth, "admin")

        self.assertEqual(env_fn("MISSING_LYN_VAR", "def"), "def")
        self.assertEqual(str(raw_html("<i>1</i>")), "<i>1</i>")
        ZIndex.reset()
        self.assertEqual(z_index("dropdown", 2), 1002)
        nz = z_index_next("toast")
        self.assertEqual(nz, 1501)
        z_index_release("toast", nz)
        self.assertEqual(live_notify("ch1", {"a": 1}).channel, "ch1")
        jid = dispatch_job("j1", {"k": 1})
        self.assertIsNotNone(job_progress(jid))
        Events.on("ev1", lambda p: p["v"])
        self.assertEqual(emit_event("ev1", {"v": 9}), [9])
        self.assertIsNone(navigate("/home"))

        # validate() branches
        with self.assertRaises(ValidationError) as ctx:
            validate(
                {"req": "", "s": 123, "i": "abc", "nmin": 2, "smax": "abcdef", "nmax": 20},
                {
                    "req": "required||string",
                    "s": "string",
                    "i": "int",
                    "nmin": "min:5",
                    "smax": "max:3",
                    "nmax": "max:10",
                },
            )
        errs = ctx.exception.errors
        self.assertIn("req", errs)
        self.assertIn("s", errs)
        self.assertIn("i", errs)
        self.assertIn("nmin", errs)
        self.assertIn("smax", errs)
        self.assertIn("nmax", errs)

    def test_live_hub_edges(self) -> None:
        # MAX_EVENTS trim + full SSE queue exception tolerance
        orig_max = LiveHub.MAX_EVENTS
        LiveHub.MAX_EVENTS = 2
        bad_q: queue.Queue = queue.Queue(maxsize=1)
        LiveHub.register_sse_queue(bad_q)
        try:
            LiveHub.notify("c", 1)
            LiveHub.notify("c", 2)
            LiveHub.notify("c", 3)
            self.assertEqual(len(LiveHub.recent_events()), 2)
        finally:
            LiveHub.MAX_EVENTS = orig_max
            LiveHub.unregister_sse_queue(bad_q)
            LiveHub.unregister_sse_queue(bad_q)  # already removed -> ValueError swallowed

        meta = LiveHub.subscription_meta(["a", "b", "a"], rpc="fn", args=[1])
        self.assertEqual(meta["channels"], ["a", "b"])

        # 0-arg guard & exception fallback guard (uninspectable callable)
        LiveHub.channel("zero", lambda: True)
        self.assertTrue(LiveHub.authorized("zero"))

        class WeirdGuard:
            def __call__(self, user):
                return bool(user)

        wg = WeirdGuard()
        with patch("inspect.signature", side_effect=ValueError("no sig")):
            self.assertTrue(LiveHub._invoke_guard(wg, {"id": 1}, "x"))

    def test_request_response_uploaded_file(self) -> None:
        # Request.from_wsgi
        r1 = Request.from_wsgi(
            {
                "REQUEST_METHOD": "POST",
                "PATH_INFO": "/up",
                "CONTENT_TYPE": "text/plain",
                "CONTENT_LENGTH": "5",
                "HTTP_X_CUSTOM": "abc",
                "wsgi.input": io.BytesIO(b"hello"),
            }
        )
        self.assertEqual(r1.body, b"hello")
        self.assertEqual(r1.header("x-custom"), "abc")
        self.assertEqual(r1.content_type, "text/plain")

        r2 = Request.from_wsgi({"REQUEST_METHOD": "GET", "CONTENT_LENGTH": "notint"})
        self.assertEqual(r2.body, b"")

        # Request.from_asgi with bytes headers
        ra = Request.from_asgi({"method": "GET", "path": "/", "headers": [(b"X-Test", b"1")], "query_string": b"a=1"}, b"{bad")
        self.assertEqual(ra.header("x-test"), "1")
        self.assertIsNone(ra.json)

        # Multipart edge cases: missing boundary, LF-only endings, chunk missing sep, chunk missing name
        rm_nob = Request(method="POST", path="/", headers={"content-type": "multipart/form-data"}, body=b"abc")
        self.assertEqual(rm_nob.params, {})

        lf_body = (
            b"--B\nno-header-sep\n"
            b"--B\nContent-Disposition: form-data\n\nno-name\n"
            b"--B\nContent-Disposition: form-data; name=\"k\"\n\nval\n"
            b"--B--\n"
        )
        rm_lf = Request(method="POST", path="/", headers={"content-type": "multipart/form-data; boundary=B"}, body=lf_body)
        self.assertEqual(rm_lf.params["k"], "val")

        # UploadedFile magic bytes & validation & save_to
        self.assertEqual(UploadedFile(field_name="f", filename="a.jpg", content=b"\xff\xd8\xff\xe0").detected_type, "image/jpeg")
        self.assertEqual(UploadedFile(field_name="f", filename="a.gif", content=b"GIF89a123").detected_type, "image/gif")
        self.assertEqual(UploadedFile(field_name="f", filename="a.webp", content=b"RIFF\x00\x00\x00\x00WEBP").detected_type, "image/webp")
        self.assertEqual(UploadedFile(field_name="f", filename="a.pdf", content=b"%PDF-1.7").detected_type, "application/pdf")
        self.assertEqual(UploadedFile(field_name="f", filename="a.zip", content=b"PK\x03\x04abcd").detected_type, "application/zip")
        self.assertEqual(UploadedFile(field_name="f", filename="a.mp4", content=b"\x00\x00\x00\x18ftypmp42").detected_type, "video/mp4")
        # Multibyte UTF-8 split across 512 bytes -> still text/plain
        split_utf8 = (b"a" * 511) + "é".encode("utf-8")
        self.assertEqual(UploadedFile(field_name="f", filename="u.txt", content=split_utf8).detected_type, "text/plain")
        # Truly invalid non-UTF8 binary (no NUL) -> None
        self.assertIsNone(UploadedFile(field_name="f", filename="b.bin", content=b"\xff\xfe\xfd\xfc").detected_type)

        uf = UploadedFile(field_name="f", filename="doc.txt", content_type="text/plain", content=b"hello world")
        with self.assertRaises(RpcError):
            uf.validate(max_bytes=2)
        with self.assertRaises(RpcError):
            uf.validate(allowed_types=["image/png"])
        with self.assertRaises(RpcError):
            uf.validate(extensions=["pdf"])
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "sub", "doc.txt")
            self.assertEqual(uf.save_to(dest), dest)
            with open(dest, "rb") as fh:
                self.assertEqual(fh.read(), b"hello world")

        # Response helpers & streaming
        with self.assertRaises(ValueError):
            check_header("bad name", "v")
        self.assertEqual(status_phrase(999), "999 OK")
        r_red = Response.redirect("/next", headers={"X-Why": "test"})
        self.assertEqual(r_red.headers["x-why"], "test")
        r_st = Response.stream([b"a", "b"])
        self.assertEqual(list(r_st.iter_bytes()), [b"a", b"b"])

        # ASGI streaming disconnect watcher non-disconnect message sleep path
        async def _run_asgi_stream() -> list[dict]:
            sent: list[dict] = []
            msgs = [{"type": "http.request"}, {"type": "http.disconnect"}]

            async def receive():
                if msgs:
                    return msgs.pop(0)
                await asyncio.sleep(0.5)
                return {"type": "http.disconnect"}

            async def send(msg):
                sent.append(msg)

            def slow_chunks():
                time.sleep(0.05)
                yield b"chunk1"
                time.sleep(0.2)
                yield b"chunk2"

            await Response.stream(slow_chunks()).to_asgi(send, receive)
            return sent

        sent = asyncio.run(_run_asgi_stream())
        self.assertTrue(any(m.get("body") == b"chunk1" for m in sent))

    def test_server_registry_edges(self) -> None:
        # user_can branches
        self.assertTrue(user_can(SimpleNamespace(can=lambda a: a == "yes"), "yes"))
        Permissions.grant(["items.edit"])
        self.assertTrue(user_can({"id": 1}, "items.edit"))
        Permissions.grant(None)
        self.assertFalse(user_can(SimpleNamespace(), "nope"))

        # check_permissions skips enforce=False
        fn_def = SimpleNamespace(permissions=[SimpleNamespace(key="k", enforce=False)])
        check_permissions(fn_def, None)

        # RateLimiter prune old bucket
        rl = RateLimiter()
        rl._buckets["old:1.2.3.4"] = [0.0]
        rl._prune(time.monotonic() + 5000.0)
        self.assertNotIn("old:1.2.3.4", rl._buckets)

        # ServerRegistry dispatch/invoke/coercion/named params/service offload
        from lyn.compiler.analyzer import ParamDef, RateLimitAnnotation, ServiceAnnotation
        reg = ServerRegistry()
        mod = SimpleNamespace(
            echo=lambda a, b=1.5, *, flag=False, **kw: {"a": a, "b": b, "flag": flag, "kw": kw},
            need_kw=lambda a, *, req_kw: (a, req_kw),
            offload=lambda x: x,
        )
        echo_def = SimpleNamespace(
            name="echo",
            params=[
                ParamDef("a", "req", annotation="int"),
                ParamDef("b", "opt", "1.5", annotation="float"),
                ParamDef("flag", "keyopt", "False", annotation="bool"),
                ParamDef("kw", "keyrest"),
            ],
        )
        need_kw_def = SimpleNamespace(
            name="need_kw",
            params=[ParamDef("a", "req"), ParamDef("req_kw", "keyreq")],
        )
        offload_def = SimpleNamespace(
            name="offload",
            params=[ParamDef("x", "req")],
            service=ServiceAnnotation("worker"),
        )
        reg.register("echo", mod, echo_def)
        reg.register("need_kw", mod, need_kw_def)
        reg.register("offload", mod, offload_def)
        self.assertTrue(reg.is_registered("echo"))

        # Batch > MAX_BATCH
        with self.assertRaises(RpcError):
            reg.dispatch({"batch": [{}] * (ServerRegistry.MAX_BATCH + 1)})

        # Non-list/dict args -> [] -> missing req arg error
        with self.assertRaises(RpcError):
            reg.dispatch({"fn": "echo", "args": "not-a-list"})

        # Named params (dict args) with coercion + **kw + errors
        out = reg.invoke_one("echo", {"a": "7", "b": "2.5", "flag": "true", "extra": "ok"})
        self.assertEqual(out, {"a": 7, "b": 2.5, "flag": True, "kw": {"extra": "ok"}})
        with self.assertRaises(RpcError):
            reg.invoke_one("echo", {"a": "not_int"})
        with self.assertRaises(RpcError):
            reg.invoke_one("need_kw", {"a": 1, "bad_kw": 2})
        with self.assertRaises(RpcError):
            reg.invoke_one("need_kw", {"a": 1})
        with self.assertRaises(RpcError):
            reg.invoke_one("need_kw", [1])  # missing keyreq in positional call

        # auth_resolver + guard + _enforce_rate_limit
        reg.auth_resolver = lambda _req: {"id": 5}
        reg.guard = lambda fn, args, req, user: user is not None and user.get("id") == 5
        self.assertEqual(reg.invoke_one("echo", [1])["a"], 1)
        reg.guard = lambda *_a: False
        with self.assertRaises(AuthError):
            reg.invoke_one("echo", [1])
        reg.guard = None
        reg._enforce_rate_limit("echo", RateLimitAnnotation(max=5, per=60), None)

        # Remote service offload
        Service.register("worker", "http://127.0.0.1:9", secret="s")
        with patch.object(Service, "call", return_value="remote_ok") as mcall:
            self.assertEqual(reg.invoke_one("offload", [99]), "remote_ok")
            mcall.assert_called_once()


class AppProjectDevServerTesterCoverageTest(unittest.TestCase):
    def setUp(self) -> None:
        Auth.reset()
        Permissions.reset()
        LiveHub.reset()
        Auth.set_secret("app-project-coverage-secret")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        os.makedirs(os.path.join(self.root, "ui", "pages", "sub"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "ui", "api"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "public"), exist_ok=True)

        with open(os.path.join(self.root, "public", "hello.txt"), "w", encoding="utf-8") as fh:
            fh.write("hello static")

        with open(os.path.join(self.root, "ui", "pages", "layout.lynpy"), "w", encoding="utf-8") as fh:
            fh.write('def Layout(children=None):\n    return <div class="root-layout">{children}</div>\n')

        with open(os.path.join(self.root, "ui", "pages", "sub", "layout.lynpy"), "w", encoding="utf-8") as fh:
            fh.write('def Layout(children=None):\n    return <div class="sub-layout">{children}</div>\n')

        with open(os.path.join(self.root, "ui", "pages", "sub", "item.lynpy"), "w", encoding="utf-8") as fh:
            fh.write(
                """
def Item(item_id: int, opt_arg: str = "x"):
    return <p>Item:{item_id}:{opt_arg}</p>
"""
            )

        with open(os.path.join(self.root, "ui", "pages", "secret.lynpy"), "w", encoding="utf-8") as fh:
            fh.write(
                """
@permission("secret.view")
def Secret():
    return <p>Top Secret</p>
"""
            )

        with open(os.path.join(self.root, "ui", "pages", "fulldoc.lynpy"), "w", encoding="utf-8") as fh:
            fh.write(
                """
@route("/custom-page/{slug}")
def FullDoc(slug: str):
    return raw_html(f"<!DOCTYPE html><html><body>Full:{slug}</body></html>")
"""
            )

        with open(os.path.join(self.root, "ui", "api", "endpoints.lynpy"), "w", encoding="utf-8") as fh:
            fh.write(
                """
from lyn import Response

@route("/api/echo/{num}", methods=["POST", "PATCH"])
def echo_ep(
    num: int,
    ratio: float = 1.5,
    flag: bool = False,
    req=None,
    files=None,
    avatar=None,
    missing_opt: str = "def",
    *,
    kreq: str,
    kopt: str = "ko",
):
    return {
        "num": num,
        "ratio": ratio,
        "flag": flag,
        "missing_opt": missing_opt,
        "has_req": req is not None,
        "file_count": len(files or {}),
        "avatar": avatar.filename if avatar is not None else None,
        "kreq": kreq,
        "kopt": kopt,
    }

@route("/api/raw", methods=["GET"])
def raw_ep():
    return Response.text("raw-resp", status=202)
"""
            )

        cfg = Config(root=self.root)
        cfg.sources = ["ui", "missing_dir_ignored"]
        cfg.hot_reload = False
        self.project = Project(cfg)
        self.app = App(self.project)

    def tearDown(self) -> None:
        Auth.reset()
        Permissions.reset()
        LiveHub.reset()
        self._tmp.cleanup()

    def test_project_edge_cases(self) -> None:
        # Project(str) & Project(None)
        p_str = Project(self.root)
        self.assertEqual(p_str.config.root, os.path.abspath(self.root))
        with patch("os.getcwd", return_value=self.root):
            p_none = Project(None)
            self.assertEqual(p_none.config.root, os.path.abspath(self.root))

        # all_functions skips file missing from _modules
        first_f = next(iter(self.project.compiled_files))
        saved_mod = self.project._modules.pop(first_f)
        try:
            self.project.all_functions()
        finally:
            self.project._modules[first_f] = saved_mod

        # Unknown component in render_component / resolve_component + hot_reload refresh
        self.assertIsNone(self.project.resolve_component("NoSuchComp"))
        self.project.config.hot_reload = True
        with self.assertRaises(LynError):
            self.project.render_component("NoSuchComp")
        self.project.config.hot_reload = False

        # _normalize_path without leading / and with trailing /
        self.assertEqual(self.project._normalize_path("foo/bar/"), "/foo/bar")

        # Nested layout; a path segment that isn't the int the parameter is annotated with doesn't match the route
        AppTester(self.app).get("/sub/item/notanint").assert_status(404)
        res_item = AppTester(self.app).get("/sub/item/7")
        res_item.assert_ok().assert_see("root-layout").assert_see("sub-layout").assert_see("Item:7:x")

        # @route on component + <!DOCTYPE html> passthrough
        res_full = AppTester(self.app).get("/custom-page/hi")
        res_full.assert_ok().assert_see("<!DOCTYPE html><html><body>Full:hi</body></html>")

        # File deletion removed on refresh() + check() collecting CompileError
        bad_file = os.path.join(self.root, "ui", "pages", "temp_bad.lynpy")
        with open(bad_file, "w", encoding="utf-8") as fh:
            fh.write("def TempOk():\n    return <p>ok</p>\n")
        self.assertTrue(self.project.refresh())
        self.assertIn(os.path.abspath(bad_file), self.project.compiled_files)
        with open(bad_file, "w", encoding="utf-8") as fh:
            fh.write("def Broken():\n    return <div></span>\n")
        errs = self.project.check()
        self.assertEqual(len(errs), 1)
        os.remove(bad_file)
        self.assertTrue(self.project.refresh())
        self.assertNotIn(os.path.abspath(bad_file), self.project.compiled_files)

    def test_app_asgi_rpc_live_endpoints_pages_static_and_tester(self) -> None:
        # ASGI lifespan + non-http scope + content-length limit + disconnect
        async def _test_asgi() -> list[dict]:
            sent: list[dict] = []

            async def send(m):
                sent.append(m)

            lifespan_msgs = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]
            await self.app.asgi({"type": "lifespan"}, lambda: asyncio.sleep(0, result=lifespan_msgs.pop(0)), send)
            await self.app.asgi({"type": "websocket"}, lambda: asyncio.sleep(0, result={}), send)

            # Invalid content-length + body disconnect
            await self.app.asgi(
                {"type": "http", "method": "POST", "path": "/", "headers": [(b"content-length", b"bad")]},
                lambda: asyncio.sleep(0, result={"type": "http.disconnect"}),
                send,
            )

            # Content-length > max_body_bytes -> 413
            self.project.config.max_body_bytes = 5
            try:
                await self.app.asgi(
                    {"type": "http", "method": "POST", "path": "/", "headers": [(b"content-length", b"100")]},
                    lambda: asyncio.sleep(0, result={"type": "http.request", "body": b""}),
                    send,
                )
            finally:
                self.project.config.max_body_bytes = 16 * 1024 * 1024
            return sent

        asgi_sent = asyncio.run(_test_asgi())
        self.assertTrue(any(m.get("type") == "lifespan.startup.complete" for m in asgi_sent))
        self.assertTrue(any(m.get("type") == "lifespan.shutdown.complete" for m in asgi_sent))
        self.assertTrue(any(m.get("status") == 413 for m in asgi_sent))

        # Unknown asset -> 404; static traversal with .. -> 404
        tester = AppTester(self.app)
        tester.get("/_lyn/assets/unknown.js").assert_status(404)
        tester.get("/../secret.txt").assert_status(404)

        # _resolve_user via lyn_session cookie
        tok = Auth.encode_session({"id": 77, "role": "member"})
        req_sess = Request.build(path="/", headers={"cookie": f"lyn_session={tok}"})
        self.assertEqual(self.app._resolve_user(req_sess)["id"], 77)

        # RPC edge cases: non-JSON -> 415, custom csrf_verifier -> 419, non-dict JSON -> 400
        self.assertEqual(
            self.app.handle(Request.build(method="POST", path="/_lyn/rpc", headers={"content-type": "text/plain"}, body=b"hi")).status,
            415,
        )
        self.project.config.csrf_verifier = lambda _r: False
        try:
            self.assertEqual(
                self.app.handle(
                    Request.build(method="POST", path="/_lyn/rpc", headers={"content-type": "application/json"}, body=b"{}")
                ).status,
                419,
            )
        finally:
            self.project.config.csrf_verifier = None
        self.assertEqual(
            self.app.handle(
                Request.build(
                    method="POST",
                    path="/_lyn/rpc",
                    headers={"content-type": "application/json", "x-lyn-rpc": "1"},
                    body=b"[1, 2]",
                )
            ).status,
            400,
        )

        # Live SSE initial event + ping comment
        LiveHub.channel("news", lambda _u=None: True)
        LiveHub.notify("news", {"msg": "first"})
        mono_vals = iter([0.0, 0.0, 1.0, 16.0, 16.0, 25.0])
        with (
            patch("lyn.http.app.time.monotonic", side_effect=lambda: next(mono_vals, 30.0)),
            patch("lyn.http.app.queue.Queue.get", side_effect=queue.Empty),
        ):
            sse_res = self.app.handle(Request.build(path="/_lyn/live?channels=news&since=0&stream=1&timeout=20.0"))
            sse_text = sse_res.body_string
        self.assertIn("first", sse_text)
        self.assertIn(": ping", sse_text)

        # Endpoint param injection: bad int (no route), bad float (400), files, named file, keyreq, keyopt, Response return
        upload = {"avatar": {"filename": "pic.png", "content_type": "image/png", "content": b"\x89PNG\r\n\x1a\n"}}
        tester.post_multipart("/api/echo/notanint?ratio=2&kreq=kr", fields={}, files=upload).assert_status(404)
        tester.post_multipart("/api/echo/5?ratio=badfloat&kreq=kr", fields={}, files=upload).assert_status(400)
        res_mp = tester.post_multipart(
            "/api/echo/5?ratio=0.5&flag=true&kreq=kr&kopt=custom",
            fields={},
            files=upload,
            headers={"X-Extra": "1"},
        )
        res_mp.assert_ok().assert_json_path("num", 5).assert_json_path("ratio", 0.5).assert_json_path("flag", True).assert_json_path("has_req", True).assert_json_path("file_count", 1).assert_json_path("avatar", "pic.png").assert_json_path("kreq", "kr").assert_json_path("kopt", "custom")

        # Valid float + patch_json + rpc with custom headers
        res_patch = tester.patch_json("/api/echo/12", {"ratio": "3.25", "flag": "0", "kreq": "v"}, headers={"X-P": "1"})
        res_patch.assert_ok().assert_json_path("num", 12).assert_json_path("ratio", 3.25).assert_json_path("flag", False)
        tester.get("/api/raw").assert_status(202).assert_see("raw-resp")
        tester.rpc("nonexistent_fn", [], headers={"X-R": "1"}).assert_status(404)

        # Page permission enforcement: guest HTML (302), guest JSON (401), user HTML (403), user JSON (403)
        tester.get("/secret").assert_status(302)
        tester.get("/secret", headers={"Accept": "application/json"}).assert_status(401)
        tester.acting_as({"id": 1, "role": "viewer"})
        tester.get("/secret").assert_status(403).assert_see("Forbidden")
        tester.get("/secret", headers={"Accept": "application/json"}).assert_status(403)

        # TestResponse assertion failure paths + list index JSON path
        tr = TestResponse(Response.json({"arr": ["zero", "one"], "n": 5}))
        tr.assert_json_path("arr.1", "one")
        with self.assertRaises(LynAssertionError):
            tr.assert_status(201)
        with self.assertRaises(LynAssertionError):
            tr.assert_see("missing")
        with self.assertRaises(LynAssertionError):
            tr.assert_dont_see("zero")
        with self.assertRaises(LynAssertionError):
            tr.assert_json_path("n.deep", 1)
        with self.assertRaises(LynAssertionError):
            tr.assert_json_path("n", 99)

    def test_dev_server_http_streaming_bad_cl_and_foreground_interrupt(self) -> None:
        self.app.hot(True)
        LiveHub.channel("devch", lambda _u=None: True)
        LiveHub.notify("devch", {"k": 1})

        srv = DevServer(self.app, host="127.0.0.1", port=0, quiet=False)
        with patch("builtins.print"), patch("http.server.BaseHTTPRequestHandler.log_message"):
            srv.start(background=True)
            try:
                # Streaming SSE over real loopback HTTP socket
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{srv.port}/_lyn/live?channels=devch&since=0&stream=1&timeout=0.05",
                    timeout=5,
                ) as resp:
                    sse_body = resp.read().decode("utf-8")
                self.assertIn("data:", sse_body)

                # Invalid Content-Length over raw socket -> HTTP 400
                with socket.create_connection(("127.0.0.1", srv.port), timeout=5) as sock:
                    sock.sendall(b"POST /api/raw HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: notanumber\r\n\r\n")
                    raw = sock.recv(4096)
                self.assertIn(b"400", raw)
            finally:
                srv.stop()

        # Foreground start catching KeyboardInterrupt cleanly
        fg = DevServer(self.app, host="127.0.0.1", port=0, quiet=True)
        with (
            patch("http.server.ThreadingHTTPServer.serve_forever", side_effect=KeyboardInterrupt),
            patch("http.server.ThreadingHTTPServer.shutdown"),
        ):
            fg.start(background=False)
        self.assertIsNone(fg._server)


if __name__ == "__main__":
    unittest.main()
