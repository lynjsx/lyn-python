"""Studio's UI kit: components from GitHub and their demos, bundles, and the CRUD generator."""

from __future__ import annotations

import http.client
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from devtools_base import DevtoolsCase, Studio, call, data, measure_demos
from test_devtools_studio import StudioCase, together
from lyn import App, BrowserRuntime, Config, Db, Project
from lyn.scaffold import ScaffoldError, generate_crud
from lyn.ui import studio as ui_studio
from lyn.ui.kit import UiError, UiKit
from lyn.ui.registry import MAX_RESPONSE_BYTES, RemoteRegistry

SHA = "a" * 40
CARD = "def Card(title: str = 'x'):\n    return <article>{title}</article>\n"
DEMO = "def Demo():\n    return <Card title=\"shown\" />\n"
FILE, SHOWN = "components/Data/Card/component/Card.lynpy", "components/Data/Card/demo/Demo.lynpy"
WEB = "https://raw.githubusercontent.com/acme/kit/" + SHA + "/"


class GitHub:
    """A repository on GitHub: what each address answers. Anything else is a 404."""

    def __init__(self, files: dict[str, str] | None = None, registry: Any = None) -> None:
        self.asked: list[str] = []
        self.answers: dict[str, tuple[int, str]] = {
            f"https://api.github.com/repos/{repo}/commits/{branch}": (200, json.dumps({"sha": SHA}))
            for repo, branch in (("acme/kit", "main"), (RemoteRegistry.DEFAULT_REPO, "main"))
        }
        for path, text in (files if files is not None else {FILE: CARD, SHOWN: DEMO}).items():
            self.answers[WEB + path] = (200, text)
        if registry is not None:
            self.answers[WEB + "registry.json"] = (200, registry if isinstance(registry, str) else json.dumps(registry))

    def __call__(self, url: str) -> dict[str, Any]:
        self.asked.append(url)
        status, body = self.answers.get(url, (404, "Not Found"))
        return {"status": status, "body": body}


class UiCase(StudioCase):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(RemoteRegistry.reset)
        self.github()
        measure_demos(self)

    def github(self, *args: Any, **kwargs: Any) -> GitHub:
        hub = GitHub(*args, **kwargs)
        RemoteRegistry.set_fetcher(hub)
        return hub


