"""End-to-end tests for Hot Module Replacement (HMR): HTML metadata/scripts, fingerprinting,
hot-recompilation, compile-error overlay + recovery, security/production disablement, and DevServer SSE push.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.request

from lyn import App, AppTester, Auth, BrowserRuntime, Config, DevServer, Project
from lyn.http.request import Request

RUNTIME_DIST = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "runtime", "dist"))


def _write(path: str, content: str, *, bump_ns: int = 0) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    if bump_ns:
        st = os.stat(path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + bump_ns))


def runtime_tag(name: str) -> str:
    return f'<script data-lyn-runtime src="/_lyn/assets/{name}.js?v={BrowserRuntime.version()}"></script>'


class HmrTest(unittest.TestCase):
    def setUp(self) -> None:
        self._env_backup = {k: os.environ.get(k) for k in ("LYN_ENV", "APP_ENV")}
        os.environ.pop("LYN_ENV", None)
        os.environ.pop("APP_ENV", None)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

        _write(
            os.path.join(self.root, "lyn.json"),
            json.dumps(
                {
                    "sources": ["ui"],
                    "pages": "ui/pages",
                    "cache": ".lyn-cache",
                    "navigation": "spa",
                    "public": "public",
                }
            ),
        )
        _write(os.path.join(self.root, "public", "style.css"), "body { color: #111; }\n")
        _write(
            os.path.join(self.root, "ui", "pages", "index.lynpy"),
            """
def Index():
    Page.title("Home v1")
    Page.head('<link rel="stylesheet" href="/style.css">')
    count = state(0)
    return (
        <main>
            <h1>Hello v1</h1>
            <button onClick={lambda: (count := count + 1)}>Count: {count}</button>
        </main>
    )
""",
        )
        _write(
            os.path.join(self.root, "ui", "pages", "about.lynpy"),
            """
def About():
    Page.title("About")
    return <section><h1>Static About</h1></section>
