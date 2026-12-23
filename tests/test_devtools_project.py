"""lyn.json with mistakes in it, `lynpy new` and the other commands in awkward places, and files from Windows."""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import shlex
import shutil
import socket
import subprocess
import sys
import unittest
from typing import Any

from devtools_base import DevtoolsCase, Studio, call
from test_devtools_studio import StudioCase
from lyn import App, Config, Db, Project
from lyn import config as config_module
from lyn.cli import Cli
from lyn.config import ConfigError
from lyn.scaffold import PRESETS

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class LynJsonTest(DevtoolsCase):
    DEFAULTS = {
        "name": None, "sources": ["ui"], "pages_dir": "ui/pages", "components_dir": None, "public_dir": "public", "bootstrap": None, "database": None,
        "migrations_dir": "database/migrations", "cache_dir": ".lyn-cache", "port": 8080, "studio_hosts": [], "max_json_bytes": 1024 * 1024, "hsts": None,
        "trusted_proxies": [], "rpc_origins": [], "middleware": [], "studio": None, "debug": None, "rpc_path": "/_lyn/rpc",
    }  # fmt: skip

    def setUp(self) -> None:
        super().setUp()
        config_module._reported.clear()

    def load(self, content: Any) -> tuple[Config, list[str]]:
        """The Config, and what was logged while it was read."""
        self.write("lyn.json", content if isinstance(content, (str, bytes)) else json.dumps(content))
        log = logging.getLogger("lyn.config")
        log.setLevel(logging.WARNING)
        with self.assertLogs("lyn.config", "WARNING") as seen:
            log.warning("start")
            cfg = Config.load_file(self.root)
        return cfg, [r.getMessage() for r in seen.records][1:]

    def test_each_wrong_value_is_named_and_the_rest_counts(self) -> None:
        wrong = {
            "name": 5, "pages": 7, "components": ["x"], "public": {}, "database": 3.5, "migrations": ["m"], "cache": 1, "port": "80a",
            "studio_hosts": "a.example", "max_json_bytes": -1, "hsts": 5, "trusted_proxies": [1], "rpc_origins": {"a": 1}, "studio": "yes", "debug": [1], "rpc_path": 9,
        }  # fmt: skip
        attributes = {key: attribute for key, (attribute, _) in config_module._KEYS.items()}
        for key, value in wrong.items():
            with self.subTest(key):
                config_module._reported.clear()
                other = {"max_live_streams": 7} if key != "name" else {"port": 9001}
                cfg, said = self.load({key: value, **other})
                self.assertEqual(getattr(cfg, attributes[key]), self.DEFAULTS[attributes[key]])
                self.assertEqual((len(said), len(cfg.problems)), (1, 1), said)
                self.assertIn(f'"{key}" must be ', said[0])
                self.assertIn(os.path.join(self.root, "lyn.json"), said[0])
                self.assertEqual((cfg.max_live_streams, cfg.port), (7, 8080) if key != "name" else (200, 9001))
        cfg, said = self.load({**wrong, "navigation": "mpa"})
        self.assertEqual((len(cfg.problems), cfg.navigation), (len(wrong), "mpa"))

    def test_values_that_stand_for_the_default_or_are_read_leniently(self) -> None:
        for unset in (None, False, ""):
            keys = [k for k in config_module._KEYS if k not in config_module._NEEDED and (unset is None or k not in ("pages", "studio", "debug", "hsts", "extension"))]
            cfg, said = self.load(dict.fromkeys(keys, unset))
            self.assertEqual(({a: getattr(cfg, a) for a in self.DEFAULTS}, said), (self.DEFAULTS, []), unset)
        cfg, said = self.load({"name": "  Shop ", "studio": "", "port": "9001", "bootstrap": " app/x.py ", "security_headers": {"X-Frame-Options": False, "x-a": 0, "x-b": ""}})
        self.assertEqual((cfg.name, cfg.port, cfg.bootstrap, said), ("Shop", 9001, "app/x.py", []))
        self.assertEqual([cfg.security_headers[k] for k in ("x-frame-options", "x-a", "x-b")], [None, "0", None])
        self.assertIn(f'not "{"9" * 59}...', self.load({"max_json_bytes": "9" * 5000})[1][0])  # (int() refuses that many digits)
        self.assertIn('not "a value that is told whole".', self.load({"port": "a value that is told whole"})[1][0])

    def test_the_folders_of_the_sources(self) -> None:
        root = os.path.abspath(self.root)
        for components, more in (("ui/components", []), ("ui", []), ("ui2", ["ui2"]), ("parts", ["parts"])):
            cfg, _ = self.load({"sources": ["ui"], "components": components})
            self.assertEqual([os.path.relpath(p, root) for p in cfg.source_paths], ["ui", *more])

    def test_an_app_never_runs_without_its_code_or_its_rules(self) -> None:
        """The default of these keys would be: no bootstrap, no middleware. Then nobody asks who a visitor is."""
        rules = {"app/bootstrap.py": "def refuse(req, nxt):\n    from lyn.http.response import Response\n    return Response.text('no', status=403)\n\n\napp.use(refuse)\n"}
        app = self.app({"bootstrap": "app/bootstrap.py"}, files=rules)
        self.assertEqual(call(app, "GET", "/").status, 403)
        for key, values, said in (
            ("bootstrap", (True, False, 0, ["app/bootstrap.py"], {"file": "app/bootstrap.py"}, "a\0b"), "text"),
            ("middleware", ("auth", 5, {"a": 1}, [["auth"]], [None], False), "a list of names"),
            ("sources", ("ui", 5, "", [""], [None], ["ui", 5], False), "a list of folders"),
        ):
            for value in values:
                with self.subTest(key, value=value):
                    self.write("lyn.json", json.dumps({key: value}))
                    with self.assertRaisesRegex(ConfigError, f'lyn.json: "{key}" must be {said}'):
                        Config.load_file(self.root)
        for name in ("app/boot.py", "app", ""):
            with self.subTest(name):
                self.write("lyn.json", json.dumps({"bootstrap": name or "app/none.py"}))
                with self.assertRaisesRegex(ConfigError, "The bootstrap file .* doesn't exist"):
                    App.from_config(self.root)
        self.write("lyn.json", '{"bootstrap": null, "middleware": null, "sources": null}')
        self.assertEqual(call(App.from_config(self.root), "GET", "/nope").status, 404)

    def test_a_bootstrap_file_that_goes_away(self) -> None:
        app = self.app({"bootstrap": "app/bootstrap.py"}, files={"app/bootstrap.py": "X = 1\n"})
        path = os.path.join(self.root, "app/bootstrap.py")
        self.assertEqual(call(app, "GET", "/nope").status, 404)
        os.rename(path, path + "x")
        for _ in range(2):
            res = call(app, "GET", "/nope")
            self.assertEqual((res.status, "The bootstrap file" in res.body_string), (500, True))
        os.rename(path + "x", path)
        self.assertEqual(call(app, "GET", "/nope").status, 404)

    def test_the_checks_fail_until_the_file_is_right(self) -> None:
        self.write("ui/pages/index.lynpy", "def Index():\n    return <p>hi</p>\n")
        for content, said in (('{"port": "80a"}', '"port" must be a port number'), ('{"nmae": "x"}', 'Lyn has no key "nmae". Did you mean "name"?'), ('{"bootstrap": "none.py"}', "none.py doesn't exist"), ('{"middleware": "auth"}', '"middleware" must be')):
            self.write("lyn.json", content)
            for command in ("check", "cache", "build"):
                with self.subTest(content, command=command):
                    out, err = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        self.assertEqual(Cli.run([command, self.root]), 1)
                    self.assertEqual(err.getvalue().count(said), 1, err.getvalue())
                    self.assertFalse(os.path.exists(os.path.join(self.root, ".lyn-cache", "compiled")))
        self.write("ui/pages/bad.lynpy", "def Bad(:\n")
        self.write("lyn.json", '{\n"port": 0}')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(Cli.run(["check", "--format=json", self.root]), 1)
        errors = json.loads(out.getvalue())["errors"]
        self.assertEqual([os.path.basename(e["file"]) for e in errors], ["lyn.json", "bad.lynpy"])
        self.assertTrue(errors[0]["message"].startswith('"port" must be a port number (1 to 65535), not 0.'))
        os.unlink(os.path.join(self.root, "ui/pages/bad.lynpy"))
        self.write("lyn.json", '{"port": 9001}')
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual([Cli.run([c, self.root]) for c in ("check", "cache", "build")], [0, 0, 0])

    def test_a_mistake_is_told_once(self) -> None:
        self.assertEqual(len(self.load({"port": "x"})[1]), 1)
        cfg, said = self.load({"port": "x"})
        self.assertEqual((said, len(cfg.problems)), ([], 1))

    def test_numbers_flags_and_lists(self) -> None:
        for value, port in ((9001, 9001), ("9001", 9001), (65535, 65535), (9001.0, 9001), (0, 8080), (65536, 8080), (-1, 8080), (True, 8080), (80.5, 8080), ("９", 8080), (2**70, 8080), (None, 8080), ("", 8080)):
            with self.subTest(value):
                self.assertEqual(self.load({"port": value})[0].port, port)
        self.assertEqual(self.load('{"max_body_bytes": 1e6}')[0].max_body_bytes, 1_000_000)
        for value, on in ((True, True), (False, False), (1, True), (0, False), ("no", None), (2, None)):
            self.assertIs(self.load({"studio": value})[0].studio, on)
        self.assertEqual(self.load({"sources": {"ui": "App"}})[0].sources, ["ui"])  # an early format
        cfg, said = self.load({"hsts": None, "studio_hosts": None, "database": "", "pages": False})
        self.assertEqual((said, cfg.hsts, cfg.pages_path), ([], None, None))

    def test_security_headers_and_navigation(self) -> None:
        cfg, said = self.load({"security_headers": {"X-Frame-Options": "DENY", "referrer-policy": None, "x-xss-protection": 0, "X-B": 5, "x-a": True}, "navigation": "ajax"})
        self.assertEqual((cfg.security_headers["x-frame-options"], cfg.security_headers["referrer-policy"], "x-a" in cfg.security_headers), ("DENY", None, False))
        self.assertEqual((cfg.security_headers["x-xss-protection"], cfg.security_headers["x-b"]), ("0", "5"))  # (a number is what the header says)
        self.assertEqual([m.split('"')[1] for m in said], ["security_headers.x-a", "navigation"])
        self.assertEqual(len(self.load({"security_headers": ["x"]})[1]), 1)

    def test_what_is_not_a_configuration_at_all(self) -> None:
        for content, said in (("", "line 1"), ('{"sources": [}', "line 1, column 14"), ("[]", "must hold a JSON object"), ("5", "JSON object"), ('"x"', "JSON object"), ("null", "JSON object"),
                              ("{'a': 1}", "isn't valid JSON"), ("[" * 200_000, "nested too deep|isn't valid JSON"), ('{"a": 1}\n// comment', "line 2")):  # fmt: skip
            with self.subTest(content[:20]):
                self.write("lyn.json", content)
                with self.assertRaisesRegex(ConfigError, said):
                    Config.load_file(self.root)
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(Cli.run(["check", self.root]), 1)
                self.assertRegex(err.getvalue(), r"^Error: .*lyn\.json")

    def test_unknown_keys_a_byte_order_mark_and_no_file(self) -> None:
        cfg, said = self.load({"$schema": "y", "src": 5, "description": "z", "version": "1", "ports": 1, "x": 2, "port": 9001})
        self.assertEqual((said, cfg.port), ([], 9001))
        for key, meant in (("nmae", "name"), ("bootstarp", "bootstrap"), ("middlewares", "middleware"), ("security-headers", "security_headers"), ("Studio_hosts", "studio_hosts")):
            cfg, said = self.load({key: "x"})
            self.assertEqual(said, [f'{os.path.join(self.root, "lyn.json")}: Lyn has no key "{key}". Did you mean "{meant}"?'])
        cfg, said = self.load(b"\xef\xbb\xbf" + b'{\r\n  "name": "Caf\xc3\xa9 \xf0\x9f\x98\x80 </script>",\r\n  "port": 9002\r\n}\r\n')
        self.assertEqual((said, cfg.name, cfg.port), ([], "Café \U0001f600 </script>", 9002))
        os.unlink(os.path.join(self.root, "lyn.json"))
        self.assertEqual(Config.load_file(self.root).sources, ["ui"])

    def test_the_name_in_the_pages(self) -> None:
        app = self.app({"name": 'A "b" </script><b>\u2028 é'})
        page = call(app, "GET", "/_lyn/admin").body_string
        self.assertNotIn("</script><b>", page)
        self.assertIn("A &quot;b&quot; &lt;/script&gt;&lt;b&gt;", page)


