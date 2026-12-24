"""Auth.attempt() and the session cookie, API tokens, and sign-in with a provider (OAuth)."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
import urllib.parse
from http.cookies import SimpleCookie
from typing import Any

from lyn import App, AppTester, Auth, Cache, Config, Db, OAuth, Project, Request, WsgiMiddleware
from lyn.errors import LynError
from lyn.integrations.asgi import RequestScope
from lyn.integrations.django import DjangoAdapter

SIGN_IN = '''
from lyn import Auth, OAuth, Response

def sign_in(email: str, password: str):
    user = Auth.attempt(email=email, password=password)
    return {"ok": True, "name": user["name"]} if user else {"ok": False}

def sign_out():
    Auth.logout()
    return True

@auth
def whoami():
    return Auth.user()

def Page():
    def submit():
        sign_in("a", "b")
        sign_out()
        whoami()
    return <button onClick={submit}>Sign in</button>

@route("/api/me")
@auth
def me():
    return Auth.user()

@route("/auth/{name}")
def start(name: str):
    return OAuth.redirect(name)

@route("/auth/{name}/callback")
def done(name: str, request):
    account = OAuth.callback(name, request)
    Auth.login({"id": account.id, "email": account.email, "unverified": account.unverified_email}, remember=3600)
    return Response.redirect("/")
'''


class AuthCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(Db.reset)
        self.addCleanup(Auth.reset)
        self.addCleanup(OAuth.reset)
        self.addCleanup(Cache.flush)
        self.addCleanup(setattr, Auth, "PASSWORD_ITERATIONS", Auth.PASSWORD_ITERATIONS)
        Auth.PASSWORD_ITERATIONS = 1_000
        Auth._dummy_hash = None
        Auth.set_secret("s" * 40)
        Db.connect(os.path.join(self.tmp.name, "app.sqlite"))
        Db.connection().execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, name TEXT, role TEXT, password TEXT)")
        Db.table("users").insert(
            {"email": "ada@x.io", "name": "Ada", "role": "member", "password": Auth.hash_password("right")}
        )
        pages = os.path.join(self.tmp.name, "ui", "pages")
        os.makedirs(pages)
        with open(os.path.join(pages, "index.lynpy"), "w", encoding="utf-8") as fh:
            fh.write(SIGN_IN)
        self.app = App(Project(Config(root=self.tmp.name)))
        self.http = AppTester(self.app)


class AttemptTest(AuthCase):
    def test_a_server_function_signs_the_browser_in_and_out(self) -> None:
        self.assertEqual(self.http.rpc("sign_in", ["ada@x.io", "wrong"]).json["result"], {"ok": False})
        self.http.rpc("whoami").assert_status(401)
        res = self.http.rpc("sign_in", ["ada@x.io", "right"])
        self.assertEqual(res.json["result"], {"ok": True, "name": "Ada"})
        self.assertEqual(res.header("cache-control"), "no-store")
        self.assertEqual(
            self.http.rpc("whoami").json["result"], {"id": 1, "email": "ada@x.io", "name": "Ada", "role": "member"}
        )
        old = dict(self.http._cookies)
        self.http.rpc("sign_out")
        self.assertNotIn("lyn_session", self.http._cookies)
        self.http._cookies = old  # a copy of the cookie kept by somebody else
        self.http.rpc("whoami").assert_status(401)

    def test_the_session_follows_the_account(self) -> None:
        self.http.rpc("sign_in", ["ada@x.io", "right"])
        Db.table("users").where("id", 1).update({"role": "admin"})
        self.assertEqual(self.http.rpc("whoami").json["result"]["role"], "admin")
        Db.table("users").where("id", 1).delete()
        self.http.rpc("whoami").assert_status(401)

    def test_the_cookie_is_protected(self) -> None:
        def cookie(scheme: str) -> str:
            body = json.dumps({"fn": "sign_in", "args": ["ada@x.io", "right"]})
            req = Request.build(
                method="POST", path="/_lyn/rpc", body=body, scheme=scheme,
                headers={"content-type": "application/json", "x-lyn-rpc": "1"},
            )
            return dict(self.app.handle(req).header_items())["set-cookie"]

        for part in ("lyn_session=", "HttpOnly", "SameSite=Lax", "Max-Age=1209600", "Secure"):
            self.assertIn(part, cookie("https"))
        self.assertNotIn("Secure", cookie("http"))

    def test_wrong_input_never_signs_in(self) -> None:
        with Auth.request_scope():
            for creds in (
                {"email": "ada@x.io"}, {"password": "right"}, {"email": "ada@x.io", "password": ""},
                {"email": ["ada@x.io"], "password": "right"}, {"email": None, "password": "right"},
                {"nope": 1, "password": "right"}, {"email": "ada@x.io", "password": ["right"]},
            ):
                self.assertIsNone(Auth.attempt(creds), creds)
            self.assertIsNone(Auth.user())
            self.assertEqual(Auth.take_response_cookies(), [])
        Db.table("users").insert({"email": "sso@x.io", "password": None})
        self.assertIsNone(Auth.attempt(email="sso@x.io", password="x"))

    def test_other_columns_narrow_the_account_and_old_hashes_are_replaced(self) -> None:
        self.assertIsNone(Auth.attempt(email="ada@x.io", role="admin", password="right"))
        old = Db.table("users").value("password")
        Auth.PASSWORD_ITERATIONS = 2_000
        self.assertEqual(Auth.attempt(email="ada@x.io", role="member", password="right")["name"], "Ada")
        new = Db.table("users").value("password")
        self.assertNotEqual(new, old)
        self.assertFalse(Auth.needs_rehash(new))
        self.assertTrue(Auth.verify_password("right", new))

    def test_an_unknown_account_hashes_the_password_too(self) -> None:
        seen = []
        real = Auth.verify_password
        self.addCleanup(setattr, Auth, "verify_password", real)
        Auth.verify_password = lambda pw, stored: seen.append(stored) or real(pw, stored)
        Auth.attempt(email="nobody@x.io", password="right")
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].startswith("pbkdf2$1000$"))

    def test_other_table_and_column_names(self) -> None:
        Db.connection().execute("CREATE TABLE members (uid INTEGER PRIMARY KEY, login TEXT, secret TEXT)")
        Db.table("members").insert({"uid": 9, "login": "bo", "secret": Auth.hash_password("pw")})
        Auth.configure(table="members", id_column="uid", password_column="secret", session_cookie="sid")
        with Auth.request_scope():
            self.assertEqual(Auth.attempt(login="bo", password="pw"), {"uid": 9, "login": "bo"})
            token = Auth.take_response_cookies()[0].split(";")[0].split("=", 1)
        self.assertEqual(token[0], "sid")
        req = Request.build(headers={"cookie": f"sid={token[1]}"})
        self.assertEqual(Auth.user_from_request(req), {"uid": 9, "login": "bo"})

    def test_without_a_users_table_it_says_so(self) -> None:
        Db.reset()
        with self.assertRaisesRegex(LynError, "connect Db"):
            Auth.attempt(email="a", password="b")

    def test_login_alone_still_holds_for_this_request_only(self) -> None:
        with Auth.request_scope():
            Auth.login({"id": 1})
            self.assertEqual(Auth.take_response_cookies(), [])
        with self.assertRaisesRegex(LynError, "while a request is handled"):
            Auth.login({"id": 1}, remember=60)

    def test_middleware_sees_the_signed_in_user(self) -> None:
        seen = []
        self.app.use(lambda req, nxt: (seen.append(Auth.user()), nxt(req))[1])
        self.http.rpc("sign_in", ["ada@x.io", "right"])
        self.http.rpc("whoami")
        self.assertEqual([u and u["name"] for u in seen], [None, "Ada"])

    def test_a_stranger_with_the_id_of_a_user_is_not_that_user(self) -> None:
        for user in ({"id": "1", "email": "x@evil.io"}, {"id": 1, "email": "x@evil.io"}, {"id": 1, "login": "x"}, {"id": "1"}):
            with self.subTest(user), Auth.request_scope():
                Auth.login(user, remember=60)
                token = Auth.take_response_cookies()[0].split(";")[0].split("=", 1)[1]
                back = Auth.user_from_request(Request.build(headers={"cookie": f"lyn_session={token}"}))
                self.assertEqual({k: back[k] for k in user}, user)
                self.assertNotIn("role", back)

    def test_logout_in_a_middleware_wins_over_the_cookie(self) -> None:
        self.http.rpc("sign_in", ["ada@x.io", "right"])
        self.app.use(lambda req, nxt: (Auth.logout(), nxt(req))[1])
        self.http.rpc("whoami").assert_status(401)


class TokenTest(AuthCase):
    def test_a_bearer_token_signs_an_api_client_in(self) -> None:
        self.http.get("/api/me").assert_status(401)
        token = Auth.issue_token({"id": 1, "password": "x"})
        self.http.with_header("Authorization", f"Bearer {token}")
        self.http.get("/api/me").assert_ok().assert_json_path("name", "Ada")
        self.assertTrue(Auth.revoke_token(token))
        self.http.get("/api/me").assert_status(401)

    def test_a_token_is_good_for_its_type_and_audience_only(self) -> None:
        reset = Auth.issue_token({"id": 1}, type="password-reset", ttl=60)
        self.assertEqual(Auth.verify_token(reset, type="password-reset")["id"], 1)
        self.assertIsNone(Auth.verify_token(reset))
        self.assertIsNone(Auth.decode_session(reset))
        self.assertIsNone(Auth.verify_token(Auth.encode_session({"id": 1})))
        api = Auth.issue_token({"id": 1}, audience="mobile")
        self.assertIsNone(Auth.verify_token(api))
        self.assertIsNone(Auth.verify_token(api, audience="web"))
        self.assertEqual(Auth.verify_token(api, audience="mobile")["id"], 1)
        self.assertIsNone(Auth.verify_token(api[:-1] + ("0" if api[-1] != "0" else "1"), audience="mobile"))

    def test_leeway(self) -> None:
        late = Auth.issue_token({"id": 1}, ttl=-5)
        self.assertIsNone(Auth.verify_token(late))
        self.assertIsNotNone(Auth.verify_token(late, leeway=30))
        self.assertIsNone(Auth.verify_token(Auth.issue_token({"id": 1}, ttl=-7200), leeway=10**9))


class HostFrameworkTest(AuthCase):
    """Auth.attempt() in a view of Flask, Django or FastAPI sets the cookie on that view's answer."""

    def test_wsgi(self) -> None:
        def host(environ: dict[str, Any], start_response: Any) -> list[bytes]:
            if environ["PATH_INFO"] == "/login":
                Auth.attempt(email="ada@x.io", password="right")
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [str((Auth.user() or {}).get("name")).encode()]

        wrapped = WsgiMiddleware(host, self.app)
        got: dict[str, Any] = {}

        def call(path: str, **extra: str) -> bytes:
            return b"".join(wrapped({"PATH_INFO": path, "REQUEST_METHOD": "GET", **extra}, lambda s, h, *a: got.update(h=h)))

        self.assertEqual(call("/login"), b"Ada")
        cookie = [v for k, v in got["h"] if k == "Set-Cookie"][0].split(";")[0]
        self.assertEqual(call("/home", HTTP_COOKIE=cookie), b"Ada")
        self.assertEqual(call("/home"), b"None")

    def test_asgi(self) -> None:
        sent: list[dict[str, Any]] = []

        async def host(scope: Any, receive: Any, send: Any) -> None:
            Auth.attempt(email="ada@x.io", password="right")
            await send({"type": "http.response.start", "status": 200, "headers": [(b"x-a", b"1")]})
            await send({"type": "http.response.body", "body": b""})

        async def send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        asyncio.run(RequestScope(host)({"type": "http", "path": "/", "headers": []}, None, send))
        self.assertTrue(sent[0]["headers"][1][1].startswith(b"lyn_session="))

    def test_django(self) -> None:
        class Reply(dict):
            def __init__(self, body: bytes = b"", status: int = 200) -> None:
                super().__init__()
                self.body, self.status, self.cookies = body, status, SimpleCookie()

        class DjangoRequest:
            method, body, scheme = "GET", b"", "http"

            def __init__(self, path: str, body: bytes = b"") -> None:
                self.path, self.META = path, {}
                if body:
                    self.method, self.body = "POST", body
                    self.META = {"CONTENT_TYPE": "application/json", "HTTP_X_LYN_RPC": "1"}

        def view(_req: Any) -> Reply:
            Auth.attempt(email="ada@x.io", password="right")
            return Reply(b"hi")

        mw = DjangoAdapter(self.app).middleware(view, response_factory=Reply)
        morsel = mw(DjangoRequest("/x")).cookies["lyn_session"]
        self.assertTrue(morsel["httponly"])
        body = json.dumps({"fn": "sign_in", "args": ["ada@x.io", "right"]}).encode()
        self.assertTrue(mw(DjangoRequest("/_lyn/rpc", body)).cookies["lyn_session"].value)