""",
        )

    def tearDown(self) -> None:
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _make_app(self, *, hot: bool = True, navigation: str = "spa") -> App:
        cfg = Config.load_file(self.root)
        cfg.hot_reload = hot
        cfg.navigation = navigation
        return App(Project(cfg))

    def test_a_browser_keeps_the_runtime_only_under_its_own_address(self) -> None:
        """After an upgrade, an older lyn.js that a browser kept must not run with a newer page."""
        app = self._make_app(hot=False)

        def cache(query: str) -> str:
            res = app.handle(Request(method="GET", path="/_lyn/assets/lyn.js", query_string=query))
            self.assertEqual(res.status, 200)
            return res.headers["cache-control"]

        self.assertEqual(cache(f"v={BrowserRuntime.version()}"), "public, max-age=31536000, immutable")
        self.assertEqual(cache("v=older"), "no-cache")
        self.assertEqual(cache(""), "no-cache")

    def test_dev_mode_html_meta_and_script_attributes(self) -> None:
        # Interactive page in dev SPA mode
        app = self._make_app(hot=True, navigation="spa")
        html = AppTester(app).get("/").assert_ok().body

        self.assertIn('<meta name="lyn-hmr" content="/_lyn/hmr">', html)
        self.assertIn(runtime_tag('lyn'), html)
        self.assertIn(runtime_tag('nav'), html)
        self.assertIn(runtime_tag('hmr'), html)
        self.assertIn("<script data-lyn-components>", html)

        # nav.js MUST come before hmr.js
        self.assertLess(html.index("/_lyn/assets/lyn.js"), html.index("/_lyn/assets/nav.js"))
        self.assertLess(html.index("/_lyn/assets/nav.js"), html.index("/_lyn/assets/hmr.js"))

        # Static page in dev MPA mode STILL gets lyn-hmr meta and nav.js before hmr.js,
        # and does NOT emit an empty <script data-lyn-components> tag.
        mpa_dev = self._make_app(hot=True, navigation="mpa")
        about_html = AppTester(mpa_dev).get("/about").assert_ok().body
        self.assertIn('<meta name="lyn-hmr" content="/_lyn/hmr">', about_html)
        self.assertIn(runtime_tag('lyn'), about_html)
        self.assertIn(runtime_tag('nav'), about_html)
        self.assertIn(runtime_tag('hmr'), about_html)
        self.assertLess(about_html.index("/_lyn/assets/nav.js"), about_html.index("/_lyn/assets/hmr.js"))
        self.assertNotIn("data-lyn-components", about_html)

    def test_browser_runtime_zero_js_when_static_and_non_spa_non_hot(self) -> None:
        self.assertEqual(BrowserRuntime.scripts_for(compiled_files=[], islands=[], spa=False, hot=False), "")

        # MPA + hot=True still loads nav.js before hmr.js
        hot_only = BrowserRuntime.scripts_for(compiled_files=[], islands=[], spa=False, hot=True)
        self.assertIn(runtime_tag('lyn'), hot_only)
        self.assertIn(runtime_tag('nav'), hot_only)
        self.assertIn(runtime_tag('hmr'), hot_only)
        self.assertLess(hot_only.index("nav.js"), hot_only.index("hmr.js"))
        self.assertNotIn("data-lyn-components", hot_only)

    def test_prod_and_hot_false_disable_hmr_completely(self) -> None:
        # 1. hot_reload=False (default / prod config)
        app_off = self._make_app(hot=False, navigation="mpa")
        tester_off = AppTester(app_off)
        home_off = tester_off.get("/").assert_ok().body
        self.assertNotIn('name="lyn-hmr"', home_off)
        self.assertNotIn("hmr.js", home_off)
        self.assertIn(runtime_tag('lyn'), home_off)
        self.assertIn("<script data-lyn-components>", home_off)

        # Static page in MPA + hot=False ships 0 bytes of JS!
        about_off = tester_off.get("/about").assert_ok().body
        self.assertNotIn("<script", about_off)
        self.assertNotIn('name="lyn-hmr"', about_off)

        tester_off.get("/_lyn/hmr").assert_status(404)

        # 2. LYN_ENV=production disables HMR even if hot_reload=True
        os.environ["LYN_ENV"] = "production"
        app_prod = self._make_app(hot=True, navigation="mpa")
        app_prod.hot(True)
        tester_prod = AppTester(app_prod)
        home_prod = tester_prod.get("/").assert_ok().body
        self.assertNotIn('name="lyn-hmr"', home_prod)
        self.assertNotIn("hmr.js", home_prod)
        about_prod = tester_prod.get("/about").assert_ok().body
        self.assertNotIn("<script", about_prod)
        tester_prod.get("/_lyn/hmr").assert_status(404)

        # 3. APP_ENV=production also disables HMR
        os.environ.pop("LYN_ENV", None)
        os.environ["APP_ENV"] = "production"
        self.assertFalse(app_prod.project.config.hmr_enabled())
        tester_prod.get("/_lyn/hmr").assert_status(404)

    def test_hmr_endpoint_loopback_and_cors_security(self) -> None:
        app = self._make_app(hot=True)
        app.use(Auth.cors_middleware(origin="*"))

        # Allowed loopback request
        ok_res = app.handle(Request.build(method="GET", path="/_lyn/hmr", headers={"host": "127.0.0.1:8080"}))
        self.assertEqual(ok_res.status, 200)
        self.assertEqual(ok_res.headers.get("cache-control"), "no-store")
        self.assertNotIn("access-control-allow-origin", ok_res.headers)
        data = json.loads(ok_res.body_string)
        self.assertEqual(set(data.keys()), {"code", "css", "version"})
        self.assertEqual(data["version"], data["code"])

        # Refused callers -> 404
        refused_cases = [
            Request.build(method="GET", path="/_lyn/hmr", remote_ip="203.0.113.9", headers={"host": "127.0.0.1:8080"}),
            Request.build(method="GET", path="/_lyn/hmr", headers={"host": "evil.example"}),
            Request.build(method="GET", path="/_lyn/hmr", headers={"host": "127.0.0.1:8080", "x-forwarded-for": "1.2.3.4"}),
            Request.build(
                method="GET", path="/_lyn/hmr", headers={"host": "127.0.0.1:8080", "sec-fetch-site": "cross-site"}
            ),
            Request.build(
                method="GET", path="/_lyn/hmr", headers={"host": "127.0.0.1:8080", "origin": "https://evil.example"}
            ),
            Request.build(method="GET", path="/_lyn/hmr", headers={"host": "127.0.0.1:8080", "origin": "null"}),
        ]
        for req in refused_cases:
            self.assertEqual(app.handle(req).status, 404)

    def test_fingerprint_tracks_code_css_and_skips_ignored_dirs(self) -> None:
        app = self._make_app(hot=True)
        tester = AppTester(app)

        fp1 = tester.get("/_lyn/hmr").assert_ok().json
        self.assertIn("code", fp1)
        self.assertIn("css", fp1)
        self.assertEqual(fp1["version"], fp1["code"])

        # Editing .lynpy changes code (not css)
        index_path = os.path.join(self.root, "ui", "pages", "index.lynpy")
        _write(index_path, "def Index():\n    return <h1>Hello v2</h1>\n", bump_ns=1_000_000)
        fp2 = tester.get("/_lyn/hmr").assert_ok().json
        self.assertNotEqual(fp2["code"], fp1["code"])
        self.assertEqual(fp2["version"], fp2["code"])
        self.assertEqual(fp2["css"], fp1["css"])

        # Editing public/*.css changes css (not code)
        css_path = os.path.join(self.root, "public", "style.css")
        _write(css_path, "body { color: #2563eb; background: #fff; }\n", bump_ns=2_000_000)
        fp3 = tester.get("/_lyn/hmr").assert_ok().json
        self.assertEqual(fp3["code"], fp2["code"])
        self.assertNotEqual(fp3["css"], fp2["css"])

        # Editing nested public/css/extra.css also changes css (not code)
        _write(os.path.join(self.root, "public", "css", "extra.css"), "h1 { font-size: 2rem; }\n")
        fp4 = tester.get("/_lyn/hmr").assert_ok().json
        self.assertEqual(fp4["code"], fp3["code"])
        self.assertNotEqual(fp4["css"], fp3["css"])

        # Editing bootstrap.py, app/*.py, lyn.json changes code (not css)
        _write(os.path.join(self.root, "app", "helpers.py"), "def greet(): return 'hi'\n")
        fp5 = tester.get("/_lyn/hmr").assert_ok().json
        self.assertNotEqual(fp5["code"], fp4["code"])
        self.assertEqual(fp5["css"], fp4["css"])

        _write(os.path.join(self.root, "bootstrap.py"), "BOOTED = True\n")
        fp6 = tester.get("/_lyn/hmr").assert_ok().json
        self.assertNotEqual(fp6["code"], fp5["code"])
        self.assertEqual(fp6["css"], fp5["css"])

        # Writes in .lyn-cache, __pycache__, data, .git do NOT change code or css
        _write(os.path.join(self.root, ".lyn-cache", "compiled", "x.py"), "X = 1\n")
        _write(os.path.join(self.root, "ui", "__pycache__", "x.py"), "X = 1\n")
        _write(os.path.join(self.root, "ui", "data", "scratch.py"), "X = 1\n")
        _write(os.path.join(self.root, "app", "data", "db.py"), "X = 1\n")
        _write(os.path.join(self.root, "ui", ".git", "hook.py"), "X = 1\n")
        fp7 = tester.get("/_lyn/hmr").assert_ok().json
        self.assertEqual(fp7, fp6)

    def test_hot_recompilation_compile_error_overlay_and_recovery(self) -> None:
        app = self._make_app(hot=True)
        tester = AppTester(app)
        index_path = os.path.join(self.root, "ui", "pages", "index.lynpy")

        # 1. Initial render
        tester.get("/").assert_ok().assert_see("Hello v1")
        fp1 = tester.get("/_lyn/hmr").assert_ok().json

        # 2. Edit .lynpy -> recompiles & reloads updated module cleanly on next GET /
        _write(
            index_path,
            """
