"""What Studio and the console never show or link to: the password in an error's message, a value that goes to a column of
passwords, an address of another site. And roles that are saved whole or not at all."""

from __future__ import annotations

import json
import os
import time
import unittest
from typing import Any
from unittest.mock import patch
from urllib.parse import quote, urlencode

from devtools_base import DevtoolsCase, Studio, call, data, together
from lyn import _masking
from lyn import App, Auth, Cache, Db, LiveHub, Queue, Schedule
from lyn.admin_panel import AdminPanel
from lyn.auth import _request_permissions
from lyn.db import Connection
from lyn.admin import Admin
from lyn.env import Env
from lyn.errors import RpcError, ValidationError
from lyn.http.request import Request
from lyn.http.response import Response, is_external_url, shown_address, without_controls
from lyn.permissions import Permissions
from lyn.runtime.live_transports import RedisTransport
from lyn.studio import RequestProfiler
from lyn.ui.registry import RemoteRegistry

PASSWORD = "S3cr/et@1"
ADDRESS = f"redis://app:{PASSWORD}@cache.internal:6379/0"
SHOWN = "redis://••••••••@cache.internal:6379/0"


class TextsTest(DevtoolsCase):
    def test_what_is_hidden(self) -> None:
        for text, wanted in (
            (f"can't reach {ADDRESS}", f"can't reach {SHOWN}"),
            (f"{ADDRESS}\n{ADDRESS}", f"{SHOWN}\n{SHOWN}"),
            (f"('{ADDRESS}',)", f"('{SHOWN}',)"),
            ("mysql+pymysql://root@db/x", "mysql+pymysql://••••••••@db/x"),
            ("https://token@api.example/a?b=c@d", "https://••••••••@d"),  # (rather too much than half a password)
            ("host=db password=hunter2 user=app", "host=db password=•••••••• user=app"), ("PASSWORD = 'a b c', x", "PASSWORD = ••••••••, x"), ('Pwd="a;b";x', "Pwd=••••••••;x"),
            ("password='half", "password=••••••••"),
            # Without a scheme, as many clients are given it
            (f"dial app:{PASSWORD}@cache.internal: refused", "dial ••••••••@cache.internal: refused"), (f"(app:{PASSWORD}@cache.internal:6379/0)", "(••••••••@cache.internal:6379/0)"),
            ("dsn=app:S3cr@db/shop,next", "dsn=••••••••@db/shop,next"), ("for ':S3cr@cache'\tand `u:p@h`", "for '••••••••@cache'\tand `••••••••@h`"), ("jdbc:mysql://u:p@h", "jdbc:mysql://••••••••@h"),
            ('{"dsn":"app:S3cr@db","to":"x"}', '{"dsn":"••••••••@db","to":"x"}'), ('{"to":"ann@x.example"}', '{"to":"ann@x.example"}'), ('{"id":5,"to":"ann@x.example"}', '{"id":5,"to":"ann@x.example"}'),
            ("to: ann@x.example, npm:@scope/x, @1:2, 12:30 @ home, a:b", "to: ann@x.example, npm:@scope/x, @1:2, 12:30 @ home, a:b"),
            ("https://example.com/a", "https://example.com/a"), ("write to ann@example.com", "write to ann@example.com"), ("ann@example.com: see https://x.io", "ann@example.com: see https://x.io"),
            ('{"url":":S3cr@host"}', '{"url":"••••••••@host"}'), ('dsn=":s3cret@host"', 'dsn="••••••••@host"'), ("dsn=':s3cret@host'", "dsn='••••••••@host'"), ("{'to':'ann@x.example'}", "{'to':'ann@x.example'}"),
            ('{\\"to\\":\\"ann@x.example\\"}', '{\\"to\\":\\"ann@x.example\\"}'), ('":S3cr@host"', '"••••••••@host"'),
            ("no password given", "no password given"), ("", ""), ("a \ud800 b", "a \ufffd b"),
        ):  # fmt: skip
            with self.subTest(text):
                self.assertEqual(_masking.message(text), wanted)

    def test_long_words_take_no_time(self) -> None:
        began = time.monotonic()
        for odd in ("a:" * 32_000, "a-" * 32_000 + "@", '":"' * 21_000 + "@", "@" * 64_000, "://" * 21_000 + "@", "a:" * 32_000 + "@", "password=" * 7_000):
            _masking.message(odd)
        self.assertLess(time.monotonic() - began, 1)

    def test_settings_of_the_env_file(self) -> None:
        self.write(".env", "MAIL_PASSWORD=pa ss/wörd\nAPP_KEY=abc\nAPP_NAME=Mailer\nDEEP_TOKEN=pa ss/wörd and more\n")
        Env.load(os.path.join(self.root, ".env"))
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in ("MAIL_PASSWORD", "APP_KEY", "APP_NAME", "DEEP_TOKEN")])
        self.assertEqual(_masking.message("Mailer: login pa ss/wörd refused"), "Mailer: login •••••••• refused")
        self.assertEqual(_masking.message("token pa ss/wörd and more"), "token ••••••••")
        self.assertEqual(_masking.message("GET /?p=pa%20ss%2Fw%C3%B6rd"), "GET /?p=••••••••")
        self.assertEqual(_masking.message("abc"), "abc")  # (too short to be told from a word)

    def test_settings_that_are_no_secrets(self) -> None:
        """A folder is in the message of each error in one of its files, and `file` or `true` are words."""
        settings = {"PWD": "/somewhere/else", "SSH_AUTH_SOCK": "/tmp/agent.sock", "KEY_FOLDER": self.root, "SESSION_DRIVER": "file", "AUTH_ENABLED": "true", "AUTH_STORE": "database", "SESSION_LIFETIME": "3600", "APP_URL": "http://localhost:8080",
                    "HOOK_WEBHOOK": "T01/B02/x9", "DB_PASSWORD": "redis", "SLACK_URL": "https://hooks.example.com/T01/B07", "KEY_FILE": "/nowhere/at/all.pem"}  # fmt: skip
        self.write(".env", "\n".join(f"{k}={v}" for k, v in settings.items()))
        with patch.dict(os.environ):
            Env.load(os.path.join(self.root, ".env"))
            for name, value in settings.items():
                with self.subTest(name):
                    hidden = name in ("HOOK_WEBHOOK", "DB_PASSWORD", "SLACK_URL", "KEY_FILE")
                    self.assertEqual(_masking.message(f"it is {value}, yes"), "it is ••••••••, yes" if hidden else f"it is {value}, yes")

    def test_a_secret_that_a_folder_here_is_named_like(self) -> None:
        self.write(".env", "SESSION_KEY=storage\n")
        self.write("storage/x", "")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        with patch.dict(os.environ):
            Env.load(".env")
            self.assertEqual(_masking.message("the key is storage"), "the key is ••••••••")

    def test_names_of_secrets(self) -> None:
        for name in ("password", "user_password", "PWD", "apiKey", "api-key", "X-Session-Token", "cardNumber", "ssn", "userSsn", "SSN", "otp", "otp_codes", "loginOtp", "csrf_token", "cvc", "Authorization", "'$.token'"):
            self.assertTrue(_masking.is_secret_name(name), name)
        for name in ("className", "hotpink", "page", "accept", "note", "", "Karotpe", "assn"):
            self.assertFalse(_masking.is_secret_name(name), name)

    def test_headers(self) -> None:
        for name, value, wanted in (
            ("Cookie", "a=b", "••••••••"), ("x-api-key", "a", "••••••••"), ("X-Session-Token", "a", "••••••••"), ("accept", "text/html;q=0.9", "text/html;q=0.9"),
            ("Location", "/next?access_token=x&page=2#id_token=y", "/next?access_token=••••••••&page=2#id_token=••••••••"), ("location", "/a#access_token=x", "/a#access_token=••••••••"),
            ("Link", "</a?token=x>; rel=next, <redis://u:p@h/>", "</a?token=••••••••>; rel=next, <redis://••••••••@h/>"), ("Referer", "https://x.example/?api%5Fkey=x", "https://x.example/?api%5Fkey=••••••••"),
        ):  # fmt: skip
            with self.subTest(name, value=value):
                self.assertEqual(_masking.header(name, value), wanted)

    def test_an_address_in_an_address(self) -> None:
        all_of_it = "••••••••"
        for inner, shown in (
            ("/x?token=abc", "/x?token=••••••••"), ("%2Fx%3Ftoken%3Dabc", all_of_it), ("%252Fx%253Fa%253D1%2526token%253Dabc", all_of_it), ("/x?a=1%26token=abc", "/x?a=••••••••"),
            ("%2Fx%23access_token%3Dabc", all_of_it), ("%25252525252Fx", all_of_it), ("/a?b=%2Fc%3Fd%3D%252Fe%253Ftoken%253Dabc", "/a?b=••••••••"), ("/a?b=/c?d=/e?token=abc", "/a?b=••••••••"),
        ):  # fmt: skip
            with self.subTest(inner):
                self.assertEqual(_masking.fields(f"/login?next={inner}&b=2"), f"/login?next={shown}&b=2")
                self.assertEqual(_masking.header("Location", f"/login?next={inner}&b=2"), f"/login?next={shown}&b=2")
                self.assertEqual(_masking.message(f"No page at /login?next={inner}&b=2"), "No page at /login?next=••••••••&b=2")
        for inner in ("/x?page=2", "%2Fx%3Fpage%3D2", "100%25", "a%", "%2Ftoken%3Dabc", "/x?token=", "a=b"):
            with self.subTest(inner):
                self.assertEqual(_masking.fields(f"/login?next={inner}&b=2"), f"/login?next={inner}&b=2")
        self.assertEqual([_masking.field(v) for v in ("/reset?token=abc&a=1", "%2Fx%3Ftoken%3Dabc", "/list?q=x", "token=abc")], ["/reset?token=••••••••&a=1", "••••••••", "/list?q=x", "token=abc"])
        self.assertEqual(_masking.message("f() got token=1; f(token=2)"), "f() got token=1; f(token=2)")
        began = time.perf_counter()
        for text in ("?a=" * 20_000, "%25" * 60_000, "?" + "a" * 100_000, "&token=x" * 20_000, "?a=%2F" * 20_000):
            _masking.fields(text), _masking.field(text)
        self.assertLess(time.perf_counter() - began, 2)

    def test_an_address_in_what_the_profiler_keeps(self) -> None:
        profiler = RequestProfiler()
        reset = "/reset?token=S3cr3t-abc"
        form = {"next": reset, "back": quote(quote(reset, safe=""), safe=""), "page": "/list?q=x"}
        for body, kind in ((urlencode(form), "application/x-www-form-urlencoded"), (json.dumps({"a": [form]}), "application/json")):
            req = Request.build(method="POST", path=f"/login?{urlencode(form)}", headers={"content-type": kind, "referer": f"http://localhost/?{urlencode(form)}"}, body=body.encode())
            answers = (Response.json(form), Response.html(f"<a href='/login?{urlencode(form)}'>"), Response("", status=302, headers={"location": f"/login?{urlencode(form)}"}))
            for res in answers:
                queries = [{"sql": "INSERT INTO visits (address) VALUES (?), (?)", "bindings": [reset, "/list?q=x"]}]
                profiler.record_request(req, res, 1, queries=queries, error=f"No page at /login?{urlencode(form)}")
                entry = profiler.entries()[0]
                kept = json.dumps(entry, ensure_ascii=False)
                self.assertNotIn("S3cr3t", kept)
                self.assertEqual(entry["queries"][0]["bindings"], ["••••••••", "/list?q=x"])
                self.assertEqual(entry["params"]["query"], {"next": "/reset?token=••••••••", "back": "••••••••", "page": "/list?q=x"})
                self.assertIn("q%3Dx", entry["uri"])

    def test_lengths(self) -> None:
        self.assertEqual(_masking.message("x" * 1000), "x" * 1000)
        self.assertEqual(_masking.message("x" * 1001), "x" * 1000 + "…")
        self.assertEqual(_masking.message("x" * 990 + " " + ADDRESS), "x" * 990 + " redis://•" + "…")
        self.assertEqual(len(_masking.message("x " * 10_000_000)), 1001)
        for text, most, wanted in (("abc", 3, ("abc", False)), ("abcd", 3, ("abc…", True)), ("éé", 3, ("é…", True)), ("éé", 4, ("éé", False)), ("\ud800b", 4, ("\ufffdb", False)), ("", 0, ("", False))):
            self.assertEqual(_masking.start(text, most), wanted)

    def test_everywhere_studio_says_what_went_wrong(self) -> None:
        class Down:
            prefix = "lyn:"

            def __getattr__(self, name: str) -> Any:
                def fail(*args: Any, **kwargs: Any) -> Any:
                    raise ConnectionError(f"no answer from {ADDRESS}")

                return fail

        def job(payload: Any, job: Any) -> None:
            job.progress(5, f"asking {ADDRESS}")
            raise ConnectionError(f"no answer from {ADDRESS}")

        st = Studio(self.app(files={"ui/api/x.lynpy": f'@route("/x")\ndef x():\n    raise ValueError({ADDRESS!r})\n'}))
        Queue.define("mail", job, max_attempts=1)
        Queue.dispatch("mail")
        st.post("queue/work")
        queue = st.get("queue")
        self.assertEqual((queue["failed"][0]["error_message"], queue["progress"][0]["error"]), (f"no answer from {SHOWN}",) * 2)
        Queue.define("again", job, max_attempts=2)
        Queue.dispatch("again")
        st.post("queue/work", {"maxJobs": 1})
        self.assertEqual(st.get("queue")["jobs"][0]["lastError"], f"no answer from {SHOWN}")
        Cache.use(Down())
        LiveHub.use_transport(RedisTransport(Down()))
        Db.register(lambda: Down().open())
        self.assertEqual((st.get("cache")["error"], st.get("live")["error"]), (f"no answer from {SHOWN}",) * 2)
        call(st.app, "GET", "/x")
        answers = [st.ask("GET", action).body_string for action in ("queue", "cache", "live", "live/send", "overview", "db/tables", "db/connections", "db/rows?table=x", "migrations", "impersonation", "ui/catalog", "diagnostics", "schedules", "mail", "services", "profiler")]
        for action, body in (("live/send", {"channel": "a"}), ("cache/flush", {}), ("cache/forget", {"key": "a"}), ("db/query", {"sql": "SELECT 1"}), ("db/query", {"sql": f"SELECT '{ADDRESS}'"}), ("migrations/run", {}), ("impersonation/start", {"id": 1})):
            res = st.ask("POST", action, body)
            self.assertGreaterEqual(res.status, 400, action)
            answers.append(res.body_string)
        for text in answers:
            self.assertNotIn("S3cr", text)
            self.assertNotIn("et@1", text)


