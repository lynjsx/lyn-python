"""Differential test: each fixture runs as Python and, compiled to JavaScript by lyn-python, in Node with the browser
runtime (runtime/dist/lyn.js and the py.json helpers a page gets). The results must match.

Results are compared as describe() lists them: every value with its type, and every dict as its (key, value) pairs
in order, because JSON would hide both (a JS object lists integer-like keys first, and json.dumps writes 1 and "1"
alike). Two things JS can't tell apart are mapped before comparing, as docs/browser-stdlib.md says:
- a whole float is an int (2.0 is the number 2 in JS);
- a dict key is a string in the browser: 1, 1.0 and True are the key "1" there (Python has 1 == 1.0 == True as a
  key too, but keeps the int), None is "null".
KNOWN_DIFFERENCES pins down what that leaves different, with what the browser gives.
"""

from __future__ import annotations

import ast
import json
import math
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from typing import Any

from lyn.compiler.file_compiler import FileCompiler
from lyn.compiler.py_to_js import PyToJs
from lyn.runtime.browser_runtime import DIST_DIR, BrowserRuntime

NODE = shutil.which("node")

# Function bodies; each returns a value
CASES: list[str] = [
    # Key order: a dict keeps the order its keys were added, integer keys or not
    'return {"b": 1, 10: 2, 2: 3}',
    'd = {"b": 1}\nd[10] = 2\nd[2] = 3\nd["a"] = 4\nreturn d',
    'return list({"b": 1, "10": 2, "2": 3})',
    'out = ""\nfor k, v in {"z": 1, "5": 2, "1": 3}.items():\n    out += k + "=" + str(v) + ";"\nreturn out',
    'd = {"b": 1, "10": 2, "2": 3}\nreturn [list(d.keys()), list(d.values()), list(d.items())]',
    'd = {"b": 1, 10: 2, 2: 3}\nreturn [str(k) for k in d]',
    'd = {"b": 1, 10: 2, 2: 3}\nreturn [[str(k), v] for k, v in d.items()]',
    'd = {"b": 1, 10: 2, 2: 3}\ndel d[10]\nd[10] = 4\nreturn d',
    'd = {"a": 1, "1": 2, "b": 3}\nd.pop("a")\nd["a"] = 5\nreturn list(d.items())',
    'd = {"x": 1, 3: 2}\nd[3] = 7\nd["x"] = 8\nreturn d',
    'd = {"x": 1, 3: 2}\nd.update({"x": 9, 1: 5, "y": 0})\nreturn d',
    'd = {"x": 1}\nd.update([(4, "a"), ("x", 2), (2, "b")])\nreturn d',
    'd = {"b": 1}\nd.setdefault(7, [])\nd.setdefault("b", 99)\nd.setdefault(1, "one")\nreturn d',
    'd = {"b": 1, 10: 2}\ne = d.copy()\ne[2] = 3\nreturn [d, e]',
    'd = {"b": 1, 10: 2}\ne = dict(d)\ne[0] = "z"\nreturn [d, e]',
    'return dict([("b", 1), (10, 2), (2, 3)])',
    'a = {"b": 1, 10: 2}\nreturn {**a, 2: 3, "b": 9}',
    'a = {"b": 1, 10: 2}\nb = {3: "x", "b": 0}\nreturn {**b, **a}',
    'return {"b": 1, 10: 2} | {2: 3, "b": 4}',
    'd = {"z": 0}\nd |= {5: 1, 1: 2}\nreturn d',
    'return [6 | 3, 4 | 1]',
    'return {k: k * 2 for k in [3, 1, 2]}',
    'return {str(n): n for n in [10, 9, 1]}',
    'return {k: v for k, v in {"b": 1, 10: 2, 2: 3}.items() if v != 1}',
    'return {"x": 1, 3: 2, "y": 3, 1: 4}',
    'k = 9\nreturn {"x": 1, k: 2, 1: 3}',
    'return {1: "a", 2: "b", 3: "c"}',
    'return {3: "c", 1: "a", 2: "b"}',
    'return {"a": 1, "a": 2, 5: 3, 5: 4}',
    'return [{"b": 1, 3: 2}, {"n": {"5": "x", "2": "y"}}]',
    'd = {}\nfor i in range(12, 0, -1):\n    d[i] = i * i\nd["x"] = 0\nreturn [d, [str(k) for k in d]]',
    'd = {}\nfor i in range(20):\n    d[str(19 - i)] = i\nreturn [list(d)[:3], list(d.values())[-3:]]',
    'd = {"b": 1, 10: 2}\nd.clear()\nd[5] = "x"\nd["a"] = "y"\nd[1] = "z"\nreturn d',
    'd = {"b": 1, "10": 2, "2": 3}\nreturn [sorted(d), list(reversed(d)), list(enumerate(d)), list(zip(d, d.values()))]',
    'd = {"b": 1, 10: 2, 2: 3}\nreturn [len(d), "b" in d, 10 in d, 4 in d, d.get(2), d.get(99, "none"), d[10]]',
    'd = {"b": 1, "10": 2, "2": 3}\nreturn [min(d), max(d), sum(d.values()), any(d), all(d.values()), sorted(d.values(), reverse=True)]',
    'd = {"b": 1, 10: 2, 2: 3}\nreturn [str({"b": 1, "10": [1, "x"], "2": None}), f"{d.get(10)}"]',
    'rows = {"30": "c", "10": "a", "20": "b"}\nreturn ",".join(v for v in rows.values())',
    'd = {"b": 1, 10: 2, 2: 3}\nreturn {**d} == d',
    'return [{"a": 1, 2: 3} == {2: 3, "a": 1}, {"a": 1} == {"a": 1, "b": 2}, {"a": [1]} != {"a": [1]}]',
    'items = [{"id": 3, "n": "c"}, {"id": 1, "n": "a"}, {"id": 2, "n": "b"}]\nby_id = {it["id"]: it["n"] for it in items}\nreturn [by_id, by_id[1], by_id.get(3)]',
    'd = {"b": 1}\nd["c"] = 2\ndel d["b"]\nd["b"] = 3\nreturn d',
    'd = {2: "a", 1: "b"}\nd.pop(2)\nd[2] = "c"\nreturn d',
    'd = {"a": 1}\nd.pop("zz", None)\nreturn [d.pop("a"), d, d.pop("q", "dflt")]',
    'xs = [1, 2, 3, 4]\ndel xs[1]\ndel xs[-1]\nreturn xs',
    # Key types: True and 1.0 are the key 1 in Python, None is a key of its own
    'd = {}\nd[1] = "a"\nd[True] = "b"\nd[1.0] = "c"\nreturn [len(d), d[1], d[True]]',
    'd = {1: "a"}\nreturn [1 in d, True in d, 1.0 in d, d.get(1.0), d.get(True)]',
    'd = {0: "zero"}\nreturn [d[False], False in d, d.get(0.0)]',
    'd = {None: "n", "k": "v"}\nreturn [d[None], None in d, d.get(None)]',
    'return [int(k) + 1 for k in {1: "a", 20: "b"}]',
    'return {True: "t", "x": 1}["x"]',
    # Truthiness
    'return [bool(x) for x in [0, 0.0, "", "0", " ", [], {}, [0], {"a": 0}, None, -1, 0.5]]',
    'return [not {}, not {"a": 0}, 1 if {} else 2, [] or "empty", {"a": 1} and "full"]',
    # Equality and comparison
    'return [1 == 1.0, True == 1, False == 0, "1" == 1, None == False, None == None, "" == False, 0 == ""]',
    'return [[1, 2] == [1, 2], [1, 2] == [2, 1], [1, [2]] == [1, [2]], "a" != "b", 2 != 2.0]',
    'return ["10" < "9", "abc" < "abd", "Z" < "a", 1 < 1.5, True < 2, -1 < 0, "a" <= "a"]',
    'return [1 < 2 < 3, 3 > 2 > 2, 1 <= 1 < 2]',
    'return [max(1, 5.5, 3), min([4, 2, 8]), max("apple", "banana"), min("b", "a", "c"), sorted([3, 1.5, 2])]',
    'return [sorted(["b", "A", "a", "B"]), sorted([3, 1, 2], reverse=True), sorted(["bb", "a", "ccc"], key=len)]',
    'rows = [{"n": "b", "p": 2}, {"n": "a", "p": 10}, {"n": "c", "p": 2}]\nreturn [r["n"] for r in sorted(rows, key=lambda r: (r["p"], r["n"]))]',
    'return [sorted([[2, "b"], [10, "a"], [2, "a"]]), max([1, 10], [1, 9]), min([3], [3, 0]), sorted([True, 0, 0.5])]',
    'return sorted([1, "a"])',
    'return max(["x", None])',
    'return list(map(str, [1, 2.5, None]))',
    # Numbers: coercion, int and float
    'return [7 + 3 * 2, 7 / 2, 7 // 2, -7 // 2, 7 % 3, -7 % 3, 7 % -3, 2 ** 10, 2 ** -1]',
    'return [int("42"), int(" 7 "), int(3.99), int(-3.99), int(True), float("1.5"), float(3), int("ff", 16)]',
    'return [int("-12"), int("+3"), int("1_000"), int("0x1A", 16), int("101", 2), float(" 1e3 "), float("-.5"), float("1_0.5")]',
    'return int("12abc")',
    'return int("1.5")',
    'return int("")',
    'return float("1.5abc")',
    'return float("")',
    'return int(None)',
    'return [round(2.567, 2), round(1234.5678, -2), abs(-3), abs(-2.5)]',
    'return [round(2.5), round(3.5), round(-2.5), round(0.5), round(0.125, 2), round(2.675, 2)]',
    'return [str(1.5), str(0.1 + 0.2), str(1e-05), str(0.0001), str(-2.5), str(10 ** 15), str(1.5e-10)]',
    'return [str(True), str(None), str(False), str(42), str("x"), str([1, "a", None, True]), str({"k": "v"})]',
    'return [f"{1.5}", f"{None}", f"{[1, 2]}", f"{3.14159:.2f}", f"{1234567:,}", f"{7:03d}", f"{0.25:.0%}"]',
    'return [repr("it\'s"), repr("a"), repr([1, "b"]), repr({"b": 1, "2": [None]})]',
    'return ["%s-%d" % ("a", 3), "%.2f" % 2.5, "ab" * 3, [0] * 3, "a" + "b", [1] + [2]]',
    'return [float("inf") > 10 ** 300, -float("inf") < 0, float("nan") == float("nan")]',
    # an item read and written: d[k] += v, each part evaluated once
    'd = {"b": 1, "10": 2}\nd["b"] += 5\nd["10"] *= 3\nk = "b"\nd[k] -= 2\nreturn d',
    'd = {"a": {"n": 7}, "l": [1, 2, 3]}\nd["a"]["n"] //= 2\nd["l"][-1] += 10\nd["l"][0] **= 3\nreturn d',
    'd = {"s": "a", "l": [1], "m": {"x": 1}}\nd["s"] += "b"\nd["l"] += [2]\nd["m"] |= {"y": 2}\nd["s"] *= 2\nreturn d',
    'xs = [5, 6, 7]\ni = 1\nxs[i] += 1\nxs[i + 1] %= 4\nxs[i - 1] /= 2\nxs[-1] -= 1\nreturn xs',
    'ks = ["a", "b", "c"]\nd = {"a": 1, "b": 1, "c": 1}\nd[ks.pop()] += 5\nreturn [d, ks]',
    'counts = {}\nfor w in ["x", "10", "x", "2"]:\n    if w not in counts:\n        counts[w] = 0\n    counts[w] += 1\nreturn counts',
    'return [bool(float("nan")), str(float("inf")), str(float("-inf")), str(float("nan"))]',
    'return [len("héllo"), "héllo".upper(), "a,b,,c".split(","), "  x ".strip(), "x".zfill(3)]',
]

