"""`lynpy clear` never deletes the app or somebody else's files, whatever folder lyn.json's "cache" names."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import time
import warnings
from unittest import skipIf

from devtools_base import DevtoolsCase
from lyn import Project
from lyn.activity_store import ActivityStore
from lyn.cli import Cli
from lyn.config import ConfigError
from lyn.env import Env
from lyn.errors import LynError
from lyn.mail import Message

TASK = "0123456789" * 4


class ClearTest(DevtoolsCase):
    """The app is a throwaway one in <a new temporary folder>/outer/app, with a folder `outside` beside it."""

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(Env.built, False)
        self.box = self.folder()
        if not self.box.startswith(os.path.realpath(tempfile.gettempdir()) + os.sep):
            raise AssertionError(f"{self.box!r} isn't in the temporary folder")
        self.root = os.path.join(self.box, "outer", "app")
        for rel, text in {
            "ui/pages/index.lynpy": "def Index():\n    return <p>hi</p>\n", "ui/components/B.lynpy": "def B():\n    return <b>b</b>\n",
            "public/style.css": "p {}", "data/app.sqlite": "", "database/migrations/.gitkeep": "", "app/rules.py": "", "storage/up.txt": "an upload",
            ".git/HEAD": "ref", ".env": "", "studio/mail/welcome.json": "{}", "compiled/mine.py": "mine", "../../outside/precious.txt": "precious",
        }.items():  # fmt: skip
            self.write(rel, text)
        self.cache(None)

    def cache(self, folder: str | None, database: str = "data/app.sqlite") -> None:
        self.write("lyn.json", json.dumps({"sources": ["ui"], "database": database, **({"cache": folder} if folder is not None else {})}))

    def all(self) -> dict[str, str]:
        """Everything in the box, with what is in the files."""
        out = {}
        for folder, dirs, files in os.walk(self.box):
            for name in dirs + files:
                path = os.path.join(folder, name)
                kind = f"-> {os.readlink(path)}" if os.path.islink(path) else "folder" if os.path.isdir(path) else self.read(path)
                out[os.path.relpath(path, self.box)] = kind
        return out

    def cli(self, command: str) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)  # of an earlier test, whose files are collected just now
            code = Cli.run([command, self.root])
        self.assertEqual((code == 0, code == 0), (not err.getvalue(), bool(out.getvalue())), out.getvalue() + err.getvalue())
        return code, (out.getvalue() + err.getvalue()).strip()

    def fill(self) -> None:
        """Lyn's files, as `lynpy cache`, Studio and the store of online components leave them."""
        self.assertEqual(0, self.cli("cache")[0])
        path = Project.from_config(self.root).config.cache_path
        Env.built(False)  # Studio is used with `lynpy serve`, which is development, after a build too
        store = ActivityStore(path)
        store.renew()
        store.add_mail(Message("a@example.com", "b@example.com", "Hi", text="x"), "log", "logged", time.time())
        store.run_ended(store.run_started(TASK), "ran", 1.0, None, [TASK])
        self.write(f"remote-ui-{'a' * 64}.json", "{}", path)
        for name in ("compiled", "studio/on.json", "studio/mail", "studio/runs", "studio/schedule.json"):
            self.assertTrue(os.path.exists(os.path.join(path, name)), name)

    def refused(self, folder: str, holds: str) -> None:
        self.cache(folder)
        before = self.all()
        self.assertEqual((1, f'lyn.json\'s "cache" is {folder}, which holds {holds}: nothing was deleted'), self.cli("clear"))
        self.assertEqual(before, self.all())
        with self.assertRaises(ConfigError):
            Project.from_config(self.root).clear_cache()
        self.assertEqual(before, self.all(), f"clear_cache() refuses {folder} too")

    def test_a_folder_with_something_of_the_app_is_refused(self) -> None:
        for folder in (".", "./", "..", "../..", "ui/..", self.root):
            self.refused(folder, "the app itself")
        for folder, held in {
            "ui": "ui", "ui/pages/..": "ui", "public": "public", "data": "data/app.sqlite", "data/app.sqlite": "data/app.sqlite", "app": "app",
            "database": "database/migrations", "database/migrations": "database/migrations", "storage": "storage", ".git": ".git", "lyn.json": "lyn.json",
        }.items():  # fmt: skip
            self.refused(folder, f"the app's {held}")
        if os.path.exists(os.path.join(self.root, "UI")):  # a file system where upper and lower case are the same
            self.refused("UI", "the app's ui")
        os.symlink(self.root, os.path.join(self.box, "outer", "link"))
        self.refused("../link", "the app itself")
        os.symlink(os.path.join(self.root, "ui"), os.path.join(self.root, "sources"))
        self.refused("sources", "the app's ui")

    def test_a_database_in_lyn_cache_is_the_apps(self) -> None:
        self.write(".lyn-cache/other.txt", "x")
        self.cache(None, ".lyn-cache/app.sqlite")  # (it doesn't exist yet)
        before = self.all()
        said = 'lyn.json\'s "cache" is .lyn-cache, which holds the app\'s .lyn-cache/app.sqlite: nothing was deleted'
        self.assertEqual((1, said), self.cli("clear"))
        self.assertEqual(before, self.all())

    def test_of_another_folder_only_lyns_files_go(self) -> None:
        for folder in ("tmp/lyn", "../shared", "storage/cache", "ui/cache"):
            self.cache(folder)
            before = self.all()
            self.fill()
            path = os.path.normpath(os.path.join(self.root, folder))
            self.assertEqual((0, f"Cleared {path}"), self.cli("clear"))
            after = self.all()
            if folder == "tmp/lyn":
                self.assertEqual("folder", after.pop("outer/app/tmp"))
            self.assertEqual(before, after)
            for theirs in ("README.txt", "Budget/2026.txt", "studio/plan.json", "studio/mail/letter.json", "compiled/a.txt"):
                self.write(theirs, "theirs", path)
            before = self.all()
            self.fill()
            self.assertEqual((0, f"Cleared {path} (files that aren't Lyn's stay)"), self.cli("clear"))
            self.assertEqual(before, self.all())

    def test_lyn_cache_goes_whole_and_the_app_still_runs(self) -> None:
        before = self.all()
        self.assertEqual((0, f"Cleared {self.root}/.lyn-cache"), self.cli("clear"))
        self.assertEqual(before, self.all())
        self.fill()
        self.write(".lyn-cache/store/x.json", "{}")
        self.assertEqual(0, self.cli("clear")[0])
        self.assertEqual(before, self.all())
        self.assertIn("hi", str(Project.from_config(self.root).render_component("Index")))

    def test_links_are_not_followed(self) -> None:
        mail = self.write("mail/1700000000000000-0a1b2c3d.json", "theirs", os.path.join(self.box, "outside"))
        for folder in (".lyn-cache", "tmp/lyn"):
            self.cache(folder)
            self.write(f"{folder}/sub/x.txt", "x")
            for name, to in {"sub/link": "outside", "studio": "outside", "nowhere": "nothing"}.items():
                os.symlink(os.path.join(self.box, to), os.path.join(self.root, folder, name))
            self.assertEqual(0, self.cli("clear")[0])
            self.assertEqual(("precious", "theirs"), (self.read(os.path.join(self.box, "outside", "precious.txt")), self.read(mail)))
        self.assertFalse(os.path.lexists(os.path.join(self.root, ".lyn-cache")))

    def test_a_cache_folder_that_is_a_link_stays(self) -> None:
        self.cache("tmp")
        for real in ("outside", "outside/.lyn-cache"):
            os.makedirs(os.path.join(self.box, real), exist_ok=True)
            os.symlink(os.path.join(self.box, real), os.path.join(self.root, "tmp"))
            before = self.all()
            self.fill()
            self.assertEqual(0, self.cli("clear")[0])
            self.assertEqual(before, self.all())
            os.unlink(os.path.join(self.root, "tmp"))

    def test_what_is_no_folder_stays(self) -> None:
        self.write("notes.txt", "mine")
        self.cache("notes.txt")
        self.assertEqual((1, 'lyn.json\'s "cache" is notes.txt, which isn\'t a folder: nothing was deleted'), self.cli("clear"))
        self.assertEqual("mine", self.read(os.path.join(self.root, "notes.txt")))
        project = Project.from_config(self.root)
        project.config.cache_dir = "loop\n"
        os.symlink("loop\n", os.path.join(self.root, "loop\n"))
        with self.assertRaisesRegex(LynError, r"loop\\n"):
            project.clear_cache()

    @skipIf(not hasattr(os, "geteuid") or os.geteuid() == 0, "root writes anywhere")
    def test_what_cannot_be_deleted_is_named(self) -> None:
        locked = os.path.dirname(self.write(".lyn-cache/locked/a.txt", "a"))
        free = self.write(".lyn-cache/free.txt", "b")
        try:
            os.chmod(locked, 0o500)
            self.assertEqual((1, f"Couldn't delete {locked}/a.txt"), self.cli("clear"))
            os.chmod(locked, 0)
            self.assertEqual((1, f"Couldn't delete {locked}"), self.cli("clear"))
        finally:
            os.chmod(locked, 0o700)
        self.assertFalse(os.path.exists(free))

    def test_nothing_else_deletes_the_apps_files(self) -> None:
        """Studio empties its list of mails: with "cache": "." the app may have a studio/mail/ too."""
        self.cache(".")
        before = self.all()
        self.fill()
        self.fill()
        ActivityStore(self.root).clear_mails()
        self.assertEqual(before, {name: text for name, text in self.all().items() if name in before})
        self.assertEqual(["welcome.json"], os.listdir(os.path.join(self.root, "studio/mail")))
