"""Reproduces the feedback #1 findings against lyn-python. Prints VULNERABLE / ok per probe."""
import asyncio, json, os, sys, tempfile, textwrap, threading, time, socket, smtplib, ssl
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from lyn import App, Project, Config
from lyn.auth import Auth
from lyn.http.request import Request
from lyn.http.response import Response

def mkproj(files, **cfgkw):
    d = tempfile.mkdtemp()
    for rel, src in files.items():
        p = os.path.join(d, rel); os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").write(textwrap.dedent(src))
    cfg = Config.load_file(d)
    for k, v in cfgkw.items(): setattr(cfg, k, v)
    return d, App(Project(cfg))

def req(app, method, path, headers=None, body=b"", ip="127.0.0.1"):
    return app.handle(Request.build(method=method, path=path, headers=headers or {}, body=body, remote_ip=ip))

def report(name, vuln, detail=""):
    print(f"[{'VULNERABLE' if vuln else 'ok'}] {name} {detail}")

# 1 Studio reachable from non-loopback / foreign Host, and cross-site text/plain POST
d, app = mkproj({"ui/pages/index.lynpy": "def Index():\n    return <p>hi</p>\n"}, studio=True)
r = req(app, "GET", "/_lyn/studio/api/overview", {"host": "evil.example:8080"}, ip="203.0.113.9")
report("studio-remote", r.status == 200, f"status={r.status}")
r = req(app, "POST", "/_lyn/studio/api/live/notify", {"content-type": "text/plain", "host": "127.0.0.1:8080", "origin": "https://evil.example"}, json.dumps({"channel": "orders:42", "payload": {"hacked": 1}}))
report("studio-csrf-notify", r.status == 200, f"status={r.status}")
cfg = Config(); report("studio-on-with-hot", (setattr(cfg, "hot_reload", True) or cfg.studio_enabled()))

# 2 predictable default secret -> forged session
os.environ.pop("LYN_APP_SECRET", None); Auth._secret = None
import hmac, hashlib, base64
b64 = base64.urlsafe_b64encode(json.dumps({"id": 1, "role": "admin", "_exp": 9999999999}).encode()).rstrip(b"=").decode()
forged = b64 + "." + hmac.new(b"lyn-dev-secret-change-in-production", b64.encode(), hashlib.sha256).hexdigest()
try:
    report("default-secret-forgery", Auth.decode_session(forged) is not None)
except Exception as e:
    report("default-secret-forgery", False, repr(e))

# 3 @auth ability ignored on @route endpoints; rate_limit ignored
d, app = mkproj({"ui/api/admin.lynpy": '''
@auth("admin")
@route("/api/admin/wipe", method="POST")
def wipe():
    return {"wiped": True}

@rate_limit(max=1, per=60)
@route("/api/ping", method="GET")
def ping():
    return {"pong": True}
'''})
app.project.config.auth_resolver = lambda r: {"id": 2, "role": "viewer"}
r = req(app, "POST", "/api/admin/wipe", {"content-type": "application/json"}, b"{}")
report("endpoint-ability-ignored", r.status == 200, f"status={r.status} body={r.body_string[:60]}")
codes = [req(app, "GET", "/api/ping").status for _ in range(3)]
report("endpoint-rate-limit-ignored", codes == [200, 200, 200], str(codes))

# 3b endpoints accept cross-site form posts
r = req(app, "POST", "/api/admin/wipe", {"content-type": "application/x-www-form-urlencoded", "origin": "https://evil.example", "host": "app.example", "sec-fetch-site": "cross-site"}, b"a=1")
report("endpoint-cross-site-form", r.status == 200, f"status={r.status}")

# 4 service node never verifies signature, accepts unsigned direct calls
d, app = mkproj({"ui/pages/index.lynpy": '''
@service("billing")
def refund(order_id: int):
    return {"refunded": order_id}

def Index():
    msg = state("")
    def go():
        msg = str(refund(1))
    return <button onClick={go}>{msg}</button>
'''})
os.environ["LYN_SPLIT_ROLE"] = "billing"; os.environ["LYN_SERVICE_SECRET"] = "mesh"
r = req(app, "POST", "/_lyn/rpc", {"content-type": "application/json", "x-lyn-rpc": "1", "x-lyn-service-sig": "garbage"}, json.dumps({"fn": "refund", "args": [7]}))
report("service-sig-not-verified", r.status == 200, f"status={r.status} {r.body_string[:60]}")
os.environ.pop("LYN_SPLIT_ROLE"); os.environ.pop("LYN_SERVICE_SECRET")