# Fixtures whose results differ because JS can't tell the types apart, with what the browser gives (see
# docs/browser-stdlib.md, "Where the browser differs"). Python's result must differ from it.
KNOWN_DIFFERENCES: list[tuple[str, Any]] = [
    # 1 and "1" are one key in the browser
    ('d = {1: "a", "1": "b"}\nreturn [len(d), d[1]]', [1, "b"]),
    ('return "1" in {1: "a"}', True),
    # keys come back as strings
    ('return list({"b": 1, 10: 2})', ["b", "10"]),
    ('return [k + 1 for k in {1: "a"}]', ["11"]),
    ('return sorted({"b": 1, 10: 2})', ["10", "b"]),
    # a whole float is an int
    ('return [str(2.0), str(10 / 2), f"{4.0}"]', ["2", "5", "4"]),
    # a tuple is a list
    ('return (1, 2) == [1, 2]', True),
    # <, <=, >, >= are JavaScript's: lists compare as text, mixed types don't raise
    ('return [[10] < [9], None < 1]', [True, True]),
]

# JSON the server sends (state, RPC results, live events): parsed in the browser, then written back
JSON_TEXTS: list[str] = [
    '{"b":1,"10":2,"2":3}',
    '{"a":{"5":1,"x":2,"1":3},"list":[{"9":"a","0":"b"}]}',
    '{"3":"c","1":"a","2":"b"}',
    '{"x":1,"4294967295":2,"4294967294":3,"-1":4,"01":5}',
    '{"\\u0000k":1,"7":2,"k":3}',
    '{"__proto__":{"2":"x","1":"y"},"0":null}',
    '[1,"2",{"1":[{"0":0}]}]',
    '{"s":"a \\" \\"1\\": b","2":"\\\\","1":"x"}',
]