class BindingsTest(DevtoolsCase):
    PAGE = "from lyn import Db\n\n\ndef Index():\n    db = Db.connection()\n    db.execute({sql!r}, {params!r})\n    return <p>1</p>\n"

    def shown(self, sql: str, params: list[Any]) -> list[Any]:
        Db.connect(":memory:").execute("CREATE TABLE IF NOT EXISTS t (a, password, b)")
        st = Studio(self.app(files={"ui/pages/index.lynpy": self.PAGE.format(sql=sql, params=params)}))
        self.assertEqual(call(st.app, "GET", "/").status, 200)
        return next(q["bindings"] for q in st.get("profiler")["entries"][0]["queries"] if q["sql"] == sql)

    def test_secrets_in_statements_of_every_form(self) -> None:
        for sql, params, wanted in (
            ("UPDATE t SET a = ?, password = coalesce(?, password) WHERE b = ?", ["x", "hunter2", 5], ["x", "••••••••", 5]),
            ("INSERT INTO t VALUES (?, ?, ?)", ["ann", b"hunter2", 5], ["••••••••", "••••••••", 5]),  # which is which isn't said
            ("INSERT INTO t (a, password) SELECT ?, ?", ["ann", "hunter2"], ["ann", "••••••••"]),
            ("SELECT * FROM t WHERE COALESCE(password, '') = ? AND b = ?", ["hunter2", "shown"], ["••••••••", "shown"]),
            ("SELECT * FROM t WHERE (password, a) = (?, ?) AND b = ?", ["hunter2", "ann", "x"], ["••••••••", "••••••••", "x"]),
        ):
            with self.subTest(sql):
                self.assertEqual(self.shown(sql, params), wanted)

    def test_secrets_in_harmless_columns(self) -> None:
        """A password's hash is one wherever it goes; so is what the same request sent as a password."""
        stored = Auth.hash_password("x", iterations=1000)
        self.assertEqual(self.shown("UPDATE t SET a = ?, b = ?", [stored, b"abc"]), ["••••••••", "(3 bytes)"])
        profiler = Studio(self.app()).app._studio._profiler
        self.assertEqual(profiler._redact_query({"sql": "SELECT ?, ?, ?, ?", "bindings": ["hunter2", "x", 5, 123456]}, {"hunter2", "123456"})["bindings"], ["••••••••", "x", 5, "••••••••"])
        self.assertEqual(profiler._redact_query({"bindings": ["x"]}, set())["bindings"], ["••••••••"])
        self.assertEqual(profiler._redact_query({"sql": "SELECT '" + "x" * 200_000 + "', ?, ?", "bindings": ["x", 5]}, set())["bindings"], ["••••••••", 5])

    def test_one_that_was_read_otherwise_than_the_database_reads_it(self) -> None:
        profiler = Studio(self.app()).app._studio._profiler
        self.assertEqual(profiler._redact_query({"sql": "SELECT ? # it's", "bindings": ["x", 5]}, set())["bindings"], ["••••••••", 5])