class OAuthTest(AuthCase):
    def setUp(self) -> None:
        super().setUp()
        for name in ("github", "google", "discord", "microsoft"):
            OAuth.provider(name, client_id="cid", client_secret="csec", redirect_uri=f"https://app.io/auth/{name}/callback")
        self.calls: list[tuple[str, str, dict[str, str], Any]] = []
        self.answers: dict[str, Any] = {}
        OAuth.http = self.fake

    def fake(self, method: str, url: str, headers: dict[str, str], body: Any) -> tuple[int, str]:
        self.calls.append((method, url, headers, body))
        if method == "POST":
            return 200, json.dumps({"access_token": "tok"})
        answer = self.answers.get(url, (404, ""))
        return answer if isinstance(answer, tuple) else (200, json.dumps(answer))

    def start(self, name: str) -> dict[str, str]:
        res = self.http.get(f"/auth/{name}").assert_status(302)
        return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(res.header("location")).query))

    def finish(self, name: str) -> Any:
        sent = self.start(name)
        res = self.http.get(f"/auth/{name}/callback?code=c1&state={sent['state']}").assert_status(302)
        self.assertEqual(res.header("location"), "/")
        return self.http.get("/api/me").assert_ok().json

    def test_the_whole_round_with_github(self) -> None:
        Db.table("users").delete()
        self.answers = {
            "https://api.github.com/user": {"id": 77, "login": "ada", "email": "public@x.io"},
            "https://api.github.com/user/emails": [
                {"email": "old@x.io", "verified": True, "primary": False},
                {"email": "ada@x.io", "verified": True, "primary": True},
            ],
        }
        sent = self.start("github")
        self.assertEqual(sent["code_challenge_method"], "S256")
        self.assertEqual(sent["redirect_uri"], "https://app.io/auth/github/callback")
        self.assertEqual(self.http.get("/api/me").status, 401)
        self.http.get(f"/auth/github/callback?code=c1&state={sent['state']}").assert_status(302)
        me = self.http.get("/api/me").assert_ok().json
        self.assertEqual((me["id"], me["email"]), ("77", "ada@x.io"))
        self.assertNotIn(OAuth.STATE_COOKIE, self.http._cookies)
        form = dict(urllib.parse.parse_qsl(self.calls[0][3]))
        self.assertEqual((form["code"], form["client_secret"]), ("c1", "csec"))
        self.assertTrue(form["code_verifier"])
        self.assertEqual(self.calls[1][2]["authorization"], "Bearer tok")

    def test_a_callback_this_browser_did_not_start_is_refused(self) -> None:
        sent = self.start("github")
        self.http.get("/auth/github/callback?code=c1&state=other").assert_status(400)
        sent = self.start("github")
        self.http.get(f"/auth/google/callback?code=c1&state={sent['state']}").assert_status(400)
        sent = self.start("github")
        self.http.clear_cookies()
        self.http.get(f"/auth/github/callback?code=c1&state={sent['state']}").assert_status(400)
        sent = self.start("github")
        self.http.get(f"/auth/github/callback?error=access_denied&state={sent['state']}").assert_status(400)
        self.assertEqual(self.calls, [])

    def test_only_a_verified_address_is_the_email(self) -> None:
        cases = {
            "google": ("https://openidconnect.googleapis.com/v1/userinfo", {"sub": "1", "email": "v@x.io", "email_verified": False}),
            "discord": ("https://discord.com/api/users/@me", {"id": "1", "email": "v@x.io", "verified": False}),
            "microsoft": ("https://graph.microsoft.com/oidc/userinfo", {"sub": "1", "email": "v@x.io"}),
            "github": ("https://api.github.com/user", {"id": 1, "login": "v", "email": "v@x.io"}),
        }
        for name, (url, raw) in cases.items():
            with self.subTest(name):
                self.answers = {url: raw}
                me = self.finish(name)
                self.assertEqual((me["email"], me["unverified"]), (None, "v@x.io"))
        self.answers = {cases["google"][0]: {"sub": "1", "email": "v@x.io", "email_verified": True}}
        self.assertEqual(self.finish("google")["email"], "v@x.io")

    def test_what_a_provider_answers_wrongly(self) -> None:
        """Each is a page that says what failed, and never signs anybody in."""
        self.assertEqual(OAuth.providers(), ["github", "google", "discord", "microsoft"])
        user = "https://api.github.com/user"
        for post, answer, said in (
            ((200, "{}"), {}, "no access token"), ((200, '["tok"]'), {}, "no access token"), ((200, '{"access_token": 5}'), {}, "no access token"),
            ((500, "down"), {}, "github.com answered HTTP 500"), ((302, ""), {}, "github.com answered HTTP 302"), ((200, "<html>"), {}, "didn't answer with JSON"),
            (OSError("no route"), {}, "github.com can't be reached"), ((200, '{"access_token": "tok"}'), {user: (401, "")}, "api.github.com answered HTTP 401"),
        ):  # fmt: skip
            def http(method: str, url: str, headers: dict[str, str], body: Any, post: Any = post) -> tuple[int, str]:
                if method != "POST":
                    return self.fake(method, url, headers, body)
                if isinstance(post, Exception):
                    raise post
                return post

            with self.subTest(said):
                OAuth.http = http
                self.answers = answer
                sent = self.start("github")
                self.assertIn(said, self.http.get(f"/auth/github/callback?code=c1&state={sent['state']}").assert_status(502).body)
                self.http.get("/api/me").assert_status(401)
        sent = self.start("github")
        self.assertIn("no authorization code", self.http.get(f"/auth/github/callback?state={sent['state']}").assert_status(400).body)
        OAuth.http = self.fake
        OAuth.provider("okta", issuer="https://id.corp", client_id="a", client_secret="b", redirect_uri="https://app.io/cb")
        self.answers = {"https://id.corp/.well-known/openid-configuration": {"issuer": "https://id.corp", "authorization_endpoint": "https://id.corp/a"}}
        self.assertIn("lacks an endpoint", self.http.get("/auth/okta").assert_status(502).body)

    def test_a_profile_without_an_id_is_nobody(self) -> None:
        """Two people without one would share an account."""
        google, github = "https://openidconnect.googleapis.com/v1/userinfo", "https://api.github.com/user"
        for raw in ({}, {"sub": None}, {"sub": ""}, {"sub": "  "}, {"sub": 0}, {"sub": ["7"]}, {"sub": {"a": 1}}, {"sub": True}, {"sub": 1.5}, [], "7", None):
            with self.subTest(raw):
                self.answers = {google: {**raw, "email": "v@x.io"} if isinstance(raw, dict) else raw}
                sent = self.start("google")
                self.http.get(f"/auth/google/callback?code=c1&state={sent['state']}").assert_status(502)
        for name, url, raw, uid in (("google", google, {"sub": "a b"}, "a b"), ("github", github, {"id": 7}, "7"), ("google", google, {"sub": "", "id": "x"}, "x")):
            self.answers = {url: raw}
            self.assertEqual(self.finish(name)["id"], uid)

    def test_an_openid_connect_issuer_is_discovered(self) -> None:
        OAuth.provider("okta", issuer="https://id.corp/", client_id="a", client_secret="b", redirect_uri="https://app.io/cb")
        well_known = "https://id.corp/.well-known/openid-configuration"
        doc = {
            "issuer": "https://id.corp", "authorization_endpoint": "https://id.corp/auth",
            "token_endpoint": "https://id.corp/token", "userinfo_endpoint": "https://id.corp/me",
        }
        self.answers = {well_known: {**doc, "issuer": "https://evil"}}
        self.http.get("/auth/okta").assert_status(502)
        self.answers = {well_known: doc, "https://id.corp/me": {"sub": "u1", "email": "a@b.c", "email_verified": True}}
        self.assertEqual(self.finish("okta")["id"], "u1")

    def test_setup_mistakes(self) -> None:
        with self.assertRaisesRegex(ValueError, "issuer"):
            OAuth.provider("mine", client_id="a", client_secret="b", redirect_uri="https://x")
        with self.assertRaisesRegex(ValueError, "client_id"):
            OAuth.provider("github", client_id="", client_secret="b", redirect_uri="https://x")
        self.http.get("/auth/nope").assert_status(404)


if __name__ == "__main__":
    unittest.main()