COMPONENT = """
def Parity():
    tick = state(0)
    return <div data-tick={[tick, CALLS]}></div>
"""


def _source(bodies: list[str]) -> str:
    fns = [f"def t{i}():\n{textwrap.indent(body, '    ')}\n" for i, body in enumerate(bodies)]
    # (the attribute calls each one: a page only gets the helpers its browser code reaches)
    return "\n".join(fns) + COMPONENT.replace("CALLS", ", ".join(f"t{i}()" for i in range(len(bodies))))


def browser_key(k: Any) -> str:
    """What a Python dict key is in the browser (see the module docstring)."""
    if k is True:
        return "1"
    if k is False:
        return "0"
    if k is None:
        return "null"
    if isinstance(k, float) and k.is_integer():
        return str(int(k))
    return str(k)


def describe(v: Any) -> Any:
    if v is None:
        return ["None"]
    if isinstance(v, bool):
        return ["bool", v]
    if isinstance(v, int):
        return ["int", v]
    if isinstance(v, float):
        if math.isnan(v):
            return ["float", "NaN"]
        if math.isinf(v):
            return ["float", "Infinity" if v > 0 else "-Infinity"]
        return ["int", int(v)] if v.is_integer() else ["float", v]
    if isinstance(v, str):
        return ["str", v]
    if isinstance(v, (list, tuple)):
        return ["list", [describe(x) for x in v]]
    if isinstance(v, dict):
        return ["dict", [[["str", browser_key(k)], describe(x)] for k, x in v.items()]]
    return ["other", str(v)]


