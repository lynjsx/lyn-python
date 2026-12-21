"""Studio's Environment view: a secret arrives with its middle hidden; Unmask and Copy fetch the full value from
POST /_lyn/studio/api/env/reveal, which gives only values loaded from .env files."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest

from lyn import App, Config, Env, Project
from lyn.http.request import Request
from lyn.http.response import Response

B = "\u2022" * 8
SECRET = "sk_live_0123456789abcdef3f9a"


def call(app: App, method: str, path: str, headers: dict[str, str] | None = None, body: str = "") -> Response:
    hdrs = {"host": "127.0.0.1:8080", **(headers or {})}
    return app.handle(Request.build(method=method, path=path, headers=hdrs, body=body.encode("utf-8"), remote_ip="127.0.0.1"))


class StudioEnvTest(unittest.TestCase):
    def test_mask_middle_by_character(self) -> None:
        self.assertEqual(Env.mask_middle(SECRET), f"sk_l{B}3f9a")
        self.assertEqual(Env.mask_middle("abcdefxyz" + "yz"), f"ab{B}yz")
        self.assertEqual(Env.mask_middle("abcdefgh"), f"ab{B}gh")
        self.assertEqual(Env.mask_middle("abcdefghijklmnop"), f"abcd{B}mnop")
        self.assertEqual(Env.mask_middle("short"), B)
        self.assertEqual(Env.mask_middle("ééabcdefüü"), f"éé{B}üü")
        self.assertEqual(Env.mask_middle("ééé"), B)

    def setUp(self) -> None:
        self.root = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.root, "ui", "pages"))
        with open(os.path.join(self.root, "ui", "pages", "index.lynpy"), "w", encoding="utf-8") as fh:
            fh.write("def Index():\n    return <p>hi</p>\n")
        with open(os.path.join(self.root, ".env"), "w", encoding="utf-8") as fh:
            fh.write(
                f"STUDIO_T_API_KEY={SECRET}\nSTUDIO_T_DB_PASSWORD=hunter2\nSTUDIO_T_EMPTY_TOKEN=\n"
                "STUDIO_T_MODE=local\nSTUDIO_T_NAME=café\n"
            )
        Env.reset_loaded()
        Env.load(os.path.join(self.root, ".env"), overwrite=True)
        os.environ["LYN_STUDIO_T_SECRET"] = "process-only-secret-value-123"
        cfg = Config.load_file(self.root)
        cfg.studio = True
        self.app = App(Project(cfg))

    def tearDown(self) -> None:
        Env.reset_loaded()
        for k in [k for k in os.environ if k.startswith(("STUDIO_T_", "LYN_STUDIO_T_"))]:
            os.environ.pop(k, None)
        shutil.rmtree(self.root, ignore_errors=True)

    def test_loaded_ignores_the_process_environment(self) -> None:
        self.assertEqual(Env.loaded("STUDIO_T_API_KEY"), SECRET)
        self.assertIsNone(Env.loaded("PATH"))
        self.assertIsNone(Env.loaded("LYN_STUDIO_T_SECRET"))

    def test_overview_never_carries_a_full_secret(self) -> None:
        res = call(self.app, "GET", "/_lyn/studio/api/overview", {"x-lyn-studio": "1"})
        self.assertEqual(res.status, 200)
        body = res.body_string
        rows = {r["key"]: r for r in json.loads(body)["env"]}
        self.assertTrue(rows["STUDIO_T_API_KEY"]["masked"])
        self.assertEqual(rows["STUDIO_T_API_KEY"]["value"], f"sk_l{B}3f9a")
        self.assertTrue(rows["STUDIO_T_API_KEY"]["fromFile"])
        self.assertEqual(rows["STUDIO_T_DB_PASSWORD"]["value"], B)
        self.assertEqual(rows["STUDIO_T_EMPTY_TOKEN"]["value"], "•••••••• (redacted)")
        self.assertFalse(rows["STUDIO_T_MODE"]["masked"])
        self.assertEqual(rows["STUDIO_T_MODE"]["value"], "local")
        self.assertEqual(rows["STUDIO_T_NAME"]["value"], "café")
        self.assertTrue(rows["LYN_STUDIO_T_SECRET"]["masked"])
        self.assertFalse(rows["LYN_STUDIO_T_SECRET"]["fromFile"])
        for full in (SECRET, "hunter2", "process-only-secret-value-123"):
            self.assertNotIn(full, body)

    def reveal(self, key: str = "STUDIO_T_API_KEY", method: str = "POST", **headers: str) -> Response:
        hdrs = {"content-type": "application/json", **{k.replace("_", "-"): v for k, v in headers.items()}}
        return call(self.app, method, "/_lyn/studio/api/env/reveal", hdrs, json.dumps({"key": key}))

    def test_reveal_and_its_guards(self) -> None:
        shown = self.reveal(x_lyn_studio="1")
        self.assertEqual(shown.status, 200)
        self.assertEqual(json.loads(shown.body_string)["value"], SECRET)
        self.assertEqual(json.loads(self.reveal("STUDIO_T_NAME", x_lyn_studio="1").body_string)["value"], "café")
        self.assertEqual(self.reveal(method="GET", x_lyn_studio="1").status, 405)
        self.assertEqual(self.reveal().status, 403)
        # Another site never reaches Studio at all (this port answers it 404, like every Studio route)
        self.assertEqual(self.reveal(x_lyn_studio="1", sec_fetch_site="cross-site").status, 404)
        self.assertEqual(self.reveal(x_lyn_studio="1", origin="https://evil.example").status, 404)
        self.assertEqual(self.reveal("PATH", x_lyn_studio="1").status, 404)
        self.assertEqual(self.reveal("LYN_STUDIO_T_SECRET", x_lyn_studio="1").status, 404)
        self.assertEqual(self.reveal("", x_lyn_studio="1").status, 404)

    def test_page_has_unmask_and_copy(self) -> None:
        page = call(self.app, "GET", "/_lyn/studio").body_string
        self.assertIn("env/reveal", page)
        self.assertIn("Unmask", page)
        self.assertIn("execCommand('copy')", page)


if __name__ == "__main__":
    unittest.main()