def Index():
    Page.title("Home v2")
    count = state(10)
    return (
        <main>
            <h1>Hello v2 updated</h1>
            <button onClick={lambda: (count := count + 2)}>Count: {count}</button>
        </main>
    )
""",
            bump_ns=2_000_000,
        )
        fp2 = tester.get("/_lyn/hmr").assert_ok().json
        self.assertNotEqual(fp2["code"], fp1["code"])
        r2 = tester.get("/").assert_ok()
        r2.assert_see("Hello v2 updated").assert_dont_see("Hello v1")
        r2.assert_see("<script data-lyn-components>")

        # 3. Introduce JSX syntax error -> /_lyn/hmr STILL returns 200 with a NEW code hash,
        # while GET / returns 500 HTML with <title>Lyn error</title> and a <pre> compile error!
        _write(index_path, "def Index():\n    return <div></span>\n", bump_ns=4_000_000)
        fp3 = tester.get("/_lyn/hmr").assert_ok().json
        self.assertNotEqual(fp3["code"], fp2["code"])

        err_res = tester.get("/")
        err_res.assert_status(500)
        self.assertIn("text/html", err_res.header("content-type") or "")
        self.assertIn("<title>Lyn error</title>", err_res.body)
        self.assertIn("<pre", err_res.body)
        self.assertIn("Compile error:", err_res.body)
        self.assertIn("index.lynpy", err_res.body)

        # Calling GET / again while still broken STILL returns 500 (_mtimes NOT poisoned!)
        tester.get("/").assert_status(500).assert_see("<pre")

        # 4. Introduce Python syntax error -> /_lyn/hmr still 200 with new code, GET / still 500 <pre>
        _write(index_path, "def Index(:\n    return <p>broken py</p>\n", bump_ns=6_000_000)
        fp4 = tester.get("/_lyn/hmr").assert_ok().json
        self.assertNotEqual(fp4["code"], fp3["code"])
        tester.get("/").assert_status(500).assert_see("Compile error:")

        # 5. Fix the file -> /_lyn/hmr returns new code hash, GET / immediately recovers with 200!
        _write(
            index_path,
            """
