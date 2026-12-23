"""Who gets into the Admin Console: the quick sign-in of development, the Host check, passwords and their limits, sessions
of accounts that changed since, and what each role may do."""

from __future__ import annotations

import base64
import json
import os
import time
from typing import Any
from unittest.mock import patch

from devtools_base import PASSWORD, DevtoolsCase, call, cookies, data
from lyn import App, Auth, Cache, Config, Db, Project
from lyn.admin import Admin
from lyn.admin_panel import AdminPanel
from lyn.cache import FileStore
from lyn.errors import LynError
from lyn.http.request import Request
from lyn.http.response import Response
from lyn.http.uploaded_file import UploadedFile
from lyn.permissions import Permissions

API = "/_lyn/admin/api/"
LOCAL = {"x-lyn-admin": "1", "origin": "http://localhost:8080", "sec-fetch-site": "same-origin"}
TUNNEL = {
    "x-lyn-admin": "1",
    "host": "quick-fox.trycloudflare.com",
    "origin": "https://quick-fox.trycloudflare.com",
    "sec-fetch-site": "same-origin",
}
FORWARDING = (
    "forwarded", "x-forwarded-for", "x-forwarded-proto", "x-forwarded-host", "x-forwarded-server", "x-real-ip", "cf-connecting-ip",
    "cf-ray", "true-client-ip", "fly-client-ip", "x-original-host", "via",
)  # fmt: skip


class Base(DevtoolsCase):
    def console(self, *people: tuple[str, str], **admin: Any) -> App:
        self.users(*(people or (("Root", "admin"), ("Mia", "member"))))
        app = self.app()
        if admin:
            app.admin(**admin)
        return app

    def quick(self, app: App, headers: dict[str, str] | None = None, peer: str = "127.0.0.1", id: Any = 1) -> Response:
        return call(app, "POST", API + "dev-login", {**LOCAL, **(headers or {})}, {"id": id}, peer)

    def sign_in(self, app: App, email: str = "root@x.io", password: str = PASSWORD, peer: str = "127.0.0.1", **headers: str) -> Response:
        return call(app, "POST", API + "login", {**LOCAL, **headers}, {"email": email, "password": password}, peer)

    def api(self, app: App, cookie: str, method: str, action: str, body: Any = None) -> tuple[int, Any]:
        res = call(app, method, API + action, {**LOCAL, "cookie": cookie}, body)
        return res.status, data(res)


class WhoItIsTest(Base):
    """A table whose key isn't its column `id`: then `id` is another number, and maybe another account's key."""

    def two(self) -> None:
        Db.connect(":memory:").execute("CREATE TABLE users (uid INTEGER PRIMARY KEY, id INTEGER, name TEXT, email TEXT, password TEXT, role TEXT)")
        stored = Auth.hash_password(PASSWORD, iterations=1000)
        for uid, other, name, role in ((1, 2, "Root", "admin"), (2, 1, "Mia", "member"), (3, 9, "Olaf", "owner")):
            Db.table("users").insert({"uid": uid, "id": other, "name": name, "email": f"{name.lower()}@x.io", "password": stored, "role": role})
        Auth.configure(id_column="uid")

    def test_the_account_of_the_console_is_the_one_with_the_key(self) -> None:
        self.two()
        desk = Permissions.create_role("Desk", permissions=["support.console"])
        Permissions.create_user_group("Desk", role_ids=[desk["id"]], member_ids=["2"])  # Mia: Root's `id` is 2 as well
        app = self.app()
        app.admin(ability="support.console")
        self.assertEqual([self.sign_in(app, f"{who}@x.io").status for who in ("mia", "olaf")], [200, 403])
        res = self.sign_in(app, "mia@x.io")
        self.assertEqual(data(res)["user"], {"id": 2, "name": "Mia", "email": "mia@x.io", "role": "member"})
        self.assertEqual(self.api(app, cookies(res), "GET", "schema")[1]["user"]["id"], 2)

    def test_administrators_behind_many_customers(self) -> None:
        self.two()
        rows = "WITH RECURSIVE n(i) AS (SELECT 10 UNION ALL SELECT i + 1 FROM n WHERE i < 1009) SELECT i, i, 'C' || i, 'c' || i || '@x.io', 'x', 'member' FROM n"
        Db.connection().execute(f"INSERT INTO users (uid, id, name, email, password, role) {rows}")
        stored = Auth.hash_password(PASSWORD, iterations=1000)
        Db.table("users").insert({"uid": 5000, "id": 1, "name": "Zoe", "email": "zoe@x.io", "password": stored, "role": "admin"})
        app = self.app()
        page = call(app, "GET", "/_lyn/admin/login").body_string
        self.assertIn("devAccounts", page)
        listed = json.loads(page.partition('"devAccounts":')[2].partition("]")[0] + "]")
        self.assertEqual([(a["id"], a["name"]) for a in listed], [("1", "Root"), ("3", "Olaf"), ("5000", "Zoe")])
        res = self.quick(app, id=5000)
        self.assertEqual((res.status, data(res)["user"]["name"]), (200, "Zoe"))
        self.assertEqual(self.quick(app, id=500).status, 403)
        Db.connection().execute("ALTER TABLE users DROP COLUMN role")  # (an app may keep no roles there)
        self.assertEqual(self.quick(app, id=5000).status, 403)

    def test_the_quick_sign_in_and_the_lists(self) -> None:
        self.two()
        app = self.app()
        page = call(app, "GET", "/_lyn/admin/login").body_string
        self.assertEqual([(a["id"], a["name"]) for a in json.loads(page.partition('"devAccounts":')[2].partition("]")[0] + "]")], [("1", "Root"), ("3", "Olaf")])
        self.assertEqual(self.quick(app, id=2).status, 403)
        res = self.quick(app, id=1)
        self.assertEqual((res.status, data(res)["user"]["id"], data(res)["user"]["name"]), (200, 1, "Root"))
        out = self.api(app, cookies(res), "GET", "rbac")[1]
        self.assertEqual([(u["id"], u["name"]) for u in out["users"]], [("1", "Root"), ("2", "Mia"), ("3", "Olaf")])
        out = self.api(app, cookies(res), "GET", "rbac/inspect?userId=2")[1]
        self.assertEqual(out["user"], {"id": 2, "name": "Mia", "email": "mia@x.io", "role": "member"})

    def test_any_kind_of_user(self) -> None:
        class Person:
            id = 5
            uid = 7
            name = "Ann"

        Auth.configure(id_column="uid")
        self.assertEqual([Auth.id_of(u) for u in ({"id": 5, "uid": 7}, {"uid": None, "id": 5}, {"id": 5}, {}, Person(), object())], [7, None, 5, None, 7, None])
        self.assertEqual(AdminPanel._normalize_user(Person())["id"], 7)


