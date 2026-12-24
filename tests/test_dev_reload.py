"""What the dev server takes up without a restart: edited Python modules of the app, the bootstrap file and lyn.json."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import time
import unittest
import unittest.mock

from devtools_base import DevtoolsCase, Studio, call, data
from lyn import App, Events, Schedule

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = "from {0} import {1}\n\n\ndef Index():\n    return <p>[{{{1}}}]</p>\n"


class ReloadTest(DevtoolsCase):
    def setUp(self) -> None:
        super().setUp()
        path, modules = list(sys.path), dict(sys.modules)
        self.clock = time.time() + 5

        def back() -> None:
            sys.path[:] = path
            for name in sys.modules.keys() - modules.keys():
                if str(getattr(sys.modules[name], "__file__", "")).startswith(self.root):
                    del sys.modules[name]
            importlib.invalidate_caches()

        self.addCleanup(back)

    def edit(self, rel: str, text: str) -> None:
        self.write(rel, text)
        self.clock += 5
        os.utime(os.path.join(self.root, rel), (self.clock, self.clock))

    def page(self, app: App, path: str = "/") -> str:
        res = call(app, "GET", path)
        self.assertEqual(res.status, 200, res.body_string)
        return res.body_string.partition("[")[2].partition("]")[0]

    def test_a_module_and_what_uses_it(self) -> None:
        app = self.app({"bootstrap": "app/bootstrap.py"}, files={
            "app/bootstrap.py": "import prices\n\nSEEN = prices.LABEL\n", "app/prices.py": "from money import SIGN\n\nLABEL = SIGN + '5'\n", "app/money.py": "SIGN = '$'\n",
            "ui/pages/index.lynpy": PAGE.format("prices", "LABEL"), "ui/pages/other.lynpy": "from random import random\n\nONCE = random()\n\n\ndef Other():\n    return <p>[{ONCE}]</p>\n",
        })  # fmt: skip
        self.assertEqual(self.page(app), "$5")
        once = self.page(app, "/other")
        self.edit("app/money.py", "SIGN = '€'\n")  # not imported by the page: by what it imports
        self.assertEqual(self.page(app), "€5")
        self.edit("app/prices.py", "from money import SIGN\n\nLABEL = SIGN + '6'\n")
        self.assertEqual(self.page(app), "€6")
        self.assertEqual(self.page(app, "/other"), once)  # it uses none of them: its file didn't load again

    def test_an_edit_within_the_same_second_and_of_the_same_length(self) -> None:
        """Python would take the .pyc it wrote for the first one."""
        app = self.app({"bootstrap": "app/bootstrap.py"}, files={"app/bootstrap.py": "", "app/prices.py": "LABEL = 'a'\n", "ui/pages/index.lynpy": PAGE.format("prices", "LABEL")})
        path = os.path.join(self.root, "app/prices.py")
        with unittest.mock.patch.object(sys, "dont_write_bytecode", False):
            for at, letter in enumerate("bcd"):
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(f"LABEL = '{letter}'\n")
                os.utime(path, ns=(10**18 + at * 10**6, 10**18 + at * 10**6))
                self.assertEqual(self.page(app), letter)

    def test_which_files_are_the_apps_own_modules(self) -> None:
        own = ["start.py", "ui/helpers.py", "app/a.py", "app/deep/b.py", "boot/run.py", "boot/more.py"]
        others = ["notes.txt", "scripts/tool.py", "app/.venv/lib/x.py", "app/env/lib/site-packages/x.py", "app/node_modules/x.py", "ui/notes.txt"]
        app = self.app({"bootstrap": "boot/run.py"}, files=dict.fromkeys([*own, *others], ""))
        os.symlink("nowhere.py", os.path.join(self.root, "app", "gone.py"))
        self.assertEqual([os.path.relpath(f, app.project.config.root) for f in app.project._own_python_files()], sorted(own))

    def test_an_edited_module_that_nothing_uses_and_a_lyn_inside_the_app(self) -> None:
        files = {"app/bootstrap.py": "import prices\n", "app/prices.py": "LABEL = 1\n", "app/unused.py": "", "app/vendor/lyn/extra.py": ""}
        project = self.app({"bootstrap": "app/bootstrap.py"}, files=files).project
        inside = type(sys)("lyn.extra")
        inside.__file__ = os.path.join(self.root, "app/vendor/lyn/extra.py")
        with unittest.mock.patch.dict(sys.modules, {"lyn.extra": inside}):
            self.assertFalse(project._drop_edited_modules())
            self.edit("app/unused.py", "A = 1\n")
            self.assertFalse(project._drop_edited_modules())
            self.assertIn("prices", sys.modules)
            self.edit("app/prices.py", "LABEL = 2\n")
            self.assertTrue(project._drop_edited_modules())
            self.assertEqual(("prices" in sys.modules, sys.modules.get("lyn.extra")), (False, inside))

    def test_an_import_inside_a_function_and_a_package(self) -> None:
        app = self.app({"bootstrap": "app/bootstrap.py"}, files={
            "app/bootstrap.py": "", "app/shop/__init__.py": "", "app/shop/tax.py": "RATE = 7\n",
            "ui/pages/index.lynpy": "def Index():\n    from shop.tax import RATE\n    return <p>[{RATE}]</p>\n",
        })  # fmt: skip
        self.assertEqual(self.page(app), "7")
        self.edit("app/shop/tax.py", "RATE = 19\n")
        self.assertEqual(self.page(app), "19")

    def test_a_module_that_breaks_and_one_that_was_missing(self) -> None:
        app = self.app({"bootstrap": "app/bootstrap.py"}, files={"app/bootstrap.py": "import prices\n", "app/prices.py": "LABEL = 'a'\n", "ui/pages/index.lynpy": PAGE.format("prices", "LABEL")})
        self.assertEqual(self.page(app), "a")
        self.edit("app/prices.py", "LABEL = \n")
        for _ in range(2):
            self.assertEqual(call(app, "GET", "/").status, 500)
        self.edit("app/prices.py", "from sizes import LABEL\n")
        self.assertIn("No module named 'sizes'", call(app, "GET", "/").body_string)
        self.edit("app/sizes.py", "LABEL = 'XL'\n")
        self.assertEqual(self.page(app), "XL")

    def test_tasks_and_listeners_are_not_registered_twice(self) -> None:
        jobs = "from lyn import Events, Schedule\n\n\n@Schedule.daily_at('jobs.clean', '02:00')\ndef clean():\n    return {0}\n\n\nEvents.on('order', lambda p: 'jobs {0}')\n\n\ndef more(name):\n    Schedule.hourly(name, clean)\n"
        boot = "import jobs\nfrom lyn import Events, Schedule\n\nSchedule.daily_at('boot', '01:00', print)\njobs.more('boot.more')\nEvents.on('order', lambda p: 'boot {0}')\n"
        page = "from lyn import Events, Schedule\nimport jobs\n\nEvents.on('order', lambda p: 'page {0}')\nSchedule.daily_at('page', '03:00', print)\n\n\ndef Index():\n    return <p>[{0}]</p>\n"
        Schedule.hourly("the test's own", print)
        app = self.app({"bootstrap": "app/bootstrap.py"}, files={"app/bootstrap.py": boot.format(1), "app/jobs.py": jobs.format(1), "ui/pages/index.lynpy": page.format(1)})
        names = ["boot", "boot.more", "jobs.clean", "page", "the test's own"]

        def registered() -> tuple[list[str], list[str]]:
            return sorted(t.name for t in Schedule.tasks()), sorted(Events.emit("order"))

        self.assertEqual(registered(), (names, ["boot 1", "jobs 1", "page 1"]))
        for rel, text, order in (
            ("app/bootstrap.py", boot, ["boot 2", "jobs 1", "page 1"]), ("ui/pages/index.lynpy", page, ["boot 2", "jobs 1", "page 2"]), ("app/jobs.py", jobs, ["boot 2", "jobs 2", "page 2"]),
        ):  # fmt: skip
            with self.subTest(rel):
                self.edit(rel, text.format(2))
                self.page(app)
                self.assertEqual(registered(), (names, order))
        self.edit("app/bootstrap.py", "import jobs\n")
        self.page(app)
        self.assertEqual(registered(), (["jobs.clean", "page", "the test's own"], ["jobs 2", "page 2"]))
        os.unlink(os.path.join(self.root, "ui/pages/index.lynpy"))
        self.assertEqual(call(app, "GET", "/").status, 404)
        self.assertEqual(registered(), (["jobs.clean", "the test's own"], ["jobs 2"]))
        self.edit("app/bootstrap.py", "from lyn import Schedule\nSchedule.hourly('half', print)\nraise RuntimeError('x')\n")
        for _ in range(3):
            self.assertEqual(call(app, "GET", "/").status, 500)
        self.assertEqual([t.name for t in Schedule.tasks()].count("half"), 1)

    def test_lyn_json(self) -> None:
        page = "def {0}():\n    return <p>[{1}]</p>\n"
        app = self.app({"sources": ["ui"], "middleware": [], "max_live_streams": 5}, files={"ui/pages/index.lynpy": page.format("Index", 1), "lib/x.py": "", "site/index.lynpy": page.format("Index", 2)})
        app.project.config.max_live_streams = 9  # the app's own code said so
        self.assertEqual(self.page(app), "1")
        self.edit("lyn.json", json.dumps({"sources": ["site"], "pages": "site", "middleware": [], "max_live_streams": 5}))
        self.assertEqual((self.page(app), app.project.config.max_live_streams), ("2", 9))
        self.edit("lyn.json", '{"middleware": "auth"}')
        for _ in range(2):
            res = call(app, "GET", "/")
            self.assertEqual((res.status, "must be a list of names" in res.body_string), (500, True))
        self.edit("lyn.json", '{"middle')
        self.assertIn("isn't valid JSON", call(app, "GET", "/").body_string)
        self.edit("lyn.json", json.dumps({"sources": ["site"], "pages": "site", "middleware": ["nobody-defined-it"]}))
        self.assertIn("Unknown middleware", call(app, "GET", "/").body_string)
        os.unlink(os.path.join(self.root, "lyn.json"))  # (an editor that replaces the file: what was read stays)
        self.assertIn("Unknown middleware", call(app, "GET", "/").body_string)

    def test_without_hot_reload_nothing_runs_again(self) -> None:
        files = {"app/bootstrap.py": "from lyn import Schedule\nSchedule.hourly('t', print)\n", "app/prices.py": "LABEL = 'a'\n", "ui/pages/index.lynpy": PAGE.format("prices", "LABEL"), "lyn.json": '{"bootstrap": "app/bootstrap.py"}'}
        for rel, text in files.items():
            self.write(rel, text)
        app = App.from_config(self.root)
        self.assertEqual(self.page(app), "a")
        self.edit("app/prices.py", "LABEL = 'b'\n")
        self.edit("app/bootstrap.py", "raise RuntimeError('half a deployment')\n")
        self.edit("lyn.json", "{")
        self.assertEqual((self.page(app), len(Schedule.tasks())), ("a", 1))


class ImportPathTest(DevtoolsCase):
    def test_python_s_own_modules_come_first(self) -> None:
        """app/calendar.py is no reason for strptime to stop working; app/store.py wins over a package of that name."""
        for rel, text in {
            "lyn.json": '{"bootstrap": "app/bootstrap.py"}', "app/bootstrap.py": "import store\nprint(store.WHOSE)\n", "app/calendar.py": "raise RuntimeError('not mine')\n", "app/store.py": "WHOSE = 'the app'\n",
            "lib/site-packages/store.py": "WHOSE = 'a package'\n",
        }.items():  # fmt: skip
            self.write(rel, text)
        code = "import sys; sys.path.append(sys.argv[2]); from lyn import App; App.from_config(sys.argv[1], hot=True); from datetime import datetime; print(datetime.strptime('2026-12-23', '%Y-%m-%d').year)"
        env = {**os.environ, "PYTHONPATH": REPO}
        done = subprocess.run([sys.executable, "-c", code, self.root, os.path.join(self.root, "lib/site-packages")], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual((done.stdout.split("\n")[:2], done.returncode), (["the app", "2026"], 0), done.stderr)


class DiagnosticsTest(DevtoolsCase):
    def test_a_file_that_fails_while_it_loads(self) -> None:
        app = self.app(files={"ui/pages/index.lynpy": "def Index():\n    return <p>hi</p>\n"})
        st = Studio(app)
        self.assertEqual(data(st.ask("GET", "diagnostics"))["problems"], [])
        self.write("ui/pages/broken.lynpy", "import json\n\nLIMIT = make_limit()\n\n\ndef Broken():\n    return <p>{LIMIT}</p>\n")
        for _ in range(2):
            out = data(st.ask("GET", "diagnostics"))
            self.assertEqual([(p["file"], p["line"]) for p in out["problems"]], [("ui/pages/broken.lynpy", 3)])
            self.assertIn("make_limit", out["problems"][0]["message"])
            self.assertEqual(out["checked"][0], {"file": "ui/pages/broken.lynpy", "errors": 1, "warnings": 0})
        self.write("ui/pages/broken.lynpy", "def Broken(:\n")  # (found by the check: said once)
        self.assertEqual(len(data(st.ask("GET", "diagnostics"))["problems"]), 1)


if __name__ == "__main__":
    unittest.main()
