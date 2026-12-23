"""What a visitor typed or chose in a served page before its scripts ran, in form fields inside a block of markup the
browser re-renders: it stays when the server wrote the field for the value the state has. And <textarea value={...}>
in a block keeps the text the server wrote. The pages are rendered by the framework and run in Node with lyn-python's
lyn.js and blocks.js (tests/js/typed_before.js)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lyn.runtime.browser_runtime import DIST_DIR
from test_feedback1_security import call, make_app

NODE = shutil.which("node")
JSDOM = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "node_modules", "jsdom")
SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "js", "typed_before.js")

# Each field in markup that is rendered once ({in}: plain), in a block (block) and in a condition inside another block (nested)
FIELDS = """
<input id="{in}-text" value={text} onInput={lambda e: (text := e.target.value)} />
<input id="{in}-search" type="search" value={text} />
<input id="{in}-email" type="email" value={mail} />
<input id="{in}-number" type="number" value={num} onInput={lambda e: (num := int(e.target.value))} />
<input id="{in}-range" type="range" value={num} />
<input id="{in}-date" type="date" value={day} />
<input id="{in}-none" value={none} />
<input id="{in}-no" value={no} />
<input id="{in}-zero" value={zero} />
<input id="{in}-yes" value={yes} />
<input id="{in}-half" type="number" value={half} />
<input id="{in}-hidden" type="hidden" value={text} />
<input id="{in}-file" type="file" />
<input id="{in}-on" type="checkbox" value={text} checked={yes} onChange={lambda e: (yes := e.target.checked)} />
<input id="{in}-off" type="checkbox" value={none} checked={no} />
<input id="{in}-alone" type="radio" value={none} checked={yes} />
<input id="{in}-a" type="radio" name="{in}" value="a" checked={pick == "a"} />
<input id="{in}-b" type="radio" name="{in}" value="b" checked={pick == "b"} />
<input id="{in}-c" type="radio" name="{in}" value="c" checked={pick == "c"} />
<textarea id="{in}-area" value={text}></textarea>
<textarea id="{in}-lines" value={lines}></textarea>
<textarea id="{in}-empty" value={none}></textarea>
<select id="{in}-pick" value={pick} onChange={lambda e: (pick := e.target.value)}><option value="a">A</option><option value="b">B</option><option value="c">C</option></select>
<select id="{in}-size" value={zero + 1}>{[<option key={size} value={size}>{size} pieces</option> for size in [0, 1, 2]]}</select>
<select id="{in}-word" value={text}><option>other</option><option>saved</option><option>new</option></select>
<select id="{in}-choose" value={none}><option value="a">A</option><option value="">Choose one</option></select>
"""

PAGE = """
def Index():
    n = state(0)
    shown = state(True)
    text = state("saved")
    mail = state("saved@example.com")
    num = state(5)
    day = state("2026-01-02")
    none = state(None)
    no = state(False)
    zero = state(0)
    half = state(2.5)
    yes = state(True)
    pick = state("a")
    lines = state("\\r\\nsecond\\r\\nthird")
    rows = state([1, 2, 3])
    return <form>
        <p id="n">{n}</p>
        <div>{PLAIN}</div>
        <div>{<section>{n}{BLOCK}<input id="both-block" type="radio" name="both" checked={pick == "b"} /></section> if shown else None}</div>
        <div>{<section><b>x</b><i>{n}</i>{<u>{NESTED}<input id="both-nested" type="radio" name="both" checked={pick == "a"} /></u> if n >= 0 else None}</section> if shown else None}</div>
        <select id="fixed" multiple value={["x", 'z & "y"']}><option value="x">X</option><option value="y" selected>Y</option><option value={'z & "y"'}>Z</option></select>
        <select id="text" value="b"><option value="a">A</option><option value="b">B</option></select>
        <select id="none" value="nowhere"><option value="1">1</option><option value="2">2</option></select>
        <select id="grouped" value={2}><optgroup label="a > b"><option value="1">1</option><option value={2}>2</option></optgroup><option value="2">again</option></select>
        <ul>{[<li key={r}><b>{n}</b>{<u><input id={f"row-{r}"} type="radio" name="row" checked={r == zero + 1} /></u> if r > 0 else None}</li> for r in rows]}</ul>
    </form>
"""


@unittest.skipIf(NODE is None, "node not installed")
class TypedBeforeTest(unittest.TestCase):
    page: dict[str, object]

    @classmethod
    def setUpClass(cls) -> None:
        source = PAGE
        for place in ("plain", "block", "nested"):
            source = source.replace("{" + place.upper() + "}", FIELDS.replace("{in}", place))
        root, app = make_app({"ui/pages/index.lynpy": source})
        cls.addClassCleanup(shutil.rmtree, root, True)
        res = call(app, "GET", "/", {"accept": "text/html"})
        cls.page = {"status": res.status, "headers": dict(res.headers), "body": res.body_string}

    def _case(self, name: str) -> None:
        self.assertEqual(self.page["status"], 200, self.page["body"])
        doms = ["jsdom"] if name == "selects" else ["", "jsdom"]
        if not os.path.isdir(JSDOM):
            self.assertNotIn("CI", os.environ, "CI has jsdom (npm ci --ignore-scripts)")
            doms.remove("jsdom")
        for dom in doms:
            with self.subTest(dom or "the small DOM"):
                out = subprocess.run([str(NODE), SCRIPT, name, "/dev/stdin", DIST_DIR, dom], input=json.dumps({"/": self.page}),
                                     capture_output=True, text=True, timeout=120)
                self.assertEqual(out.stdout.strip() + out.stderr.strip(), "ok")
        if not doms:
            self.skipTest("needs jsdom: npm ci --ignore-scripts")

    def test_the_server_fills_the_fields_in(self) -> None:
        body = str(self.page["body"])
        self.assertIn('<input id="block-text" value="saved"', body)
        self.assertIn('<textarea id="block-area">\nsaved</textarea>', body)
        self.assertIn('<textarea id="nested-lines">\n\r\nsecond\r\nthird</textarea>', body)

    def test_inputs_as_a_browser_has_them(self) -> None:
        self._case("inputs")

    def test_a_select_shows_the_option_of_its_value(self) -> None:
        self._case("selects")

    def test_untouched_fields_show_the_state(self) -> None:
        self._case("untouched")

    def test_typed_text_stays_until_the_markup_is_rendered_again(self) -> None:
        self._case("typed")

    def test_typed_text_stays_outside_a_block_until_the_next_update(self) -> None:
        self._case("outside")

    def test_the_first_handler_sees_what_was_typed_before(self) -> None:
        self._case("reported")

    def test_a_choice_stays(self) -> None:
        self._case("chosen")

    def test_markup_of_another_state_shows_the_state(self) -> None:
        self._case("anotherState")

    def test_a_radio_group_of_another_state_shows_the_state(self) -> None:
        self._case("anotherChoice")

    def test_a_chosen_file_stays(self) -> None:
        self._case("chosenFile")

    def test_a_reset_brings_the_text_back(self) -> None:
        self._case("reset")


if __name__ == "__main__":
    unittest.main()