def Index():
    Page.title("Home v3")
    return <main><h1>Recovered v3</h1></main>
""",
            bump_ns=8_000_000,
        )
        fp5 = tester.get("/_lyn/hmr").assert_ok().json
        self.assertNotEqual(fp5["code"], fp4["code"])
        tester.get("/").assert_ok().assert_see("Recovered v3").assert_see('<meta name="lyn-hmr" content="/_lyn/hmr">')

        # 6. Deleting a page removes stale compiled_files / routes cleanly
        about_path = os.path.join(self.root, "ui", "pages", "about.lynpy")
        tester.get("/about").assert_ok()
        os.remove(about_path)
        fp6 = tester.get("/_lyn/hmr").assert_ok().json
        self.assertNotEqual(fp6["code"], fp5["code"])
        tester.get("/about").assert_status(404)

        # 7. When debug is off (e.g. production), HTML 500 error never leaks exception details
        _write(index_path, "def Index():\n    raise RuntimeError('secret-db-token')\n", bump_ns=10_000_000)
        app.project.refresh()
        os.environ["LYN_ENV"] = "production"
        prod_err = app.handle(Request.build(method="GET", path="/", headers={"accept": "text/html"}))
        self.assertEqual(prod_err.status, 500)
        self.assertIn("<pre", prod_err.body_string)
        self.assertIn("Internal Server Error", prod_err.body_string)
        self.assertNotIn("secret-db-token", prod_err.body_string)

    def test_dev_server_sse_push_and_json_fallback_and_clean_shutdown(self) -> None:
        app = self._make_app(hot=True)
        srv = DevServer(app, host="127.0.0.1", port=0, quiet=True)
        srv.HMR_POLL_INTERVAL = 0.05  # fast push for deterministic test timing
        srv.start(background=True)
        conn: http.client.HTTPConnection | None = None
        try:
            # 1. Plain GET /_lyn/hmr (non-SSE Accept) -> JSON {code, css, version} + Cache-Control: no-store
            with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/_lyn/hmr", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(set(body.keys()), {"code", "css", "version"})
                self.assertEqual(body["version"], body["code"])

            # 2. SSE GET /_lyn/hmr with Accept: text/event-stream -> immediate push + push on code & css edits
            conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=3)
            conn.request("GET", "/_lyn/hmr", headers={"Accept": "text/event-stream"})
            sse_resp = conn.getresponse()
            self.assertEqual(sse_resp.status, 200)
            self.assertIn("text/event-stream", sse_resp.getheader("Content-Type") or "")
            self.assertEqual(sse_resp.getheader("Cache-Control"), "no-store")

            def read_event() -> dict[str, str]:
                while True:
                    raw = sse_resp.readline()
                    self.assertTrue(raw, "SSE stream closed unexpectedly")
                    line = raw.decode("utf-8").strip()
                    if line.startswith("data: "):
                        return json.loads(line[6:])

            ev1 = read_event()
            self.assertEqual(ev1["code"], body["code"])
            self.assertEqual(ev1["css"], body["css"])

            # Edit .lynpy -> SSE pushes new code hash
            index_path = os.path.join(self.root, "ui", "pages", "index.lynpy")
            _write(index_path, "def Index():\n    return <h1>SSE v2</h1>\n", bump_ns=2_000_000)
            ev2 = read_event()
            self.assertNotEqual(ev2["code"], ev1["code"])
            self.assertEqual(ev2["css"], ev1["css"])

            # Edit CSS -> SSE pushes new css hash
            css_path = os.path.join(self.root, "public", "style.css")
            _write(css_path, "body { color: #16a34a; }\n", bump_ns=4_000_000)
            ev3 = read_event()
            self.assertEqual(ev3["code"], ev2["code"])
            self.assertNotEqual(ev3["css"], ev2["css"])

            # Break .lynpy -> SSE STILL pushes new code hash!
            _write(index_path, "def Index():\n    return <div></span>\n", bump_ns=6_000_000)
            ev4 = read_event()
            self.assertNotEqual(ev4["code"], ev3["code"])
            self.assertEqual(ev4["css"], ev3["css"])

            # Verify shutdown does NOT block even while SSE connection is still open!
            t0 = time.monotonic()
            srv.stop()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.0, f"DevServer.stop() blocked for {elapsed:.2f}s with active SSE client")
        finally:
            if conn is not None:
                conn.close()
            srv.stop()

    def test_dev_server_sse_refused_in_production_and_cross_site(self) -> None:
        app = self._make_app(hot=True)
        srv = DevServer(app, host="127.0.0.1", port=0, quiet=True)
        srv.start(background=True)
        try:
            # Cross-site EventSource refused with 404
            req = urllib.request.Request(
                f"http://127.0.0.1:{srv.port}/_lyn/hmr",
                headers={"Accept": "text/event-stream", "Origin": "https://evil.example"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=3)
            self.assertEqual(ctx.exception.code, 404)
            ctx.exception.close()

            # Production env refuses SSE with 404
            os.environ["LYN_ENV"] = "production"
            req2 = urllib.request.Request(
                f"http://127.0.0.1:{srv.port}/_lyn/hmr",
                headers={"Accept": "text/event-stream"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                urllib.request.urlopen(req2, timeout=3)
            self.assertEqual(ctx2.exception.code, 404)
            ctx2.exception.close()
        finally:
            srv.stop()

    def test_runtime_hmr_js_protocol_end_to_end_with_node(self) -> None:
        if not shutil.which("node"):
            self.skipTest("node not installed")

        app = self._make_app(hot=True)
        tester = AppTester(app)
        page_v1 = tester.get("/").assert_ok().body

        # Introduce compile error and capture the exact 500 HTML page lyn-python serves
        index_path = os.path.join(self.root, "ui", "pages", "index.lynpy")
        _write(index_path, "def Index():\n    return <div></span>\n", bump_ns=2_000_000)
        err_html = tester.get("/").assert_status(500).body

        # Fix the file with updated markup while keeping state(0), capture v2 HTML
        _write(
            index_path,
            """