class WhoseSessionTest(Base):
    """The console's session is the console's: on the app's own pages its administrator is nobody."""

    FILES = {
        "ui/pages/index.lynpy": "from lyn import Auth\n\n\ndef who(n: int):\n    return str((Auth.user() or {}).get('name'))\n\n\ndef Index():\n    said = state('')\n\n    def go(e):\n        said = who(1)\n\n    return <button onClick={go}>{said}|{str((Auth.user() or {}).get('name'))}</button>\n",
        "ui/api/me.lynpy": 'from lyn import Auth, auth, route\n\n\n@auth\n@route("/api/admin/me")\ndef me():\n    return {"name": Auth.user()["name"]}\n',
    }

    def test_pages_endpoints_and_server_functions(self) -> None:
        os.environ.update(LYN_ADMIN_EMAIL="ops@x.io", LYN_ADMIN_PASSWORD="a long enough password")
        app = self.app(files=self.FILES)
        app.admin()
        cookie = cookies(self.sign_in(app, "ops@x.io", "a long enough password"))
        rpc = {"cookie": cookie, "x-lyn-rpc": "1", "origin": "http://localhost:8080"}
        call_who = {"fn": "who", "args": [1]}
        self.assertIn("None</button>", call(app, "GET", "/", {"cookie": cookie}).body_string.replace("<!--/pe:t:1-->", ""))
        self.assertEqual(call(app, "GET", "/api/admin/me", {"cookie": cookie}).status, 401)
        self.assertEqual(data(call(app, "POST", "/_lyn/rpc", rpc, call_who))["result"], "None")
        console = {"referer": "http://localhost:8080/_lyn/admin", "sec-fetch-site": "same-origin", "sec-fetch-dest": "empty"}
        for headers in ({"x-lyn-admin": "1", "origin": "http://localhost:8080"}, console, {"referer": "http://localhost:8080/_lyn/admin/"}):
            with self.subTest(headers):
                res = call(app, "GET", "/api/admin/me", {"cookie": cookie, **headers})
                self.assertEqual((res.status, data(res)), (200, {"name": "ops@x.io"}))
                self.assertEqual(data(call(app, "POST", "/_lyn/rpc", {**rpc, **headers}, call_who))["result"], "ops@x.io")
                self.assertIn("None</button>", call(app, "GET", "/", {"cookie": cookie, **headers}).body_string.replace("<!--/pe:t:1-->", ""))
        for headers in (
            {**console, "referer": "http://localhost:8080/_lyn/administrators"}, {**console, "referer": "http://localhost:8080/"}, {**console, "referer": "http://evil.example/_lyn/admin"}, {**console, "referer": "::"},
            {**console, "sec-fetch-dest": "document"}, {**console, "sec-fetch-site": "cross-site"}, {"x-lyn-admin": "1", "origin": "http://evil.example"}, {"x-lyn-admin": "1", "sec-fetch-site": "cross-site"},
        ):  # fmt: skip
            with self.subTest(headers):
                self.assertEqual(call(app, "GET", "/api/admin/me", {"cookie": cookie, **headers}).status, 401)
        # The page the console is on lets its calls say where they come from
        self.assertEqual(call(app, "GET", "/_lyn/admin", {"cookie": cookie}).headers["referrer-policy"], "same-origin")

    def test_whoever_is_signed_in_to_the_app_is_that_person_everywhere(self) -> None:
        app = self.app(files=self.FILES)
        self.users(("Root", "admin"), ("Mia", "member"))
        console = cookies(self.sign_in(app))
        self.assertIn("|None</button>", call(app, "GET", "/", {"cookie": console}).body_string)
        both = f"{console}; {Auth.session_cookie_name()}={Auth.encode_session({'id': 2, 'name': 'Mia'})}"
        self.assertIn("|Mia</button>", call(app, "GET", "/", {"cookie": both}).body_string)
        self.assertEqual(data(call(app, "GET", "/api/admin/me", {"cookie": both, "x-lyn-admin": "1", "origin": "http://localhost:8080"})), {"name": "Mia"})
        self.assertEqual(self.api(app, both, "GET", "schema")[1]["user"]["name"], "Root")