# 5 RPC kwarg injection
d, app = mkproj({"ui/pages/index.lynpy": '''
def save(text: str, *, owner_id: int = 0):
    return {"text": text, "owner_id": owner_id}

def Index():
    msg = state("")
    def go():
        msg = str(save("x"))
    return <button onClick={go}>{msg}</button>
'''})
r = req(app, "POST", "/_lyn/rpc", {"content-type": "application/json", "x-lyn-rpc": "1"}, json.dumps({"fn": "save", "args": ["x", {"owner_id": 999}]}))
report("rpc-kwarg-injection", '"owner_id": 999' in r.body_string, r.body_string[:80])
r = req(app, "POST", "/_lyn/rpc", {"content-type": "application/json", "x-lyn-rpc": "1"}, json.dumps({"fn": "save", "args": ["x", {"__class__": 1}]}))
report("rpc-error-leak", "unexpected keyword" in r.body_string, r.body_string[:100])

# 6 SSE timeout=nan never ends
d, app = mkproj({"ui/pages/index.lynpy": "def Index():\n    return <p>hi</p>\n"})
from lyn.runtime.live_hub import LiveHub
LiveHub.channel("pub", lambda u=None: True)
res = req(app, "GET", "/_lyn/live?channels=pub&stream=1&timeout=nan")
done = threading.Event()
def drain():
    for _ in res.iter_bytes(): pass
    done.set()
threading.Thread(target=drain, daemon=True).start()
report("sse-nan-timeout-hangs", not done.wait(3.0), "(stream still open after 3s; would be 30s max)")
r = req(app, "GET", "/_lyn/live?channels=pub&since=abc")
report("live-bad-since-500", r.status == 500, f"status={r.status}")

# 7 ASGI SSE blocks the event loop
async def asgi_probe():
    sent = []
    async def recv(): return {"type": "http.request", "body": b"", "more_body": False}
    async def send(m): sent.append(m)
    scope = {"type": "http", "method": "GET", "path": "/_lyn/live", "query_string": b"channels=pub&stream=1&timeout=1.5", "headers": []}
    ticks = []
    async def ticker():
        for _ in range(10):
            ticks.append(time.monotonic()); await asyncio.sleep(0.1)
    t = asyncio.create_task(ticker())
    await app.asgi(scope, recv, send)
    await t
    gaps = [b - a for a, b in zip(ticks, ticks[1:])]
    return max(gaps)
gap = asyncio.run(asgi_probe())
report("asgi-sse-blocks-loop", gap > 1.0, f"max ticker gap={gap:.2f}s")

# 8 internal exception text leaked
d, app = mkproj({"ui/api/x.lynpy": '''
@route("/api/boom", method="GET")
def boom():
    raise RuntimeError("password=hunter2 at /srv/app/secret.py")
'''})
r = req(app, "GET", "/api/boom")
report("exception-text-leak", "hunter2" in r.body_string, r.body_string[:80])

# 9 no body size limit
class BigInput:
    def read(self, n=-1): return b"x" * (64 * 1024 * 1024)
env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/x", "wsgi.input": BigInput(), "CONTENT_LENGTH": str(64 * 1024 * 1024)}
try:
    rq = Request.from_wsgi(env)
    report("no-body-limit", len(rq.body) == 64 * 1024 * 1024, f"buffered {len(rq.body)>>20} MiB")
except Exception as e:
    report("no-body-limit", False, repr(e))