def Index():
    Page.title("Home v2")
    Page.head('<link rel="stylesheet" href="/style.css">')
    count = state(0)
    return (
        <main>
            <h1>Hello v2</h1>
            <button onClick={lambda: (count := count + 1)}>Count: {count}</button>
        </main>
    )
""",
            bump_ns=4_000_000,
        )
        page_v2 = tester.get("/").assert_ok().body

        script = f"""
const fs = require('fs');
const pageV1 = {json.dumps(page_v1)};
const errHtml = {json.dumps(err_html)};
const pageV2 = {json.dumps(page_v2)};

const metaMatch = pageV1.match(/<meta name="lyn-hmr" content="([^"]+)">/);
if (!metaMatch || metaMatch[1] !== '/_lyn/hmr') throw new Error('Missing lyn-hmr meta tag');
const stateV2Match = pageV2.match(/<script type="application\\/json" data-pe-state="([^"]+)">([\\s\\S]*?)<\\/script>/);
const compV2Match = pageV2.match(/<script data-lyn-components>([\\s\\S]*?)<\\/script>/);
if (!stateV2Match || !compV2Match) throw new Error('Missing state or data-lyn-components script in v2');

const listeners = {{}};
const links = [{{
  href: '/style.css',
  getAttribute(k) {{ return k === 'href' ? this.href : null; }},
  setAttribute(k, v) {{ if (k === 'href') this.href = v; }},
}}];
let overlayEl = null;
let hotEvents = [];
let evaledScripts = [];