class QuickSignInTest(Base):
    def test_at_this_machine_an_administrator_signs_in_with_a_click(self) -> None:
        app = self.console()
        page = call(app, "GET", "/_lyn/admin/login").body_string
        self.assertIn("root@x.io", page)
        self.assertNotIn("mia@x.io", page)
        for host in ("localhost", "localhost:8080", "shop.localhost:8080", "127.0.0.1:8080", "[::1]:8080"):
            with self.subTest(host):
                res = self.quick(app, {"host": host, "origin": f"http://{host}"})
                self.assertEqual((res.status, data(res)["user"]["email"]), (200, "root@x.io"))
        self.assertEqual(self.api(app, cookies(res), "GET", "schema")[1]["user"]["role"], "admin")
        self.assertEqual(self.quick(app, id=2).status, 403)  # a member
        self.assertEqual(self.quick(app, id=99).status, 403)
        self.assertEqual(self.quick(app, id=None).status, 422)

    def test_a_tunnel_to_this_machine_gets_no_quick_sign_in(self) -> None:
        """The attacker's requests come from cloudflared or ngrok on this machine: a loopback peer."""
        for setup in ({}, {"LYN_ADMIN_PASSWORD": "s3cret-enough"}, {"LYN_ADMIN_HOSTS": TUNNEL["host"]},
                      {"LYN_ADMIN_PASSWORD": "s3cret-enough", "LYN_ADMIN_HOSTS": TUNNEL["host"]}):  # fmt: skip
            with self.subTest(setup):
                self.reset()
                os.environ.update(setup)
                app = self.console()
                for extra in ({"x-forwarded-for": "203.0.113.7"}, {}):  # (`ssh -R` adds no header at all)
                    self.assertEqual(self.quick(app, {**TUNNEL, **extra}).status, 403)
                    page = call(app, "GET", "/_lyn/admin/login", {**TUNNEL, **extra})
                    self.assertNotIn("root@x.io", page.body_string)
                    self.assertNotEqual(call(app, "GET", API + "schema", {**TUNNEL, **extra}).status, 200)
                for key in setup:
                    del os.environ[key]

    def test_no_forwarding_header_even_as_localhost(self) -> None:
        app = self.console()
        for name in FORWARDING:
            with self.subTest(name):
                self.assertEqual(self.quick(app, {name: "203.0.113.7"}).status, 403)

    def test_anything_that_protects_the_console_ends_the_quick_sign_in(self) -> None:
        for how in ({"ability": "admin"}, {"guard": lambda r: True}, {"authenticate": lambda who, pw: None}):
            with self.subTest(how):
                self.reset()
                self.assertEqual(self.quick(self.console(**how)).status, 403)
        for key in ("LYN_ADMIN_PASSWORD", "LYN_ADMIN_PASSWORD_HASH"):
            with self.subTest(key):
                self.reset()
                app = self.console()
                before = cookies(self.quick(app))
                os.environ[key] = "s3cret-enough"
                self.assertEqual(self.quick(app).status, 403)
                # and a session it gave out before ends as well
                self.assertEqual(self.api(app, before, "GET", "schema")[0], 401)
                del os.environ[key]

    def test_not_from_another_machine_and_not_in_production(self) -> None:
        app = self.console()
        self.assertEqual(self.quick(app, peer="192.168.1.20").status, 403)
        session = cookies(self.quick(app))
        self.assertEqual(self.api(app, session, "GET", "schema")[0], 200)
        os.environ["APP_ENV"] = "production"
        self.assertEqual(self.quick(app).status, 403)
        self.assertEqual(self.api(app, session, "GET", "schema")[0], 401)

    def test_other_sites_cannot_ask(self) -> None:
        app = self.console()
        self.assertEqual(self.quick(app, {"origin": "https://evil.example"}).status, 403)
        self.assertEqual(self.quick(app, {"sec-fetch-site": "cross-site"}).status, 403)
        self.assertEqual(self.quick(app, {"x-lyn-admin": ""}).status, 403)
        self.assertEqual(call(app, "GET", API + "dev-login", LOCAL).status, 405)


class HostTest(Base):
    def test_a_password_does_not_switch_the_host_check_off_in_development(self) -> None:
        os.environ["LYN_ADMIN_PASSWORD"] = "s3cret-enough"
        app = self.app()
        for how in (None, {}):
            if how is not None:
                app.admin(**how)
            for path in ("/_lyn/admin", "/_lyn/admin/login", API + "schema"):
                with self.subTest(path, how=how):
                    res = call(app, "GET", path, {**TUNNEL, "x-forwarded-for": "203.0.113.7"})
                    self.assertEqual(res.status, 403)
                    self.assertIn("LYN_ADMIN_HOSTS", res.body_string)
            self.assertEqual(call(app, "GET", "/_lyn/admin/login").status, 200)
            self.assertEqual(call(app, "GET", "/_lyn/admin/login", {"host": "192.168.1.5:8080"}).status, 200)

    def test_a_deployed_console_answers_under_its_name(self) -> None:
        os.environ["LYN_ADMIN_PASSWORD"] = "s3cret-enough"
        app = self.app(hot=False)
        app.admin()
        name = {"host": "admin.shop.example", "origin": "https://admin.shop.example"}
        self.assertEqual(call(app, "GET", "/_lyn/admin/login", name).status, 200)
        self.assertEqual(self.sign_in(app, "admin", "s3cret-enough", **name).status, 200)
        os.environ["LYN_ADMIN_HOSTS"] = "admin.shop.example"
        self.assertEqual(call(app, "GET", "/_lyn/admin/login", name).status, 200)
        self.assertEqual(call(app, "GET", "/_lyn/admin/login", {"host": "other.example"}).status, 403)

    def test_an_open_console_is_for_this_machine_only(self) -> None:
        app = self.app()  # no users table, so no sign-in
        self.assertEqual(call(app, "GET", API + "schema", LOCAL).status, 200)
        self.assertEqual(call(app, "GET", API + "schema", LOCAL, peer="203.0.113.7").status, 403)
        self.assertEqual(call(app, "GET", API + "schema", {**LOCAL, "x-forwarded-for": "203.0.113.7"}).status, 403)
        self.assertEqual(call(app, "GET", API + "schema", TUNNEL).status, 403)

    def test_production_refuses_an_unguarded_console(self) -> None:
        os.environ["LYN_ENV"] = "production"
        app = self.app()
        self.assertEqual(call(app, "GET", "/_lyn/admin").status, 404)
        with self.assertRaisesRegex(LynError, "refused in production"):
            app.admin()


