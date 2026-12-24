"""if/elif/else (and match) in a component's body, followed into the browser (lyn/compiler/flow.py):

- values assigned in branches, returns in branches and Page.title/head/redirect in branches update when state changes.
  Most tests compare the page after some clicks with what the server renders for the same state
- what the browser can't follow is a compile error at its line, and code that worked keeps compiling
- what only a branch the server ruled out reads isn't in the page: searched for in the whole response
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import unittest
from unittest import mock
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lyn.compiler.file_compiler import FileCompiler
from lyn.errors import CompileError
from lyn.lsp.server import LspServer
from lyn.runtime.browser_runtime import DIST_DIR
from test_feedback1_security import call, make_app

NODE = shutil.which("node")
DRIVE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "js", "drive.js")
INC = '<button id="b" onClick={lambda: (n := n + 1)}>{n}</button>'

# The secret is computed, so that the code in the page can't be what holds it
SECRET = "S3CRET"
PAGE = '''
import base64
import os

RAN = []

def load_secret():
    os.environ["LYN_TEST_RAN"] = "yes"
    return base64.b64decode("UzNDUkVU").decode()

%(head)s

def Box(start, admin, secret, user):
%(body)s

def Index(request=None):
    q = request.query
    secret = base64.b64decode("UzNDUkVU").decode()
    return <main><Box start={int(q.get("n", "0"))} admin={q.get("admin") == "1"} secret={secret} user={{"name": "bo", "hash": secret}} /></main>
'''


def component(body: str, head: str = "") -> str:
    """A page showing <Box>, whose body this is. INC stands for a button that adds 1 to n."""
    code = textwrap.dedent(body).strip("\n").replace("INC", INC)
    return PAGE % {"head": textwrap.dedent(head), "body": textwrap.indent(code, "    ")}


class _Case(unittest.TestCase):
    def app(self, source: str) -> Any:
        root, app = make_app({"ui/pages/index.lynpy": source})
        self.addCleanup(shutil.rmtree, root, True)
        return app

    def get(self, app: Any, query: str) -> Any:
        res = call(app, "GET", "/?" + query, {"accept": "text/html"})
        self.assertEqual(res.status, 200, res.body_string)
        return res

    def drive(self, app: Any, query: str, clicks: list[str]) -> list[dict[str, Any]]:
        res = self.get(app, query)
        page = {"status": res.status, "headers": dict(res.headers), "body": res.body_string}
        job = {"pages": {"/?" + query: page}, "start": "/?" + query, "clicks": clicks}
        out = subprocess.run([NODE, DRIVE, "/dev/stdin", DIST_DIR], input=json.dumps(job), capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        steps = json.loads(out.stdout)
        for i, step in enumerate(steps):
            self.assertNotIn("missing", step, f"after {i} clicks")
            self.assertEqual(step["errors"], [], f"after {i} clicks")
        return steps

    def server(self, app: Any, query: str) -> str:
        """<main> as the server renders it, written as drive.js writes it."""
        html = re.search(r"<main.*</main>", self.get(app, query).body_string, re.S).group(0)  # type: ignore[union-attr]
        html = re.sub(r"<script.*?</script>|<!--.*?-->", "", html, flags=re.S)
        return re.sub(r' data-[\w-]+="[^"]*"', "", html)

    def follows(self, body: str, clicks: int = 3, head: str = "", query: str = "admin=0") -> list[str]:
        """Clicking INC `clicks` times shows what the server renders for n = 0, 1, 2...; returns <main> each time."""
        app = self.app(component(body, head))
        steps = self.drive(app, query + "&n=0", ["b"] * clicks)
        for n, step in enumerate(steps):
            self.assertEqual(step["html"], self.server(app, f"{query}&n={n}"), f"n = {n}")
        return [step["html"] for step in steps]


@unittest.skipIf(NODE is None, "node not installed")
class ConditionsFollowedTest(_Case):
    def test_values_assigned_in_branches(self) -> None:
        seen = self.follows("""
            n = state(start)
            label = "none"
            if n == 1:
                label = "one"
            elif n > 1:
                label = f"{n} things"
            if n % 2:
                cls: str = "odd"
            else:
                cls: str = "even"
            return <p class={cls}>{label} INC</p>
        """)
        self.assertIn('<p class="odd">one', seen[1])
        self.assertIn('<p class="even">2 things', seen[2])

    def test_values_read_between_assignments_and_swapped(self) -> None:
        seen = self.follows("""
            n = state(start)
            x = n
            x = x + 1
            before = x
            x = x * 10
            a, b = 1, n
            if n > 1:
                a, b = b, a
            return <p>{x} {before} {a}/{b} INC</p>
        """)
        self.assertIn("<p>30 3 2/1 ", seen[2])

    def test_match_on_plain_values(self) -> None:
        seen = self.follows("""
            n = state(start)
            match n % 5:
                case 0:
                    return <i>zero INC</i>
                case 1 | 2:
                    label = "few"
                case _ if n > 3:
                    label = "many"
                case _:
                    label = "three"
            return <b>{label} INC</b>
        """, clicks=5)
        self.assertEqual([re.sub(r"<[^>]+>|\d", "", s).strip() for s in seen], ["zero", "few", "few", "three", "many", "zero"])

    def test_conditional_expressions(self) -> None:
        self.follows("""
            n = state(start)
            size = "small" if n == 0 else "medium" if n == 1 else "large"
            n == 2 and Page.title("two")
            return <p>{size} INC</p> if n % 2 == 0 else <div>{size} INC</div>
        """)

    def test_expressions_of_several_lines(self) -> None:
        """Inside {...} a line may end anywhere, as inside brackets. The browser follows them as it does those of one line."""
        seen = self.follows("""
            n = state(start
              + 0)
            return <p title={n
                + 1}>{"none" if n == 0
                  else "some"} {n > 1 and
                    <b>many {n
                      * 2}</b>} INC</p>
        """)
        self.assertIn('<p title="1">none', seen[0])
        self.assertIn('<p title="4">some <b>many 6</b>', seen[3])
        # A handler, and markup in a component without a state
        app = self.app("""
