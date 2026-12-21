"""The component graph Lyn Studio draws: props, what renders what (with the props passed), pages, layouts and contexts."""

from __future__ import annotations

import os
import tempfile
import unittest

from lyn import App, AppTester, Config, Project

CARD = '''def Card(title: str, count: int | None = 0, *, tone="info", children=None):
    return <div class={tone}><h2>{title}</h2>{children}</div>


def Unused():
    return <p>x</p>
'''
LAYOUT = '''def Layout(children=None):
    cart = context("cart", [])
    return <main><span>{len(cart)}</span>{children}</main>
'''
INDEX = '''def Index():
    cart = context("cart", [])
    return (
        <section>
            <Card title="Cart" count={len(cart)}>
                <button onClick={lambda: cart.append(1)}>Add</button>
            </Card>
            {[<Card title={str(i)} /> for i in [1, 2]]}
            <Missing />
        </section>
    )
'''
ADMIN_INDEX = '''from lyn import ContextStore


def Index():
    ContextStore.write("theme", "dark")
    return <Card title="Admin" />
'''
ADMIN_LAYOUT = '''def Layout(children=None):
    user = context("user", None)

    def logout():
        user = None

    return <div><button onClick={logout}>Log out</button>{children}</div>
'''
BOOTSTRAP = '''from lyn import ContextStore


def locale(req, nxt):
    ContextStore.write("locale", "en")
    return nxt(req)


app.use(locale)
'''


class ComponentGraphTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.root = tmp.name
        self.addCleanup(tmp.cleanup)
        self.write({
            "ui/components/card.lynpy": CARD,
            "ui/pages/layout.lynpy": LAYOUT,
            "ui/pages/index.lynpy": INDEX,
            "ui/pages/admin/index.lynpy": ADMIN_INDEX,
            "ui/pages/admin/layout.lynpy": ADMIN_LAYOUT,
            "bootstrap.py": BOOTSTRAP,
            "lyn.json": '{"bootstrap": "bootstrap.py"}',
        })

    def write(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            path = os.path.join(self.root, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)

    def test_graph(self) -> None:
        graph = Project(Config.load_file(self.root)).graph()
        self.assertEqual([], graph["problems"])
        by_id = {c["id"]: c for c in graph["components"]}
        self.assertEqual(
            [
                "ui/components/card.lynpy:Card",
                "ui/components/card.lynpy:Unused",
                "ui/pages/admin/index.lynpy:Index",
                "ui/pages/admin/layout.lynpy:Layout",
                "ui/pages/index.lynpy:Index",
                "ui/pages/layout.lynpy:Layout",
            ],
            [c["id"] for c in graph["components"]],
            "sorted by file, then line",
        )

        card = by_id["ui/components/card.lynpy:Card"]
        self.assertEqual(("Card", "component", None, 1), (card["name"], card["kind"], card["route"], card["line"]))
        self.assertEqual(
            [
                {"name": "title", "type": "str", "required": True, "default": None},
                {"name": "count", "type": "int | None", "required": False, "default": "0"},
                {"name": "tone", "type": "", "required": False, "default": '"info"'},
                {"name": "children", "type": "", "required": False, "default": "None"},
            ],
            card["props"],
        )
        self.assertEqual(5, by_id["ui/components/card.lynpy:Unused"]["line"])

        index = by_id["ui/pages/index.lynpy:Index"]
        self.assertEqual(("page", "/", ["ui/pages/layout.lynpy:Layout"]), (index["kind"], index["route"], index["layouts"]))
        self.assertEqual(
            [
                {"component": "ui/components/card.lynpy:Card", "tag": "Card", "props": ["title", "count", "children"], "line": 5},
                {"component": "ui/components/card.lynpy:Card", "tag": "Card", "props": ["title"], "line": 8},
                {"component": None, "tag": "Missing", "props": [], "line": 9},
            ],
            index["renders"],
            "tags inside {...} count too; one that names no component has no id",
        )
        self.assertEqual(
            [{"id": "client:cart", "key": "cart", "kind": "client", "access": "write", "variable": "cart"}],
            index["contexts"],
            "an onClick changes it in place",
        )

        layout = by_id["ui/pages/layout.lynpy:Layout"]
        self.assertEqual(("layout", None, []), (layout["kind"], layout["route"], layout["layouts"]))
        self.assertEqual("read", layout["contexts"][0]["access"])

        admin = by_id["ui/pages/admin/index.lynpy:Index"]
        self.assertEqual("/admin", admin["route"])
        self.assertEqual(["ui/pages/layout.lynpy:Layout", "ui/pages/admin/layout.lynpy:Layout"], admin["layouts"], "outermost first")
        self.assertEqual([{"id": "client:theme", "key": "theme", "kind": "client", "access": "write"}], admin["contexts"])
        self.assertEqual("write", by_id["ui/pages/admin/layout.lynpy:Layout"]["contexts"][0]["access"], "a def handler assigns it")

        contexts = {c["id"]: c for c in graph["contexts"]}
        self.assertEqual(["client:cart", "client:locale", "client:theme", "client:user"], [c["id"] for c in graph["contexts"]])
        cart = contexts["client:cart"]
        self.assertEqual("[]", cart["default"])
        self.assertEqual(["ui/pages/index.lynpy:Index"], cart["writers"])
        self.assertEqual(["ui/pages/index.lynpy:Index", "ui/pages/layout.lynpy:Layout"], sorted(cart["readers"]))
        self.assertEqual(["bootstrap.py"], contexts["client:locale"]["writers"], "the bootstrap file's middleware sets it")
        self.assertEqual("None", contexts["client:user"]["default"])

    def test_a_broken_file_is_reported_and_the_rest_drawn(self) -> None:
        project = Project(Config.load_file(self.root))
        self.write({"ui/components/broken.lynpy": "def Broken():\n    return <div>\n"})
        graph = project.graph()
        self.assertEqual(1, len(graph["problems"]))
        self.assertEqual("ui/components/broken.lynpy", graph["problems"][0]["file"])
        self.assertEqual(2, graph["problems"][0]["line"])
        self.assertEqual(6, len(graph["components"]))


class StudioGraphTest(unittest.TestCase):
    STUDIO = {"X-Lyn-Studio": "1", "Host": "localhost"}

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.root = tmp.name
        self.addCleanup(tmp.cleanup)
        for name, text in {"ui/pages/index.lynpy": "def Index():\n    return <Hello name=\"you\" />\n",
                           "ui/hello.lynpy": "def Hello(name: str):\n    return <p>Hi {name}</p>\n"}.items():
            os.makedirs(os.path.dirname(os.path.join(self.root, name)), exist_ok=True)
            with open(os.path.join(self.root, name), "w", encoding="utf-8") as fh:
                fh.write(text)
        cfg = Config(root=self.root)
        cfg.hot_reload = True
        self.http = AppTester(App(Project(cfg)))

    def test_tab_view_and_endpoint(self) -> None:
        page = self.http.get("/_lyn/studio", headers=self.STUDIO).assert_ok().body
        self.assertIn('data-tab="graph"', page, "Studio has the Components tab")
        self.assertIn("window.LynGraph = { mount, layout };", page, "Studio carries the shared graph view")
        data = self.http.get("/_lyn/studio/api/graph", headers=self.STUDIO).assert_ok().json
        self.assertEqual(["ui/hello.lynpy:Hello", "ui/pages/index.lynpy:Index"], [c["id"] for c in data["components"]])
        self.assertEqual("ui/hello.lynpy:Hello", data["components"][1]["renders"][0]["component"])
        self.assertEqual(([], []), (data["contexts"], data["problems"]))
        # Not for other sites, nor without the Studio header
        self.http.get("/_lyn/studio/api/graph", headers={"Host": "localhost"}).assert_status(403)

    def test_studio_opens_on_a_broken_file(self) -> None:
        with open(os.path.join(self.root, "ui/broken.lynpy"), "w", encoding="utf-8") as fh:
            fh.write("def Broken():\n    return <div>\n")
        data = self.http.get("/_lyn/studio/api/graph", headers=self.STUDIO).assert_ok().json
        self.assertEqual(["ui/broken.lynpy"], [p["file"] for p in data["problems"]])
        self.assertEqual(2, len(data["components"]))
        # The app itself still shows the compile error
        with self.assertLogs("lyn", level="ERROR"):
            self.assertEqual(500, self.http.get("/", headers={"Host": "localhost"}).status)


if __name__ == "__main__":
    unittest.main()