class PasswordSignInTest(Base):
    def test_a_password_for_the_console_from_the_environment(self) -> None:
        os.environ.update(LYN_ADMIN_EMAIL="Ops@Acme.io", LYN_ADMIN_PASSWORD_HASH=Auth.hash_password("s3cret", iterations=1000))
        app = self.app()
        self.assertEqual(self.sign_in(app, "ops@acme.io", "wrong").status, 401)
        self.assertEqual(self.sign_in(app, "someone@acme.io", "s3cret").status, 401)
        res = self.sign_in(app, "ops@acme.io", "s3cret")
        self.assertEqual((res.status, data(res)["user"]["role"]), (200, "admin"))
        session = cookies(res)
        self.assertEqual(self.api(app, session, "GET", "schema")[0], 200)
        os.environ["LYN_ADMIN_PASSWORD_HASH"] = Auth.hash_password("another", iterations=1000)
        self.assertEqual(self.api(app, session, "GET", "schema")[0], 401)

    def test_fields_nobody_types_are_refused_without_an_error(self) -> None:
        for env in ({}, {"LYN_ADMIN_PASSWORD": "s3cret"}):
            self.reset()
            os.environ.update(env)
            app = self.console()
            for body in ({}, {"email": None, "password": None}, {"email": ["a"], "password": {"b": 1}},
                         {"email": True, "password": True}, {"email": "root@x.io"}, {"password": "x"},
                         {"email": "root@x.io\0", "password": "x"}, {"email": "   ", "password": "x"}):  # fmt: skip
                with self.subTest(env=env, body=body):
                    AdminPanel.reset_login_limiter()
                    res = call(app, "POST", API + "login", LOCAL, body)
                    self.assertEqual(res.status, 422, res.body_string)
            AdminPanel.reset_login_limiter()
            res = call(app, "POST", API + "login", {**LOCAL, "content-type": "application/json"}, b'{"email": ')
            self.assertEqual(res.status, 400)
            for odd in ("\ud800", "' OR 1=1 --", "\U0001f600@x.io", "</script>", "a" * 5000, "x\ny"):
                AdminPanel.reset_login_limiter()
                self.assertEqual(self.sign_in(app, odd, odd).status, 401, odd[:20])

    def test_an_account_without_a_password_has_no_password_that_fits(self) -> None:
        app = self.console(("Root", "admin"))  # one that signs in with GitHub, say
        for stored in (None, "", 0, b"", "not a hash"):
            Db.table("users").where("id", 1).update({"password": stored})
            for typed in ("None", "null", "0", "b''", "not a hash", " "):
                with self.subTest(stored=stored, typed=typed):
                    AdminPanel.reset_login_limiter()
                    self.assertIn(self.sign_in(app, "root@x.io", typed).status, (401, 422))

    def test_ten_guesses_a_minute_from_one_address(self) -> None:
        app = self.console()
        statuses = [self.sign_in(app, f"u{n}@x.io", "guess").status for n in range(11)]
        self.assertEqual(statuses, [401] * 10 + [429])
        res = self.sign_in(app)
        self.assertEqual(res.status, 429)
        self.assertGreater(int(res.headers["retry-after"]), 0)
        self.assertEqual(self.sign_in(app, peer="127.0.0.2").status, 200)

    def test_signing_in_to_an_own_account_buys_no_more_guesses(self) -> None:
        app = self.console(("Root", "admin"), ("Eve", "admin"))
        statuses = []
        for n in range(12):
            statuses.append(self.sign_in(app, "root@x.io", f"guess{n}").status)
            statuses.append(self.sign_in(app, "eve@x.io").status)
        self.assertEqual(statuses.count(401), 5)
        self.assertEqual(statuses[10:], [429] * 14)

    def test_many_addresses_share_twenty_guesses_at_one_account_but_do_not_lock_its_owner_out(self) -> None:
        app = self.console(allowed_hosts=["localhost"], ability="admin")
        Auth.define_gate("admin", lambda u: u["role"] == "admin")
        self.assertEqual(self.sign_in(app, peer="198.51.100.1").status, 200)
        guesses = [self.sign_in(app, "ROOT@x.io", "guess", peer=f"203.0.113.{n}").status for n in range(22)]
        self.assertEqual(guesses, [401] * 20 + [429] * 2)
        self.assertEqual(self.sign_in(app, peer="198.51.100.1").status, 200)  # the owner, from the usual place
        self.assertEqual(self.sign_in(app, "mia@x.io", "guess", peer="203.0.113.1").status, 401)  # another account

    def test_a_shared_cache_keeps_the_limits_for_all_processes(self) -> None:
        Cache.use(FileStore(self.folder()))
        key = patch.object(Cache, "_limit_key", lambda key, per: f"{key}:{per}")  # (a window that doesn't end during the test)
        key.start()
        self.addCleanup(key.stop)
        app = self.console(("Root", "admin"), ability="admin")
        Auth.define_gate("admin", lambda u: u["role"] == "admin")
        self.assertEqual(self.sign_in(app, peer="198.51.100.1").status, 200)
        for n in range(20):
            AdminPanel.reset_login_limiter()  # (each guess at another process)
            self.assertEqual(self.sign_in(app, "root@x.io", "guess", peer=f"203.0.113.{n}").status, 401)
        AdminPanel.reset_login_limiter()
        self.assertEqual(self.sign_in(app, "root@x.io", "guess", peer="203.0.113.99").status, 429)
        self.assertEqual(self.sign_in(app, peer="198.51.100.1").status, 200)

    def test_a_cache_that_fails_does_not_stop_the_sign_in(self) -> None:
        class Broken:
            def fail(self, *args: Any, **kwargs: Any) -> Any:
                raise OSError("cache is down")

            get = put = increment = forget = fail

        app = self.console()
        Cache.use(Broken())
        self.assertEqual(self.sign_in(app, "root@x.io", "guess").status, 401)
        self.assertEqual(self.sign_in(app).status, 200)

    def test_a_member_is_no_administrator(self) -> None:
        app = self.console(title="Shop Admin")
        self.assertEqual(self.sign_in(app, "mia@x.io").status, 403)
        res = self.sign_in(app, "MIA@x.io", "wrong")
        self.assertEqual(res.status, 401)

    def test_an_authenticator_of_the_app(self) -> None:
        app = self.app()
        app.admin(authenticate=lambda who, password, request: {"id": 7, "name": who} if password == request.header("x-code") else None)
        self.assertEqual(self.sign_in(app, "ann", "42", **{"x-code": "41"}).status, 401)
        res = self.sign_in(app, "ann", "42", **{"x-code": "42"})
        self.assertEqual(data(res)["user"], {"id": 7, "name": "ann", "email": None, "role": None})
        self.assertEqual(self.api(app, cookies(res), "GET", "schema")[1]["user"]["id"], 7)
        app.admin(authenticate=lambda *who: True)
        self.assertEqual(data(self.sign_in(app, "ann", "x"))["user"]["role"], "admin")

    def test_no_backend_at_all(self) -> None:
        app = self.app()
        app.admin(require_login=True)
        self.assertEqual(self.sign_in(app).status, 400)