function makeEl(tag, attrs = {{}}, text = '') {{
  const el = {{
    tagName: tag.toUpperCase(),
    nodeType: 1,
    style: {{}},
    attrs: Object.assign({{}}, attrs),
    childNodes: [],
    textContent: text,
    parentNode: null,
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    getAttribute(k) {{ return k in this.attrs ? this.attrs[k] : null; }},
    hasAttribute(k) {{ return k in this.attrs; }},
    closest() {{ return null; }},
    appendChild(c) {{
      c.parentNode = this;
      if (c.attrs && 'data-lyn-hmr-overlay' in c.attrs) overlayEl = c;
      this.childNodes.push(c);
      return c;
    }},
    insertBefore(c, ref) {{
      c.parentNode = this;
      const idx = ref ? this.childNodes.indexOf(ref) : -1;
      if (idx >= 0) this.childNodes.splice(idx, 0, c);
      else this.childNodes.push(c);
      return c;
    }},
    removeChild(c) {{
      const idx = this.childNodes.indexOf(c);
      if (idx >= 0) this.childNodes.splice(idx, 1);
      c.parentNode = null;
      if (c === overlayEl) overlayEl = null;
      return c;
    }},
    querySelector(sel) {{
      if (sel === 'script[data-lyn-runtime]') {{
        return this.childNodes.find(n => n.tagName === 'SCRIPT' && n.hasAttribute('data-lyn-runtime')) || null;
      }}
      return null;
    }},
  }};
  return el;
}}

const body = makeEl('body');
// Existing island on v1 with user-mutated state count=5, plus runtime script tags
const existingIsland = makeEl('main', {{ 'data-pe-id': 'i1', 'data-pe-comp': 'Index' }});
existingIsland.__peState = {{ count: 5 }};
const rtLyn = makeEl('script', {{ 'data-lyn-runtime': '', src: '/_lyn/assets/lyn.js' }});
const rtNav = makeEl('script', {{ 'data-lyn-runtime': '', src: '/_lyn/assets/nav.js' }});
const rtHmr = makeEl('script', {{ 'data-lyn-runtime': '', src: '/_lyn/assets/hmr.js' }});
body.appendChild(existingIsland);
body.appendChild(rtLyn);
body.appendChild(rtNav);
body.appendChild(rtHmr);