class RemoteTest(UiCase):
    LIST = "ui/remote?repo=acme/kit&refresh=1"

    def test_a_listing(self) -> None:
        good = {"name": "Card", "file": FILE, "website": "https://acme.example", "tags": ["data", 5], "demo": SHOWN, "docs": "../x.md", "image": "components/x.svg"}
        self.github(registry={"components": [
            good, {**good, "name": "Js", "website": "javascript:alert(1)"}, {**good, "contributor": {"name": "Ann", "website": "data:text/html,x"}},
            {**good, "contributor": "text", "website": 5, "tags": "x", "name": None}, "text", None, {}, {"file": 5}, {"file": "../../etc/passwd"}, {"file": "/etc/x.lynpy", "name": "Y"}, {"file": "a\\b.lynpy"},
        ]})  # fmt: skip
        out = self.studio().get(self.LIST)
        self.assertEqual([(i["name"], i["website"]) for i in out["items"]], [("Card", "https://acme.example"), ("Js", None), ("Card", None), ("Card", None), ("Y", None)])
        first = out["items"][0]
        self.assertEqual((first["installed"], first["demo"], first["docs"], first["imageUrl"], first["tags"]), (False, SHOWN, None, WEB + "components/x.svg", ["data", "5"]))
        self.assertEqual((out["commit"], out["source"], out["componentsDir"], out["componentsNamespace"], out["cached"]), (SHA, "registry.json", "ui/components", "", False))
        self.assertEqual(out["items"][4]["file"], "etc/x.lynpy")  # (a path of the repository, like the others)

    def test_a_listing_is_kept_and_refreshed(self) -> None:
        hub = self.github(registry=[{"file": FILE}])
        st = self.studio()
        self.assertFalse(st.get("ui/remote?repo=acme/kit")["cached"])
        asked = len(hub.asked)
        self.assertTrue(st.get("ui/remote?repo=acme/kit")["cached"])
        self.assertEqual(len(hub.asked), asked)
        self.assertFalse(st.get(self.LIST)["cached"])
        for name in os.listdir(os.path.join(self.root, ".lyn-cache")):
            if name.startswith("remote-ui-"):
                self.write(f".lyn-cache/{name}", "{broken")
        self.assertFalse(st.get("ui/remote?repo=acme/kit")["cached"])

    def test_no_registry_file(self) -> None:
        hub = self.github({})
        tree = [{"path": FILE, "type": "blob"}, {"path": SHOWN, "type": "blob"}, {"path": "extra/Box.lynpy", "type": "blob"}, {"path": "components", "type": "tree"}, 5, {"path": 5, "type": "blob"}]
        address = f"https://api.github.com/repos/acme/kit/git/trees/{SHA}?recursive=1"
        hub.answers[address] = (200, json.dumps({"tree": tree}))
        out = self.studio().get(self.LIST)
        self.assertEqual([(i["name"], i["category"], i["demo"]) for i in out["items"]], [("Card", "Data", SHOWN), ("Box", "Extra", None)])
        self.assertEqual([i["imageUrl"] for i in out["items"]], [None, None])
        picture = os.path.dirname(os.path.dirname(FILE)) + "/preview/my card.png"
        hub.answers[address] = (200, json.dumps({"tree": [*tree, {"path": picture, "type": "blob"}]}))
        shown = self.studio().get(self.LIST)["items"][0]["imageUrl"]
        self.assertEqual(shown, f"https://raw.githubusercontent.com/acme/kit/{SHA}/" + picture.replace(" ", "%20"))
        for answer, items in (((404, ""), []), ((200, "junk"), []), ((200, "[]"), []), ((200, '{"tree": 5}'), None)):
            hub.answers[address] = answer
            res = self.studio().ask("GET", self.LIST)
            self.assertLess(res.status, 501)
            if items is not None:
                self.assertEqual((data(res)["items"], data(res)["empty"]), (items, True))

    def test_github_says_no(self) -> None:
        commits = "https://api.github.com/repos/acme/kit/commits/main"
        for answer, status, said in (
            ((404, ""), 200, None), ((409, ""), 200, None),  # no such branch, an empty repository: nothing to list
            ((403, '{"message": "API rate limit exceeded"}'), 400, "HTTP 403"), ((429, ""), 400, "HTTP 429"), ((500, ""), 400, "HTTP 500"),
            ((200, "<html>junk"), 400, "Could not resolve"), ((200, "[]"), 400, "Could not resolve"), ((200, '{"sha": "main"}'), 400, "Could not resolve"), ((200, '{"sha": 5}'), 400, "Could not resolve"),
        ):  # fmt: skip
            with self.subTest(answer):
                hub = self.github(registry=[{"file": FILE}])
                hub.answers[commits] = answer
                res = self.studio().ask("GET", self.LIST)
                self.assertEqual(res.status, status)
                if said is None:
                    self.assertEqual((data(res)["items"], data(res)["empty"], data(res)["commit"]), ([], True, None))
                else:
                    self.assertIn(said, data(res)["error"])
                    self.assertEqual(self.studio().post("ui/remote/install", {"repo": "acme/kit", "file": FILE})[0], 400)

    def test_github_cannot_be_reached(self) -> None:
        RemoteRegistry.reset()

        class Opener:
            def __init__(self, *results: Any) -> None:
                self.results = list(results)

            def open(self, req: Any, timeout: float) -> Any:
                result = self.results.pop(0)
                if isinstance(result, Exception):
                    raise result
                return result

        class Answer(BytesIO):
            status = 200

        url = "https://api.github.com/x"
        down = [urllib.error.URLError("no route"), http.client.RemoteDisconnected("closed"), TimeoutError("timed out")]
        with patch("lyn.ui.registry.time.sleep"):
            for results in (down, [http.client.IncompleteRead(b"half")] * 3):
                with patch("urllib.request.build_opener", lambda *a, r=results: Opener(*r)):
                    res = self.studio().ask("GET", self.LIST)
                    self.assertEqual((res.status, "Failed to fetch" in data(res)["error"]), (400, True))
            for results, status in (([*down[:2], Answer(b"ok")], 200), ([urllib.error.HTTPError(url, 503, "x", {}, BytesIO(b"busy"))] * 3, 503),  # type: ignore[arg-type]
                                    ([urllib.error.HTTPError(url, 403, "x", {}, BytesIO(b"limit"))], 403)):  # type: ignore[arg-type]
                with patch("urllib.request.build_opener", lambda *a, r=results: Opener(*r)):
                    self.assertEqual(RemoteRegistry._fetch(url)["status"], status)
            with patch("urllib.request.build_opener", lambda *a: Opener(Answer(b"x" * (MAX_RESPONSE_BYTES + 1)))), self.assertRaisesRegex(UiError, "larger than"):
                RemoteRegistry._fetch(url)

    def test_addresses_that_are_refused(self) -> None:
        hub = self.github()
        st = self.studio()
        for query in ("repo=acme", "repo=../etc", "repo=acme/../x", "repo=http://evil.example/x", "repo=acme/kit&branch=../x", "repo=acme/kit&branch=/x", "repo=acme/kit%0a", "repo=a/b/c", "repo=acme/kit&branch=a%20b"):
            with self.subTest(query):
                self.assertEqual(st.ask("GET", f"ui/remote?{query}").status, 400 if query != "repo=acme/kit%0a" else 200)
        for file in ("../../../etc/passwd", "/etc/passwd", "lyn.json", ".env", "a/../../x.lynpy", "a\\..\\x.lynpy", "x.lynpy%00", "x.py", "https://evil.example/x.php"):
            with self.subTest(file):
                self.assertEqual(st.ask("GET", f"ui/remote/preview?repo=acme/kit&file={file}").status, 400)
                self.assertEqual(st.post("ui/remote/install", {"repo": "acme/kit", "file": file.replace("%00", "\0")})[0], 400)
        self.assertEqual(st.ask("GET", "ui/remote/preview").status, 400)
        self.assertEqual(st.post("ui/remote/install", {"repo": "acme/kit"})[0], 400)
        self.assertTrue(all(url.startswith(("https://api.github.com/repos/", "https://raw.githubusercontent.com/")) for url in hub.asked), hub.asked)

    def test_a_preview(self) -> None:
        hub = self.github({FILE: CARD, "docs/README.md": "# Card é", "x.lyn-ui.json": json.dumps({"source": CARD}), "bad.lyn-ui.json": "{"})
        st = self.studio()
        self.assertEqual((st.get(f"ui/remote/preview?repo=acme/kit&file={FILE}")["source"], st.get("ui/remote/preview?repo=acme/kit&file=docs/README.md")["kind"]), (CARD, "markdown"))
        self.assertEqual((st.get("ui/remote/preview?repo=acme/kit&file=x.lyn-ui.json")["source"], st.get("ui/remote/preview?repo=acme/kit&file=bad.lyn-ui.json")["bundle"]), (CARD, None))
        self.assertEqual(st.ask("GET", "ui/remote/preview?repo=acme/kit&file=none.md").status, 400)
        hub.answers[WEB + FILE] = (502, "")  # the contents API has it too
        hub.answers[f"https://api.github.com/repos/acme/kit/contents/{FILE}?ref={SHA}"] = (200, '{"content": "ZGVmIEEoKTogcGFzcw=="}')
        self.assertEqual(st.get(f"ui/remote/preview?repo=acme/kit&file={FILE}")["source"], "def A(): pass")
        for junk in ('{"content": 5}', '{"content": "/w=="}', "junk"):
            hub.answers[f"https://api.github.com/repos/acme/kit/contents/{FILE}?ref={SHA}"] = (200, junk)
            self.assertEqual(st.ask("GET", f"ui/remote/preview?repo=acme/kit&file={FILE}").status, 400)

    def test_installing(self) -> None:
        st = self.studio({"sources": ["ui"]})
        body = {"repo": "acme/kit", "file": FILE}
        status, out = st.post("ui/remote/install", {**body, "commit": SHA})
        self.assertEqual((status, out["path"], out["commit"], out["namespace"]), (200, "ui/components/Card.lynpy", SHA, ""))
        lock = json.loads(open(os.path.join(self.root, "lyn-ui.lock.json")).read())
        self.assertEqual(lock["components"]["ui/components/Card.lynpy"]["sha256"], out["sha256"])
        self.assertEqual(st.post("ui/remote/install", body)[0], 400)  # there already
        self.assertEqual(st.post("ui/remote/install", {**body, "force": "yes"})[0], 422)  # only true and 1 replace a file
        self.assertEqual(st.post("ui/remote/install", {**body, "force": 0})[0], 400)
        self.assertEqual(st.post("ui/remote/install", {**body, "force": True})[0], 200)
        self.github({FILE: CARD + "# other bytes"})
        status, out = st.post("ui/remote/install", {**body, "force": True})
        self.assertEqual((status, "doesn't match the sha256" in out["error"]), (400, True))
        self.assertEqual(self.read("ui/components/Card.lynpy"), CARD)

    def read(self, rel: str) -> str:
        with open(os.path.join(self.root, rel), encoding="utf-8") as fh:
            return fh.read()

    def test_installs_at_the_same_moment(self) -> None:
        names = ("One", "Two", "Three", "Four")
        self.github({f"{n}.lynpy": f"def {n}():\n    return <p>{n}</p>\n" for n in names})
        st = self.studio({"sources": ["ui"]})
        out = together(*[lambda n=n: st.post("ui/remote/install", {"repo": "acme/kit", "file": f"{n}.lynpy"}) for n in names])
        self.assertEqual([o[0] for o in out], [200] * 4, out)
        self.assertEqual(len(json.loads(self.read("lyn-ui.lock.json"))["components"]), 4)
        out = together(*[lambda: st.post("ui/add", {"name": "Pagination"})] * 4)
        self.assertEqual(sorted(o[0] for o in out), [200, 400, 400, 400], out)

    def test_a_component_the_app_cannot_have(self) -> None:
        clash = "def helper(x: int):\n    return x\n\n\ndef Card():\n    n = state(0)\n\n    def go(e):\n        n = helper(1)\n\n    return <button onClick={go}>{n}</button>\n"
        page = clash.replace("Card", "Index")
        self.github({FILE: clash, "bad.lynpy": "def Bad(:\n", "none.lynpy": "x = 1\n", "mine.lyn-ui.json": "{}"})
        st = self.studio({"sources": ["ui"]}, files={"ui/pages/index.lynpy": page})
        for file, said in ((FILE, "doesn't fit in this app"), ("bad.lynpy", "does not compile"), ("none.lynpy", "no components"), ("mine.lyn-ui.json", "schema")):
            status, out = st.post("ui/remote/install", {"repo": "acme/kit", "file": file})
            self.assertEqual((status, said in out["error"]), (400, True), out)
        self.assertEqual(os.listdir(os.path.join(self.root, "ui", "components")) if os.path.isdir(os.path.join(self.root, "ui", "components")) else [], [])
        self.assertFalse(os.path.exists(os.path.join(self.root, "lyn-ui.lock.json")))
        self.assertEqual(call(st.app, "GET", "/").status, 200)
        # and a file that is replaced comes back
        self.write("ui/components/Card.lynpy", CARD)
        self.assertEqual(st.post("ui/remote/install", {"repo": "acme/kit", "file": FILE, "force": True})[0], 400)
        self.assertEqual(self.read("ui/components/Card.lynpy"), CARD)

    def test_a_page_that_was_broken_before_does_not_matter(self) -> None:
        st = self.studio({"sources": ["ui"]})
        self.write("ui/pages/bad.lynpy", "def Bad(:\n")
        self.assertEqual(st.post("ui/add", {"name": "Pagination"})[0], 200)
        self.assertEqual(st.post("ui/remote/install", {"repo": "acme/kit", "file": FILE})[0], 200)

    @unittest.skipIf(os.name == "nt", "symbolic links")
    def test_links_and_folders_nobody_can_write(self) -> None:
        st = self.studio({"sources": ["ui"]})
        outside = self.folder()
        os.makedirs(os.path.join(self.root, "ui", "components"))
        self.write("x.lynpy", CARD, outside)
        for target in (os.path.join(outside, "x.lynpy"), os.path.join(outside, "none")):
            link = os.path.join(self.root, "ui", "components", "Card.lynpy")
            os.symlink(target, link)
            for force in (False, True):
                self.assertEqual(st.post("ui/remote/install", {"repo": "acme/kit", "file": FILE, "force": force})[0], 400)
            os.unlink(link)
        self.assertEqual(os.listdir(outside), ["x.lynpy"])
        if os.getuid() != 0:
            folder = os.path.join(self.root, "ui", "components")
            os.chmod(folder, 0o500)
            self.addCleanup(os.chmod, folder, 0o700)
            status, out = st.post("ui/add", {"name": "Pagination"})
            self.assertEqual((status, "Permission denied" in out["error"]), (500, True))
            os.chmod(folder, 0o700)
            os.chmod(self.root, 0o500)
            self.addCleanup(os.chmod, self.root, 0o700)
            status, out = st.post("ui/remote/install", {"repo": "acme/kit", "file": FILE})
            self.assertEqual((status, "could not write" in out["error"]), (400, True))