class SessionTest(Base):
    def signed_in(self, app: App) -> str:
        res = self.sign_in(app)
        self.assertEqual(res.status, 200)
        return cookies(res)

    def test_a_changed_account_is_out_at_the_next_request(self) -> None:
        for change, status in (
            (lambda: Db.table("users").where("id", 1).update({"role": "member"}), 403),
            (lambda: Db.table("users").where("id", 1).update({"password": Auth.hash_password("new", iterations=1000)}), 401),
            (lambda: Db.table("users").where("id", 1).delete(), 401),
            (lambda: Auth.revoke_user_sessions(1), 401),
        ):
            self.reset()
            Auth.set_secret("devtools-test-secret-32-bytes-or-more!!")
            app = self.console()
            session = self.signed_in(app)
            self.assertEqual(self.api(app, session, "GET", "schema")[0], 200)
            change()
            self.assertEqual(self.api(app, session, "GET", "schema")[0], status)
            self.assertIn(call(app, "GET", "/_lyn/admin", {"cookie": session}).status, (200, 403))
            self.assertNotIn("All Users", call(app, "GET", "/_lyn/admin", {"cookie": session}).body_string)

    def test_expired_tampered_and_foreign_sessions(self) -> None:
        app = self.console()
        session = self.signed_in(app)
        name, _, token = next(p for p in session.split("; ") if p.startswith(AdminPanel.COOKIE_NAME)).partition("=")
        payload, _, sig = token.partition(".")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))

        def forged(**changed: Any) -> str:
            raw = json.dumps({**claims, **changed}).encode()
            return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

        for bad in ("", ".", "x", "x.y", payload, f"{payload}.", f"{payload}.{sig[:-1]}{'1' if sig[-1] == '0' else '0'}", f"{payload}.{'0' * 64}", f"{payload}.é",
                    f"{forged(user={'id': 1, 'role': 'admin'})}.{sig}", f"{forged(_exp=time.time() + 9e9)}.{sig}", "a" * 20000):  # fmt: skip
            with self.subTest(bad[:40]):
                self.assertIsNone(AdminPanel.decode_session(bad))
                self.assertEqual(self.api(app, f"{name}={bad}", "GET", "schema")[0], 401)
        self.assertIsNone(AdminPanel.decode_session(AdminPanel.encode_session({"id": 1, "role": "admin"}, ttl=-1)))
        Auth.set_secret("another-secret-of-another-app-32-bytes!!")
        self.assertIsNone(AdminPanel.decode_session(token))

    def test_logout_ends_the_session_itself(self) -> None:
        app = self.console()
        session = self.signed_in(app)
        res = call(app, "POST", API + "logout", {**LOCAL, "cookie": session})
        self.assertIn("Max-Age=0", res.headers["set-cookie"])
        self.assertEqual(self.api(app, session, "GET", "schema")[0], 401)

    def test_the_apps_own_session_does_not_open_the_console(self) -> None:
        app = self.console()
        mine = f"{Auth.session_cookie_name()}={Auth.encode_session({'id': 1, 'role': 'admin'})}"
        self.assertEqual(self.api(app, mine, "GET", "schema")[0], 401)