class AddressesTest(DevtoolsCase):
    AWAY = ("//evil.example", "/\\evil.example", "\\\\evil.example", "\\/evil.example", "/\t/evil.example", "/\n/evil.example", "/\r/evil.example", "\t//evil.example", "\x01//evil.example", "\x1f/\\evil.example",
            "\0//evil.example", " //evil.example", "http:/evil.example", "http:evil.example", "HTTPS://evil.example", "\x02https://evil.example", "java\nscript:alert(1)", "data:text/html,x", "ht\ttp://evil.example")  # fmt: skip
    HERE = ("/next?a=1", "next", "?a=1", "#a", "", "/a//b", "/a b", "/a:b", "./a:b", "/http://evil.example", "/é")

    def test_redirects_stay_here(self) -> None:
        for address in self.AWAY:
            with self.subTest(address):
                self.assertTrue(is_external_url(address))
                with self.assertRaisesRegex(ValueError, "Refusing to redirect to an (external URL|address with a control character)"):
                    Response.redirect(address)
        for address in self.HERE:
            with self.subTest(address):
                self.assertFalse(is_external_url(address))
                self.assertNotRegex(Response.redirect(address).headers["location"], "[\r\n\0]")

    def test_an_answer_with_one(self) -> None:
        app = self.app(files={"ui/api/go.lynpy": "from lyn import Response, route\n\n\n@route('/go')\ndef go(to: str):\n    return Response.redirect(to)\n"})
        from urllib.parse import quote

        for address in self.AWAY:
            res = call(app, "GET", f"/go?to={quote(address, safe='')}")
            self.assertEqual((res.status, res.headers.get("location")), (500, None), address)
        res = call(app, "GET", "/go?to=%2Fa%0D%0AX-A%3A%201")
        self.assertEqual((res.status, "x-a" in res.headers, "location" in res.headers), (500, False, False))

    def test_what_a_page_may_link_to(self) -> None:
        for address in self.AWAY:
            if not address.startswith("HTTPS://"):
                self.assertIsNone(shown_address(address), address)
        for address in ("/_lyn/studio", "http://localhost:9/x", "HTTPS://acme.example"):
            self.assertEqual(shown_address(address), address)
        for address in (None, "", 5, "studio", "http:///x", "https://a b", "/a b", "/a\x7f", "/\u0085"):
            self.assertIsNone(shown_address(address), address)
        self.assertEqual(without_controls("/a\t\x00\x7f\x85é b"), "/a%09%00%7F%C2%85é b")

    def test_links_from_a_component_library(self) -> None:
        for url, kept in (("https://acme.example/a", True), ("http://acme.example", True), ("https:///x", False), ("https://.x", False), ("javascript:alert(1)", False), ("https://a\nb", False), ("/a", False), ("https://a/\x01", False)):
            self.assertEqual(RemoteRegistry.sanitize_http_url(url), url if kept else None, url)

    def test_the_consoles_own_addresses(self) -> None:
        project = self.app().project

        def prefix_of(given: str) -> str:
            return AdminPanel(project, prefix=given).prefix

        self.assertEqual(prefix_of("//evil.example"), "/evil.example")
        for prefix in ("/\\evil.example", "/a\nb", "/a b", "/\t/evil.example"):
            with self.assertRaisesRegex(ValueError, "must be a path of this site"):
                prefix_of(prefix)
        self.assertEqual((prefix_of("console/"), prefix_of("/")), ("/console", "/_lyn/admin"))
        for given, wanted in (("javascript:alert(1)", None), ("//evil.example", None), ("/_lyn/studio", "/_lyn/studio"), ("http://localhost:9/", "http://localhost:9/")):
            app = self.app()
            app.admin()
            app._admin.studio_url = given
            schema = data(call(app, "GET", "/_lyn/admin/api/schema", {"x-lyn-admin": "1"}))
            self.assertEqual(schema["studioUrl"], wanted, given)

    def test_what_the_consoles_schema_says_of_a_route(self) -> None:
        app = self.app(files={"ui/api/a.lynpy": (
            'from lyn import route, admin\n\n\n@route("/users/:id/{more}")\n@admin("Users", type="table")\ndef users(id: int, more: str):\n    return []\n\n\n'
            '@route("/all")\n@admin("Users", type="table")\ndef everybody():\n    return []\n\n\n'
            '@route("/none")\n@admin("Users", type="table", auto_load=False)\ndef nobody():\n    return []\n\n\n'
            '@route("/pay", method="POST")\n@admin("Users", type="form", auto_load=True)\ndef pay():\n    return {}\n'
        )})  # fmt: skip
        app.admin()
        items = {i["path"]: i for i in data(call(app, "GET", "/_lyn/admin/api/schema", {"x-lyn-admin": "1"}))["items"]}
        self.assertEqual({"/users/{id}/{more}", "/all", "/none", "/pay"}, set(items))
        self.assertEqual({k: v["autoLoad"] for k, v in items.items()}, {"/users/{id}/{more}": False, "/all": True, "/none": False, "/pay": False})