def Note(text, big=False):
    return <i>{text
        if big
        else text.lower()}</i>

def save(n):
    return n

def Index():
    n = state(0)
    return <main><button id="b" onClick={lambda: (n := n + 1)
        if n < 1
        else save(n)}>{n}</button><Note
        text="Hi" /></main>
""")
        self.assertIn("<i>hi</i>", self.get(app, "").body_string)
        self.assertIn("save", app.project.server_registry._entries)

    def test_a_mistake_in_an_expression_of_several_lines(self) -> None:
        for code, line in (("a\n  + b)", 4), ("a\n  b", 3), ("(a\n  + b", 3)):
            with self.subTest(code), self.assertRaises(CompileError) as raised:
                FileCompiler.compile_source("def Box(a, b):\n    return <p>\n{" + code + "}</p>\n", file="box.lynpy")
            self.assertEqual((raised.exception.file, raised.exception.line), ("box.lynpy", line))

    def test_markup_assigned_in_branches_has_live_handlers(self) -> None:
        app = self.app(component("""
            n = state(start)
            if n % 2:
                part = <b>odd {n}</b>
            else:
                part = <i>even <button id="in" onClick={lambda: (n := n + 1)}>{n}</button></i>
            return <p>{part}INC</p>
        """))
        seen = self.drive(app, "n=0", ["in", "b", "in"])
        self.assertIn("<b>odd 1</b>", seen[1]["html"])
        self.assertIn('<i>even <button id="in">2</button></i>', seen[2]["html"])
        self.assertIn("<b>odd 3</b>", seen[3]["html"])

    def test_handlers_read_the_current_value(self) -> None:
        app = self.app(component("""
            n = state(start)
            if n > 1:
                step = 10
            else:
                step = 1
            if n > 20:
                go = lambda: (n := 0)
            else:
                go = lambda: (n := n + step)
            return <p><button id="b" onClick={go}>{n}</button></p>
        """))
        seen = self.drive(app, "n=0", ["b"] * 6)
        self.assertEqual([re.sub(r"<[^>]+>", "", s["html"]) for s in seen], ["0", "1", "2", "12", "22", "0", "1"])

    def test_returns_switch_both_ways_with_live_handlers(self) -> None:
        app = self.app(component("""
            n = state(start)
            if n > 1:
                if n > 2:
                    return <section>much <button id="b" onClick={lambda: (n := 0)}>{n}</button></section>
                return <i>some <button id="b" onClick={lambda: (n := n + 1)}>{n}</button></i>
            return <p><button id="b" onClick={lambda: (n := n + 2)}>{n}</button></p>
        """))
        seen = [s["html"] for s in self.drive(app, "n=0", ["b"] * 4)]
        self.assertIn('<p><button id="b">0</button></p>', seen[0])
        self.assertIn('<i>some <button id="b">2</button></i>', seen[1])
        self.assertIn('<section>much <button id="b">3</button></section>', seen[2])
        self.assertEqual(seen[3], seen[0])
        self.assertEqual(seen[4], seen[1])

    def test_returning_nothing(self) -> None:
        for nothing in ("return None", "return", "pass"):
            with self.subTest(nothing):
                body = "n = state(start)\nshow = context('show', True)\n"
                body += "if n == 0:\n    return <p>here INC</p>\n" + nothing
                seen = self.follows(body, clicks=1)
                self.assertIn("here", seen[0])
                self.assertNotIn("<p>", seen[1])

    def test_lists_text_fragments_and_stateless_components(self) -> None:
        self.follows("""
            n = state(start)
            rows = state(["a", "b"])
            if n == 1:
                return <><u>{n}</u>INC</>
            if n == 2:
                return <ul>{[<li key={r} onClick={lambda: save(r)}>{r}</li> for r in rows]}<Tag x={n} />INC</ul>
            return <div><Tag x={n} />INC</div>
        """, head="""
            def save(x):
                return x

            def Tag(x):
                if x > 1:
                    return <b>big {x}</b>
                return <i>small {x}</i>
        """)

    def test_page_title_and_head(self) -> None:
        app = self.app(component("""
            n = state(start)
            if n == 1:
                Page.title("one")
                Page.head(<meta name="d" content="first" />)
            else:
                Page.title(f"n is {n}")
            if n > 2:
                return <i>INC</i>
            return <p>INC</p>
        """))
        seen = self.drive(app, "n=0", ["b"] * 3)
        self.assertEqual([s["title"] for s in seen], ["n is 0", "one", "n is 2", "n is 3"])
        self.assertEqual(['content="first"' in s["head"] for s in seen], [False, True, False, False])

    def test_markup_given_to_page_head_updates(self) -> None:
        # (it was written once, by the server, and went stale without a word)
        app = self.app(component("""
            n = state(start)
            tag = <meta name="t" content={n} />
            Page.head(tag)
            Page.head(<><meta name="k" content={'"<' + str(n)} />{<meta name="odd" /> if n % 2 else None}</>)
            return <p>INC</p>
        """))
        heads = [s["head"] for s in self.drive(app, "n=0", ["b"] * 2)]
        self.assertEqual([re.findall(r'<meta name="t".*?>', h) for h in heads], [[f'<meta name="t" content="{n}">'] for n in range(3)])
        self.assertIn('<meta name="k" content="&quot;&lt;1">', heads[1])
        self.assertEqual(['name="odd"' in h for h in heads], [False, True, False])

    def test_page_meta_follows_state(self) -> None:
        app = self.app(component("""
            n = state(start)
            Page.meta("description", f'"{n}" & <items')
            if n == 1:
                Page.meta(name="og:title", content="one", property_attr=True)
            return <p>INC</p>
        """))
        heads = [s["head"] for s in self.drive(app, "n=0", ["b"] * 2)]
        self.assertEqual(
            [re.findall(r'<meta name="description".*?>', h) for h in heads],
            [[f'<meta name="description" content="&quot;{n}&quot; &amp; &lt;items">'] for n in range(3)],
        )
        self.assertEqual(['<meta property="og:title" content="one">' in h for h in heads], [False, True, False])

    def test_page_calls_after_a_return_apply_while_it_does_not(self) -> None:
        app = self.app(component("""
            n = state(start)
            Page.title("top")
            if n == 1:
                return <i>INC</i>
            Page.title(f"below {n}")
            if n > 2:
                Page.redirect("/done")
            return <p>INC</p>
        """))
        seen = self.drive(app, "n=0", ["b"] * 3)
        self.assertEqual([s["title"] for s in seen], ["below 0", "top", "below 2", "below 3"])
        self.assertEqual([len(s["left"]) for s in seen], [0, 0, 0, 1])

    def test_the_documented_examples(self) -> None:
        with open(os.path.join(os.path.dirname(DRIVE), "..", "..", "docs", "components.md"), encoding="utf-8") as fh:
            blocks = re.findall(r"```python\n(.*?)```", fh.read().split("\n## Conditions: `if`")[1], re.S)
        inbox, salaries = blocks[:2]
        app = self.app(
            "def load_messages(user):\n    import os\n    return [{'id': i, 'subject': f's{i}', 'body': f'b{i}'} for i in (1, 2)]\n"
            + inbox.replace('<li key={m["id"]}', '<li id={str(m["id"])}').replace("<button ", '<button id="back" ')
            + "\ndef Index():\n    return <main><Inbox user=\"ann\" /></main>\n"
        )
        seen = [s["html"] for s in self.drive(app, "", ["2", "back", "1"])]
        self.assertIn("<h2>2 messages</h2>", seen[0])
        self.assertIn("<p>b2</p></article>", seen[1])
        self.assertEqual(seen[2], seen[0])
        self.assertIn("<p>b1</p></article>", seen[3])

        app = self.app(
            "import os\ndef load_salaries():\n    return [{'name': 'ann', 'salary': os.environ['LYN_TEST_SALARY']}]\n" + salaries.replace("<p ", '<p id="x" ').replace("<button ", '<button id="x" ')
            + "\ndef Index(request=None):\n    return <main><Salaries is_admin={request.query.get('a') == '1'} /></main>\n"
        )
        # (a comma: a random token of the page can hold digits, but no comma)
        os.environ["LYN_TEST_SALARY"] = "4,217"
        self.addCleanup(os.environ.pop, "LYN_TEST_SALARY", None)
        self.assertNotIn("4,217", self.get(app, "a=0").body_string)
        self.assertIn("Ask your manager", self.drive(app, "a=0", ["x"])[1]["html"])
        self.assertIn("ann: 4,217", self.drive(app, "a=1", ["x"])[1]["html"])

    def test_every_return_is_an_island(self) -> None:
        both = """
            n = state(start)
            if admin:
                return <p><button id="b" onClick={lambda: (n := n + 1)}>{n}</button></p>
            else:
                return <div><button id="b" onClick={lambda: (n := n + 10)}>{n}</button></div>
        """
        tried = """
            n = state(start)
            try:
                if not admin:
                    raise ValueError("guest")
            except ValueError:
                return <div><button id="b" onClick={lambda: (n := n + 10)}>{n}</button></div>
            return <p><button id="b" onClick={lambda: (n := n + 1)}>{n}</button></p>
        """
        for body in (both, tried):
            app = self.app(component(body))
            for admin, tag, added in ("1", "p", 1), ("0", "div", 10):
                with self.subTest(admin=admin):
                    seen = self.drive(app, f"n=0&admin={admin}", ["b", "b"])
                    self.assertIn(f'<{tag}><button id="b">{2 * added}</button></{tag}>', seen[2]["html"])

    def test_a_handler_that_calls_the_server_in_a_list(self) -> None:
        # (made the markup around it async, and the block failed to render)
        seen = self.follows("""
            n = state(start)
            return <div>{<ul>{[<li onClick={lambda: save(x)}>{x}</li> for x in (1, 2)]}</ul> if n < 2 else None}INC</div>
        """, head="def save(x):\n    return x")
        self.assertIn("<li>1</li><li>2</li>", seen[1])
        self.assertNotIn("<li>", seen[2])


@unittest.skipIf(NODE is None, "node not installed")
class RuledOutOnTheServerTest(_Case):
    """The page a guest gets holds nothing that only an admin's branches read."""

    def check(self, body: str, head: str = "", *, sent: bool = True) -> Any:
        app = self.app(component(body, head))
        guest, admin = (self.get(app, f"n=0&admin={a}").body_string for a in "01")
        self.assertNotIn(SECRET, guest)
        self.assertEqual(SECRET in admin, sent)
        return app

    def test_returns(self) -> None:
        app = self.check("""
            n = state(start)
            if not admin:
                return <p>denied <button id="b" onClick={lambda: (n := n + 1)}>{n}</button></p>
            if n > 0:
                return <p>{secret} INC</p>
            return <div>INC</div>
        """)
        self.assertIn(SECRET, self.drive(app, "n=0&admin=1", ["b"])[1]["html"])
        self.assertIn("denied", self.drive(app, "n=0&admin=0", ["b"])[1]["html"])

    def test_values(self) -> None:
        for assign in (
            "if admin:\n    label = secret",
            "if admin:\n    label = secret + str(n)",
            "label = secret if admin else label",
            "if n > 0:\n    label = 'more'\nelif admin:\n    label = secret",
            "match admin:\n    case True:\n        label = <b>{secret}{n}</b>",
            "if n > 0:\n    if not admin:\n        return <i>INC</i>\n    label = secret",
        ):
            with self.subTest(assign):
                self.check("n = state(start)\nlabel = 'none'\n" + assign + "\nreturn <p>{label} INC</p>")

    def test_mixed_conditions_in_any_order(self) -> None:
        for cond in ("admin and n > 0", "n > 0 and admin", "(n > 0 and (admin)) and n < 9", "not (n == 0 or not admin)", "n > 0 and admin is True"):
            with self.subTest(cond):
                app = self.check(f"""
                    n = state(start)
                    if {cond}:
                        return <p>{{secret}} INC</p>
                    return <div>INC</div>
                """)
                self.assertIn(SECRET, self.drive(app, "n=0&admin=1", ["b"])[1]["html"])
                self.assertIn('<div><button id="b">1', self.drive(app, "n=0&admin=0", ["b"])[1]["html"])
        self.check("""
            n = state(start)
            if n == 0 or not admin:
                return <div>INC</div>
            return <p>{secret} INC</p>
        """)

    def test_conditions_held_in_a_local(self) -> None:
        shown = "{if_}\n    return <p>{{secret}} INC</p>\nreturn <div>INC</div>"
        inline = "return <div>{shown}INC</div>"
        for held, use in (
            ("show = admin and n > 0", "if show:"),
            ("show = n > 0 and admin", "if show:"),
            ("hidden = not (admin and n > 0)", "if not hidden:"),
            ("hide = not admin or n == 0", "if not hide:"),
            ("show = admin and n > 0\nboth = show and n < 9", "if both:"),
            ("hide = not admin or n == 0\nboth = not hide", "if both:"),
            ("guest = not admin\nshow = not guest and n > 0", "if show is True:"),
            ("show = admin\nshow = show and n > 0\nadmin = True", "if show:"),
            ("show = False\nif admin:\n    show = n > 0", "if show:"),
            ("show = n > 0 if admin else False", "if bool(show):"),
            ("show = may(user, admin) and n > 0", "if show:"),
            ("hidden = not (admin and n > 0)", "{None if hidden else <b>{secret}</b>}"),
            ("show = admin and n > 0", "{show and <b>{secret}</b>}"),
            ("show = admin and n > 0\nlabel = secret if show else '-'", "{label}"),
        ):
            with self.subTest(held + " / " + use):
                end = shown.format(if_=use) if use.startswith("if") else inline.replace("{shown}", use)
                app = self.check(f"n = state(start)\n{held}\n{end}", head="def may(user, admin):\n    return admin and len(user['name']) > 0")
                for admin in "01":
                    seen = self.drive(app, f"n=0&admin={admin}", ["b"])
                    self.assertNotIn(SECRET, seen[0]["html"])
                    self.assertEqual(SECRET in seen[1]["html"], admin == "1")

    def test_a_local_compared_with_a_literal(self) -> None:
        flag = "show = n > 0\nif not admin:\n    show = False"
        both = "show = n > 0 and admin"
        none = "show = None\nif admin:\n    show = n"
        for held, cond in (
            (flag, "show is not False"),
            (flag, "show != False"),
            (flag, "False != show"),
            (flag, "True == show"),
            (flag, "not (show is False)"),
            (flag, "(show or None) is not None and show"),
            (both, "show is not False"),
            (both, "(show if n < 9 else False) != False"),
            (none, "show is not None and show > 0"),
            (none, "None != show and n > 0"),
            (none, "not (show is None) and n > 0"),
            ("show = None\nif admin:\n    show = <b>{n}</b>", "show is not None and n > 0"),
            ("mode = 'off'\nif admin:\n    mode = 'on' if n > 0 else 'off'", "mode == 'on'"),
            ("level = 0\nif admin:\n    level = n", "level > 0"),
            ("a = admin\nshow = False\nif a:\n    show = n > 0\na = True", "show is not False"),
        ):
            for body in (
                f"v = 'no'\nif {cond}:\n    v = secret\nreturn <p>{{v}} INC</p>",
                f"if not ({cond}):\n    return <i>INC</i>\nv = secret\nreturn <p>{{v}} INC</p>",
                f"return <p>{{<b>{{secret}}</b> if {cond} else None}} INC</p>",
            ):
                with self.subTest(held + " / " + cond, body=body[:6]):
                    app = self.check(f"n = state(start)\n{held}\n{body}")
                    for admin in "01":
                        seen = self.drive(app, f"n=0&admin={admin}", ["b"])
                        self.assertNotIn(SECRET, seen[0]["html"])
                        self.assertEqual(SECRET in seen[1]["html"], admin == "1")

    def test_a_condition_on_state_asked_twice(self) -> None:
        """After `if open and not admin: return ...` a guest can't come to what is behind the next `if open:`."""
        for body in (
            "if n > 0 and not admin:\n    return <p>denied INC</p>\nif n > 0:\n    return <b>{secret} INC</b>\nreturn <i>INC</i>",
            "v = 'no'\nif n > 0 and not admin:\n    v = 'denied'\nelif n > 0:\n    v = secret\nreturn <p>{v} INC</p>",
            "v = 'no'\nif n > 0:\n    if not admin:\n        return <p>denied INC</p>\nif n > 0:\n    v = secret\nreturn <p>{v} INC</p>",
            "opened = n > 0\nv = 'no'\nif opened and not admin:\n    v = 'denied'\nelif opened:\n    v = secret\nreturn <p>{v} INC</p>",
            "if n > 0 and not admin:\n    return <p>denied INC</p>\nreturn <p>{secret if n > 0 else '-'} INC</p>",
            "if n > 0 and not admin:\n    return <p>denied INC</p>\nPage.title(secret if n > 0 else '-')\nreturn <p>{secret if n > 0 else '-'} INC</p>",
            "if not admin and n != 0:\n    return <p>denied INC</p>\nif n == 0:\n    return <i>INC</i>\nreturn <b>{secret} INC</b>",
            "if not admin and not (n == 0):\n    return <p>denied INC</p>\nif 0 != n:\n    return <b>{secret} INC</b>\nreturn <i>INC</i>",
            "if n > 0 and not admin:\n    return <p>denied INC</p>\nif n <= 0:\n    return <i>INC</i>\nreturn <b>{secret} INC</b>",
            "if n and not admin:\n    return <p>denied INC</p>\nif 0 < n:\n    return <b>{secret} INC</b>\nreturn <i>INC</i>",
            "if busy(n) and not admin:\n    return <p>denied INC</p>\nif busy(n):\n    return <b>{secret} INC</b>\nreturn <i>INC</i>",
        ):
            with self.subTest(body):
                app = self.check("n = state(start)\n" + body, head="def busy(n):\n    return n % 10 > 0")
                for admin in "01":
                    seen = self.drive(app, f"n=0&admin={admin}", ["b"])
                    self.assertNotIn(SECRET, seen[0]["html"])
                    self.assertEqual(SECRET in seen[1]["html"], admin == "1")

    def test_what_is_none_is_not_true(self) -> None:
        for again in ("opened", "opened is not None", "not (opened is None)"):
            with self.subTest(again):
                app = self.check(f"""
                    n = state(start)
                    opened = state(None)
                    rows = state([])
                    button = <button id="b" onClick={{lambda: ((n := n + 1), (opened := "x"), (rows := [n]))}}>{{n}}</button>
                    if opened is not None and not admin:
                        return <p>denied {{button}}</p>
                    if {again}:
                        return <b>{{secret}} {{button}}</b>
                    if len(rows) >= 1 and not admin:
                        return <p>denied {{button}}</p>
                    return <i>{{secret if rows else "-"}} {{button}}</i>
                """)
                for admin in "01":
                    self.assertEqual(SECRET in self.drive(app, f"n=0&admin={admin}", ["b"])[1]["html"], admin == "1")

    def test_conditions_on_other_values_stay_apart(self) -> None:
        """The same code after its local changed is another condition, and a handler may change state before it reads."""
        for body in (
            "x = n\nif x > 0 and not admin:\n    return <p>denied INC</p>\nx = n + 1\nif x > 0:\n    return <b>{secret} INC</b>\nreturn <i>INC</i>",
            "if abs(n - 2) < 1:\n    return <i>INC</i>\nif abs(n - 2):\n    return <b>{secret} INC</b>\nreturn <i>INC</i>",
            "v = state('')\nif n > 0:\n    label = secret\nelse:\n    label = 'x'\n"
            "if n == 0:\n    return <p>{v}<button id=\"b\" onClick={lambda: ((n := n + 1), (v := label), (n := 0))}>go</button></p>\nreturn <i>INC</i>",
        ):
            with self.subTest(body):
                app = self.app(component("n = state(start)\n" + body))
                seen = " ".join(s["html"] for s in self.drive(app, "n=0&admin=0", ["b"]))
                self.assertIn(SECRET, seen)

    def test_what_a_comparison_cannot_tell_is_sent(self) -> None:
        """State can hold anything, so `show is not False` may be true for whoever has it: the page must work."""
        app = self.app(component("""
            n = state(start)
            show = n and admin
            return <p>{secret if show is not False else "-"} INC</p>
        """))
        for admin in "01":
            seen = self.drive(app, f"n=0&admin={admin}", ["b"])
            self.assertIn(SECRET, seen[0]["html"])  # (0 and ... is 0, which is not False)
            self.assertEqual(SECRET in seen[1]["html"], admin == "1")

    def test_a_condition_does_not_send_what_it_reads(self) -> None:
        app = self.app(component("""
            n = state(start)
            show = user["hash"] == "x" and n > 0
            if show:
                return <p>INC</p>
            return <div>{"a" if user["hash"] and n > 0 else "b"} INC</div>
        """))
        self.assertNotIn(SECRET, self.get(app, "n=0&admin=1").body_string)
        self.assertIn("<div>a ", self.drive(app, "n=0&admin=1", ["b"])[1]["html"])

    def test_the_condition_itself(self) -> None:
        for cond in ("admin and str(n) == secret", "n == 0 and admin and str(n) != secret"):
            with self.subTest(cond):
                self.check(f"n = state(start)\nok = 'no'\nif {cond}:\n    ok = 'yes'\nreturn <p>{{ok}} INC</p>")
                self.check(f"n = state(start)\nif {cond}:\n    return <i>yes INC</i>\nreturn <p>no INC</p>")

    def test_page_calls_after_an_early_return(self) -> None:
        app = self.check("""
            n = state(start)
            if not admin:
                return <p>INC</p>
            Page.title(f"{secret} {n}")
            Page.head(<meta name="k" content={secret + str(n)} />)
            if n > 0:
                Page.redirect("/" + secret)
            return <p>INC</p>
        """)
        app.project.config.name = "The App"
        guest = self.drive(app, "n=0&admin=0", ["b"])[1]
        self.assertEqual((guest["title"], guest["left"]), ("The App", []))
        self.assertNotIn('name="k"', guest["head"])
        admin = self.drive(app, "n=0&admin=1", ["b"])[1]
        self.assertEqual((admin["title"], admin["left"]), (SECRET + " 1", ["https://app.test/" + SECRET]))

    def test_fields_read_only_by_markup_that_was_not_rendered(self) -> None:
        self.check("""
            n = state(start)
            name = user["name"]
            if admin and n > 0:
                return <p>{user["hash"]} INC</p>
            return <p>{n} INC</p>
        """)
        # A binding of a return that the server didn't come to
        self.check("""
            n = state(start)
            if admin:
                return <p title={user["hash"] + str(n)}>INC</p>
            return <p>{n} INC</p>
        """)

    def test_conditions_inside_markup(self) -> None:
        for shown in (
            '{<b>{secret}</b> if admin and n > 0 else None}',
            '{n > 0 and admin and <b>{secret}</b>}',
            '{[<b>{secret if admin else r}</b> for r in range(n)]}',
            '{f"{secret}{n}" if not (not admin) else "-"}',
        ):
            with self.subTest(shown):
                app = self.check(f"n = state(start)\nreturn <p>{shown} INC</p>")
                self.assertIn(SECRET, self.drive(app, "n=0&admin=1", ["b"])[1]["html"])
                self.assertNotIn(SECRET, self.drive(app, "n=0&admin=0", ["b"])[1]["html"])

    def test_handlers(self) -> None:
        self.check("""
            n = state(start)
            shown = state("")
            def reveal():
                shown = secret
            if not admin:
                return <p>INC</p>
            return <p onClick={reveal}>{shown} INC</p>
        """)
        self.check("""
            shown = state("")
            if admin:
                go = lambda: (shown := secret)
            else:
                go = lambda: (shown := "no")
            return <p onClick={go}>{shown}</p>
        """)

    def test_state_and_server_functions(self) -> None:
        for guard in "if not admin:\n    return <p>INC</p>\nrows = state(load_secret())", "rows = state(secret)\nif not admin:\n    return <p>INC</p>":
            with self.subTest(guard):
                os.environ.pop("LYN_TEST_RAN", None)
                body = f"n = state(start)\n{guard}\nif n > 0:\n    return <i>{{rows}} INC</i>\nreturn <p>INC</p>"
                app = self.app(component(body))
                self.assertNotIn(SECRET, self.get(app, "n=0&admin=0").body_string)
                self.assertNotIn("LYN_TEST_RAN", os.environ)
                self.assertIn(SECRET, self.get(app, "n=0&admin=1").body_string)
                self.assertIn(SECRET, self.drive(app, "n=0&admin=1", ["b"])[1]["html"])
        os.environ.pop("LYN_TEST_RAN", None)

    def test_a_call_behind_a_guard_does_not_start(self) -> None:
        app = self.app(component("""
            n = state(start)
            if not admin:
                return <p>INC</p>
            rows, status = call(lambda: load_secret())
            return <p>{rows} INC</p>
        """))
        self.assertIn("<p>", self.drive(app, "n=0&admin=0", ["b"])[1]["html"])  # (drive() checks that nothing failed)
        with self.assertRaisesRegex(AssertionError, r"load_secret\(\)"):  # an admin's page asks; there is no server here
            self.drive(app, "n=0&admin=1", [])

    def test_a_condition_the_server_cannot_evaluate_is_only_asked_for_where_it_applies(self) -> None:
        app = self.app(component("""
            n = state(start)
            nobody = None
            if n == 1 and nobody["role"] == "x":
                return <i>INC</i>
            return <p>INC</p>
        """))
        # The if would fail in Python too, but only for n == 1
        res = self.get(app, "n=0&admin=0")
        self.assertNotIn('"$if', res.body_string)