NODE_HELPERS = r"""
const php = __pe.php;
// (an older runtime without ordered maps: plain JS, so this file can measure what it gets wrong)
const keysOf = php.ownKeys || Object.keys;
const toJson = php.json || JSON.stringify;
const parseJson = php.parseJson || JSON.parse;
function describe(v) {
  if (v === null || v === undefined) return ['None'];
  if (typeof v === 'boolean') return ['bool', v];
  if (typeof v === 'number') return Number.isFinite(v) ? (Number.isInteger(v) ? ['int', v] : ['float', v]) : ['float', String(v)];
  if (typeof v === 'string') return ['str', v];
  if (Array.isArray(v)) return ['list', v.map(describe)];
  if (typeof v === 'object') return ['dict', keysOf(v).map((k) => [['str', k], describe(v[k])])];
  return ['other', String(v)];
}
function run(i) {
  try {
    const v = __pe.fn['t' + i]();
    let json = null;
    try { json = toJson(v); } catch (e) { json = null; }
    return { ok: true, v: describe(v), json };
  } catch (e) {
    return { ok: false, v: String(e && e.message) };
  }
}
"""


def run_in_node(bodies: list[str], json_texts: list[str]) -> dict[str, Any]:
    cf = FileCompiler.compile_source(_source(bodies), file="parity.lynpy")
    in_browser = {fn.name for fn in cf.functions if fn.can_run_in_browser and not fn.called_from_handlers}
    missing = [i for i in range(len(bodies)) if f"t{i}" not in in_browser]
    script = (
        "global.window = global;\n"
        "global.document = { readyState: 'complete', querySelectorAll: () => [], querySelector: () => null, addEventListener() {} };\n"
        f"require({json.dumps(os.path.join(DIST_DIR, 'lyn.js'))});\n"
        # the py.json helpers the file uses, minified and tree-shaken, as a page gets them
        + BrowserRuntime.py_bundle_for(cf.used_py) + "\n"
        + cf.js_code + "\n"
        + NODE_HELPERS
        + f"const out = {{ cases: [], json: [] }};\nfor (let i = 0; i < {len(bodies)}; i++) out.cases.push(run(i));\n"
        + f"for (const t of {json.dumps(json_texts)}) {{ const v = parseJson(t); out.json.push({{ v: describe(v), back: toJson(v) }}); }}\n"
        + "console.log(JSON.stringify(out));\n"
    )
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
        fh.write(script)
        path = fh.name
    try:
        res = subprocess.run([NODE, path], capture_output=True, text=True)
    finally:
        os.unlink(path)
    if res.returncode != 0:
        raise AssertionError("Node failed running the parity script:\n" + res.stderr[-4000:])
    out = json.loads(res.stdout)
    out["missing"] = missing
    return out