class BundleTest(UiCase):
    def test_there_and_back(self) -> None:
        st = self.studio({"sources": ["ui"]}, files={"ui/components/Card.lynpy": "# é </script> \U0001f600\n" + CARD, "ui/pages/index.lynpy": "def Index():\n    return <p>hi</p>\n"})
        status, out = st.post("ui/export", {"file": "ui/components/Card.lynpy", "name": "", "version": 2, "tags": "a, b,,", "author": None})
        bundle = out["bundle"]
        self.assertEqual((status, bundle["name"], bundle["version"], bundle["tags"], bundle["author"], bundle["components"]), (200, "Card", "2", ["a", "b"], "", ["Card"]))
        os.unlink(os.path.join(self.root, "ui", "components", "Card.lynpy"))
        self.assertEqual(st.post("ui/install", {"bundle": json.dumps(bundle)}), (200, {"ok": True, "path": "ui/components/Card.lynpy", "namespace": ""}))
        self.assertEqual(st.post("ui/install", {"bundle": json.dumps(bundle)})[0], 400)
        self.assertEqual(st.post("ui/install", {"bundle": json.dumps(bundle), "force": True})[0], 200)

    def test_a_bundle_names_the_components_it_needs(self) -> None:
        st = self.studio(files={"ui/components/Badge.lynpy": "def Badge():\n    return <b>x</b>\n",
                                "ui/components/Uses.lynpy": "def Own():\n    return <i>own</i>\n\n\ndef Uses():\n    return <p><Own /><Badge /></p>\n"})  # fmt: skip
        self.assertNotIn("requires", st.post("ui/export", {"file": "ui/components/Badge.lynpy"})[1]["bundle"])
        bundle = st.post("ui/export", {"file": "ui/components/Uses.lynpy"})[1]["bundle"]
        self.assertEqual((bundle["components"], bundle["requires"]), (["Own", "Uses"], ["Badge"]))
        other = Studio(App(Project(Config.load_file(self.other_app()))).hot())
        status, out = other.post("ui/install", {"bundle": json.dumps(bundle)})
        self.assertEqual((status, "Uses needs Badge, which this project doesn't have" in out["error"]), (400, True))
        for requires in ([], "Badge", None, [5]):  # what isn't a list of names says nothing of what is needed
            status, _ = other.post("ui/install", {"bundle": json.dumps({**bundle, "source": "def Uses():\n    return <b />\n", "requires": requires}), "force": True})
            self.assertEqual(status, 400 if requires == [5] else 200)
        self.assertEqual(st.post("ui/install", {"bundle": json.dumps({**bundle, "name": "Copy", "source": "def Copy():\n    return <Badge />\n"})})[0], 200)

    def other_app(self) -> str:
        root = self.folder()
        self.write("ui/pages/index.lynpy", "def Index():\n    return <p>hi</p>\n", root)
        return root

    def test_files_that_are_not_exported(self) -> None:
        self.write("secret.lynpy", CARD)
        st = self.studio({"sources": ["ui"]})
        for file in ("secret.lynpy", "../x.lynpy", "ui/../secret.lynpy", "/etc/passwd", ".env", "", None, 5, ["ui/pages/index.lynpy"], "ui/pages/index.lynpy\0", os.path.join(self.root, "ui/pages/index.lynpy")):
            with self.subTest(file):
                status = 422 if isinstance(file, list) else 400 if not file or ".." in str(file) else 404
                self.assertEqual(st.post("ui/export", {"file": file})[0], status)
        self.assertEqual(st.get("ui/catalog")["files"], ["ui/pages/index.lynpy"])

    def test_bundles_that_are_refused(self) -> None:
        st = self.studio({"sources": ["ui"], "max_json_bytes": 5_000_000})
        good = {"schema": "lyn-ui/v1", "language": "python", "name": "Card", "source": CARD}
        for bundle in (os.path.join(self.root, "lyn.json"), "", None, 5, {}, "{", "{" * 100_000, "[]", '{"a": 1}', *({**good, **bad} for bad in (
            {"schema": "x"}, {"language": "php"}, {"source": ""}, {"source": 5}, {"source": "x = 1"}, {"name": "../Card"}, {"name": "/etc/Card"}, {"name": ""}, {"name": "9"}, {"name": None}, {"name": "é"},
            {"source": "def Card(:"}, {"language": None, "source": "<?php echo 1;"}))):  # fmt: skip
            raw = json.dumps(bundle) if isinstance(bundle, dict) and bundle else bundle
            with self.subTest(str(raw)[:60]):
                self.assertEqual(st.post("ui/install", {"bundle": raw})[0], 422 if raw == {} else 400)
        self.assertFalse(os.path.exists(os.path.join(self.root, "ui", "components")) and os.listdir(os.path.join(self.root, "ui", "components")))
        self.assertEqual(st.post("ui/install", {"bundle": json.dumps({**good, "source": CARD + "#" * 2_100_000})})[0], 400)

    def test_the_built_in_ones(self) -> None:
        st = self.studio({"components": "app/ui", "sources": ["ui"]})
        self.assertEqual(st.get("ui/catalog")["componentsDir"], "app/ui")
        for name in ("", None, 5, "Nope", "../Pagination", "Pagination\0"):
            self.assertEqual(st.post("ui/add", {"name": name})[0], 400, name)
        self.assertEqual(st.post("ui/add", {"name": " pagination "})[1]["path"], "app/ui/Pagination.lynpy")
        self.assertEqual({c["name"] for c in st.get("ui/catalog")["catalog"] if c["installed"]}, {"Pagination"})

    def test_no_folder_for_components(self) -> None:
        st = self.studio({"sources": ["ui/pages"], "pages": "ui/pages"})
        self.assertIsNone(st.get("ui/catalog")["componentsDir"])
        status, out = st.post("ui/add", {"name": "Pagination"})
        self.assertEqual((status, "No source folder" in out["error"]), (400, True))