class ConsoleErrorsTest(DevtoolsCase):
    """What a driver says about its server is masked, whichever kind of error it comes in."""

    SAYS, MASKED = f"app:{PASSWORD}@cache.internal is down", "••••••••@cache.internal is down"

    def test_text_that_is_no_message(self) -> None:
        """In the JSON of a page a word with a colon and an @ is mostly something else: only addresses with a scheme count."""
        self.assertEqual(_masking.addresses("https://a:b@c.example npm:x/y@1.2"), "https://" + _masking.MASK + "@c.example npm:x/y@1.2")

    def test_errors_of_the_console(self) -> None:
        def raises(error: Exception) -> Any:
            def run() -> None:
                raise error

            return run

        kinds = {"invalid": (ValidationError({"x": [self.SAYS]}), 422), "refused": (RpcError(self.SAYS, 409), 409), "crash": (RuntimeError(self.SAYS), 500)}
        for name, (error, _status) in kinds.items():
            Admin.register(name, raises(error))
        app = self.app()

        def post(action: str, body: Any) -> tuple[int, Any]:
            res = call(app, "POST", f"/_lyn/admin/api/{action}", {"x-lyn-admin": "1", "origin": "http://localhost:8080", "sec-fetch-site": "same-origin"}, body)
            return res.status, json.loads(res.body_string)["error"]

        for name, (_error, status) in kinds.items():
            self.assertEqual(post("invoke", {"id": f"registered:{name}", "args": {}}), (status, ("x " if name == "invalid" else "") + self.MASKED), name)
        Db.connect(":memory:")
        Permissions.ensure_tables()
        Db.connection().execute(f"CREATE TRIGGER full BEFORE INSERT ON lyn_roles BEGIN SELECT RAISE(ABORT, '{self.SAYS}'); END")
        self.assertEqual(post("rbac/roles", {"name": "Staff"}), (500, self.MASKED))
        status, error = post("rbac/permissions", {"key": "a b:S3cr@host!"})
        self.assertEqual((status, "S3cr" in error), (422, False))

    def test_a_demo_that_can_not_be_had(self) -> None:
        with patch.object(RemoteRegistry, "preview", side_effect=OSError(self.SAYS)):
            res = Studio(self.app()).ask("GET", "ui/remote/demo?file=components/A/component/A.lynpy&demo=components/A/demo/Demo.lynpy")
        self.assertEqual((res.status, res.body_string), (500, f"The demo could not be shown: {self.MASKED}"))