def run_in_python(body: str) -> dict[str, Any]:
    ns: dict[str, Any] = {}
    exec(f"def t():\n{textwrap.indent(body, '    ')}\n", ns)
    try:
        return {"ok": True, "value": ns["t"]()}
    except Exception as e:  # noqa: BLE001 - an exception is a result to compare
        return {"ok": False, "v": f"{type(e).__name__}: {e}"}


def py_json(v: Any) -> str | None:
    try:
        return json.dumps(v, separators=(",", ":"), allow_nan=False, ensure_ascii=False)
    except (TypeError, ValueError):
        return None


def parity_failures() -> tuple[list[str], int]:
    """Every mismatch between Python and the browser, and the number of comparisons made."""
    bodies = CASES + [body for body, _ in KNOWN_DIFFERENCES]
    node = run_in_node(bodies, JSON_TEXTS)
    failures: list[str] = []
    checks = 0
    for i in node["missing"]:
        failures.append(f"{bodies[i]!r}\n      not compiled for the browser")
    for i, body in enumerate(CASES):
        py, js = run_in_python(body), node["cases"][i]
        checks += 1
        if not py["ok"] or not js["ok"]:
            if py["ok"] != js["ok"]:
                failures.append(f"{body!r}\n      Python: {py.get('v', describe(py.get('value')))}\n      JS:     {js['v']}")
            continue
        want = describe(py["value"])
        if js["v"] != want:
            failures.append(f"{body!r}\n      Python: {json.dumps(want)}\n      JS:     {json.dumps(js['v'])}")
            continue
        # The value as JSON: what goes back to the server (RPC arguments, state) has the same keys in the same order
        text = py_json(py["value"])
        if text is not None:
            checks += 1
            if js["json"] is None or describe(json.loads(js["json"])) != describe(json.loads(text)):
                failures.append(f"{body!r} as JSON\n      Python: {text}\n      JS:     {js['json']}")
    for j, (body, expected) in enumerate(KNOWN_DIFFERENCES):
        py, js = run_in_python(body), node["cases"][len(CASES) + j]
        checks += 1
        if expected is None:  # Python features the browser doesn't have: an error there
            if js["ok"]:
                failures.append(f"{body!r}\n      expected an error in the browser, got {json.dumps(js['v'])}")
            continue
        if not js["ok"] or js["v"] != describe(expected):
            failures.append(f"{body!r}\n      documented browser result: {json.dumps(describe(expected))}\n      JS: {json.dumps(js['v'])}")
        if py["ok"] and describe(py["value"]) == describe(expected):
            failures.append(f"{body!r}\n      no longer differs from Python: move it to CASES and fix the docs")
    for t, js in zip(JSON_TEXTS, node["json"]):
        checks += 2
        want = describe(json.loads(t))
        if js["v"] != want:
            failures.append(f"parseJson({t})\n      Python: {json.dumps(want)}\n      JS:     {json.dumps(js['v'])}")
        if describe(json.loads(js["back"])) != want:
            failures.append(f"json(parseJson({t}))\n      Python: {t}\n      JS:     {js['back']}")
    return failures, checks