class AccessControlTest(Base):
    """Each route of Access Control, as an administrator, as somebody with admin.rbac, and as a mere supporter."""

    def setUp(self) -> None:
        super().setUp()
        self.site = self.console(("Root", "admin"), ("Mia", "support"), ("Sam", "helper"), ability="console")
        Auth.define_gate("console", lambda u: u["role"] in ("admin", "support", "helper"))
        Permissions.create_role("Support", "support", permissions=["admin.rbac", "tickets.read"])
        self.owner = Permissions.create_role("Owner", "owner", permissions=["*"])
        self.root = cookies(self.sign_in(self.site))
        self.mia = cookies(self.sign_in(self.site, "mia@x.io"))
        self.sam = cookies(self.sign_in(self.site, "sam@x.io"))

    ROUTES = (
        ("GET", "rbac", None), ("GET", "rbac/inspect?userId=1", None),
        ("POST", "rbac/permissions", {"key": "a.b"}), ("DELETE", "rbac/permissions", {"key": "tickets.read"}),
        ("POST", "rbac/roles", {"name": "New"}), ("DELETE", "rbac/roles", {"id": 1}),
        ("POST", "rbac/groups", {"name": "New"}), ("DELETE", "rbac/groups", {"id": 1}),
    )  # fmt: skip

    def test_every_route_needs_the_right(self) -> None:
        for method, action, body in self.ROUTES:
            with self.subTest(f"{method} {action}"):
                self.assertEqual(self.api(self.site, self.sam, method, action, body)[0], 403)
                self.assertEqual(self.api(self.site, "", method, action, body)[0], 401)
                plain = call(self.site, method, API + action, {"cookie": self.root}, body)
                self.assertEqual(plain.status, 403)  # without the page's header
                other = call(self.site, method, API + action, {**LOCAL, "cookie": self.root, "origin": "https://evil.example"}, body)
                self.assertEqual(other.status, 403)
        self.assertEqual([r["slug"] for r in Permissions.list_roles()], ["owner", "support"])

    def test_nobody_hands_out_more_than_they_have(self) -> None:
        group = Permissions.create_user_group("Owners", role_ids=[self.owner["id"]])
        for method, action, body in (
            ("POST", "rbac/roles", {"name": "Mine", "permissions": ["*"]}),
            ("POST", "rbac/roles", {"name": "Mine", "permissions": ["tickets.read|users.delete"]}),
            ("POST", "rbac/roles", {"id": self.owner["id"], "name": "Mine", "permissions": []}),
            ("DELETE", "rbac/roles", {"id": self.owner["id"]}),
            ("POST", "rbac/groups", {"name": "Mine", "roleIds": [self.owner["id"]], "memberIds": [2]}),
            ("POST", "rbac/groups", {"id": group["id"], "name": "Mine", "memberIds": [2]}),
            ("DELETE", "rbac/groups", {"id": group["id"]}),
            ("DELETE", "rbac/permissions", {"key": "users.delete"}),
        ):
            with self.subTest(body):
                self.assertEqual(self.api(self.site, self.mia, method, action, body)[0], 403)
        for method, action, body, said in (
            ("DELETE", "rbac/roles", {"id": 999}, "Role #999 not found."),
            ("DELETE", "rbac/groups", {"id": 999}, "User group #999 not found."),
            ("POST", "rbac/groups", {"name": "Mine", "roleIds": [999]}, "Role #999 not found."),
        ):
            status, out = self.api(self.site, self.mia, method, action, body)
            self.assertEqual((status, out["error"]), (422, said))
        status, made = self.api(self.site, self.mia, "POST", "rbac/roles", {"name": "Readers", "permissions": ["tickets.read"]})
        self.assertEqual((status, made["role"]["permissions"]), (200, ["tickets.read"]))

    def test_shapes_the_page_reads(self) -> None:
        self.api(self.site, self.root, "POST", "rbac/permissions", {"key": "Reports.View", "label": "See reports"})
        support = next(r for r in Permissions.list_roles() if r["slug"] == "support")
        self.api(self.site, self.root, "POST", "rbac/groups", {"name": "Desk", "roleIds": [support["id"]], "memberIds": ["2", 3]})
        state = self.api(self.site, self.root, "GET", "rbac")[1]
        custom = next(p for p in state["permissions"] if p["key"] == "reports.view")
        self.assertIs(custom["isCustom"], True)
        role = next(r for r in state["roles"] if r["slug"] == "support")
        self.assertEqual((role["permissionCount"], role["groupCount"], role["isSystem"]), (2, 1, False))
        group = state["groups"][0]
        self.assertEqual((group["memberCount"], group["memberIds"]), (2, ["2", "3"]))
        self.assertEqual(group["roles"], [{"id": support["id"], "slug": "support", "name": "Support", "permissionCount": 2}])
        self.assertEqual(state["users"][0], {"id": "1", "name": "Root", "email": "root@x.io", "role": "admin"})
        seen = self.api(self.site, self.root, "GET", "rbac/inspect?userId=2&check=tickets.read")[1]
        self.assertEqual(seen["permissions"], ["admin.rbac", "tickets.read"])
        self.assertEqual(seen["roles"][0]["sources"], ["group: Desk", "user.role (support)"])
        self.assertEqual((seen["groups"][0]["name"], seen["check"]), ("Desk", {"key": "tickets.read", "allowed": True}))
        self.assertNotIn("tok-", json.dumps([state, seen]))

    def test_an_unknown_user_is_not_found(self) -> None:
        for who in ("99", "007", "%20", "9" * 40, "-1", "%00", "%F0%9F%98%80", "' OR 1=1"):
            with self.subTest(who):
                status, said = self.api(self.site, self.root, "GET", f"rbac/inspect?userId={who}")
                self.assertIn((status, said["ok"]), ((404, False), (400, False)))
        # An app that keeps its users elsewhere: those with a group here are known
        Db.connection().execute("DROP TABLE users")
        Permissions.create_user_group("Away", member_ids=["ann"])
        panel = self.site._admin
        panel.ability, panel.guard = None, lambda r: True
        self.assertEqual(self.api(self.site, "", "GET", "rbac/inspect?userId=ann")[1]["groups"][0]["name"], "Away")
        self.assertEqual(self.api(self.site, "", "GET", "rbac/inspect?userId=bob")[0], 404)

    def test_wrong_types_are_refused_and_change_nothing(self) -> None:
        before = self.api(self.site, self.root, "GET", "rbac")[1]
        for action, body in (
            ("rbac/roles", {"name": {"a": 1}}), ("rbac/roles", {"name": "R", "permissions": "all"}),
            ("rbac/roles", {"name": "R", "permissions": [1]}), ("rbac/roles", {"name": "R", "id": "abc"}),
            ("rbac/roles", {"name": "R", "id": True}), ("rbac/roles", {"name": "R", "id": -1}), ("rbac/roles", {"name": "R", "id": 1.5}),
            ("rbac/roles", {"name": "R", "id": 2**70}), ("rbac/roles", {"name": "R", "id": 9999}), ("rbac/roles", {"name": ""}),
            ("rbac/roles", {"name": None}), ("rbac/roles", {"name": "R\0"}), ("rbac/roles", {}), ("rbac/roles", {"name": "R", "slug": 5}),
            ("rbac/groups", {"name": "G", "roleIds": ["x"]}), ("rbac/groups", {"name": "G", "roleIds": [None]}),
            ("rbac/groups", {"name": "G", "roleIds": {"a": 1}}), ("rbac/groups", {"name": "G", "memberIds": [[1]]}),
            ("rbac/groups", {"name": "G", "id": [1]}), ("rbac/groups", {"name": 7}), ("rbac/groups", {"name": "G", "id": 9999}),
            ("rbac/permissions", {"key": 5}), ("rbac/permissions", {"key": "not a key"}), ("rbac/permissions", {}),
            ("rbac/permissions", {"key": "a.b", "label": ["x"]}),
        ):  # fmt: skip
            with self.subTest(body):
                status, said = self.api(self.site, self.root, "POST", action, body)
                self.assertEqual((status, said["ok"]), (422, False), said)
        for action in ("rbac/roles", "rbac/groups", "rbac/permissions"):
            for body in ([], "x", None, b"{bad"):
                self.assertEqual(self.api(self.site, self.root, "POST", action, body)[0], 400)
            self.assertEqual(self.api(self.site, self.root, "DELETE", action, {"id": 2**70} if action != "rbac/permissions" else {})[0], 400)
        self.assertEqual(self.api(self.site, self.root, "GET", "rbac")[1], before)

    def test_names_in_any_script(self) -> None:
        name = '役割 "x" </script> \U0001f600\n'
        made = self.api(self.site, self.root, "POST", "rbac/roles", {"name": name, "description": "é"})[1]["role"]
        self.assertEqual((made["name"], made["description"]), (name.strip(), "é"))
        for n in (1, 2):
            other = self.api(self.site, self.root, "POST", "rbac/roles", {"name": "役割"})[1]["role"]
            self.assertEqual(other["slug"], ["custom", "custom_2"][n - 1])
        # A blank one is none; one that was asked for, and a name that says it, is not numbered
        self.assertEqual(self.api(self.site, self.root, "POST", "rbac/roles", {"name": "役割", "slug": "  "})[1]["role"]["slug"], "custom_3")
        for again in ({"name": "Custom"}, {"name": "役割", "slug": "custom"}):
            self.assertEqual(self.api(self.site, self.root, "POST", "rbac/roles", again)[0], 422, again)
        clash = self.api(self.site, self.root, "POST", "rbac/roles", {"name": "Support"})
        self.assertEqual((clash[0], "already exists" in clash[1]["error"]), (422, True))
        half = self.api(self.site, self.root, "POST", "rbac/groups", {"name": "half \ud83d"})[1]["group"]
        self.assertEqual(half["name"], "half \ufffd")