class ConditionErrorsTest(unittest.TestCase):
    def fails(self, line: int, text: str, body: str, head: str = "") -> None:
        """Compiling fails at the body's line (1 is its first)."""
        code = textwrap.dedent(body).strip("\n").replace("INC", INC)
        src = textwrap.dedent(head) + "def Box(who=None, children=None):\n" + textwrap.indent(code, "    ") + "\n"
        offset = textwrap.dedent(head).count("\n") + 1
        with self.assertRaises(CompileError) as cm:
            FileCompiler.compile_source(src, file="t.lynpy")
        self.assertEqual(cm.exception.line - offset, line, cm.exception.raw_message)
        self.assertIn(text, cm.exception.raw_message)

    def test_values(self) -> None:
        read = "\nreturn <p>{x}INC</p>"
        for line, text, body in (
            (3, "it is changed with +=, which the browser can't follow. Assign it with =: x = x + ...", "n = state(0)\nx = n\nx += 1"),
            (4, "it is changed in a loop", "n = state(0)\nx = 0\nfor i in range(n):\n    x = x + i"),
            (4, ".append() changes it in place", "n = state(0)\nx = []\nif n:\n    x.append(n)"),
            (3, "an item or attribute of it is assigned", "n = state(0)\nx = {}\nx['a'] = n"),
            (3, "it is assigned in a try block", "n = state(0)\ntry:\n    x = 10 // n\nexcept ZeroDivisionError:\n    x = 0"),
            (3, "in a match that takes its value apart", "n = state([])\nmatch n:\n    case [x, *_]:\n        pass\n    case _:\n        x = 0"),
            (2, "it is assigned with := inside an expression", "n = state(0)\nif (x := n * 2) > 3:\n    Page.title('t')"),
            (3, "it is a def inside an if", "n = state(0)\nif n:\n    def x():\n        return 1\nelse:\n    x = None"),
            (3, "x is state, so the component's body can't assign it", "x = state(0)\nn = state(0)\nx = 1"),
            (3, "state() works only as `name = state(...)`", "n = state(0)\nif who:\n    x = state(1)"),
        ):
            with self.subTest(body):
                self.fails(line, text, body + read)
        self.fails(2, "is inside an expression that the browser computes again", """
            n = state(0)
            if (x := n * 2) > 3:
                label = "big"
            else:
                label = "small"
            return <p>{label}INC</p>
        """)
        # Markup the browser renders reads it: what the server computed isn't there
        self.fails(4, "Keep it in state()", "n = state(0)\nx = 1\nx += 1\nreturn <p>{<i>{x}</i> if n else None}INC</p>")

    def test_returns(self) -> None:
        last = "\nreturn <p>INC</p>"
        unfollowed = "Choose what to return with if/elif/else"
        for line, text, body in (
            (3, unfollowed, "n = state(0)\nfor i in range(n):\n    return <i>{i}</i>"),
            (3, unfollowed, "n = state(0)\nwhile n > 3:\n    return <i>{n}</i>"),
            (4, unfollowed, "n = state(0)\nwith open('x') as f:\n    if n:\n        return <i>{n}</i>"),
            (4, unfollowed, "n = state(0)\ntry:\n    if n:\n        return <i>{n}</i>\nfinally:\n    pass"),
            (4, unfollowed, "n = state([])\nmatch n:\n    case [a]:\n        return <i>{a}</i>"),
            (4, "this comes after a return that depends on state", "n = state(0)\nif n:\n    return <i>INC</i>\nx = state(1)"),
            (3, "children is markup the server rendered", "n = state(0)\nif n:\n    return <i>{children}</i>"),
            (3, "<Box> has state or handlers of its own, so the browser can't render it", "n = state(0)\nif n:\n    return <Box />"),
        ):
            with self.subTest(body):
                self.fails(line, text, body.replace("n = state([])", "n = state([0])") + last)

    def test_a_value_only_the_server_has(self) -> None:
        self.fails(2, "Keep its value in state()", """
            n = state(0)
            rows = load()
            if n:
                return <i>{rows} INC</i>
            return <p>INC</p>
        """, head="import os\ndef load():\n    return os.listdir('.')\n")

    def test_page_calls(self) -> None:
        self.fails(3, "Page.title() depends on state here, but it is changed in a loop", "n = state(0)\nfor i in (1, 2):\n    Page.title(str(n))\nreturn <p>INC</p>")

    def test_a_server_decision_that_reads_what_may_not_be_there(self) -> None:
        self.fails(5, "Compute rows before the first of them", """
            n = state(0)
            if n:
                return <i>INC</i>
            rows = load()
            if rows:
                return <b>INC</b>
            return <p>INC</p>
        """, head="import os\ndef load():\n    return os.listdir('.')\n")

    def test_the_language_server_reports_them_too(self) -> None:
        src = "def Box():\n    n = state(0)\n    x = 1\n    x += 1\n    if n:\n        return <p>{x}</p>\n    return <p>" + INC + "</p>\n"
        (found,) = LspServer().analyze_diagnostics("file:///t.lynpy", src)
        self.assertEqual(found["range"]["start"]["line"], 5)
        self.assertIn("Keep it in state()", found["message"])

    def test_what_still_compiles(self) -> None:
        """None of it is read by browser code, or no state decides it."""
        for body in (
            "n = state(0)\ntotal = 0\nfor i in range(5):\n    total += i\nreturn <p>{total}INC</p>",
            "n = state(0)\nx = n\nx += 1\nreturn <p>INC</p>",
            "n = state(0)\nif (size := len(who or [])) > 3:\n    label = 'big'\nelse:\n    label = 'small'\nreturn <p>{size} {label}INC</p>",
            "n = state(0)\nfor i in (1, 2):\n    if who == i:\n        return <i>{i}{n}INC</i>\nreturn <p>INC</p>",
            "n = state(0)\ntry:\n    text = open('x').read()\nexcept OSError:\n    text = ''\nreturn <p>{text}INC</p>",
            "n = state(0)\nmatch who:\n    case [a, *_]:\n        label = a\n    case _:\n        label = ''\nreturn <p>{label}INC</p>",
            "n = state(0)\nif who:\n    return <i>{children}INC</i>\nreturn <Box />",
            "n = state(0)\nif n:\n    raise ValueError('no')\nreturn <p>INC</p>",
        ):
            with self.subTest(body):
                src = "def Box(who=None, children=None):\n" + textwrap.indent(body.replace("INC", INC), "    ") + "\n"
                FileCompiler.compile_source(src, file="t.lynpy")