class NewTest(DevtoolsCase):
    def lynpy(self, *args: str, code: int = 0) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            got = Cli.run(list(args))
        self.assertEqual(got, code, out.getvalue())
        return out.getvalue()

    def test_in_a_folder_with_spaces_and_accents(self) -> None:
        for preset in PRESETS:
            Db.reset()
            root = os.path.join(self.root, f"my {preset} é's app")
            said = self.lynpy("new", root, f"--preset={preset}")
            self.assertEqual(shlex.split(said.split("Run: ")[1]), ["lynpy", "serve", root])  # to copy into a shell
            self.assertIn("No problems", self.lynpy("check", root))
            self.lynpy("migrate", root)
            app = App.from_config(root, hot=True)
            self.assertIn(call(app, "GET", "/").status, (200, 302, 404) if preset == "api" else (200,))
            self.assertEqual(call(app, "GET", "/_lyn/studio").status, 200)
            with open(os.path.join(root, "lyn.json"), encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["name"], f"My {preset.capitalize()} É S App")

    def test_into_a_folder_with_files(self) -> None:
        self.write("README.md", "mine")
        self.write("lyn.json", '{"name": "Mine"}')
        self.write("ui/pages/index.lynpy", "def Index():\n    return <p>mine</p>\n")
        said = self.lynpy("new", self.root)
        self.assertEqual(said.count("Kept existing"), 2)
        for rel, text in (("README.md", "mine"), ("lyn.json", '{"name": "Mine"}'), ("ui/pages/index.lynpy", "def Index():\n    return <p>mine</p>\n")):
            with open(os.path.join(self.root, rel), encoding="utf-8") as fh:
                self.assertEqual(fh.read(), text)
        self.assertIn("No problems", self.lynpy("check", self.root))
        self.assertEqual(self.lynpy("new", self.root).count("Kept existing"), len(self.files()) - 1)  # (all but README.md)

    def files(self) -> list[str]:
        return [f for folder, dirs, names in os.walk(self.root) for f in names if ".lyn-cache" not in folder and "__pycache__" not in folder]

    def test_where_it_cannot_be(self) -> None:
        path = self.write("file", "x")
        self.assertIn("Can't write", self.lynpy("new", path, code=1))
        self.assertIn("Can't write", self.lynpy("new", os.path.join(path, "x"), code=1))
        self.assertIn("Usage", self.lynpy("new", code=1))
        self.assertIn("Usage", self.lynpy("new", "a", "b", code=1))
        self.assertIn("There is no folder", self.lynpy("serve", os.path.join(self.root, "none"), code=1))
        self.assertIn("There is no folder", self.lynpy("check", os.path.join(self.root, "none"), code=1))
        if os.name != "nt" and os.getuid() != 0:
            os.chmod(self.root, 0o500)
            self.addCleanup(os.chmod, self.root, 0o700)
            self.assertIn("Permission denied", self.lynpy("new", os.path.join(self.root, "app"), code=1))

    def test_a_port_that_is_taken(self) -> None:
        self.app({"name": "x"})
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            port = taken.getsockname()[1]
            said = self.lynpy("serve", self.root, f"--port={port}", code=1)
            self.assertIn(f"Can't listen on 127.0.0.1:{port}", said)
            self.write("lyn.json", json.dumps({"port": port}))
            self.assertIn(f"127.0.0.1:{port}", self.lynpy("serve", self.root, code=1))
        self.assertIn("at most 65535", self.lynpy("serve", self.root, "--port=65536", code=1))

    def test_generated_files_and_their_folders(self) -> None:
        self.app({"sources": ["ui"], "pages": "ui/pages", "components": "ui/components", "migrations": "database/migrations", "database": "database/app.sqlite"})
        self.lynpy("make:page", "Admin/ReportList", self.root)
        self.lynpy("make:component", "status_badge", self.root)
        self.lynpy("make:model", "BlogPost", self.root)
        self.lynpy("make:migration", "Create Blog-Posts", self.root)
        made = {os.path.relpath(os.path.join(folder, f), self.root).replace(os.sep, "/") for folder, _, names in os.walk(self.root) for f in names}
        self.assertLessEqual({"ui/pages/Admin/report_list.lynpy", "ui/components/StatusBadge.lynpy", "app/models/blog_post.py"}, made)
        self.assertEqual(len([m for m in made if m.startswith("database/migrations/") and m.endswith("_create_blog_posts.py")]), 1)
        self.assertEqual([d for d in os.listdir(self.root) if d != d.lower()], [])
        self.lynpy("migrate", self.root)
        self.assertIn("No problems", self.lynpy("check", self.root))

    def test_a_project_nobody_can_write_in(self) -> None:
        if os.name == "nt" or os.getuid() == 0:
            self.skipTest("needs a user who isn't root")
        root = os.path.join(self.root, "app")
        self.lynpy("new", root)
        folders = [folder for folder, _, _ in os.walk(root)]
        self.addCleanup(lambda: [os.chmod(f, 0o700) for f in folders])
        for folder in folders:
            os.chmod(folder, 0o500)
        app = App(Project(Config.load_file(root))).hot()
        self.assertEqual(call(app, "GET", "/").status, 200)
        st = Studio(app)
        for action in ("overview", "routes", "diagnostics", "ui/catalog", "cache", "queue", "profiler"):
            self.assertEqual(st.ask("GET", action).status, 200, action)
        self.assertEqual(st.ask("GET", "db/tables").status, 500)  # its database can't be made, and the page says why
        status, out = st.post("ui/add", {"name": "Pagination"})
        self.assertEqual((status, "Permission denied" in out["error"]), (500, True))

    def test_the_command_itself(self) -> None:
        """A mistake is a line on the error output, never a traceback."""
        self.write("lyn.json", "{")
        env = {**os.environ, "PYTHONPATH": REPO}
        out = subprocess.run([sys.executable, "-c", "from lyn.cli import main; main()", "serve", self.root], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual((out.returncode, out.stdout, "Traceback" in out.stderr), (1, "", False))
        self.assertIn("isn't valid JSON", out.stderr)


class ExamplesTest(DevtoolsCase):
    def test_each_bootstrap_file_runs_once(self) -> None:
        """A page that imports the bootstrap file as a module would run it a second time (and seed and connect twice)."""
        for name in ("coop", "roster", "site", "taskboard"):
            with self.subTest(name):
                root = os.path.join(self.root, name)
                shutil.copytree(os.path.join(REPO, "examples", name), root, ignore=shutil.ignore_patterns("*.sqlite*", "__pycache__", ".lyn-cache"))
                path = os.path.join(root, json.loads(open(os.path.join(root, "lyn.json"), encoding="utf-8").read())["bootstrap"])
                with open(path, "a", encoding="utf-8") as fh:
                    fh.write("\n\nprint('bootstrap ran')\n")
                code = (
                    "import sys\nfrom lyn import App\nfrom lyn.http.request import Request\n"
                    f"app = App.from_config({root!r}, hot=True)\n"
                    "print('status', app.handle(Request.build(path='/', headers={'host': 'localhost'}, remote_ip='127.0.0.1')).status)\n"
                    "print('problems', len(app.project.check()))\n"
                )
                env = {k: v for k, v in os.environ.items() if not k.startswith("LYN_")}
                out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, cwd=root, env={**env, "PYTHONPATH": REPO})
                self.assertEqual((out.stdout.count("bootstrap ran"), "status 200" in out.stdout, "problems 0" in out.stdout), (1, True, True), out.stdout + out.stderr)