global.document = {{
  readyState: 'complete',
  hidden: false,
  title: 'Home v1',
  body,
  head: {{ children: [] }},
  documentElement: {{ removeAttribute() {{}}, setAttribute() {{}} }},
  addEventListener(ev, fn) {{ (listeners[ev] = listeners[ev] || []).push(fn); }},
  dispatchEvent(ev) {{
    if (ev.type === 'lyn:hot') hotEvents.push(ev.detail);
    (listeners[ev.type] || []).forEach(fn => fn(ev));
  }},
  createElement: makeEl,
  querySelector(sel) {{
    if (sel === 'meta[name="lyn-hmr"]') return {{ getAttribute: () => '/_lyn/hmr', setAttribute() {{}} }};
    if (sel === 'script[data-lyn-runtime]') return rtLyn;
    const m = sel.match(/^\\[data-pe-id="([^"]+)"\\]$/);
    if (m) return body.childNodes.find(n => n.getAttribute && n.getAttribute('data-pe-id') === m[1]) || null;
    return null;
  }},
  querySelectorAll(sel) {{
    if (sel === 'link[rel="stylesheet"][href]') return links;
    if (sel === '[data-pe-id]') return body.childNodes.filter(n => n.hasAttribute && n.hasAttribute('data-pe-id'));
    return [];
  }},
}};
global.window = global;
global.addEventListener = (ev, fn) => {{ (listeners[ev] = listeners[ev] || []).push(fn); }}; // as every browser has
global.location = {{ href: 'http://127.0.0.1:8080/', origin: 'http://127.0.0.1:8080', reload() {{}} }};
global.history = {{ state: {{}}, replaceState() {{}}, pushState() {{}} }};
global.performance = {{ now: () => 1 }};
global.CustomEvent = class CustomEvent {{ constructor(type, opts) {{ this.type = type; this.detail = opts && opts.detail; }} }};

const fps = [
  {{ code: 'aaa', css: 'c1', version: 'aaa' }},
  {{ code: 'aaa', css: 'c2', version: 'aaa' }},
  {{ code: 'bbb', css: 'c2', version: 'bbb' }},
  {{ code: 'ccc', css: 'c2', version: 'ccc' }},
];
let fpIdx = 0;
let pageFetches = 0;
global.fetch = async (url) => {{
  if (url === '/_lyn/hmr') {{
    const fp = fps[Math.min(fpIdx++, fps.length - 1)];
    return {{ ok: true, status: 200, json: async () => fp }};
  }}
  pageFetches += 1;
  if (pageFetches === 1) {{
    return {{
      ok: false,
      status: 500,
      url,
      headers: {{ get: (k) => k.toLowerCase() === 'content-type' ? 'text/html; charset=utf-8' : '' }},
      text: async () => errHtml,
    }};
  }}
  return {{
    ok: true,
    status: 200,
    url,
    headers: {{ get: (k) => k.toLowerCase() === 'content-type' ? 'text/html; charset=utf-8' : '' }},
    text: async () => pageV2,
  }};
}};