class StaticStaysStaticTest(unittest.TestCase):
    def test_an_if_on_props_adds_no_javascript(self) -> None:
        cf = FileCompiler.compile_source(textwrap.dedent("""
            def Tag(kind):
                label = "x"
                if kind == "a":
                    label = "y"
                if kind == "b":
                    return <b>{label}</b>
                return <i>{label}</i>
        """), file="t.lynpy")
        self.assertEqual(cf.js_code, "")

    def test_the_server_renders_a_return_that_only_props_choose(self) -> None:
        src = "def Box(who):\n    n = state(0)\n    if who:\n        return <i>{n}" + INC + "</i>\n    return <p>" + INC + "</p>\n"
        cf = FileCompiler.compile_source(src, file="t.lynpy")
        self.assertNotIn("blocks:", cf.js_code)  # (the text updates in place)
        self.assertNotIn("$if", cf.js_code + cf.python_code)
        self.assertNotIn("p.who", cf.js_code)


BADGE = """
PREFIX = "* "

def tone_of(done):
    return "green" if done else "gray"

def Badge(label, done=False, children=None):
    return <b class={tone_of(done)}>{PREFIX}{label}{children}</b>
"""


class ComponentsInMarkupTest(_Case):
    """Components whose tags are in markup the browser renders again: a list, a condition, a prop that reads state."""

    def project(self, files: dict[str, str]) -> Any:
        root, app = make_app(files)
        self.addCleanup(shutil.rmtree, root, True)
        return app

    @unittest.skipIf(NODE is None, "node not installed")
    def test_in_a_list_a_condition_a_returned_branch_and_with_a_prop_of_state(self) -> None:
        app = self.project({"ui/components/badge.lynpy": BADGE, "ui/pages/index.lynpy": """
            def tone_of(done):
                return "another helper of this name"

            def Row(item):
                return <span><Badge label={item["t"]} done={item["on"]} /></span>

            def Index():
                n = state(0)
                rows = state([{"id": 1, "t": "a", "on": False}, {"id": 2, "t": "b", "on": True}])

                def go():
                    n = n + 1
                    rows = [{**r, "on": not r["on"]} for r in rows]

                if n == 2:
                    return <main><Badge label="last" /></main>
                return <main><button id="b" onClick={go}>{n}</button><p>{[<Row key={r["id"]} item={r} /> for r in rows]}</p><p>{<Badge label="shown"><em>{n}</em></Badge> if n else None}</p><Badge label={f"n{n}"} /><p>{tone_of(n)}</p></main>
        """})
        first, second, last = [s["html"] for s in self.drive(app, "", ["b", "b"])]
        for text in ('<b class="gray">* a</b>', '<b class="green">* b</b>', '* n0', "another helper of this name"):
            self.assertIn(text, first)
        self.assertNotIn("shown", first)
        for text in ('<b class="green">* a</b>', '<b class="gray">* b</b>', "* shown<em>1</em>", "* n1", "another helper of this name"):
            self.assertIn(text, second)
        self.assertEqual(last, '<main><b class="gray">* last</b></main>')

    def test_defaults_count_in_the_browser_too(self) -> None:
        app = self.project({"ui/pages/index.lynpy": """
            # it's a comment above an import
            from math import (
                floor,  # it's one (inside
            )
            LIMIT = 3


            def Tag(
                n: int = LIMIT + 2,  # it's five, (really)
                t: str = "a, )",
                b: bool = True,
                l: list = ["x", "y"],
                *,
                note: str | None = "note",
                children: str = "none",
            ):
                return <b title={note}>{n}|{t}|{"yes" if b else "no"}|{"+".join(l)}|{children}</b>


            def Index():
                on = state(False)
                return <main>
                    {/* it's a "comment } */}{# it's one
                    }
            import this
                    <button id="b" onClick={lambda: (on := True)}>on</button><Tag /><i>{<p>don't {/* it's */}<Tag /><Tag n={0} t="" b={False} note={None}>c</Tag></p> if on else ""}</i></main>
        """})
        first, second = [s["html"] for s in self.drive(app, "", ["b"])]
        full = '<b title="note">5|a, )|yes|x+y|none</b>'
        self.assertIn("import this", first)
        self.assertNotIn("it's", first)
        self.assertIn(f"{full}<i></i>", first)
        self.assertIn(f"{full}<i><p>don't {full}<b>0||no|x+y|c</b></p></i>", second)

    def test_its_code_comes_only_with_markup_that_uses_it(self) -> None:
        app = self.project({"ui/components/badge.lynpy": BADGE, "ui/pages/index.lynpy": """
            def Index():
                n = state(0)
                return <main><button onClick={lambda: (n := n + 1)}>{n}</button><Badge label="x" /></main>
        """})
        self.assertNotIn("__pe.comps", self.get(app, "").body_string.split("data-lyn-components")[1].split("register(")[-1])
        self.assertNotIn("tone_of", self.get(app, "").body_string)

    def test_one_with_a_permission_is_sent_to_who_has_it(self) -> None:
        app = self.project({"ui/components/chip.lynpy": """
            @permission("money.view")
            def Chip(n):
                return <b>secret margin {n}</b>
        """, "ui/pages/index.lynpy": """
            def Index():
                n = state(0)
                return <main><button id="b" onClick={lambda: (n := n + 1)}>go</button><p><Chip n={n} /></p></main>
        """})
        self.assertNotIn("secret margin", self.get(app, "").body_string)
        if NODE is not None:
            self.assertNotIn("margin", self.drive(app, "", ["b"])[1]["html"])
        with mock.patch("lyn.permissions.Permissions.allowed", return_value=True):
            self.assertIn("secret margin", self.get(app, "").body_string.split("data-lyn-components")[1])

    def test_what_the_browser_cannot_render_is_an_error_at_the_tag(self) -> None:
        page = "def Index():\n    n = state(0)\n    return <main onClick={lambda: (n := n + 1)}>\n        {<Bad /> if n else None}\n    </main>\n"
        for text, code in (
            ("has state or handlers of its own", "def Bad():\n    m = state(1)\n    return <b>{m}</b>\n"),
            ("has a decorator", "@auth\ndef Bad():\n    return <b>x</b>\n"),
            ("has code that can't run there", "import os\n\ndef Bad():\n    return <b>{os.getcwd()}</b>\n"),
            ("shows <Inner>, which has state", "def Bad():\n    return <i><Inner /></i>\n\ndef Inner():\n    m = state(1)\n    return <b>{m}</b>\n"),
            ("isn't a component of this app", "def Other():\n    return <b>x</b>\n"),
        ):
            with self.subTest(text), self.assertRaises(CompileError) as ctx:
                self.project({"ui/components/bad.lynpy": code, "ui/pages/index.lynpy": page})
            self.assertIn(text, ctx.exception.raw_message)
            self.assertEqual((os.path.basename(ctx.exception.file), ctx.exception.line), ("index.lynpy", 4))


if __name__ == "__main__":
    unittest.main()