class SchemaTest(Base):
    FILES = {
        "ui/api/admin.lynpy": (
            'from lyn import Admin, admin, route, UploadedFile\n\n\n'
            '@admin(group="Users", type=Admin.TABLE, title="All")\n@route("/api/admin/users/{team}")\n'
            "def list_users(team: str, page: int = 1, ratio: float = 0.5, deep: bool = False, tags: list = None, extra=None):\n"
            "    return []\n\n\n"
            '@admin(group="Users", type=Admin.IMPORT, title="Import")\n@route("/api/admin/import", method="POST")\n'
            "def import_users(file: UploadedFile, note: str):\n    return {}\n\n\n"
            '@admin(group="Ops")\ndef admin_ping(times: int, rows: dict = None):\n    return {"times": times, "rows": rows}\n'
        )
    }

    def schema(self) -> tuple[App, dict[str, Any]]:
        app = self.app(files=self.FILES)
        Admin.register("tidy", lambda note="ok": {"note": note}, group="Ops", title="Tidy up")
        return app, self.api(app, "", "GET", "schema")[1]

    def test_kinds_sources_and_defaults(self) -> None:
        _, schema = self.schema()
        items = {i["title"]: i for i in schema["items"]}
        self.assertEqual({t: i["kind"] for t, i in items.items()},
                         {"All": "endpoint", "Import": "endpoint", "Admin Ping": "admin_rpc", "Tidy up": "admin_rpc"})  # fmt: skip
        self.assertEqual((items["Tidy up"]["id"], items["Tidy up"]["discovery"]), ("registered:tidy", "registered"))
        params = {p["name"]: p for p in items["All"]["params"]}
        self.assertEqual({n: p["source"] for n, p in params.items()},
                         {"team": "path", "page": "query", "ratio": "query", "deep": "query", "tags": "query", "extra": "query"})  # fmt: skip
        # The page converts what is typed, and a CSV's cells, by valueType
        self.assertEqual([params[n]["valueType"] for n in ("team", "page", "ratio", "deep", "tags", "extra")],
                         ["string", "int", "float", "bool", "array", "mixed"])  # fmt: skip
        self.assertEqual([(p["source"], p["input"]) for p in items["Import"]["params"]], [("file", "file"), ("body", "text")])
        self.assertEqual([(p["source"], p["valueType"]) for p in items["Admin Ping"]["params"]], [("arg", "int"), ("arg", "array")])
        for item in schema["items"]:
            self.assertEqual(item["icon"], "")
            for p in item["params"]:
                self.assertEqual((p["placeholder"], p["help"]), ("", ""))
        self.assertEqual({g["name"]: g["types"] for g in schema["groups"]}, {"Users": {"table": 1, "import": 1}, "Ops": {"action": 2}})
        self.assertEqual((schema["counts"]["adminRpcs"], schema["mode"], schema["loggedIn"]), (2, "dev-loopback", False))

    def test_what_a_plain_python_function_takes(self) -> None:
        """One of app/bootstrap.py: its annotations are the classes, not their names, and the request is no field."""

        def who(by: Request, note: str = "x", picture: UploadedFile = None) -> dict[str, Any]:  # type: ignore[assignment]
            return {"method": by.method, "note": note, "picture": picture}

        who.__annotations__ = {"by": Request, "note": str, "picture": UploadedFile}
        app = self.app()
        Admin.register("who", who, group="Ops")
        item = self.api(app, "", "GET", "schema")[1]["items"][0]
        self.assertEqual([(p["name"], p["input"]) for p in item["params"]], [("note", "text"), ("picture", "file")])
        for args in ({"note": "y"}, {"note": "y", "by": {"method": "HACK"}}):
            status, out = self.api(app, "", "POST", "invoke", {"id": item["id"], "args": args})
            self.assertEqual((status, out.get("result")), (200, {"method": "POST", "note": "y", "picture": None}), out)

    def test_tabs_have_addresses_of_their_own(self) -> None:
        names = ("R&D", "R D", "r-d", "Overview", "RBAC", "Docs", "\u041b\u044e\u0434\u0438", "\u8ca1\u52d9", "General")
        files = {f"ui/tools{i}.lynpy": f"from lyn import admin\n\n\n@admin(group={name!r})\ndef tool_{i}():\n    return 1\n" for i, name in enumerate(names)}
        out = data(call(self.app(files=files), "GET", API + "schema", LOCAL))
        slugs = {g["name"]: g["slug"] for g in out["groups"]}
        self.assertEqual(len(set(slugs.values())), len(names))
        self.assertEqual(set(slugs.values()) & {"overview", "rbac", "docs"}, set())
        self.assertEqual(sorted(slugs[n] for n in ("R&D", "R D", "r-d")), ["r-d", "r-d-2", "r-d-3"])
        self.assertEqual(sorted((slugs["\u041b\u044e\u0434\u0438"], slugs["\u8ca1\u52d9"], slugs["General"])), ["general", "general-2", "general-3"])
        self.assertEqual({(it["group"], it["groupSlug"]) for it in out["items"]}, set(slugs.items()))

    def test_functions_of_one_name_in_two_files(self) -> None:
        tool = "from lyn import admin\n\n\n@admin(title={0!r})\ndef prune():\n    return {0!r}\n\n\n@admin\ndef only_{1}():\n    return 1\n"
        app = self.app(files={"ui/tools/orders.lynpy": tool.format("orders", "a"), "ui/tools/users.lynpy": tool.format("users", "b"), "ui/plain.lynpy": "def prune():\n    return 'plain'\n"})
        items = {it["id"]: it["title"] for it in data(call(app, "GET", API + "schema", LOCAL))["items"]}
        self.assertEqual(items, {"admin_rpc:prune:ui/tools/orders.lynpy": "orders", "admin_rpc:prune:ui/tools/users.lynpy": "users", "admin_rpc:only_a": "Only A", "admin_rpc:only_b": "Only B"})
        for name in ("orders", "users"):
            self.assertEqual(data(call(app, "POST", API + "invoke", LOCAL, {"id": f"admin_rpc:prune:ui/tools/{name}.lynpy"}))["result"], name)
        self.assertEqual(call(app, "POST", API + "invoke", LOCAL, {"id": "admin_rpc:prune"}).status, 404)

    def test_an_app_in_a_folder_called_admin(self) -> None:
        """Only folders of the app count for "its file is in a folder admin": not where the app itself is."""
        root = os.path.join(self.root, "admin", "shop")
        fn = "from lyn import route\n\n\n@route({!r})\ndef {}():\n    return 1\n"
        self.write("ui/pages/index.lynpy", "def Index():\n    return <p>hi</p>\n", root)
        self.write("ui/api/orders.lynpy", fn.format("/api/orders", "orders"), root)
        self.write("ui/admin/tools.lynpy", fn.format("/api/tools", "tools"), root)
        app = App(Project(Config.load_file(root))).hot()
        self.assertEqual([it["id"] for it in data(call(app, "GET", API + "schema", LOCAL))["items"]], ["endpoint:GET:/api/tools"])

    def test_a_body_that_is_no_object(self) -> None:
        app = self.app()
        for action in ("login", "dev-login"):
            for body in (b"", b"[]", b"5", b'"x"', b"null", [{"email": "a"}]):
                with self.subTest(action, body=body):
                    res = call(app, "POST", API + action, LOCAL, body)
                    self.assertEqual((res.status, data(res)["error"]), (400, "Send a JSON object"))
            self.assertEqual(call(app, "POST", API + action, LOCAL, b"{bad").status, 400)

    def test_invoke(self) -> None:
        app, _ = self.schema()
        ask = lambda body: self.api(app, "", "POST", "invoke", body)  # noqa: E731
        ok = ask({"id": "admin_rpc:admin_ping", "args": {"times": "3", "rows": {"a": 1}}})
        self.assertEqual((ok[0], ok[1]["ok"], ok[1]["result"]), (200, True, {"times": 3, "rows": {"a": 1}}))
        self.assertIsInstance(ok[1]["durationMs"], float)
        self.assertEqual(ask({"id": "registered:tidy"})[1]["result"], {"note": "ok"})
        for body, status in (
            ({"id": "admin_rpc:admin_ping"}, 400), ({"id": "admin_rpc:admin_ping", "args": {"times": "x"}}, 400),
            ({"id": "admin_rpc:admin_ping", "args": {"times": []}}, 400), ({"id": "admin_rpc:admin_ping", "args": [1]}, 400),
            ({"id": "nope"}, 404), ({"id": 5}, 400), ({}, 400), ([], 400), (None, 400), (b"{bad", 400),
        ):  # fmt: skip
            with self.subTest(body):
                self.assertEqual(ask(body)[0], status)
        self.assertEqual(self.api(app, "", "GET", "invoke")[0], 405)

    def test_a_guarded_console_shows_and_runs_only_what_the_user_may(self) -> None:
        self.users(("Root", "admin"), ("Mia", "support"))
        app = self.app(files=self.FILES)
        app.admin(ability="console")
        Auth.define_gate("console", lambda u: True)
        Auth.define_gate("tidy", lambda u: u["role"] == "admin")
        Admin.register("tidy", lambda: "done", group="Ops", ability="tidy")
        for who, seen, status in (("root", True, 200), ("mia", False, 403)):
            session = cookies(self.sign_in(app, f"{who}@x.io"))
            ids = [i["id"] for i in self.api(app, session, "GET", "schema")[1]["items"]]
            self.assertEqual("registered:tidy" in ids, seen)
            self.assertEqual(self.api(app, session, "POST", "invoke", {"id": "registered:tidy"})[0], status)
        self.assertEqual(self.api(app, "", "POST", "invoke", {"id": "registered:tidy"})[0], 401)