eval(fs.readFileSync({json.dumps(os.path.join(RUNTIME_DIST, "lyn.js"))}, 'utf8'));
eval(fs.readFileSync({json.dumps(os.path.join(RUNTIME_DIST, "nav.js"))}, 'utf8'));
global.__lyn.hmrPoll = true;
global.__lyn.evalScript = (code) => {{ evaledScripts.push(code); }};
global.__lyn.parseHtml = (html) => {{
  const titleM = html.match(/<title>([^<]*)<\\/title>/i);
  const preM = html.match(/<pre[^>]*>([\\s\\S]*?)<\\/pre>/i);
  const hasHmr = html.includes('name="lyn-hmr"');
  const nextBody = makeEl('body');
  let nextIsland = null;
  let nextStateScript = null;
  if (hasHmr) {{
    nextIsland = makeEl('main', {{ 'data-pe-id': stateV2Match[1], 'data-pe-comp': 'Index' }});
    nextStateScript = makeEl('script', {{ type: 'application/json', 'data-pe-state': stateV2Match[1] }}, stateV2Match[2]);
    const nextCompScript = makeEl('script', {{ 'data-lyn-components': '' }}, compV2Match[1]);
    nextBody.appendChild(nextIsland);
    nextBody.appendChild(nextStateScript);
    nextBody.appendChild(nextCompScript);
  }}
  return {{
    title: titleM ? titleM[1] : '',
    head: {{ children: [] }},
    body: preM ? {{ textContent: preM[1], childNodes: [] }} : nextBody,
    querySelector(sel) {{
      if (sel === 'title') return titleM ? {{ textContent: titleM[1] }} : null;
      if (sel === 'pre') return preM ? {{ textContent: preM[1] }} : null;
      if (sel === 'meta[name="lyn-hmr"]') return hasHmr ? {{ getAttribute: () => '/_lyn/hmr' }} : null;
      if (nextStateScript && sel === 'script[type="application/json"][data-pe-state="' + stateV2Match[1] + '"]') return nextStateScript;
      return null;
    }},
    querySelectorAll(sel) {{
      if (sel === '[data-pe-id]') return nextIsland ? [nextIsland] : [];
      if (sel === 'meta[name]') return [];
      return [];
    }},
  }};
}};
eval(fs.readFileSync({json.dumps(os.path.join(RUNTIME_DIST, "hmr.js"))}, 'utf8'));

(async () => {{
  await new Promise(r => setTimeout(r, 20));
  const rCss = await global.__lyn.hmrCheck();
  const cssHrefAfter = links[0].href;
  const rErr = await global.__lyn.hmrCheck();
  const overlayDuringErr = overlayEl ? overlayEl.textContent : null;
  const rRecover = await global.__lyn.hmrCheck();
  const overlayAfterRecover = overlayEl ? overlayEl.textContent : null;
  const runtimeKept = body.childNodes.filter(n => n.tagName === 'SCRIPT' && n.hasAttribute('data-lyn-runtime')).length;
  const restoredStateScript = body.childNodes.find(n => n.tagName === 'SCRIPT' && n.getAttribute('type') === 'application/json');
  const restoredState = restoredStateScript ? JSON.parse(restoredStateScript.textContent).state : null;
  console.log(JSON.stringify({{
    mode: global.__lyn.hmrMode(),
    rCss,
    cssHrefAfter,
    rErr,
    overlayDuringErr,
    rRecover,
    overlayAfterRecover,
    runtimeKept,
    evaledCount: evaledScripts.length,
    restoredState,
    hotEventsCount: hotEvents.length,
    titleAfter: global.document.title,
  }}));
}})().catch(err => {{ console.error(err); process.exit(1); }});
"""
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, f"node failed:\n{proc.stderr}")
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["mode"], "poll")
        self.assertEqual(out["rCss"], "css")
        self.assertRegex(out["cssHrefAfter"], r"^/style\.css\?lyn-hmr=\d+$")
        self.assertEqual(out["rErr"], "code")
        self.assertIn("Compile error:", out["overlayDuringErr"])
        self.assertIn("index.lynpy", out["overlayDuringErr"])
        self.assertIn("Save the fix: the page updates by itself.", out["overlayDuringErr"])
        self.assertEqual(out["rRecover"], "code")
        self.assertIsNone(out["overlayAfterRecover"])
        self.assertEqual(out["runtimeKept"], 3)
        self.assertEqual(out["evaledCount"], 1)
        self.assertEqual(out["restoredState"], {"count": 5})
        self.assertEqual(out["hotEventsCount"], 1)
        self.assertEqual(out["titleAfter"], "Home v2")


if __name__ == "__main__":
    unittest.main()