class WindowsFilesTest(StudioCase):
    """An app checked out with CRLF line endings."""

    def test_every_kind_of_file(self) -> None:
        files = {
            "lyn.json": '{\n  "name": "Shop",\n  "sources": ["ui"],\n  "bootstrap": "app/bootstrap.py",\n  "database": "app.sqlite"\n}\n',
            ".env": "# comment\nAPP_KEY=" + "k" * 40 + "\nGREETING=\"hi\"\n",
            "app/bootstrap.py": "from words import WORD\n\nfrom lyn import Env\n\nEnv.load('%s')\nassert WORD == 'ok'\n" % os.path.join(self.root, ".env").replace(os.sep, "/"),
            "app/words.py": "WORD = 'ok'\n",
            "ui/pages/index.lynpy": 'from lyn import Db, Env\n\nTEXT = """a\nb"""\n\n\ndef Index():\n    n = state(0)\n\n    def go(e):\n        n = n + 1\n\n    return (\n        <main onClick={go}>\n            {Env.get("GREETING")} {len(TEXT)} {Db.table("notes").count()}\n        </main>\n    )\n',
            "database/migrations/001_notes.sql": "CREATE TABLE notes (id INTEGER PRIMARY KEY);\nINSERT INTO notes VALUES (1);\n-- down\nDROP TABLE notes;\n",
        }
        for rel, text in files.items():
            self.write(rel, text.replace("\n", "\r\n"))
        for key in ("GREETING", "APP_KEY"):
            self.addCleanup(os.environ.pop, key, None)
        st = Studio(App.from_config(self.root, hot=True))
        self.assertEqual(st.post("migrations/run")[1].get("applied"), ["001_notes"])
        res = call(st.app, "GET", "/")
        self.assertEqual(res.status, 200, res.body_string)
        self.assertRegex(res.body_string, r">\s*hi 3 1\s*<")
        self.assertEqual(st.get("diagnostics")["problems"], [])
        self.assertEqual({r["key"]: r["value"] for r in st.get("overview")["env"] if r["fromFile"]}["GREETING"], "hi")
        bundle = st.post("ui/export", {"file": "ui/pages/index.lynpy"})[1]["bundle"]
        self.assertEqual(bundle["components"], ["Index"])


if __name__ == "__main__":
    unittest.main()
