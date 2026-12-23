"""Source files end in .lynpy or .lpy: both are read, side by side, and lyn.json says which one the generators write."""

from __future__ import annotations

import contextlib
import glob
import io
import json
import os
import unittest
from typing import Any

from devtools_base import call
from test_devtools_studio import StudioCase

from lyn import App, Config, Db, Project
from lyn._sources import discover, extension, stem, target
from lyn.cli import Cli
from lyn.compiler.file_compiler import FileCompiler
from lyn.config import ConfigError
from lyn.env import Env
from lyn.errors import CompileError
from lyn.lsp.server import LspServer
from lyn.port_info import framework
from lyn.scaffold import PRESETS, generate_crud, new_project
from lyn.ui import RemoteRegistry, UiError, UiKit

CARD = 'def {0}(text=""):\n    n = state(0)\n    return <b onClick={{lambda: n + 1}}>{0}: {{text}}</b>\n'
CHIP = "def Chip(text=''):\n    return <i>{text}</i>\n"


class SourceExtensionTest(StudioCase):
    def project(self, files: dict[str, str], **settings: Any) -> Project:
        self.root = self.folder()
        self.write("lyn.json", json.dumps({"sources": ["ui"], "pages": "ui/pages", "components": "ui/components", **settings}))
        os.makedirs(os.path.join(self.root, "ui", "components"))
        for name, text in files.items():
            self.write(name, text)
        return Project(Config.load_file(self.root))

    @staticmethod
    def get(app: App, path: str) -> str:
        return call(app, "GET", path).body_string

    def problems(self, files: dict[str, str]) -> str:
        try:
            return "\n".join(map(str, self.project(files).check()))
        except CompileError as exc:
            return str(exc)

    def lynpy(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = Cli.run(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_names(self) -> None:
        for path, name, ext in (
            ("ui/pages/index.lynpy", "ui/pages/index", "lynpy"), ("ui/pages/index.lpy", "ui/pages/index", "lpy"),
            ("/a.lynpy/b.lpy", "/a.lynpy/b", "lpy"), ("two.lynpy.lpy", "two.lynpy", "lpy"), ("Kärtchen.lpy", "Kärtchen", "lpy"),
        ):  # fmt: skip
            self.assertEqual((name, ext), (stem(path), extension(path)), path)
        for path in ("a.py", "a.lynpy.bak", "a.lpy~", "a.lyn-ui.json", "a.LPY", "lpy", ".lpy", "ui/.lynpy", "alpy", "", "x.lpy/", "a.lyn", "a.lphp"):
            self.assertEqual((path, ""), (stem(path), extension(path)), path)

    def test_a_project_of_both(self) -> None:
        files = {
            "ui/pages/layout.lpy": "def Layout(children=None):\n    return <main id='own'>{children}</main>\n",
            "ui/pages/index.lynpy": "def Index():\n    return <New text='from lynpy' />\n",
            "ui/pages/blog/post.lpy": "def Post(slug):\n    return <Old text={slug} />\n",
            "ui/pages/not_found.lpy": "def NotFound():\n    return <p>nothing here</p>\n",
            "ui/api/end.lpy": '@route("/api/one")\ndef one():\n    return {"one": 1}\n',
            "ui/components/new.lpy": CARD.format("New"),
            "ui/components/old.lynpy": CARD.format("Old"),
            "ui/components/notes.lpy.txt": "not a source",
            "ui/components/.lpy": "not a source",
            "ui/components/Old.lpy~": "not a source",
        }
        project = self.project(files)
        self.assertEqual([], project.check())
        app = App(project)
        self.assertEqual(6 + 1, len(project.compiled_files))
        self.assertIn('id="own"', self.get(app, "/"))
        self.assertIn("New: ", self.get(app, "/"))
        self.assertIn("from lynpy", self.get(app, "/"))
        self.assertIn("Old: ", self.get(app, "/blog/post/hello"))
        self.assertEqual({"one": 1}, json.loads(self.get(app, "/api/one")))
        missing = call(app, "GET", "/nothing")
        self.assertEqual((404, True), (missing.status, "nothing here" in missing.body_string))
        before = {r.pattern for r in app.project.page_routes}

        # Both have their file in the cache; a renamed file keeps its address and leaves nothing of the old one
        project.write_cache()
        compiled = os.path.join(project.config.cache_path, "compiled")
        self.assertTrue(glob.glob(os.path.join(compiled, "old.*.py")) and glob.glob(os.path.join(compiled, "new.lpy.*.py")))
        self.write("ui/../.lyn-cache/compiled/mine.py", "")
        os.rename(os.path.join(self.root, "ui/components/old.lynpy"), os.path.join(self.root, "ui/components/old.lpy"))
        os.rename(os.path.join(self.root, "ui/pages/index.lynpy"), os.path.join(self.root, "ui/pages/index.lpy"))
        again = Project(Config.load_file(self.root))
        self.assertEqual([], again.check())
        app = App(again)
        self.assertEqual(before, {r.pattern for r in again.page_routes})
        self.assertIn("Old: ", self.get(app, "/blog/post/hi"))
        again.write_cache()
        self.assertEqual([], glob.glob(os.path.join(compiled, "old.[0-9a-f]*")))
        self.assertTrue(glob.glob(os.path.join(compiled, "old.lpy.*.py")))
        self.assertTrue(os.path.exists(os.path.join(compiled, "mine.py")), "somebody else's file")

    def test_what_is_no_source_of_the_app(self) -> None:
        project = self.project({"ui/a.lynpy": "", "ui/node_modules/x/b.lynpy": "", "ui/deep/.git/c.lpy": "", "ui/built/d.lynpy": "", "ui/z.lynpy/e.lpy": ""})
        root = os.path.join(self.root, "ui")
        os.symlink("somebody@nowhere", os.path.join(root, ".#a.lynpy"))  # (Emacs' lock on a file that is open)
        found = discover([root, os.path.join(root, "deep"), project.config.root], os.path.join(root, "built"))
        self.assertEqual([os.path.join(root, "a.lynpy"), os.path.join(root, "z.lynpy", "e.lpy")], found)

    def test_the_same_thing_in_two_files(self) -> None:
        page = "def {}():\n    return <p>x</p>\n"
        for first, second, name in (
            (("ui/components/card.lynpy", CARD.format("Card")), ("ui/components/card.lpy", CARD.format("Card")), "ui/components/card"),
            (("ui/components/card.lynpy", CARD.format("Card")), ("ui/components/other/box.lpy", CARD.format("Card")), "the component Card"),
            (("ui/components/a.lynpy", "def one():\n    return 1\n"), ("ui/components/a.lpy", "def two():\n    return 2\n"), "ui/components/a"),
            (("ui/pages/about.lynpy", page.format("About")), ("ui/pages/about.lpy", page.format("About")), "ui/pages/about"),
            (("ui/pages/about_us.lynpy", page.format("AboutUs")), ("ui/pages/about-us.lpy", page.format("AboutUs")), "the page /about-us"),
            (("ui/pages/layout.lynpy", page.format("Layout")), ("ui/pages/frame.lpy", page.format("Layout")), "the Layout"),
            (("ui/pages/not_found.lynpy", page.format("NotFound")), ("ui/pages/a/missing.lpy", page.format("NotFound")), "the NotFound"),
        ):
            problems = self.problems(dict([first, second]))
            self.assertIn(f"There are two files for {name}, ", problems)
            for part in (first[0], second[0]):
                self.assertIn(part, problems)
        # Two folders have a page, a layout and an Index each; one extension keeps what it could do
        self.assertEqual("", self.problems({
            "ui/pages/index.lynpy": page.format("Index"), "ui/pages/admin/index.lpy": page.format("Index"),
            "ui/pages/layout.lynpy": page.format("Layout"), "ui/pages/admin/layout.lpy": page.format("Layout"),
        }))  # fmt: skip

    def test_the_setting(self) -> None:
        for setting, want in ({}, "lynpy"), ({"extension": "lynpy"}, "lynpy"), ({"extension": "lpy"}, "lpy"), ({"extension": None}, "lynpy"):
            config = self.project({}, **setting).config
            self.assertEqual((want, []), (config.extension, config.problems))
            self.assertEqual("." + want, framework(config.extension)["fileExt"])
        self.assertEqual(".lynpy", framework()["fileExt"])
        for wrong in ("py", ".lpy", "LPY", 7, ["lynpy"], "", False, "../lpy", {}):
            config = self.project({}, extension=wrong).config
            self.assertEqual("lynpy", config.extension, wrong)
            self.assertEqual(1, len(config.problems), wrong)
            self.assertIn('"lynpy" or "lpy"', config.problems[0])

    def test_generators(self) -> None:
        self.project({}, extension="lpy")
        ui, parts = os.path.join(self.root, "ui"), os.path.join(self.root, "ui", "components")
        self.assertEqual(0, self.lynpy("make:component", "Badge", self.root)[0])
        self.assertEqual(0, self.lynpy("make:page", "shop/Basket", self.root)[0])
        self.assertTrue(os.path.isfile(os.path.join(ui, "pages", "shop", "basket.lpy")))
        self.assertIn("DataTable.lpy", self.lynpy("ui:add", "DataTable", self.root)[1])
        # The component is there already, in a file with the other extension
        for ext in ("lynpy", "lpy"):
            with self.assertRaisesRegex(UiError, r"DataTable\.lpy"):
                UiKit.add("DataTable", parts, extension=ext)
        self.assertEqual(os.path.join(parts, "DataTable.lpy"), UiKit.add("DataTable", parts, overwrite=True))
        self.write("lyn.json", json.dumps({"sources": ["ui"], "pages": "ui/pages", "components": "ui/components"}))
        self.assertIn("Kept existing", self.lynpy("make:component", "Badge", self.root)[1])

        code, _, _ = self.lynpy("ui:export", os.path.join(parts, "Badge.lpy"), f"--out={self.root}/badge.lyn-ui.json")
        bundle = json.loads(self.read(f"{self.root}/badge.lyn-ui.json"))
        self.assertEqual((0, "Badge"), (code, bundle["name"]))
        code, _, err = self.lynpy("ui:install", f"{self.root}/badge.lyn-ui.json", self.root)
        self.assertEqual((1, True), (code, "Badge.lpy" in err))
        self.assertIn("Badge.lpy", self.lynpy("ui:install", f"{self.root}/badge.lyn-ui.json", self.root, "--force")[1])
        os.unlink(os.path.join(parts, "Badge.lpy"))
        self.assertIn("Badge.lynpy", self.lynpy("ui:install", f"{self.root}/badge.lyn-ui.json", self.root)[1])
        with self.assertRaisesRegex(UiError, r"Only \.lynpy and \.lpy files"):
            UiKit.export(self.write("a.py", "x"))

        self.write("lyn.json", json.dumps({"sources": ["ui"], "pages": "ui/pages", "extension": "lpy"}))
        Db.connect(":memory:")
        project = Project(Config.load_file(self.root))
        made = generate_crud(project, "Gadget", fields="name:string")
        self.assertEqual("ui/pages/gadgets.lpy", os.path.relpath(os.path.join(self.root, made["path"]), self.root).replace(os.sep, "/"))
        project.config.extension = "lynpy"
        with self.assertRaisesRegex(Exception, r"gadgets\.lpy exists already"):
            generate_crud(project, "Gadget", fields="name:string")

    def test_new_apps(self) -> None:
        for preset in PRESETS:
            root = os.path.join(self.root, preset)
            self.assertEqual(0, self.lynpy("new", root, f"--{preset}", "--ext=lpy")[0])
            found = [os.path.join(d, f) for d, _, files in os.walk(root) for f in files]
            self.assertEqual(([], True), ([f for f in found if f.endswith(".lynpy")], any(f.endswith(".lpy") for f in found)), preset)
            self.assertEqual("lpy", json.loads(self.read(os.path.join(root, "lyn.json")))["extension"])
            self.assertEqual(0, self.lynpy("check", root)[0], preset)
            # A second run adds no file beside the first ones
            self.assertEqual(0, self.lynpy("new", root, f"--{preset}")[0])
            self.assertEqual([], glob.glob(os.path.join(root, "ui", "**", "*.lynpy"), recursive=True), preset)
            self.reset()
        usual = new_project("minimal", "2026_01_01_000000")
        self.assertIn("ui/pages/index.lynpy", usual)
        settings = json.loads(usual["lyn.json"])
        self.assertEqual("lynpy", settings["extension"])
        self.assertEqual(["name", "sources", "pages", "components", "extension", "public"], list(settings)[:6])
        for wrong in ("php", ".lpy", "", "../x", "1"):
            code, _, err = self.lynpy("new", os.path.join(self.root, "wrong"), f"--ext={wrong}")
            self.assertEqual((1, True), (code, f"Unknown extension '{wrong}': Lyn's source files end in .lynpy or .lpy" in err))
        self.assertFalse(os.path.exists(os.path.join(self.root, "wrong")))

    def test_an_apps_name_can_be_read_back(self) -> None:
        self.addCleanup(os.environ.pop, "APP_NAME", None)
        for name in ("Café", 'Say "hi"', "Rocket \U0001f680", "back\\slash", "new\\name", "it's"):
            files = new_project("minimal", "2026_01_01_000000", name)
            root = self.folder()
            self.write(".env", files[".env"], root)
            self.assertEqual(name, json.loads(files["lyn.json"])["name"])
            self.assertIn(name.split()[0].split("\\")[0].split('"')[0], files[".env"])
            os.environ.pop("APP_NAME", None)
            self.assertEqual(name, Env.load(os.path.join(root, ".env"))["APP_NAME"])

    def test_components_from_a_repository(self) -> None:
        def answers(url: str) -> dict[str, Any]:
            return {"status": 200, "body": json.dumps({"sha": "a" * 40}) if "/commits/" in url else CHIP}

        RemoteRegistry.set_fetcher(answers)
        self.addCleanup(RemoteRegistry.reset)
        for ext, file in (("lpy", "components/Chip.lynpy"), ("lynpy", "components/Chip/component/Chip.lpy")):
            self.project({})
            parts = os.path.join(self.root, "ui", "components")
            done = RemoteRegistry.install(file, parts, "someone/components", "main", extension=ext)
            self.assertEqual(os.path.join(parts, f"Chip.{ext}"), done["path"])  # the project's, not the repository's
            self.assertEqual({}, RemoteRegistry.verify_lock(done["lockFile"]))
            for wrong in ("components/Chip.py", "components/../Chip.lpy", "Chip.lpy.py"):
                with self.assertRaisesRegex(UiError, "can be installed"):
                    RemoteRegistry.install(wrong, parts, "someone/components", "main")

    def test_a_bundle_that_needs_other_components(self) -> None:
        """What the app has is asked in every way a bundle is installed."""
        bundle = UiKit.export(self.write("ui/components/chip.lynpy", CHIP))
        bundle["requires"] = ["Frame"]
        text = json.dumps(bundle)
        RemoteRegistry.set_fetcher(lambda url: {"status": 200, "body": json.dumps({"sha": "a" * 40}) if "/commits/" in url else text})
        self.addCleanup(RemoteRegistry.reset)
        self.project({})
        file = self.write("chip.lyn-ui.json", text)
        code, _, err = self.lynpy("ui:install", file, self.root)
        self.assertEqual((1, True), (code, "Frame" in err))
        parts = os.path.join(self.root, "ui", "components")
        with self.assertRaisesRegex(UiError, "Frame"):
            RemoteRegistry.install("components/chip.lyn-ui.json", parts, "someone/components", "main", have=[])
        self.write("ui/components/frame.lpy", "def Frame(children=None):\n    return <div>{children}</div>\n")
        self.assertEqual(0, self.lynpy("ui:install", file, self.root)[0])

    def test_commands_for_a_folder_that_is_not_there(self) -> None:
        gone = os.path.join(self.root, "gone")
        bundle = self.write("chip.lyn-ui.json", json.dumps(UiKit.export(self.write("chip.lynpy", CHIP))))
        for args in (("ui:add", "DataTable"), ("ui:install", bundle), ("make:page", "About"), ("make:component", "Card"), ("make:model", "Post")):
            code, _, err = self.lynpy(*args, gone)
            self.assertEqual((1, True), (code, f"There is no folder {gone}" in err), args)
        self.assertFalse(os.path.exists(gone))

    def test_reloading(self) -> None:
        project = self.project({"ui/pages/index.lpy": "def Index():\n    return <p>one</p>\n", "ui/pages/notes.lpy.txt": "a"})
        code = lambda: project.hmr_fingerprint()["code"]  # noqa: E731
        before = code()
        self.write("ui/pages/notes.lpy.txt", "bcd")
        self.assertEqual(before, code())
        self.write("ui/pages/index.lpy", "def Index():\n    return <p>two and more</p>\n")
        changed = code()
        self.assertNotEqual(before, changed)
        self.write("ui/pages/more.lpy", "def More():\n    return <p>x</p>\n")
        self.assertNotEqual(changed, code())
        self.write("top.lpy", "def Top():\n    return <p>x</p>\n")
        flat = Project(Config.load_file(self.root))
        self.assertIn("top", str(sorted(os.listdir(self.root))))
        self.assertTrue(flat.hmr_fingerprint())

    def test_an_error_names_the_real_file(self) -> None:
        app = self.app({"sources": ["ui"], "pages": "ui/pages"}, files={"ui/pages/broken.lpy": "def Broken():\n    x = 1\n    return <p>{x / 0}</p>\n"})
        self.assertIn("broken.lpy:3", self.get(app, "/broken"))
        path = self.write("wrong.lpy", "def Wrong():\n    return <p>x</b>\n")
        with self.assertRaisesRegex(CompileError, "b") as raised:
            FileCompiler.compile_file(path)
        self.assertEqual(path, raised.exception.file)
        names = {FileCompiler.compile_file(self.write(f"card.{e}", CARD.format("Card"))).module_name for e in ("lynpy", "lpy")}
        self.assertEqual(2, len(names))

    def test_the_editor(self) -> None:
        self.project({"ui/pages/index.lynpy": "def Index():\n    return <Tag />\n", "ui/components/tag.lpy": "def Tag():\n    return <i>x</i>\n"})
        server = LspServer()
        for name, text, wrong in (
            ("ui/pages/index.lynpy", "def Index():\n    return <Tag />\n", False),
            ("ui/components/tag.lpy", "def Tag():\n    return <i>x</b>\n", True),
        ):
            self.assertEqual(wrong, server.analyze_diagnostics(f"file://{self.root}/{name}", text) != [], name)

    def test_studio(self) -> None:
        st = self.studio({"sources": ["ui"], "pages": "ui/pages", "components": "ui/components", "extension": "lpy"})
        self.assertEqual(".lpy", st.get("overview")["framework"]["fileExt"])
        self.assertEqual(200, st.post("ui/add", {"name": "Pagination"})[0])
        self.assertTrue(os.path.isfile(os.path.join(self.root, "ui/components/Pagination.lpy")))
        kit = {c["name"]: c["installed"] for c in st.get("ui/catalog")["catalog"]}
        self.assertEqual((True, False), (kit["Pagination"], kit["DataTable"]))
        self.assertEqual("Pagination", st.post("ui/export", {"file": "ui/components/Pagination.lpy"})[1]["bundle"]["name"])
        bundle = json.dumps({"schema": "lyn-ui/v1", "language": "python", "name": "Chip", "source": CHIP})
        self.assertEqual(200, st.post("ui/install", {"bundle": bundle})[0])
        self.assertTrue(os.path.isfile(os.path.join(self.root, "ui/components/Chip.lpy")))

    def test_target(self) -> None:
        self.assertEqual(os.path.join(self.root, "a.lpy"), target(self.root, "a", "lpy"))
        os.symlink("nowhere", os.path.join(self.root, "a.lynpy"))
        self.assertEqual(os.path.join(self.root, "a.lynpy"), target(self.root, "a", "lpy"))
        self.assertRaises(ConfigError, Config.load_file, self.write("lyn.json", "{"))


if __name__ == "__main__":
    unittest.main()
