"""Comprehensive coverage tests for lyn.admin, lyn.permissions, and lyn.admin_panel."""

from __future__ import annotations

import base64
import hashlib
import hmac
import inspect
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from lyn import Admin, App, Auth, Config, Db, Env, Permission, Permissions, Project, Request, Response, admin, permission
from lyn.admin_panel import AdminPanel
from lyn.errors import LynError, RateLimitError, RpcError
from lyn.http.uploaded_file import UploadedFile


def _make_req(
    path: str,
    method: str = "GET",
    *,
    headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
    body: bytes = b"",
    cookies: dict[str, str] | None = None,
    remote_ip: str = "127.0.0.1",
    scheme: str = "http",
    user: object = None,
) -> Request:
    hdrs = {"host": "localhost:8000", **(headers or {})}
    if cookies:
        hdrs["cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    qs = "&".join(f"{k}={v}" for k, v in (query or {}).items())
    req = Request(
        method=method,
        path=path,
        query_string=qs,
        headers=hdrs,
        body=body,
        remote_ip=remote_ip,
        scheme=scheme,
    )
    req.user = user
    return req


class AdminAndPermissionsCoverageTest(unittest.TestCase):
    def setUp(self) -> None:
        Admin.reset()
        Permissions.reset()
        Auth.reset()
        Db.reset()

    def tearDown(self) -> None:
        Admin.reset()
        Permissions.reset()
        Auth.reset()
        Db.reset()

    def test_admin_decorator_and_registry_validation(self) -> None:
        with self.assertRaises(ValueError):
            Admin.group("   ")
        with self.assertRaises(ValueError):
            Admin.register("  ", lambda: 1)
        with self.assertRaises(ValueError):
            Admin.register("bad", "not_callable")  # type: ignore[arg-type]

        @admin
        def bare_decorated():
            return 1

        self.assertIsInstance(bare_decorated._lyn_admin, Admin)
        self.assertEqual(bare_decorated._lyn_admin.group, "General")

    def test_permissions_core_resolvers_db_crud_and_helpers(self) -> None:
        # Empty keys / lists
        with self.assertRaises(ValueError):
            Permission("   ")
        with self.assertRaises(ValueError):
            Permissions.define("   ")
        Permissions.define("reports.export", label="Export", category="Reports", description="Export CSV")
        self.assertIn("reports.export", Permissions.defined())

        self.assertFalse(Permissions.allowed(""))
        self.assertFalse(Permissions.allowed_all([]))
        self.assertFalse(Permissions.matches("", "a.b"))
        self.assertEqual(Permissions.category_of("*"), "System")
        self.assertEqual(Permissions.category_of("plain"), "General")
        self.assertEqual(Permissions.humanize_key("*"), "Full Access (All Permissions)")
        self.assertEqual(Permissions._normalize_list([123, "A.B", ""]), ["a.b"])

        # Without DB connection
        self.assertFalse(Permissions.has_tables())
        self.assertEqual(Permissions.list_roles(), [])
        self.assertEqual(Permissions.list_user_groups(), [])
        with self.assertRaises(RuntimeError):
            Permissions.ensure_tables()

        # Custom resolver and granted_override with explicit user
        Permissions.resolve_using(lambda u: ["tasks.*"] if u else [])
        self.assertEqual(Permissions.effective_permissions({"id": 1}), ["tasks.*"])
        Permissions.resolve_using(None)
        Permissions.grant(["billing.read"])
        self.assertEqual(Permissions.effective_permissions({"id": 1}), ["billing.read"])
        Permissions.grant(None)

        # Inline user dict permissions + non-dict user object
        u_dict = {"id": 9, "permissions": ["Alpha.Read", "", 42]}
        self.assertEqual(Permissions.effective_permissions(u_dict), ["alpha.read"])
        u_obj = SimpleNamespace(id=10, role="editor")
        self.assertIsNone(Permissions._user_cache_key(u_obj))

        # Connect in-memory SQLite DB
        Db.connect(":memory:")
        with patch.object(Db, "has_table", side_effect=RuntimeError("boom")):
            self.assertFalse(Permissions.has_tables())

        Permissions.ensure_tables()
        self.assertTrue(Permissions.has_tables())

        # Custom permissions CRUD + update + empty delete + bad key
        with self.assertRaises(ValueError):
            Permissions.save_custom_permission("INVALID KEY!!!")
        p1 = Permissions.save_custom_permission("custom.one", label="One", category="Custom", description="First")
        self.assertTrue(p1["isCustom"])
        p1_upd = Permissions.save_custom_permission("custom.one", label="One Updated", category="Custom", description="Updated")
        self.assertEqual(p1_upd["label"], "One Updated")
        self.assertFalse(Permissions.delete_custom_permission(""))
        self.assertTrue(Permissions.delete_custom_permission("custom.one"))

        # Insert a blank perm_key row to exercise blank skip in discover_in_project
        Db.table(Permissions.TABLE_PERMISSIONS).insert({"perm_key": "   ", "label": "blank", "category": "General", "is_custom": 1})
        Permissions.save_custom_permission("reports.export", label="Export Custom", category="Reports", description="DB")

        # Roles CRUD + validation errors
        self.assertIsNone(Permissions.get_role(99999))
        with self.assertRaises(ValueError):
            Permissions.create_role("   ")
        r1 = Permissions.create_role("Editor", slug="editor", permissions=["docs.edit"])
        with self.assertRaises(ValueError):
            Permissions.create_role("Editor 2", slug="editor")
        r2 = Permissions.create_role("Viewer", slug="viewer", permissions=["docs.read"])

        with self.assertRaises(ValueError):
            Permissions.update_role(99999, "Missing")
        with self.assertRaises(ValueError):
            Permissions.update_role(r1["id"], "   ")
        with self.assertRaises(ValueError):
            Permissions.update_role(r1["id"], "Editor", slug="viewer")
        r1_upd = Permissions.update_role(r1["id"], "Senior Editor", description="Edits", permissions=["docs.*"], slug="senior_editor")
        self.assertEqual(r1_upd["slug"], "senior_editor")
        self.assertEqual(r1_upd["permissions"], ["docs.*"])

        # User groups CRUD + validation errors + set_group_roles invalid entries + set_user_roles
        self.assertIsNone(Permissions.get_user_group(99999))
        with self.assertRaises(ValueError):
            Permissions.create_user_group("   ")
        g1 = Permissions.create_user_group("Ops", slug="ops", role_ids=[r1["id"], "bad", -1], member_ids=["10"])  # type: ignore[list-item]
        with self.assertRaises(ValueError):
            Permissions.create_user_group("Ops 2", slug="ops")
        g2 = Permissions.create_user_group("QA", slug="qa")

        with self.assertRaises(ValueError):
            Permissions.update_user_group(99999, "Missing")
        with self.assertRaises(ValueError):
            Permissions.update_user_group(g1["id"], "   ")
        with self.assertRaises(ValueError):
            Permissions.update_user_group(g1["id"], "Ops", slug="qa")
        g1_upd = Permissions.update_user_group(
            g1["id"],
            "Operations",
            description="Ops team",
            role_ids=[r1["id"], r2["id"]],
            member_ids=["10", "11"],
            slug="operations",
        )
        self.assertEqual(g1_upd["slug"], "operations")
        self.assertEqual(g1_upd["memberCount"], 2)

        # Direct user roles + non-dict user object + inspect_user fallback when user not in users table
        assigned = Permissions.set_user_roles("10", [r2["id"], "not-an-int", r2["id"]])
        self.assertEqual(assigned, [r2["id"]])
        self.assertIn(r2["id"], Permissions._user_role_ids(u_obj))
        info = Permissions.inspect_user(10)
        self.assertEqual(info["user"]["id"], 10)
        self.assertTrue(any("direct assignment" in r["sources"] for r in info["roles"]))

        # discover_in_project handling missing file, empty file, custom DB merge
        with tempfile.TemporaryDirectory() as tmp:
            empty_path = os.path.join(tmp, "empty.lynpy")
            with open(empty_path, "w", encoding="utf-8") as fh:
                fh.write("")
            missing_path = os.path.join(tmp, "missing.lynpy")
            fake_project = SimpleNamespace(
                config=SimpleNamespace(root=tmp),
                compiled_files={
                    empty_path: SimpleNamespace(components=[], functions=[]),
                    missing_path: SimpleNamespace(components=[], functions=[]),
                },
                _modules={},
            )
            discovered = Permissions.discover_in_project(fake_project)
            keys = {item["key"]: item for item in discovered}
            self.assertIn("reports.export", keys)
            self.assertTrue(keys["reports.export"]["isCustom"])


class AdminPanelCoverageTest(unittest.TestCase):
    def setUp(self) -> None:
        Admin.reset()
        Permissions.reset()
        Auth.reset()
        Db.reset()
        AdminPanel.reset_login_limiter()
        self._saved_env = {
            k: os.environ.get(k)
            for k in (
                "LYN_ADMIN_PASSWORD",
                "LYN_ADMIN_PASSWORD_HASH",
                "LYN_ADMIN_EMAIL",
                "LYN_ADMIN_USER",
                "LYN_ADMIN_HOSTS",
                "APP_ENV",
                "LYN_APP_SECRET",
            )
        }
        os.environ["LYN_APP_SECRET"] = "test-secret-key-for-admin-panel-coverage"
        for k in ("LYN_ADMIN_PASSWORD", "LYN_ADMIN_PASSWORD_HASH", "LYN_ADMIN_EMAIL", "LYN_ADMIN_USER", "LYN_ADMIN_HOSTS", "APP_ENV"):
            os.environ.pop(k, None)

        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        os.makedirs(os.path.join(self.root, "ui", "api", "admin"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "ui", "pages"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "ui", "billing"), exist_ok=True)

        # Create .lynpy files covering conventions, inference types, rate_limit, auth, responses, errors
        with open(os.path.join(self.root, "ui", "api", "admin", "ops.lynpy"), "w", encoding="utf-8") as fh:
            fh.write(
                """
from lyn import Response, UploadedFile
from lyn.errors import RpcError

@route("/api/admin/items/{item_id}", methods=["GET"])
@auth("admin")
@rate_limit(max=1, per=60)
def get_item_detail(item_id: int, request):
    return {"id": item_id}

@route("/api/admin/audit", methods=["GET"])
@auth
def audit_logs():
    return []

@route("/api/admin/chart", methods=["GET"])
def revenue_chart():
    return []

@route("/api/admin/import", methods=["POST"])
def import_csv_data(file: UploadedFile):
    return {"imported": True}

@route("/api/admin/create", methods=["POST"])
def create_record(title: str):
    return Response.text("plain text ok", status=200)

@route("/api/admin/json-res", methods=["POST"])
def json_res_action():
    return Response.json({"hello": "world"}, status=201)

@route("/api/admin/list", methods=["GET"])
def list_invoices(limit: int = 10):
    return []

@route("/api/admin/delete", methods=["DELETE"])
def purge_old_records():
    return {"purged": True}

@route("/api/admin/rpc-err", methods=["POST"])
def trigger_rpc_err():
    raise RpcError("custom rpc error", 409, data={"reason": "conflict"})

@route("/api/admin/boom", methods=["POST"])
def trigger_boom():
    raise RuntimeError("kaboom")
"""
            )

        with open(os.path.join(self.root, "ui", "billing", "actions.lynpy"), "w", encoding="utf-8") as fh:
            fh.write(
                """
def admin_billing_summary():
    return {"total": 100}

def admin_list_invoices(limit: int = 10):
    return []

def admin_update_note(note: str):
    return {"note": note}

def admin_noop():
    return {"ok": True}

def BillingPage():
    return (
        <div>
            <button onClick={lambda: admin_billing_summary()}>S</button>
            <button onClick={lambda: admin_list_invoices()}>L</button>
            <button onClick={lambda: admin_update_note("hi")}>U</button>
            <button onClick={lambda: admin_noop()}>N</button>
        </div>
    )
"""
            )

        with open(os.path.join(self.root, "ui", "pages", "index.lynpy"), "w", encoding="utf-8") as fh:
            fh.write(
                """
@route("/special/admin-check", methods=["GET"])
@auth("billing.admin")
def check_status():
    return {"ok": True}

def Home():
    return <h1>Home</h1>
"""
            )

        cfg = Config(root=self.root)
        cfg.hot_reload = False
        cfg.debug = True
        self.project = Project(cfg)
        self.project.boot()

    def tearDown(self) -> None:
        Admin.reset()
        Permissions.reset()
        Auth.reset()
        Db.reset()
        AdminPanel.reset_login_limiter()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_session_encode_decode_cookie_and_static_helpers(self) -> None:
        self.assertIsNone(AdminPanel.decode_session(None))
        self.assertIsNone(AdminPanel.decode_session("nodot"))
        self.assertIsNone(AdminPanel.decode_session(".sig"))
        self.assertIsNone(AdminPanel.decode_session("b64."))
        self.assertIsNone(AdminPanel.decode_session("abc.badsig"))

        # Valid signature, non-dict / missing _exp payload
        def _sign(obj: object) -> str:
            raw = json.dumps(obj).encode("utf-8")
            b64 = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
            sig = hmac.new(Auth.derived_key("admin_session"), b64.encode("ascii"), hashlib.sha256).hexdigest()
            return f"{b64}.{sig}"

        self.assertIsNone(AdminPanel.decode_session(_sign([1, 2, 3])))
        self.assertIsNone(AdminPanel.decode_session(_sign({"user": {"id": 1}})))
        # Expired
        self.assertIsNone(AdminPanel.decode_session(AdminPanel.encode_session({"id": 1}, ttl=-10)))
        # Corrupted base64 with valid sig -> caught by generic Exception
        bad_b64 = "!!!"
        bad_sig = hmac.new(Auth.derived_key("admin_session"), bad_b64.encode("ascii"), hashlib.sha256).hexdigest()
        self.assertIsNone(AdminPanel.decode_session(f"{bad_b64}.{bad_sig}"))
        # LynError propagates
        with patch.object(Auth, "derived_key", side_effect=LynError("secret fail")):
            with self.assertRaises(LynError):
                AdminPanel.decode_session("a.b")

        # Secure cookie
        self.assertIn("Secure", AdminPanel.session_cookie("tok", secure=True))

        # Static helpers: _host_name, _is_valid_ip, _is_loopback_ip, _host_of, _normalize_host
        self.assertIsNone(AdminPanel._host_name(""))
        self.assertEqual(AdminPanel._host_name("[::1]:8000"), "::1")
        self.assertIsNone(AdminPanel._host_name("[]:8000"))
        self.assertEqual(AdminPanel._host_name("2001:db8::1"), "2001:db8::1")
        self.assertEqual(AdminPanel._host_name("example.com:8080"), "example.com")
        self.assertTrue(AdminPanel._is_valid_ip("127.0.0.1"))
        self.assertFalse(AdminPanel._is_valid_ip("not-an-ip"))
        self.assertTrue(AdminPanel._is_loopback_ip("::ffff:127.0.0.1"))
        self.assertFalse(AdminPanel._is_loopback_ip("8.8.8.8"))
        self.assertFalse(AdminPanel._is_loopback_ip("not-an-ip"))
        self.assertIsNone(AdminPanel._host_of("not-a-url"))
        self.assertEqual(AdminPanel._host_of("https://example.com/path"), "example.com:443")
        self.assertEqual(AdminPanel._host_of("http://example.com:8080/p"), "example.com:8080")
        self.assertEqual(AdminPanel._normalize_host("example.com:8080", "http://example.com:8080"), "example.com:8080")
        self.assertEqual(AdminPanel._normalize_host("[::1]:8080", "http://[::1]:8080"), "[::1]:8080")
        self.assertEqual(AdminPanel._normalize_host("example.com", "https://example.com"), "example.com:443")

        # _callable_source on built-in C function (TypeError / OSError)
        panel = AdminPanel(self.project, allow_loopback_dev=True)
        self.assertEqual(panel._callable_source(len), "")

        # _is_request_param, _is_upload_param, _param_type_info, _infer_input_type
        def sample_sig(
            r: Request,
            u: UploadedFile,
            a: int,
            b: list[str],
            c: dict[str, int],
            d=True,
            e=5,
            f=2.5,
            g=[1],
            h={"k": 1},
            *args,
            **kwargs,
        ):
            pass

        sig = inspect.signature(sample_sig)
        self.assertTrue(AdminPanel._is_request_param(sig.parameters["r"]))
        self.assertTrue(AdminPanel._is_upload_param(sig.parameters["u"]))
        self.assertEqual(AdminPanel._param_type_info(sig.parameters["a"])[0], "int")
        self.assertEqual(AdminPanel._param_type_info(sig.parameters["b"])[0], "list")
        self.assertEqual(AdminPanel._param_type_info(sig.parameters["c"])[0], "dict")
        self.assertEqual(AdminPanel._param_type_info(sig.parameters["d"])[0], "bool")
        self.assertEqual(AdminPanel._param_type_info(sig.parameters["e"])[0], "int")
        self.assertEqual(AdminPanel._param_type_info(sig.parameters["f"])[0], "float")
        self.assertEqual(AdminPanel._param_type_info(sig.parameters["g"])[0], "list")
        self.assertEqual(AdminPanel._param_type_info(sig.parameters["h"])[0], "dict")

        self.assertEqual(AdminPanel._infer_input_type("data", "list"), "json")
        self.assertEqual(AdminPanel._infer_input_type("api_token", "str"), "password")
        self.assertEqual(AdminPanel._infer_input_type("start_date", "str"), "date")
        self.assertEqual(AdminPanel._infer_input_type("webhook_url", "str"), "url")
        self.assertEqual(AdminPanel._infer_input_type("description", "str"), "textarea")

        # _coerce_value branches
        self.assertIsNone(AdminPanel._coerce_value(None, "int", "x"))
        self.assertTrue(AdminPanel._coerce_value(True, "bool", "x"))
        self.assertTrue(AdminPanel._coerce_value("yes", "bool", "x"))
        self.assertFalse(AdminPanel._coerce_value("no", "bool", "x"))
        self.assertTrue(AdminPanel._coerce_value(1, "bool", "x"))
        self.assertEqual(AdminPanel._coerce_value("42", "int", "x"), 42)
        self.assertAlmostEqual(AdminPanel._coerce_value("3.5", "float", "x"), 3.5)
        with self.assertRaises(RpcError):
            AdminPanel._coerce_value("abc", "int", "x")

        # _normalize_user with object
        nu = AdminPanel._normalize_user(SimpleNamespace(id=7, name="Obj", email="o@x.com", role="admin"))
        self.assertEqual(nu["id"], 7)  # type: ignore[index]

    def test_discovery_inference_params_and_invoke_paths(self) -> None:
        # Register items with group_order lowering, dict options, list-of-dict options, list-of-str options, *args/**kwargs
        def custom_form(
            kind: str = "a",
            tier: str = "free",
            tag: str = "x",
            flag: bool = False,
            *args,
            **kwargs,
        ):
            return {"kind": kind, "tier": tier, "tag": tag, "flag": flag}

        Admin.register(
            "custom_form_1",
            custom_form,
            group="CustomGrp",
            type=Admin.FORM,
            group_order=50,
            fields={
                "kind": {"options": {"a": "Alpha", "b": "Beta"}},
                "tier": {"options": [{"value": "free", "label": "Free"}, "pro"]},
                "tag": {"options": ["x", "y"]},
            },
        )
        Admin.register("custom_form_2", lambda: {"ok": 2}, group="CustomGrp", type=Admin.ACTION, group_order=10)

        panel = AdminPanel(self.project, allow_loopback_dev=True)
        disc = panel.discover()
        by_fn = {it["fn"]: it for it in disc["items"]}
        self.assertEqual(by_fn["get_item_detail"]["type"], Admin.DETAIL)
        self.assertEqual(by_fn["audit_logs"]["type"], Admin.LOG)
        self.assertEqual(by_fn["revenue_chart"]["type"], Admin.CHART)
        self.assertEqual(by_fn["import_csv_data"]["type"], Admin.IMPORT)
        self.assertEqual(by_fn["create_record"]["type"], Admin.FORM)
        self.assertEqual(by_fn["purge_old_records"]["type"], Admin.ACTION)
        self.assertEqual(by_fn["list_invoices"]["type"], Admin.TABLE)
        self.assertEqual(by_fn["admin_update_note"]["type"], Admin.FORM)
        self.assertEqual(by_fn["admin_noop"]["type"], Admin.ACTION)
        self.assertEqual(by_fn["check_status"]["ability"], "billing.admin")
        # Group order lowered from 50 to 10
        grp = next(g for g in disc["groups"] if g["name"] == "CustomGrp")
        self.assertEqual(grp["order"], 10)

        # Duplicate item id + non-callable skipped in discover()
        Admin.register("dup_id", lambda: 1)
        ep0 = self.project.endpoint_routes[0]
        orig_fn = getattr(ep0.mod, ep0.fn_def.name)
        setattr(ep0.mod, ep0.fn_def.name, None)
        try:
            panel.discover()
        finally:
            setattr(ep0.mod, ep0.fn_def.name, orig_fn)

        # Invoke endpoints via HTTP API
        hdr = {"x-lyn-admin": "1", "content-type": "application/json"}

        # Missing item id -> 400
        res = panel.handle(_make_req("/_lyn/admin/api/invoke", "POST", headers=hdr, body=b"{}"))
        self.assertEqual(res.status, 400)

        # Missing required arg -> 400 RpcError
        res = panel.handle(
            _make_req(
                "/_lyn/admin/api/invoke",
                "POST",
                headers=hdr,
                body=json.dumps({"id": by_fn["create_record"]["id"], "args": {}}).encode(),
            )
        )
        self.assertEqual(res.status, 400)

        # Plain text Response return
        res = panel.handle(
            _make_req(
                "/_lyn/admin/api/invoke",
                "POST",
                headers=hdr,
                body=json.dumps({"id": by_fn["create_record"]["id"], "args": {"title": "abc"}}).encode(),
            )
        )
        self.assertEqual(res.status, 200)
        self.assertEqual(json.loads(res.body_string)["result"], "plain text ok")

        # JSON Response return
        res = panel.handle(
            _make_req(
                "/_lyn/admin/api/invoke",
                "POST",
                headers=hdr,
                body=json.dumps({"id": by_fn["json_res_action"]["id"], "args": {}}).encode(),
            )
        )
        self.assertEqual(res.status, 200)
        self.assertEqual(json.loads(res.body_string)["result"], {"hello": "world"})

        # RpcError with data
        res = panel.handle(
            _make_req(
                "/_lyn/admin/api/invoke",
                "POST",
                headers=hdr,
                body=json.dumps({"id": by_fn["trigger_rpc_err"]["id"], "args": {}}).encode(),
            )
        )
        self.assertEqual(res.status, 409)
        self.assertEqual(json.loads(res.body_string)["data"], {"reason": "conflict"})

        # Generic Exception -> 500
        res = panel.handle(
            _make_req(
                "/_lyn/admin/api/invoke",
                "POST",
                headers=hdr,
                body=json.dumps({"id": by_fn["trigger_boom"]["id"], "args": {}}).encode(),
            )
        )
        self.assertEqual(res.status, 500)

        # Rate limit enforcement on @rate_limit(max=1, per=60) + Request injection
        admin_user = {"id": 1, "role": "admin"}
        r1 = panel.handle(
            _make_req(
                "/_lyn/admin/api/invoke",
                "POST",
                headers=hdr,
                body=json.dumps({"id": by_fn["get_item_detail"]["id"], "args": {"item_id": "5"}}).encode(),
                user=admin_user,
            )
        )
        self.assertEqual(r1.status, 200)
        r2 = panel.handle(
            _make_req(
                "/_lyn/admin/api/invoke",
                "POST",
                headers=hdr,
                body=json.dumps({"id": by_fn["get_item_detail"]["id"], "args": {"item_id": "5"}}).encode(),
                user=admin_user,
            )
        )
        self.assertEqual(r2.status, 429)
        self.assertIn("retry-after", r2.headers)

        # Registered custom form with *args/**kwargs skipped in _bind_invoke_args
        r_cf = panel.handle(
            _make_req(
                "/_lyn/admin/api/invoke",
                "POST",
                headers=hdr,
                body=json.dumps({"id": "registered:custom_form_1", "args": {"flag": "true"}}).encode(),
            )
        )
        self.assertEqual(r_cf.status, 200)
        self.assertTrue(json.loads(r_cf.body_string)["result"]["flag"])

    def test_routes_rbac_api_errors_security_hosts_and_login_modes(self) -> None:
        hdr = {"x-lyn-admin": "1", "content-type": "application/json"}
        panel = AdminPanel(self.project, allow_loopback_dev=True)

        # Non-loopback peer rejected in dev-loopback mode
        self.assertEqual(panel.handle(_make_req("/_lyn/admin", remote_ip="8.8.8.8")).status, 403)
        # /login GET, HEAD, POST(405)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/login", "GET")).status, 200)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/login", "HEAD")).body_string, "")
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/login", "POST")).status, 405)
        # /api/login without header -> 403
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/login", "POST")).status, 403)
        # / with POST -> 405; unknown subpath -> 404
        self.assertEqual(panel.handle(_make_req("/_lyn/admin", "POST")).status, 405)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/unknown-sub", "GET")).status, 404)

        # Origin header checks: cross-origin rejected, matching accepted
        bad_orig = panel.handle(
            _make_req("/_lyn/admin/api/schema", "GET", headers={"x-lyn-admin": "1", "origin": "https://evil.test", "host": "localhost:8000"})
        )
        self.assertEqual(bad_orig.status, 403)
        good_orig = panel.handle(
            _make_req("/_lyn/admin/api/schema", "GET", headers={"x-lyn-admin": "1", "origin": "http://localhost:8000", "host": "localhost:8000"})
        )
        self.assertEqual(good_orig.status, 200)

        # Host allow-list via LYN_ADMIN_HOSTS and valid IP / .localhost
        os.environ["LYN_ADMIN_HOSTS"] = "admin.local, 10.0.0.1:8080"
        self.assertEqual(
            panel.handle(_make_req("/_lyn/admin", "GET", headers={"host": "admin.local:8000"})).status,
            200,
        )
        os.environ.pop("LYN_ADMIN_HOSTS", None)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin", "GET", headers={"host": "sub.localhost:8000"})).status, 200)

        # Unknown API action -> 404; ValueError -> 422; unexpected Exception -> 500
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/nope", "GET", headers=hdr)).status, 404)
        with patch.object(panel, "_api_schema", side_effect=ValueError("bad val")):
            self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/schema", "GET", headers=hdr)).status, 422)
        with patch.object(panel, "_api_schema", side_effect=RuntimeError("unhandled")):
            self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/schema", "GET", headers=hdr)).status, 500)

        # RBAC API method/body validation paths (without DB -> _rbac_users returns [])
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/rbac", "POST", headers=hdr)).status, 405)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/rbac", "GET", headers=hdr)).status, 200)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/rbac/permissions", "GET", headers=hdr)).status, 405)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/rbac/permissions", "POST", headers=hdr, body=b"[]")).status, 400)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/rbac/roles", "GET", headers=hdr)).status, 405)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/rbac/roles", "POST", headers=hdr, body=b"[]")).status, 400)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/rbac/roles", "DELETE", headers=hdr, body=b'{"id":"bad"}')).status, 400)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/rbac/groups", "GET", headers=hdr)).status, 405)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/rbac/groups", "POST", headers=hdr, body=b"[]")).status, 400)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/rbac/groups", "DELETE", headers=hdr, body=b'{"id":"bad"}')).status, 400)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/rbac/inspect", "POST", headers=hdr)).status, 405)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/rbac/inspect", "GET", headers=hdr)).status, 400)

        # With DB connected: RBAC ensure_tables exception swallowed, _rbac_users query exception, DELETE roles/groups
        Db.connect(":memory:")
        with patch.object(Permissions, "ensure_tables", side_effect=RuntimeError("tbl err")):
            self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/rbac", "GET", headers=hdr)).status, 200)
        Permissions.ensure_tables()
        r = Permissions.create_role("TempRole", permissions=["a.b"])
        g = Permissions.create_user_group("TempGroup")
        self.assertEqual(
            panel.handle(_make_req("/_lyn/admin/api/rbac/roles", "DELETE", headers=hdr, body=json.dumps({"id": r["id"]}).encode())).status,
            200,
        )
        self.assertEqual(
            panel.handle(_make_req("/_lyn/admin/api/rbac/groups", "DELETE", headers=hdr, body=json.dumps({"id": g["id"]}).encode())).status,
            200,
        )
        # _rbac_users query exception & _has_db_users_table exception
        Db.connection().execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, email TEXT, username TEXT, password TEXT, role TEXT)")
        with patch.object(Db, "table", side_effect=RuntimeError("db fail")):
            self.assertEqual(panel._rbac_users(), [])
        with patch.object(Db, "has_table", side_effect=RuntimeError("db fail")):
            self.assertFalse(AdminPanel._has_db_users_table())

        # Login / Logout / Dev-login edge cases
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/login", "GET", headers=hdr)).status, 405)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/logout", "GET", headers=hdr)).status, 405)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/dev-login", "GET", headers=hdr)).status, 405)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/login", "POST", headers=hdr, body=b"{}")).status, 422)
        self.assertEqual(panel.handle(_make_req("/_lyn/admin/api/dev-login", "POST", headers=hdr, body=b"{}")).status, 422)

        # No auth backend configured -> 400
        Db.reset()
        self.assertEqual(
            panel.handle(
                _make_req("/_lyn/admin/api/login", "POST", headers=hdr, body=json.dumps({"email": "a", "password": "b"}).encode())
            ).status,
            400,
        )

        # Guard rejecting API request -> 403 JSON
        guarded_panel = AdminPanel(self.project, guard=lambda _r: False)
        self.assertEqual(guarded_panel.handle(_make_req("/_lyn/admin/api/schema", "GET", headers=hdr)).status, 403)

        # Fail-closed default panel (allow_loopback_dev=False, no auth/guard) -> 403
        closed_panel = AdminPanel(self.project, allow_loopback_dev=False)
        self.assertEqual(closed_panel.handle(_make_req("/_lyn/admin", "GET")).status, 403)

        # require_login=True + built_in_login=False -> 302 redirect
        redir_panel = AdminPanel(self.project, require_login=True, built_in_login=False)
        self.assertEqual(redir_panel.handle(_make_req("/_lyn/admin", "GET")).status, 302)

        # _access_error loopback check when allow_loopback_dev=True and require_login=False
        dev_no_login = AdminPanel(self.project, allow_loopback_dev=True, require_login=False)
        self.assertEqual(dev_no_login._access_error(_make_req("/_lyn/admin", remote_ip="8.8.8.8"), True, "8.8.8.8").status, 403)  # type: ignore[union-attr]

        # _active_non_admin_user via auth_resolver and via lyn_session cookie
        self.project.config.auth_resolver = lambda _req: {"id": 5, "role": "admin"}
        try:
            self.assertEqual(panel._active_non_admin_user(_make_req("/_lyn/admin"))["id"], 5)  # type: ignore[index]
        finally:
            self.project.config.auth_resolver = None
        sess_tok = Auth.encode_session({"id": 8, "role": "member"})
        self.assertEqual(panel._active_non_admin_user(_make_req("/_lyn/admin", cookies={"lyn_session": sess_tok}))["id"], 8)  # type: ignore[index]

        # 2-arg custom authenticate returning dict with id + ability check failure -> 403
        auth_panel = AdminPanel(
            self.project,
            ability="super.only",
            authenticate=lambda u, p: {"id": 42, "email": u, "role": "member"} if p == "ok" else False,
        )
        res_403 = auth_panel.handle(
            _make_req("/_lyn/admin/api/login", "POST", headers=hdr, body=json.dumps({"email": "bob@x.com", "password": "ok"}).encode())
        )
        self.assertEqual(res_403.status, 403)

        # LYN_ADMIN_PASSWORD_HASH env login
        os.environ["LYN_ADMIN_PASSWORD_HASH"] = Auth.hash_password("hashpass", iterations=10_000)
        os.environ["LYN_ADMIN_EMAIL"] = "root@test.local"
        env_panel = AdminPanel(self.project)
        res_hash = env_panel.handle(
            _make_req("/_lyn/admin/api/login", "POST", headers=hdr, body=json.dumps({"email": "root@test.local", "password": "hashpass"}).encode())
        )
        self.assertEqual(res_hash.status, 200)
        os.environ.pop("LYN_ADMIN_PASSWORD_HASH", None)
        os.environ.pop("LYN_ADMIN_EMAIL", None)

        # DB login: exact-case email fallback, username column, missing user dummy hash
        Db.connect(":memory:")
        Db.connection().execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, email TEXT, username TEXT, password TEXT, role TEXT)")
        pw_hash = Auth.hash_password("secret123", iterations=10_000)
        Db.table("users").insert({"name": "Alice", "email": "Alice@Test.com", "username": "alice_u", "password": pw_hash, "role": "admin"})
        db_panel = AdminPanel(self.project, allow_loopback_dev=True)
        # Case-sensitive email match (second query)
        r_email = db_panel.handle(
            _make_req("/_lyn/admin/api/login", "POST", headers=hdr, body=json.dumps({"email": "Alice@Test.com", "password": "secret123"}).encode())
        )
        self.assertEqual(r_email.status, 200)
        # Username match
        r_user = db_panel.handle(
            _make_req("/_lyn/admin/api/login", "POST", headers=hdr, body=json.dumps({"username": "alice_u", "password": "secret123"}).encode())
        )
        self.assertEqual(r_user.status, 200)
        # Non-existent user triggers dummy hash
        r_miss = db_panel.handle(
            _make_req("/_lyn/admin/api/login", "POST", headers=hdr, body=json.dumps({"email": "nobody@x.com", "password": "wrong"}).encode())
        )
        self.assertEqual(r_miss.status, 401)

        # Dev quick login in production blocked + _dev_admin_accounts exception & non-dict row
        os.environ["APP_ENV"] = "production"
        self.assertFalse(db_panel._is_local_dev_quick_login_allowed(_make_req("/_lyn/admin"), "127.0.0.1"))
        os.environ.pop("APP_ENV", None)
        with patch.object(Auth, "impersonatable_accounts", side_effect=RuntimeError("err")):
            self.assertEqual(db_panel._dev_admin_accounts(_make_req("/_lyn/admin"), "127.0.0.1"), [])
        with patch.object(Auth, "impersonatable_accounts", return_value=["not-a-dict", {"id": 1, "role": "admin"}]):
            accs = db_panel._dev_admin_accounts(_make_req("/_lyn/admin"), "127.0.0.1")
            self.assertEqual(len(accs), 1)


if __name__ == "__main__":
    unittest.main()