# 10 header injection via redirect in dev server
from lyn.http.dev_server import DevServer
d, app = mkproj({"ui/pages/go.lynpy": '''
def Go(to: str):
    Page.redirect("/next?u=" + to)
    return <p/>
''', "ui/pages/index.lynpy": "def Index():\n    return <p>hi</p>\n"})
app.project.page_routes  # noqa
from urllib.parse import quote
srv = DevServer(app, port=0, quiet=True); srv.start(background=True)
s = socket.create_connection(("127.0.0.1", srv.port))
s.sendall(b"GET /go/x%0d%0aSet-Cookie:%20pwn=1 HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
time.sleep(0.5); raw = s.recv(65536).decode("latin-1"); s.close(); srv.stop()
report("crlf-header-injection", "\r\nSet-Cookie: pwn=1" in raw, raw.split("\r\n\r\n")[0].replace("\r\n", " | ")[:160])

# 11 Model mass assignment / guarded bypass
from lyn.db import Db, Model
Db.reset(); conn = Db.connect(":memory:")
conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, is_admin INTEGER DEFAULT 0)")
class User(Model): table_name = "users"
u = User.create({"name": "eve", " is_admin": 1})
report("mass-assignment", u.get("is_admin") == 1, str(u))

# 12 native DB-API transaction not atomic
import sqlite3
nat = sqlite3.connect(":memory:"); nat.execute("CREATE TABLE t (v INTEGER)")
c2 = Db.connect(native=nat, name="nat")
try:
    with c2.transaction():
        c2.execute("INSERT INTO t (v) VALUES (?)", [1]); raise RuntimeError("abort")
except RuntimeError: pass
report("native-tx-not-atomic", nat.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1)

# 13 upload trusts client MIME/extension
from lyn.http.uploaded_file import UploadedFile
f = UploadedFile(field_name="f", filename="avatar.png", content_type="image/png", content=b"<html><script>alert(1)</script>")
try:
    f.validate(allowed_types=["image/*"], extensions=["png"]); report("upload-mime-trusted", True)
except Exception as e:
    report("upload-mime-trusted", False, repr(e))

# 14 SMTP no cert verification
seen = {}
class FakeSMTP:
    def __init__(self, *a, **k): seen["init_ctx"] = k.get("context")
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def starttls(self, context=None): seen["ctx"] = context
    def login(self, u, p): pass
    def send_message(self, m): pass
from lyn import mail as lmail
orig = smtplib.SMTP; smtplib.SMTP = FakeSMTP
try:
    lmail.SmtpDriver(host="x", port=25, username="u", password="p", use_tls=True).deliver(lmail.Message(to="a@b.c", from_addr="f@b.c", subject="s", text="t"))
finally:
    smtplib.SMTP = orig
report("smtp-no-cert-verify", seen.get("ctx") is None, "(starttls() called with no SSLContext -> CERT_NONE)")

# 15 storage default secret
from lyn.storage import LocalDisk
disk = LocalDisk(root=tempfile.mkdtemp())
exp = int(time.time()) + 3600
sig = hmac.new(b"lyn-dev-storage-secret", f"private/report.pdf:{exp}".encode(), hashlib.sha256).hexdigest()
report("storage-default-secret", disk.verify_signed_url("private/report.pdf", exp, sig))

# 16 island state JSON allows <!--<script
from lyn.runtime.component_context import ComponentContext
html = str(ComponentContext.wrap_island("<div></div>", id="i1", component="C", state={"x": "<!--<script>"}, props={}, live={}, has_root_tag=True))
report("island-json-comment-open", "<!--<script>" in html)

# 17 static dotfiles
d, app = mkproj({"ui/pages/index.lynpy": "def Index():\n    return <p>hi</p>\n", "public/.env": "SECRET=1\n"})
r = req(app, "GET", "/.env")
report("static-dotfiles", r.status == 200 and b"SECRET" in r.body_bytes)

# 18 CSRF cookie attrs / pbkdf2 iterations
d, app = mkproj({"ui/pages/index.lynpy": "def Index():\n    return <p>hi</p>\n"})
r = req(app, "GET", "/")
report("csrf-cookie-not-httponly", "HttpOnly" not in r.headers.get("set-cookie", ""), r.headers.get("set-cookie"))
report("pbkdf2-low-iterations", Auth.hash_password("x").split("$")[1] == "100000")