class RolesTest(DevtoolsCase):
    """A change of roles or groups happens as a whole or not at all."""

    def setUp(self) -> None:
        super().setUp()
        self.users(("Root", "admin"), ("Mia", "member"))
        self.role = Permissions.create_role("Desk", permissions=["tickets.read", "tickets.write"])

    def state(self) -> str:
        return json.dumps([Permissions.list_roles(), Permissions.list_user_groups()], sort_keys=True)

    def test_one_that_breaks_off_leaves_nothing(self) -> None:
        group = Permissions.create_user_group("Night", role_ids=[self.role["id"]], member_ids=[1])
        before = self.state()
        execute = Connection.execute
        left = [0]

        def breaks(conn: Any, sql: str, params: Any = ()) -> Any:
            if sql.lstrip().upper().startswith(("INSERT", "DELETE", "UPDATE")):
                left[0] -= 1
                if left[0] < 0:
                    raise OSError("disk full")
            return execute(conn, sql, params)

        rid, gid = self.role["id"], group["id"]
        for name, change, writes in (
            ("create_role", lambda: Permissions.create_role("New", permissions=["a.b", "a.c"]), 3), ("update_role", lambda: Permissions.update_role(rid, name="Other", permissions=["x.y"]), 3),
            ("delete_role", lambda: Permissions.delete_role(rid), 3), ("create_user_group", lambda: Permissions.create_user_group("New", role_ids=[rid], member_ids=[2]), 3),
            ("update_user_group", lambda: Permissions.update_user_group(gid, name="Other", role_ids=[], member_ids=[2]), 3), ("delete_user_group", lambda: Permissions.delete_user_group(gid), 2),
            ("set_user_roles", lambda: Permissions.set_user_roles(2, [rid]), 2),
        ):  # fmt: skip
            for after in range(1, writes):
                left[0] = after
                with self.subTest(name, after=after), patch.object(Connection, "execute", breaks), patch.object(Connection, "insert", lambda c, sql, params=(): breaks(c, sql, params)), \
                        patch.object(Connection, "execute_rowcount", lambda c, sql, params=(): breaks(c, sql, params)), self.assertRaises(OSError):  # fmt: skip
                    change()
                self.assertEqual(self.state(), before, f"{name} after {after}")
        self.assertEqual(Permissions.roles_for_user({"id": 2}) if hasattr(Permissions, "roles_for_user") else [], [])

    def test_a_role_nobody_made(self) -> None:
        before = self.state()
        for change in (lambda: Permissions.create_user_group("New", role_ids=[self.role["id"], 999]), lambda: Permissions.set_user_roles(2, [999]), lambda: Permissions.set_role_permissions(999, ["a.b"])):
            with self.assertRaisesRegex(ValueError, "Role #999 not found."):
                change()
        self.assertEqual(self.state(), before)

    def test_a_group_nobody_made(self) -> None:
        before = self.state()
        for change in (lambda: Permissions.set_group_roles(9, [self.role["id"]]), lambda: Permissions.set_group_members(9, [1])):
            with self.assertRaisesRegex(ValueError, "User group #9 not found."):
                change()
        self.assertEqual(self.state(), before)

    def test_looking_makes_nothing(self) -> None:
        """An app may be shown the console without wanting its tables. The first change makes them."""
        Db.connect(":memory:")
        app = self.app()
        for action in ("rbac", "schema", "docs"):
            res = call(app, "GET", f"/_lyn/admin/api/{action}", {"x-lyn-admin": "1"})
            self.assertEqual(res.status, 200, action)
        shown = json.loads(call(app, "GET", "/_lyn/admin/api/rbac", {"x-lyn-admin": "1"}).body_string)
        self.assertEqual((shown["dbAvailable"], shown["roles"], shown["groups"], shown["users"]), (True, [], [], []))
        call(app, "GET", "/_lyn/admin/api/rbac/inspect?userId=1&check=a.b", {"x-lyn-admin": "1"})
        call(app, "GET", "/_lyn/admin")
        self.assertFalse(Permissions.allowed("a.b", {"id": 1, "role": "member"}))
        self.assertEqual(Db.connection().tables(), [])
        call(app, "POST", "/_lyn/admin/api/rbac/roles", {"x-lyn-admin": "1", "origin": "http://localhost:8080", "sec-fetch-site": "same-origin"}, {"name": "First"})
        self.assertEqual([r["name"] for r in Permissions.list_roles()], ["First"])

    def test_rows_of_an_older_version(self) -> None:
        """It stored any role and group id. They give nobody anything, also not when the id is taken later."""
        ghost = self.role["id"] + 1
        for table, row in (
            ("lyn_role_permissions", {"role_id": ghost, "permission_key": "*"}), ("lyn_user_roles", {"user_id": "2", "role_id": ghost}), ("lyn_user_group_members", {"group_id": 1, "user_id": "2"}),
            ("lyn_group_roles", {"group_id": 1, "role_id": self.role["id"]}), ("lyn_group_roles", {"group_id": 1, "role_id": ghost}),
        ):  # fmt: skip
            Db.table(table).insert(row)
        self.assertEqual((Permissions.effective_permissions({"id": 2}), Permissions.inspect_user(2)["roles"]), ([], []))
        self.assertEqual(Permissions.list_roles()[0]["groupIds"], [])
        group = Permissions.create_user_group("Ops")
        self.assertEqual((group["id"], group["roleIds"], group["memberIds"]), (1, [], []))
        Db.table("lyn_group_roles").insert({"group_id": 1, "role_id": ghost})
        self.assertEqual(Permissions.get_user_group(1)["roleIds"], [])
        role = Permissions.create_role("New")
        self.assertEqual((role["id"], role["permissions"], role["groupIds"], Permissions.effective_permissions({"id": 2})), (ghost, [], [], []))

    def test_a_group_and_its_roles_as_listed(self) -> None:
        group = Permissions.create_user_group("Desk", role_ids=[self.role["id"]], member_ids=[2])
        role = Permissions.list_roles()[0]
        self.assertEqual((role["groupIds"], group["effectivePermissions"]), ([group["id"]], role["permissions"]))
        self.assertEqual(group["roles"], [{k: role[k] for k in ("id", "slug", "name", "permissionCount")}])
        self.assertIn("tickets.read", role["permissions"])

    def test_a_change_counts_in_the_same_request(self) -> None:
        """What a user may do is asked once per request, until a change."""
        mia = {"id": 2}
        token = _request_permissions.set({})
        self.addCleanup(_request_permissions.reset, token)
        self.assertFalse(Permissions.allowed("tickets.read", mia))
        Permissions.set_user_roles(2, [self.role["id"]])
        self.assertTrue(Permissions.allowed("tickets.read", mia))
        Permissions.set_role_permissions(self.role["id"], [])
        self.assertFalse(Permissions.allowed("tickets.read", mia))

    def test_two_saves_at_once(self) -> None:
        def save(keys: list[str]) -> Any:
            return Permissions.update_role(self.role["id"], name="Desk", permissions=keys)

        a, b = [f"a.p{n}" for n in range(20)], [f"b.p{n}" for n in range(20)]
        out = together(*[lambda keys=keys: save(keys) for keys in (a, b) * 3])
        self.assertFalse([o for o in out if isinstance(o, Exception)], out)
        self.assertIn(sorted(Permissions.get_role(self.role["id"])["permissions"]), (sorted(a), sorted(b)))


if __name__ == "__main__":
    unittest.main()
