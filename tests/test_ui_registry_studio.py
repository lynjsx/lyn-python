"""The online component registry (`RemoteRegistry`) and Lyn Studio's UI Kit tab, against a fake GitHub."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest

from lyn import App, AppTester, Config, Project
from lyn.cli import Cli
from lyn.ui import RemoteRegistry, UiError, UiKit
from lyn.ui.studio import builtin_demo_source

SHA = "a" * 40
SHA2 = "b" * 40
REPO = "lynjsx/python-components"


class FakeGitHub:
    """Answers the three kinds of GitHub URL RemoteRegistry uses, from an in-memory repository."""

    def __init__(self, files: dict[str, str], sha: str = SHA, registry: bool = True) -> None:
        self.files = dict(files)
        self.sha = sha
        self.registry = registry
        self.requests: list[str] = []
        self.tamper: dict[str, str] = {}

    def __call__(self, url: str) -> dict:
        self.requests.append(url)
        if url == f"https://api.github.com/repos/{REPO}/commits/main":
            return {"status": 200, "body": json.dumps({"sha": self.sha})}
        if url.startswith("https://api.github.com/repos/") and "/commits/" in url:
            return {"status": 404, "body": "{}"}
        if url == f"https://api.github.com/repos/{REPO}/git/trees/{self.sha}?recursive=1":
            tree = [{"path": p, "type": "blob"} for p in self.files if p != "registry.json"]
            return {"status": 200, "body": json.dumps({"tree": tree})}
        # A commit's files stay readable after the branch moves on (this fake has the same files at both)
        prefix = next((f"https://raw.githubusercontent.com/{REPO}/{c}/" for c in (SHA, SHA2) if f"/{c}/" in url), "")
        if prefix and url.startswith(prefix):
            path = url[len(prefix) :]
            if path == "registry.json" and not self.registry:
                return {"status": 404, "body": ""}
            if path in self.tamper:
                return {"status": 200, "body": self.tamper[path]}
            if path in self.files:
                return {"status": 200, "body": self.files[path]}
        return {"status": 404, "body": ""}


def fake_repo() -> dict[str, str]:
    files: dict[str, str] = {}
    entries = []
    for name, cat in (("DataTable", "Data"), ("Pagination", "Navigation")):
        base = f"components/{cat}/{name}"
        files[f"{base}/component/{name}.lynpy"] = UiKit.source(name)
        files[f"{base}/demo/Demo.lynpy"] = builtin_demo_source(name) or ""
        files[f"{base}/docs/README.md"] = f"# {name}\n\nDocs for **{name}**.\n"
        files[f"{base}/preview/preview.svg"] = "<svg/>"
        entries.append(
            {
                "name": name,
                "version": "1.0.0",
                "category": cat,
                "author": "Lyn Framework",
                "website": "https://github.com/lynjsx",
                "description": f"{name} component",
                "tags": [name.lower()],
                "file": f"{base}/component/{name}.lynpy",
                "demo": f"{base}/demo/Demo.lynpy",
                "docs": f"{base}/docs/README.md",
                "image": f"{base}/preview/preview.svg",
            }
        )
    # Entries Studio must ignore or clean up
    entries.append({"name": "Evil", "file": "../../etc/passwd.lynpy"})
    entries.append({"name": "Php", "file": "components/X/Php/component/Php.lyn"})
    entries.append(
        {"name": "Odd", "file": "components/Odd/Odd/component/Odd.lynpy", "website": "javascript:alert(1)", "demo": "/../x.lynpy"}
    )
    files["components/Odd/Odd/component/Odd.lynpy"] = "def Odd():\n    return <i>odd</i>\n"
    files["registry.json"] = json.dumps({"schema": "lyn-registry/v1", "components": entries})
    return files


def new_app(root: str) -> str:
    app = os.path.join(root, "app")
    with contextlib.redirect_stdout(io.StringIO()):
        Cli(["new", app]).execute()
    return app


class RemoteRegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.gh = FakeGitHub(fake_repo())
        RemoteRegistry.set_fetcher(self.gh)

    def tearDown(self) -> None:
        RemoteRegistry.reset()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_list_from_registry_json_pins_a_commit_and_drops_bad_entries(self) -> None:
        data = RemoteRegistry.list(REPO, "main")
        self.assertEqual(data["commit"], SHA)
        self.assertEqual(data["source"], "registry.json")
        names = [i["name"] for i in data["items"]]
        self.assertEqual(names, ["DataTable", "Pagination", "Odd"])
        odd = data["items"][2]
        self.assertIsNone(odd["website"], "only http(s) websites are kept")
        self.assertIsNone(odd["demo"], "paths with .. or a leading / are dropped")
        dt = data["items"][0]
        self.assertEqual(dt["imageUrl"], f"https://raw.githubusercontent.com/{REPO}/{SHA}/components/Data/DataTable/preview/preview.svg")
        self.assertEqual(data["categories"], ["Data", "General", "Navigation"])

    def test_tree_fallback_groups_component_folders(self) -> None:
        self.gh.registry = False
        data = RemoteRegistry.list(REPO, "main")
        self.assertEqual(data["source"], "github-tree")
        by_name = {i["name"]: i for i in data["items"]}
        self.assertEqual(by_name["DataTable"]["category"], "Data")
        self.assertTrue(by_name["DataTable"]["demo"].endswith("demo/Demo.lynpy"))
        self.assertTrue(by_name["Pagination"]["docs"].endswith("docs/README.md"))

    def test_empty_or_missing_repository(self) -> None:
        RemoteRegistry.set_fetcher(lambda url: {"status": 409, "body": ""})
        data = RemoteRegistry.list(REPO, "main")
        self.assertTrue(data["empty"])
        self.assertIsNone(data["commit"])

    def test_listing_is_cached_until_refresh(self) -> None:
        cache = os.path.join(self.tmp, "cache")
        RemoteRegistry.list(REPO, "main", cache)
        n = len(self.gh.requests)
        self.assertTrue(RemoteRegistry.list(REPO, "main", cache)["cached"])
        self.assertEqual(len(self.gh.requests), n)
        self.assertFalse(RemoteRegistry.list(REPO, "main", cache, refresh=True)["cached"])

    def test_validation(self) -> None:
        for repo in ("nope", "a/b/c", "../x", "a b/c"):
            with self.subTest(repo=repo), self.assertRaises(UiError):
                RemoteRegistry.list(repo, "main")
        for branch in ("", "../main", "a b", "/abs"):
            with self.subTest(branch=branch), self.assertRaises(UiError):
                RemoteRegistry.list(REPO, branch)
        for file in ("../x.lynpy", "/etc/passwd", "a\\b.lynpy", "x.py", "x.lyn"):
            with self.subTest(file=file), self.assertRaises(UiError):
                RemoteRegistry.preview(file, REPO, "main")

    def test_preview_reads_at_the_commit(self) -> None:
        res = RemoteRegistry.preview("components/Data/DataTable/docs/README.md", REPO, "main")
        self.assertEqual(res["kind"], "markdown")
        self.assertEqual(res["commit"], SHA)
        self.assertIn(f"/{SHA}/", res["url"])
        self.assertEqual(len(res["sha256"]), 64)
        # A commit SHA as the branch is used as it is, without asking GitHub where a branch points
        before = len(self.gh.requests)
        RemoteRegistry.preview("components/Data/DataTable/docs/README.md", REPO, SHA)
        self.assertFalse(any("/commits/" in u for u in self.gh.requests[before:]))

    def test_install_writes_the_file_and_the_lock(self) -> None:
        app = new_app(self.tmp)
        dest = UiKit.components_dir(app)
        res = RemoteRegistry.install("components/Data/DataTable/component/DataTable.lynpy", dest, REPO, "main")
        self.assertEqual(res["commit"], SHA)
        self.assertTrue(os.path.isfile(os.path.join(dest, "DataTable.lynpy")))
        lock_path = os.path.join(app, "lyn-ui.lock.json")
        self.assertEqual(res["lockFile"], lock_path)
        with open(lock_path, encoding="utf-8") as fh:
            lock = json.load(fh)
        entry = lock["components"]["ui/components/DataTable.lynpy"]
        self.assertEqual((entry["repo"], entry["branch"], entry["commit"]), (REPO, "main", SHA))
        self.assertEqual(RemoteRegistry.verify_lock(lock_path), {})

        with self.assertRaises(UiError):  # already there
            RemoteRegistry.install("components/Data/DataTable/component/DataTable.lynpy", dest, REPO, "main")

        # Same commit, different bytes: the download was changed on the way
        self.gh.tamper["components/Data/DataTable/component/DataTable.lynpy"] = UiKit.source("DataTable") + "\n# changed\n"
        with self.assertRaises(UiError) as ctx:
            RemoteRegistry.install("components/Data/DataTable/component/DataTable.lynpy", dest, REPO, "main", overwrite=True)
        self.assertIn("doesn't match", str(ctx.exception))
        with open(os.path.join(dest, "DataTable.lynpy"), encoding="utf-8") as fh:
            self.assertNotIn("# changed", fh.read())

        with open(os.path.join(dest, "DataTable.lynpy"), "a", encoding="utf-8") as fh:
            fh.write("\n# my edit\n")
        self.assertEqual(RemoteRegistry.verify_lock(lock_path), {"ui/components/DataTable.lynpy": "modified"})
        os.remove(os.path.join(dest, "DataTable.lynpy"))
        self.assertEqual(RemoteRegistry.verify_lock(lock_path), {"ui/components/DataTable.lynpy": "missing"})

    def test_install_pins_the_listed_commit(self) -> None:
        app = new_app(self.tmp)
        listing = RemoteRegistry.list(REPO, "main")
        self.gh.sha = SHA2  # the branch moved after the listing
        res = RemoteRegistry.install(
            listing["items"][1]["file"], UiKit.components_dir(app), REPO, "main", commit=listing["commit"]
        )
        self.assertEqual(res["commit"], SHA)
        self.assertEqual(res["branch"], "main")

    def test_refuses_components_that_do_not_compile_and_unreadable_locks(self) -> None:
        app = new_app(self.tmp)
        self.gh.files["components/Odd/Odd/component/Odd.lynpy"] = "def Odd():\n    return <div><span></div>\n"
        with self.assertRaises(UiError):
            RemoteRegistry.install("components/Odd/Odd/component/Odd.lynpy", UiKit.components_dir(app), REPO, "main")
        self.assertFalse(os.path.exists(os.path.join(UiKit.components_dir(app), "Odd.lynpy")))

        with open(os.path.join(app, "lyn-ui.lock.json"), "w", encoding="utf-8") as fh:
            fh.write("not json")
        with self.assertRaises(UiError):
            RemoteRegistry.install("components/Data/DataTable/component/DataTable.lynpy", UiKit.components_dir(app), REPO, "main")


class StudioUiKitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.app_dir = new_app(self.tmp)
        cfg = Config.load_file(self.app_dir)
        cfg.studio = True
        self.app = App(Project(cfg))
        self.tester = AppTester(self.app).with_header("X-Lyn-Studio", "1")
        self.gh = FakeGitHub(fake_repo())
        RemoteRegistry.set_fetcher(self.gh)

    def tearDown(self) -> None:
        RemoteRegistry.reset()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_page_has_the_ui_kit_tab(self) -> None:
        page = self.tester.get("/_lyn/studio").assert_ok()
        page.assert_see('data-tab="ui"').assert_see("function renderUi").assert_see("Online Explorer")

    def test_catalog_add_and_source(self) -> None:
        cat = self.tester.get("/_lyn/studio/api/ui/catalog").assert_ok().json
        self.assertEqual(sorted(c["name"] for c in cat["catalog"]), ["CrudPanel", "DataTable", "Pagination", "VirtualList"])
        self.assertTrue(all(c["hasDemo"] and not c["installed"] for c in cat["catalog"]))
        self.assertEqual(cat["componentsDir"], "ui/components")
        self.assertEqual(cat["defaultRepo"], REPO)

        self.tester.post_json("/_lyn/studio/api/ui/add", {"name": "DataTable"}).assert_ok().assert_json_path("path", "ui/components/DataTable.lynpy")
        self.tester.post_json("/_lyn/studio/api/ui/add", {"name": "DataTable"}).assert_status(400)
        cat = self.tester.get("/_lyn/studio/api/ui/catalog").json
        self.assertTrue(next(c for c in cat["catalog"] if c["name"] == "DataTable")["installed"])
        self.assertIn("DataTable", self.app.project.components, "the project picks up the new component")

        src = self.tester.get("/_lyn/studio/api/ui/source?name=crudpanel").assert_ok().json
        self.assertIn("def CrudPanel(", src["source"])
        self.assertIn("def Demo(", src["demo"])

    def test_export_only_project_files_and_install_only_json(self) -> None:
        res = self.tester.post_json("/_lyn/studio/api/ui/export", {"file": "ui/pages/about.lynpy", "version": "2.0.0"}).assert_ok()
        bundle = res.json["bundle"]
        self.assertEqual((bundle["name"], bundle["version"], bundle["language"]), ("About", "2.0.0", "python"))
        self.tester.post_json("/_lyn/studio/api/ui/export", {"file": "../../etc/passwd"}).assert_status(404)
        self.tester.post_json("/_lyn/studio/api/ui/export", {"file": "lyn.json"}).assert_status(404)

        bundle["name"] = "AboutCopy"
        self.tester.post_json("/_lyn/studio/api/ui/install", {"bundle": json.dumps(bundle)}).assert_ok()
        self.assertTrue(os.path.isfile(os.path.join(self.app_dir, "ui", "components", "AboutCopy.lynpy")))
        # A path is refused: Studio never reads files from this machine on a request's say-so
        path = os.path.join(self.tmp, "b.lyn-ui.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(bundle, fh)
        self.tester.post_json("/_lyn/studio/api/ui/install", {"bundle": path}).assert_status(400)

    def test_online_explorer_list_preview_install(self) -> None:
        data = self.tester.get(f"/_lyn/studio/api/ui/remote?repo={REPO}&branch=main").assert_ok().json
        self.assertEqual(data["commit"], SHA)
        self.assertEqual([i["installed"] for i in data["items"]], [False, False, False])
        prev = self.tester.get(
            f"/_lyn/studio/api/ui/remote/preview?repo={REPO}&branch={SHA}&file=components/Data/DataTable/docs/README.md"
        ).assert_ok().json
        self.assertIn("Docs for", prev["source"])
        self.tester.get(f"/_lyn/studio/api/ui/remote/preview?repo={REPO}&file=../secret.md").assert_status(400)

        res = self.tester.post_json(
            "/_lyn/studio/api/ui/remote/install",
            {"repo": REPO, "branch": "main", "commit": SHA, "file": "components/Navigation/Pagination/component/Pagination.lynpy"},
        ).assert_ok().json
        self.assertEqual(res["path"], "ui/components/Pagination.lynpy")
        self.assertEqual(res["lockFile"], "lyn-ui.lock.json")
        cat = self.tester.get("/_lyn/studio/api/ui/catalog").json
        self.assertEqual((cat["lock"]["entries"], cat["lock"]["problems"]), (1, {}))
        data = self.tester.get(f"/_lyn/studio/api/ui/remote?repo={REPO}&branch=main").json
        self.assertTrue(next(i for i in data["items"] if i["name"] == "Pagination")["installed"])

    def test_demo_needs_a_studio_post_and_is_served_sandboxed(self) -> None:
        res = self.tester.post_json("/_lyn/studio/api/ui/demo", {"kind": "builtin", "name": "DataTable"}).assert_ok().json
        url = res["url"]
        self.assertRegex(url, r"^/_lyn/studio/demo/[0-9a-f]{32}$")

        plain = AppTester(self.app)  # an iframe sends no custom header
        page = plain.get(url).assert_ok()
        page.assert_see('data-pe-comp="DataTable"').assert_see("Espresso Machine").assert_dont_see('<script src=')
        csp = page.header("content-security-policy") or ""
        self.assertIn("sandbox allow-scripts", csp)
        self.assertNotIn("allow-same-origin", csp)
        self.assertEqual(page.header("x-frame-options"), "SAMEORIGIN")

        plain.get("/_lyn/studio/demo/" + "0" * 32).assert_status(404)
        plain.get("/_lyn/studio/demo/../api/ui/catalog").assert_status(404)
        # Without Studio's header, nothing renders a demo
        plain.post_json("/_lyn/studio/api/ui/demo", {"kind": "builtin", "name": "DataTable"}).assert_status(403)

        remote = self.tester.post_json(
            "/_lyn/studio/api/ui/demo",
            {
                "kind": "remote",
                "repo": REPO,
                "branch": "main",
                "file": "components/Navigation/Pagination/component/Pagination.lynpy",
                "demo": "components/Navigation/Pagination/demo/Demo.lynpy",
            },
        ).assert_ok().json
        plain.get(remote["url"]).assert_ok().assert_see('aria-label="Pagination"')

    def test_demo_errors_are_reported(self) -> None:
        self.gh.files["components/Navigation/Pagination/demo/Demo.lynpy"] = "def NotDemo():\n    return <p>x</p>\n"
        res = self.tester.post_json(
            "/_lyn/studio/api/ui/demo",
            {
                "kind": "remote",
                "repo": REPO,
                "file": "components/Navigation/Pagination/component/Pagination.lynpy",
                "demo": "components/Navigation/Pagination/demo/Demo.lynpy",
            },
        ).assert_status(400)
        self.assertIn("Demo()", res.json["error"])

    def test_studio_ui_endpoints_stay_local(self) -> None:
        from lyn.http.request import Request

        req = Request.build(method="GET", path="/_lyn/studio/api/ui/catalog", headers={"x-lyn-studio": "1"}, remote_ip="10.0.0.5")
        self.assertEqual(self.app.handle(req).status, 404)


if __name__ == "__main__":
    unittest.main()