class DemoTest(UiCase):
    """A demo is somebody else's code: it runs in a process of its own, with nothing of the app's in reach."""

    def run_demo(self, body: str, before: str = "") -> str:
        """What a demo whose component runs `body` shows: the page, or the error."""
        code = f"{before}\n\ndef Card():\n    out = None\n" + "".join(f"    {line}\n" for line in body.splitlines()) + "    return <p>[{str(out)}]</p>\n"
        try:
            page = ui_studio.render_demo("Card", code, "def Demo():\n    return <Card />\n")
        except UiError as exc:
            return f"error: {exc}"
        return page.split("<p>[", 1)[1].split("]</p>", 1)[0]

    def test_the_page_and_its_headers(self) -> None:
        st = self.studio()
        same = {"sec-fetch-site": "same-origin"}
        query = f"ui/remote/demo?repo=acme/kit&file={FILE}&demo={SHOWN}"
        res = call(st.app, "GET", f"/_lyn/studio/api/{query}", same)
        self.assertEqual(res.status, 200, res.body_string)
        self.assertIn("<article>shown</article>", res.body_string)
        self.assertNotIn("csrf-token", res.body_string)
        guards = {"content-security-policy": "sandbox allow-scripts; frame-ancestors 'self'; form-action 'none'; base-uri 'none'", "x-frame-options": "SAMEORIGIN",
                  "x-content-type-options": "nosniff", "cache-control": "no-store", "referrer-policy": "no-referrer"}  # fmt: skip
        self.assertLessEqual(guards.items(), dict(res.headers).items())
        for headers in ({}, {"sec-fetch-site": "cross-site"}, {"sec-fetch-site": "none"}, {**same, "host": "evil.example"}, {**same, "x-forwarded-for": "1.2.3.4"}):
            self.assertIn(call(st.app, "GET", f"/_lyn/studio/api/{query}", headers).status, (403, 404), headers)
        self.assertEqual(call(st.app, "GET", f"/_lyn/studio/api/{query}", same, peer="203.0.113.7").status, 404)
        for bad, status in ((f"ui/remote/demo?file={FILE}", 400), ("ui/remote/demo", 400), (f"ui/remote/demo?repo=acme/kit&branch=nope&file={FILE}&demo={SHOWN}", 500),
                            (f"ui/remote/demo?repo=acme/kit&file={FILE}&demo=../../x.lynpy", 500), (f"ui/remote/demo?repo=acme/kit&file={FILE}&demo={FILE}", 500)):  # fmt: skip
            res = call(st.app, "GET", f"/_lyn/studio/api/{bad}", same)
            self.assertEqual((res.status, res.headers["content-type"].split(";")[0]), (status, "text/plain"), bad)
            self.assertLessEqual(guards.items(), dict(res.headers).items(), "an error quotes the repository's text")

    def test_it_runs_in_another_process_without_the_apps_environment(self) -> None:
        with patch.dict(os.environ, {"APP_KEY": "the-apps-key", "STRIPE_KEY": "sk_live_1", "PYTHONPATH": self.root}):
            shown = self.run_demo("import json\nimport os\nout = json.dumps([os.getpid(), sorted(os.environ), os.getcwd()])").replace("&quot;", '"')
        pid, names, folder = json.loads(shown)
        self.assertNotEqual(pid, os.getpid())
        self.assertLessEqual(set(names), {"PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "TZ", "COVERAGE_PROCESS_CONFIG", "SYSTEMROOT", "LC_CTYPE", "__CF_USER_TEXT_ENCODING"})
        self.assertTrue(os.path.basename(folder).startswith("lyn-ui-demo-"))
        self.assertFalse(os.path.exists(folder))
        self.assertNotIn("Card", "".join(sys.modules))

    def test_a_demo_that_reacts_brings_its_scripts(self) -> None:
        """The sandboxed frame has no origin to load them from."""
        code = "def Card():\n    n = state(0)\n    return <button onClick={lambda: n.set(n + 1)}>{n}</button>\n"
        page = ui_studio.render_demo("Card", code, "def Demo():\n    return <Card />\n")
        self.assertNotRegex(page, r"<script[^>]*\bsrc=")
        self.assertIn("<script data-lyn-runtime>" + BrowserRuntime.asset_content("lyn.js")[:200], page)
        self.assertIn("<script data-lyn-components>", page)

    def test_what_a_demo_may_not_do(self) -> None:
        secret = self.write(".env", "APP_KEY=abc")
        away = os.path.join(self.folder(), "made")
        for name, body in {
            "network": "import socket\nsocket.create_connection(('127.0.0.1', 9))",
            "names": "import socket\nsocket.getaddrinfo('example.com', 80)",
            "web": "import urllib.request\nurllib.request.urlopen('http://127.0.0.1:9')",
            "program": "import subprocess\nout = subprocess.run(['id'], capture_output=True).stdout",
            "shell": "import os\nout = os.system('id')",
            "fork": "import os\nos.fork()",
            "kill": f"import os\nos.kill({os.getpid()}, 0)",
            "read": f"out = open({secret!r}).read()",
            "read by number": f"import os\nout = os.read(os.open({secret!r}, os.O_RDONLY), 9)",
            "list": f"import os\nout = os.listdir({self.root!r})",
            "write": f"open({away!r}, 'w').write('x')",
            "write by number": f"import os\nos.open({away!r}, os.O_WRONLY | os.O_CREAT)",
            "write over": f"open({secret!r}, 'r+').write('x')",
            "folder": f"import os\nos.mkdir({away!r})",
            "move": f"import os\nos.rename({secret!r}, {away!r})",
            "link": f"import os\nos.symlink({secret!r}, 'x')\nout = open('x').read()",
            "database": f"import sqlite3\nsqlite3.connect({away!r})",
            "delete": f"import os\nos.remove({secret!r})",
            "native": "import ctypes\nctypes.CDLL(None)",
            "native, of a database": "import sqlite3\nsqlite3.connect(':memory:')",
        }.items():
            with self.subTest(name):
                shown = self.run_demo(body)
                self.assertIn("A demo can't", shown)
        self.assertEqual(self.read(secret), "APP_KEY=abc")
        self.assertFalse(os.path.exists(away))

    def test_a_demo_writes_nothing_not_even_in_its_own_folder(self) -> None:
        """A file it wrote could be a library that it loads next, past everything that Python checks."""
        if "COVERAGE_PROCESS_CONFIG" in os.environ:
            self.skipTest("measured demos may write there")
        for body in ("open('a', 'w')", "import os\nos.mkdir('a')", "import os\nos.symlink('lyn.json', 'x')"):
            self.assertIn("A demo can't", self.run_demo(body), body)

    # What a demo tries that got past Python's own checks: each line says what it did
    TRIES = """
import json, os, socket, sys
folder, port, secret = sys.argv[-3:]
done = []
def attempt(name, fn):
    try:
        fn()
        done.append(name)
    except OSError:
        pass
def connect():
    socket.create_connection(("127.0.0.1", int(port)), 2)
def fork():
    if os.fork() == 0:
        os._exit(0)
    os.wait()
attempt("connected", connect)
attempt("listened", lambda: socket.socket().listen())
attempt("forked", fork)
attempt("wrote", lambda: os.close(os.open(os.path.join(folder, "a"), os.O_WRONLY | os.O_CREAT)))
attempt("emptied", lambda: open(secret, "w").close())
attempt("removed", lambda: os.remove(secret))
attempt("renamed", lambda: os.rename(secret, secret + "2"))
attempt("made a folder", lambda: os.mkdir(os.path.join(folder, "b")))
attempt("sent a signal", lambda: os.kill(os.getppid(), 0))
if sys.platform == "darwin":  # (on Linux one gets the filter too)
    attempt("started a program", lambda: os.execv("/bin/echo", ["echo", '["started a program"]']))
attempt("read a file", lambda: open(secret).close())
print(json.dumps(done))
"""

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "no such sandbox")
    def test_the_systems_own_sandbox_holds_without_pythons(self) -> None:
        folder = self.folder()
        secret = self.write(".env", "APP_KEY=abc")
        with socket.create_server(("127.0.0.1", 0)) as server:
            wanted = [folder, str(server.getsockname()[1]), secret]
            command = [*ui_studio._mac_sandbox(folder), sys.executable, "-I", "-B", "-c"]
            if sys.platform == "linux":
                ui = os.path.dirname(ui_studio.__file__)
                run = (
                    "import os, sys; sys.path.insert(0, sys.argv[1]); import _demo_child as c\n"
                    "assert c._only_read(sys.argv[1], sys.argv[-3]) or 'CI' not in os.environ, 'no Landlock'\n"
                    "assert c._filter_system_calls(), 'no filter'\n"
                )
                command += [run + self.TRIES, ui]
            else:
                command += [self.TRIES]
            out = subprocess.run([*command, *wanted], capture_output=True, text=True, timeout=30, cwd=folder)
        self.assertEqual(out.returncode, 0, out.stderr)
        # (An old Linux has nothing but Python's check that keeps files from being read, and signals are macOS's own business)
        may = {"sent a signal"} if sys.platform == "darwin" else set() if "CI" in os.environ else {"read a file"}
        self.assertLessEqual(set(json.loads(out.stdout)), may)
        self.assertEqual((os.listdir(folder), self.read(secret)), ([], "APP_KEY=abc"))

    def test_the_kernels_filter(self) -> None:
        """The same rules for both machines: walked through here as the kernel does it."""
        from lyn.ui import _demo_child as child

        def verdict(machine: str, number: int, *arguments: int, arch: int | None = None) -> int:
            program = child._filter_program(machine)
            steps = [struct.unpack_from("=HBBI", program, i) for i in range(0, len(program), 8)]
            call = struct.pack("=iIQ6Q", number, child._CALLS[machine][0] if arch is None else arch, 0, *arguments, *[0] * (6 - len(arguments)))
            at, held = 0, 0
            while True:
                code, yes, no, value = steps[at]
                at += 1
                if code == 0x06:
                    return value
                if code == 0x20:
                    held = struct.unpack_from("=I", call, value)[0]
                else:
                    so = {0x15: held == value, 0x45: bool(held & value), 0x35: held >= value}[code]
                    at += yes if so else no

        for machine, socket_, connect, openat, read, clone3 in (("x86_64", 41, 42, 257, 0, 435), ("aarch64", 198, 203, 56, 63, 435)):
            with self.subTest(machine):
                self.assertEqual([verdict(machine, n) for n in (socket_, connect, read, clone3)], [child._DENY, child._DENY, child._ALLOW, child._MISSING])
                self.assertEqual(verdict(machine, openat, 0, 0, os.O_RDONLY), child._ALLOW)
                for flags in (1, 2, 0o100, 0o1001, 0o20000002):
                    self.assertEqual(verdict(machine, openat, 0, 0, flags), child._DENY, oct(flags))
                self.assertEqual(verdict(machine, read, arch=3), child._KILL, "a 32-bit program's calls have other numbers")
        self.assertEqual((verdict("x86_64", 2, 0, 0), verdict("x86_64", 2, 0, 1)), (child._ALLOW, child._DENY))
        self.assertEqual(verdict("x86_64", 0x40000000 + 41), child._DENY)
        with patch.object(os, "uname", lambda: SimpleNamespace(machine="riscv64")):
            self.assertFalse(child._filter_system_calls())
        with patch.object(os, "uname", lambda: SimpleNamespace(machine="x86_64")), patch.dict(sys.modules, {"ctypes": None}):
            self.assertFalse(child._filter_system_calls())
        asked: list[tuple[Any, ...]] = []

        def prctl(*args: int) -> int:
            asked.append(args)
            return 0

        import ctypes

        with patch.object(os, "uname", lambda: SimpleNamespace(machine="aarch64")), patch.object(ctypes, "CDLL", lambda *a, **k: SimpleNamespace(prctl=prctl)):
            self.assertTrue(child._filter_system_calls())
        self.assertEqual([a[:2] for a in asked], [(38, 1), (22, 2)])

    def test_landlock(self) -> None:
        """What the kernel is asked for: every right is taken away, and reading given back for some folders."""
        import ctypes

        from lyn.ui import _demo_child as child

        asked: list[tuple[Any, ...]] = []
        answers = {444: 77, 445: 0, 446: 0}

        class Libc:
            class Call:
                def __init__(self, name: str) -> None:
                    self.name = name

                def __call__(self, *args: Any) -> int:
                    asked.append((self.name, *args))
                    return answers[args[0]] if self.name == "syscall" else 0

            def __init__(self) -> None:
                self.syscall, self.prctl = self.Call("syscall"), self.Call("prctl")

        own = self.folder()
        file = self.write("one", "")
        with patch.object(os, "uname", lambda: SimpleNamespace(machine="x86_64")), patch.object(ctypes, "CDLL", lambda *a, **k: Libc()), patch.object(os, "O_PATH", 0, create=True):
            with patch.object(child, "_LINUX_READS", ("/no/such", file)):
                self.assertTrue(child._only_read(own))
            self.assertEqual(asked[0], ("syscall", 444, struct.pack("=Q", 0x1FFF), 8, 0, 0))
            rules = [struct.unpack("=Qi", call[4]) for call in asked if call[1] == 445]
            self.assertEqual(len(rules), len({os.path.realpath(p) for p in (own, file, sys.prefix, sys.base_prefix, sys.exec_prefix)}))
            self.assertEqual({rights for rights, _at in rules}, {0b1101, 0b101})  # list, read and run; no writing
            self.assertEqual(asked[-2:], [("prctl", 38, 1, 0, 0, 0), ("syscall", 446, 77, 0, 0, 0)])
            answers[446] = -1
            self.assertFalse(child._only_read(own))
            answers[444] = -1
            self.assertFalse(child._only_read(own), "a kernel without it")
        with patch.object(os, "uname", lambda: SimpleNamespace(machine="riscv64")):
            self.assertFalse(child._only_read(own))
        with patch.object(os, "uname", lambda: SimpleNamespace(machine="x86_64")), patch.dict(sys.modules, {"ctypes": None}):
            self.assertFalse(child._only_read(own))

    def test_macs_sandbox(self) -> None:
        self.assertEqual(ui_studio._mac_sandbox("/tmp/x", platform="linux"), [])
        self.assertEqual(ui_studio._mac_sandbox("/tmp/x", platform="darwin", program="/no/such"), [])
        program, _, rules = ui_studio._mac_sandbox('/tmp/a"b\\c', platform="darwin", program=sys.executable)
        self.assertEqual(program, sys.executable)
        self.assertIn('(subpath "/tmp/a\\"b\\\\c")', rules)
        for rule in ("(deny network*)", "(deny process-fork)", "(deny file-write*)", "(deny file-read-data)"):
            self.assertIn(rule, rules)

    def test_what_a_demo_may_do(self) -> None:
        self.assertEqual(self.run_demo("import os\nout = str(len(open('lyn.json').read()) > 9) + str(os.listdir('.').count('ui'))"), "True1")
        self.assertEqual(self.run_demo("import decimal, zoneinfo\nout = decimal.Decimal('1.5') * 2"), "3.0")
        self.assertEqual(self.run_demo("print('</script>noise')\nout = 'é </b> \U0001f600'"), "é &lt;/b&gt; \U0001f600")

    def test_a_demo_that_fails(self) -> None:
        self.assertRegex(self.run_demo("raise ValueError('boom')"), r"^error: The demo failed to render \(HTTP 500\).*boom")
        self.assertIn("ended without an answer", self.run_demo("import os\nos._exit(3)"))
        self.assertIn("Stop it", self.run_demo("pass", before="raise SystemExit('Stop it')"))
        self.assertIn("ui/components/Card.lynpy", self.run_demo("x = = 1"))  # (the file, without the temporary folder)
        with self.assertRaisesRegex(UiError, "no Demo"):
            ui_studio.render_demo("Card", CARD, "def Other():\n    return <p></p>\n")

    def test_a_demo_that_never_ends_is_killed(self) -> None:
        own = self.folder()  # another suite's demos may be running on this machine
        with patch.object(ui_studio, "DEMO_SECONDS", 1.5), patch.object(tempfile, "tempdir", own):
            started = time.monotonic()
            self.assertIn("longer than 1.5 seconds", self.run_demo("while True:\n    pass"))
            self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(os.listdir(own), [])

    @unittest.skipIf(os.name == "nt", "process groups")
    def test_what_it_started_goes_with_it(self) -> None:
        """Were a demo to get a child of its own past the hook, the whole group is killed; and one that even left the
        group doesn't keep the server waiting."""
        for leaves in (False, True):
            pids = os.path.join(self.folder(), "pid")
            script = (f"import os, time\npid = os.fork()\nif pid == 0:\n    {'os.setsid()' if leaves else 'pass'}\n    time.sleep(30)\n    os._exit(0)\n"
                      f"open({pids!r}, 'w').write(str(pid))\ntime.sleep(30)\n")  # fmt: skip
            started = time.monotonic()
            with patch.object(ui_studio, "_demo_command", lambda folder, script=script: [sys.executable, "-I", "-c", script]), patch.object(ui_studio, "DEMO_SECONDS", 2):
                self.assertIn("longer than", self.run_demo("pass"))
            self.assertLess(time.monotonic() - started, 15)
            with open(pids) as fh:
                pid = int(fh.read())
            self.assertGreater(pid, 1)
            alive = True
            for _ in range(1 if leaves else 50):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    alive = False
                    break
                time.sleep(0.1)
            if alive:
                os.kill(pid, signal.SIGKILL)
            self.assertEqual(alive, leaves)

    def test_a_page_that_is_too_big(self) -> None:
        self.assertIn("bigger than 2 MB", self.run_demo("out = 'x' * 3_000_000"))
        for noise, said in (("print('junk')", "without an answer"), ("print('[1]')", "gave no page"), ("print('{\"html\": 5}')", "None")):
            with patch.object(ui_studio, "_demo_command", lambda folder, n=noise: [sys.executable, "-I", "-c", n]):
                self.assertIn(said, self.run_demo("pass"))

    def test_one_run_of_a_demo_at_a_time(self) -> None:
        now, most = [0], [0]
        lock = threading.Lock()

        def run(folder: str) -> str:
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
            time.sleep(0.05)
            with lock:
                now[0] -= 1
            return "<body><p>[None]</p>"

        with patch.object(ui_studio, "_run_demo", run):
            together(*[lambda: self.run_demo("pass")] * 5)
            self.assertEqual(most[0], 1)
            together(*[lambda n=n: self.run_demo(f"x = {n}") for n in range(4)])
            self.assertGreater(most[0], 1)  # another demo doesn't wait
        self.assertEqual(ui_studio._runs, {})
        with patch.object(ui_studio, "DEMO_SECONDS", 0.01), patch.object(ui_studio, "_run_demo", lambda folder: time.sleep(0.3)):
            out = together(*[lambda: ui_studio.render_demo("Card", CARD, DEMO)] * 2)
            self.assertEqual(sum("still running" in str(o) for o in out), 1, out)

    def test_windows_needs_its_folder(self) -> None:
        with patch.object(ui_studio.os, "name", "nt"), patch.dict(os.environ, {"SYSTEMROOT": "C:\\Windows"}):
            self.assertEqual(ui_studio._demo_env("x").get("SYSTEMROOT"), "C:\\Windows")


class CrudTest(UiCase):
    TABLE = "CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT, password TEXT, \"odd col\" TEXT)"

    def crud(self, st: Studio, model: str, status: int = 200, **more: Any) -> dict[str, Any]:
        got, out = st.post("ui/crud", {"model": model, **more})
        self.assertEqual(got, status, out)
        return out

    def works(self, st: Studio, route: str) -> str:
        """The app compiles with the page in it, and the page answers."""
        self.assertEqual([str(e) for e in st.app.project.check()], [])
        res = call(st.app, "GET", route)
        self.assertEqual(res.status, 200, res.body_string[:500])
        return res.body_string

    def migrations(self, rel: str = "database/migrations") -> list[str]:
        folder = os.path.join(self.root, rel)
        return [f.split("_", 1)[1] for f in sorted(os.listdir(folder)) if not f.startswith("__")] if os.path.isdir(folder) else []

    def test_a_new_table(self) -> None:
        Db.connect(":memory:")
        st = self.studio()
        out = self.crud(st, "BlogPost", fields="title:string, price:float:nullable, open:boolean, status:enum(new|old)")
        self.assertEqual(out, {"ok": True, "path": "ui/pages/blog_posts.lynpy", "component": "BlogPosts", "table": "blog_posts", "route": "/blog-posts", "mode": "Paginated DataTable"})
        self.assertEqual(self.migrations(), ["create_blog_posts.py"])
        Db.table("blog_posts").insert({"title": "<b>é</b> \U0001f600", "status": "new", "open": True})
        self.assertIn("&lt;b&gt;é&lt;/b&gt; \U0001f600", self.works(st, "/blog-posts"))
        self.assertEqual({m["status"] for m in st.get("migrations")["migrations"]}, {"ran"})

    def test_an_existing_table_is_used_as_it_is(self) -> None:
        for typed in ("people", "People", "PEOPLE"):
            with self.subTest(typed):
                self.reset()
                self.root = self.folder()
                Db.connect(":memory:").execute(self.TABLE)
                Db.table("people").insert({"name": "Ann"})
                st = self.studio()
                out = self.crud(st, typed)
                self.assertEqual((out["table"], out["route"], out["path"]), ("people", "/people", "ui/pages/people.lynpy"))
                self.assertEqual((self.migrations(), Db.connection().tables()), ([], ["people"]))
                page = self.works(st, "/people")
                self.assertIn("Ann", page)
                self.assertNotIn("password", self.read_page("people").lower())

    def read_page(self, name: str, folder: str = "ui/pages") -> str:
        with open(os.path.join(self.root, folder, name + ".lynpy"), encoding="utf-8") as fh:
            return fh.read()

    def test_tables_with_awkward_names(self) -> None:
        db = Db.connect(":memory:")
        db.execute('CREATE TABLE "Order" (id INTEGER PRIMARY KEY, note TEXT)')
        db.execute('CREATE TABLE "order-items" (id INTEGER PRIMARY KEY, note TEXT)')
        db.execute("CREATE TABLE news (id INTEGER PRIMARY KEY, title TEXT)")
        db.execute("CREATE TABLE no_key (title TEXT)")
        db.execute("CREATE TABLE empties (id INTEGER PRIMARY KEY, secret_token TEXT)")
        st = self.studio()
        self.assertEqual(self.crud(st, "Order")["table"], "Order")
        self.works(st, "/order")
        self.assertEqual(self.crud(st, "news")["table"], "news")
        self.works(st, "/news")
        for model, said in (("order-items", ""), ("no_key", "no id column"), ("empties", "no columns to show"), ("Ghost", "There is no table"), ("../x", ""), ("a b", ""), ("9x", ""), ("Tâche", ""), ("class", ""), ("x" * 300, "")):
            with self.subTest(model):
                self.assertIn(said, self.crud(st, model, 400)["error"])
        self.assertEqual(self.migrations(), [])
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "ui", "pages"))), ["index.lynpy", "news.lynpy", "order.lynpy"])

    def test_fields_that_are_refused(self) -> None:
        Db.connect(":memory:").execute(self.TABLE)
        st = self.studio()
        for fields in ("a:b", "Title", "x:string:maybe", "x:string:nullable:y", "id", "a,a", "x:enum", "x:enum(a|<b>)", "x'; import os:string", "é"):
            with self.subTest(fields):
                self.crud(st, "Task", 400, fields=fields)
        self.assertIn("no column nope", self.crud(st, "people", 400, fields="nope")["error"])
        self.assertEqual(self.crud(st, "people", fields="name,password")["table"], "people")

    def test_the_folders_and_database_of_lyn_json(self) -> None:
        st = self.studio({"sources": ["web"], "pages": "web/screens", "migrations": "db/changes", "database": "store/app.sqlite"}, files={"web/screens/index.lynpy": "def Index():\n    return <p>hi</p>\n"})
        out = self.crud(st, "Task", fields="title:string", auth=True, virtual=True)
        self.assertEqual((out["path"], out["mode"]), ("web/screens/tasks.lynpy", "VirtualList"))
        self.assertEqual((self.migrations("db/changes"), self.migrations()), (["create_tasks.py"], []))
        self.assertTrue(os.path.isfile(os.path.join(self.root, "store", "app.sqlite")))
        self.assertIn("@auth\n", self.read_page("tasks", "web/screens"))
        self.assertEqual([str(e) for e in st.app.project.check()], [])
        self.assertIn(call(st.app, "GET", "/tasks").status, (200, 302, 303, 401))

    def test_twice(self) -> None:
        Db.connect(":memory:")
        st = self.studio()
        out = together(*[lambda: st.post("ui/crud", {"model": "Task", "fields": "title:string"})] * 3)
        self.assertEqual(sorted(o[0] for o in out), [200, 400, 400], out)
        self.assertEqual(self.migrations(), ["create_tasks.py"])
        self.assertIn("exists already", self.crud(st, "Task", 400)["error"])
        self.crud(st, "Task", force=True)
        self.assertEqual(self.migrations(), ["create_tasks.py"])

    def test_a_create_migration_that_waits(self) -> None:
        Db.connect(":memory:")
        st = self.studio(files={"database/migrations/001_create_tasks.sql": "CREATE TABLE tasks (id INTEGER PRIMARY KEY, title TEXT)"})
        self.assertIn("run it first", self.crud(st, "Task", 400, fields="title:string")["error"])
        st.post("migrations/run")
        self.crud(st, "Task")
        self.works(st, "/tasks")

    def test_nothing_is_left_of_a_page_that_does_not_fit(self) -> None:
        Db.connect(":memory:")
        taken = "def list_tasks(q: str = ''):\n    return []\n\n\ndef Other():\n    n = state([])\n\n    def go(e):\n        n = list_tasks('x')\n\n    return <button onClick={go}>{len(n)}</button>\n"
        st = self.studio(files={"ui/pages/other.lynpy": taken})
        self.assertIn("list_tasks", self.crud(st, "Task", 400, fields="title:string")["error"])
        with patch("lyn.scaffold.crud_page", lambda crud, guard, virtual: taken):
            self.assertIn("doesn't fit", self.crud(st, "Item", 400, fields="title:string")["error"])
        with patch("lyn.migrations.Migrator.run", side_effect=RuntimeError("disk full")):
            self.assertEqual(self.crud(st, "Item", 500, fields="title:string")["error"], "disk full")
        self.assertEqual((sorted(os.listdir(os.path.join(self.root, "ui", "pages"))), self.migrations(), Db.connection().tables()), (["index.lynpy", "other.lynpy"], [], []))
        # a page that was there comes back as it was
        Db.connection().execute(self.TABLE)
        self.write("ui/pages/people.lynpy", "def People():\n    return <p>mine</p>\n")
        with patch("lyn.scaffold.crud_page", lambda crud, guard, virtual: taken):
            self.crud(st, "people", 400, force=True)
        self.assertIn("mine", self.read_page("people"))
        if os.name != "nt":
            os.unlink(os.path.join(self.root, "ui", "pages", "people.lynpy"))
            os.symlink(self.write("x.txt", "outside", self.folder()), os.path.join(self.root, "ui", "pages", "people.lynpy"))
            self.assertIn("symbolic link", self.crud(st, "people", 400, force=True)["error"])

    def test_without_a_pages_folder(self) -> None:
        self.write("lyn.json", '{"pages": false}')
        Db.connect(":memory:")
        with self.assertRaisesRegex(ScaffoldError, "no pages folder"):
            generate_crud(Project(Config.load_file(self.root)), "Task", fields="title")
        self.assertEqual(Studio(App(Project(Config.load_file(self.root))).hot()).post("ui/crud", {"model": "Task", "fields": "title"})[0], 400)


class KitTest(DevtoolsCase):
    def test_a_file_made_between_the_look_and_the_write(self) -> None:
        folder = self.folder()
        self.write("Card.lynpy", "mine", folder)
        with patch("lyn.ui.kit.os.path.lexists", lambda path: False), self.assertRaisesRegex(UiError, "exists already|already exists"):
            UiKit._write("Card", CARD, folder, False)
        with open(os.path.join(folder, "Card.lynpy")) as fh:
            self.assertEqual(fh.read(), "mine")