@unittest.skipIf(NODE is None, "node not installed")
class ParityTest(unittest.TestCase):
    def test_python_and_the_browser_agree(self) -> None:
        failures, checks = parity_failures()
        self.assertGreater(checks, len(CASES))
        if failures:
            self.fail(f"{len(failures)} parity mismatch(es) between Python and the browser:\n  - " + "\n  - ".join(failures))

    def test_a_proto_key_is_a_key_not_the_prototype(self) -> None:
        js = PyToJs().emit_expr(ast.parse('{"__proto__": 1, "a": 2}', mode="eval").body)
        self.assertEqual(js, '__pe.py.dict_lit([["__proto__", 1], ["a", 2]])')

    def test_dict_displays_in_js_order_stay_object_literals(self) -> None:
        js = FileCompiler.compile_source(
            _source(['return [{"a": 1, "b": 2}, {1: "x", 2: "y", "k": 3}, {}, {"b": 1, 10: 2}, {True: 1}]']),
            file="lit.lynpy",
        ).js_code
        self.assertIn('({ "a": 1, "b": 2 })', js)
        self.assertIn('({ "1": "x", "2": "y", "k": 3 })', js)
        self.assertIn("({  })", js)
        self.assertIn('__pe.py.dict_lit([["b", 1], [10, 2]])', js)
        self.assertIn("__pe.py.dict_lit([[true, 1]])", js)

    def test_py_json_helpers_and_functions_have_distinct_names(self) -> None:
        # A page gets only the helpers its functions need, looked up by name: a helper named like a function
        # (repr) would be taken for the function and left out
        cat = BrowserRuntime.py_catalog()
        self.assertEqual(set(cat["helpers"]) & set(cat["functions"]), set())
        self.assertIn("reprOf", cat["needs"]["toStr"])

    def test_island_state_keeps_the_server_order(self) -> None:
        from lyn import App, AppTester, Config, Project

        with tempfile.TemporaryDirectory() as root:
            for path, text in {
                "lyn.json": json.dumps({"sources": ["ui"], "pages": "ui/pages", "cache": ".lyn-cache"}),
                "ui/pages/index.lynpy": (
                    "def Index():\n"
                    '    items = state({"b": "B", 10: "Ten", 2: "Two"})\n'
                    "    return (\n"
                    "        <main>\n"
                    "            <ul>{[<li>{v}</li> for v in items.values()]}</ul>\n"
                    '            <button onClick={lambda: items.update({1: "One"})}>add</button>\n'
                    "        </main>\n"
                    "    )\n"
                ),
            }.items():
                os.makedirs(os.path.dirname(os.path.join(root, path)), exist_ok=True)
                with open(os.path.join(root, path), "w", encoding="utf-8") as fh:
                    fh.write(text)
            html = AppTester(App(Project(Config.load_file(root)))).get("/").assert_ok().body
        self.assertIn("<li>B</li><li>Ten</li><li>Two</li>", html.replace("\n", ""))
        state = html.split('data-pe-state="', 1)[1].split(">", 1)[1].split("</script>", 1)[0]
        self.assertIn('{"b": "B", "10": "Ten", "2": "Two"}', state)
        script = (
            "global.window = global;\n"
            "global.document = { readyState: 'loading', addEventListener() {} };\n"
            f"require({json.dumps(os.path.join(DIST_DIR, 'lyn.js'))});\n"
            f"const st = __pe.php.parseJson({json.dumps(state)});\n"
            "const items = Object.values(st.state)[0];\n"
            "__pe.php.setKey(items, 1, 'One');\n"
            "console.log(JSON.stringify([__pe.php.ownKeys(items), __pe.php.values(items), __pe.php.json(items)]));\n"
        )
        out = json.loads(subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out, [["b", "10", "2", "1"], ["B", "Ten", "Two", "One"], '{"b":"B","10":"Ten","2":"Two","1":"One"}'])
        self.assertIn("__pe.py.values(", html)


if __name__ == "__main__":  # a report of every mismatch, also against an older checkout
    found, n = parity_failures()
    print("\n".join(found))
    print(f"{len(found)} mismatch(es) in {n} checks ({len(CASES)} cases, {len(KNOWN_DIFFERENCES)} known differences, {len(JSON_TEXTS)} JSON texts)")
