"""Regression tests for feedback/doc-challenge-2026-12-17.md, browser side: the Python helpers a page gets (py.json)
and the number display of runtime/lyn.js, run in Node and compared with what Python itself gives.

Each case is a Python expression and the browser call that compiled code makes for it. Values are compared as
tests/test_parity.py's describe() lists them (a whole float is an int in JS); an exception is compared by its class
name (err.name in the browser).
"""

from __future__ import annotations

import json
import math
import os
import random
import shutil
import subprocess
import sys
import unittest
import warnings
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lyn.runtime.browser_runtime import DIST_DIR, BrowserRuntime
from test_feedback1_security import call, make_app
from test_parity import describe

NODE = shutil.which("node")
REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def js(v: Any) -> str:
    """A Python value as a JS literal."""
    if isinstance(v, float) and math.isnan(v):
        return "NaN"
    return json.dumps(v)


def pyr(v: Any) -> str:
    """A Python value as Python source (inf and nan included)."""
    if isinstance(v, float) and not math.isfinite(v):
        return f"float({str(v)!r})"
    return repr(v)


def assign(code: str, v: Any) -> Any:
    """The targets of `code` (an assignment from v), as a list: for unpacking cases."""
    ns: dict[str, Any] = {"v": v}
    exec(code, ns)  # noqa: S102 - the test's own statements
    return [ns[k] for k in sorted(ns) if k not in ("v", "__builtins__")]


def method(s: str, name: str, *args: Any) -> tuple[str, str]:
    """s.name(*args) in Python, py.name(s, *args) in the browser."""
    return f"{s!r}.{name}(*{list(args)!r})", f"py.{name}({', '.join(js(a) for a in (s, *args))})"


def fmt(v: Any, spec: str) -> tuple[str, str]:
    return f"format({pyr(v)}, {spec!r})", f"py.fmt({js(v)}, {json.dumps(spec)})"


def pct(f: str, args: Any) -> tuple[str, str]:
    return f"{f!r} % {args!r}", f"py.mod({json.dumps(f)}, {js(list(args) if isinstance(args, tuple) else args)})"


def fn(name: str, *args: Any) -> tuple[str, str]:
    return f"{name}({', '.join(pyr(a) for a in args)})", f"py.{name}({', '.join(js(a) for a in args)})"


# DC-07: strings are code points, as in Python
STRINGS = [
    fn("len", "😀"), fn("len", "👨‍👩‍👧"), fn("len", "🇨🇦"), fn("len", "héllo"),
    ("'😀ab'[1]", "py.getitem('😀ab', 1)"), ("'😀ab'[-1]", "py.getitem('😀ab', -1)"), ("'a😀b'[1]", "py.getitem('a😀b', 1)"),
    method("😀abc", "find", "a"), method("😀abc", "find", "a", 2), method("😀a😀a", "rfind", "a"), method("😀abc", "index", "c"),
    method("abc", "find", "", 3), method("abc", "find", "", 4), method("a😀b", "count", ""),
    fn("sorted", ["é", "😀", "￿", "a"]), fn("min", ["😀", "￿"]), fn("max", "😀", "￿"),
    ("'😀' < '\\uffff'", "py.lt('😀', '\\uffff')"), ("['b', 1] < ['b', 2]", "py.lt(['b', 1], ['b', 2])"),
    ("[1, 2] <= [1]", "py.le([1, 2], [1])"), ("[10] < [9]", "py.lt([10], [9])"), ("None < 1", "py.lt(null, 1)"),
    ("'a' > 1", "py.gt('a', 1)"), ("float('nan') <= 1", "py.le(NaN, 1)"), ("True >= 1", "py.ge(true, 1)"),
    fmt("😀", ">3"), method("😀", "center", 4, "*"), method("x", "center", 4, "*"), method("ab", "center", 5, "*"),
    method("😀", "zfill", 3), method("😀", "ljust", 3, "-"), method("😀", "rjust", 3),
    ("'😀ab'[0:2]", "py.slice('😀ab', 0, 2, null)"),
]

# DC-08: string methods
METHODS = [
    method("hello world's end", "title"), method("o'neil mcdonald-smith", "title"), method("3rd street", "title"),
    method("ǆemal", "capitalize"), method("ǆemal", "title"), method("ßa", "title"), method("ﬁx", "title"), method("hELLO wORLD", "capitalize"),
    method("\x1cx\x1f", "strip"), method("\x85 x　", "strip"), method("﻿x", "strip"), method("a\x1cb", "split"),
    method("a b  c  ", "split", None, 1), method("  a b  ", "split", None, 0), method("", "split"), method("a,b,,c", "split", ","),
    method("a,b,c", "split", ",", 1), method("a,b,c", "rsplit", ",", 1), method(" a b c ", "rsplit", None, 1), method("abc", "split", ""),
    method("a\nb\r\nc\rd\x0be f\x85g", "splitlines"), method("x\n", "splitlines"), method("x\n\ny\r\n", "splitlines", True), method("", "splitlines"),
    method("²", "isdigit"), method("١٢٣", "isdigit"), method("½", "isdigit"), method("½", "isnumeric"), method("一二", "isnumeric"),
    method("٣", "isdecimal"), method("²", "isdecimal"), method("ßé", "isalpha"), method("日本", "isalpha"), method("a1", "isalpha"),
    method("é٣", "isalnum"), method("a-b", "isalnum"), method("\x1c", "isspace"), method("﻿", "isspace"), method("", "isspace"),
    method("ABC1", "isupper"), method("ǅ", "isupper"), method("ß", "islower"), method("abC", "islower"), method("123", "isupper"),
    method("aaa", "replace", "", "-"), method("a😀", "replace", "", "|"), method("aaa", "replace", "", "-", 2), method("aaa", "replace", "a", "b", 2),
    method("xyabcyx", "strip", "xy"), method("a-z-b", "strip", "a-"), method("]x[", "strip", "[]"), method("^x^", "lstrip", "^"),
    method("Straße", "casefold"), method("ﬁ", "casefold"), method("Hello ß", "swapcase"),
    method("a=b=c", "partition", "="), method("a=b=c", "rpartition", "="), method("abc", "partition", "="), method("abc", "rpartition", "="),
    method("abc", "rindex", "z"), method("abc", "index", "z"),
    ("','.join(['a', 1])", "py.join(',', ['a', 1])"), ("','.join(['a', 'b'])", "py.join(',', ['a', 'b'])"),
]

# DC-09: the errors Python raises
ERRORS = [
    ("{'a': 1}['zz']", "py.getitem({a: 1}, 'zz')"), ("[1][5]", "py.getitem([1], 5)"), ("[1][-2]", "py.getitem([1], -2)"),
    ("'ab'[5]", "py.getitem('ab', 5)"), ("None[0]", "py.getitem(null, 0)"), ("[1]['a']", "py.getitem([1], 'a')"), ("5[0]", "py.getitem(5, 0)"),
    ("1 / 0", "py.div(1, 0)"), ("1.5 / 0.0", "py.div(1.5, 0)"), ("7 / 2", "py.div(7, 2)"), ("1 // 0", "py.floordiv(1, 0)"),
    ("1 % 0", "py.mod(1, 0)"), ("1 // 0.1", "py.floordiv(1, 0.1)"), ("-7 // 2", "py.floordiv(-7, 2)"), ("7.5 // -2", "py.floordiv(7.5, -2)"),
    ("-7.5 % 2", "py.mod(-7.5, 2)"), ("7 % -3", "py.mod(7, -3)"), ("'a' / 1", "py.div('a', 1)"),
    ("int(float('inf'))", "py.int(Infinity)"), ("round(float('nan'))", "py.round(NaN)"),
    fn("min", []), fn("max", []), ("min([], default=7)", "py.minkw([[]], null, 7)"), ("max([3, 1, 2], key=lambda x: -x)", "py.maxkw([[3, 1, 2]], (x) => -x)"),
    ("min(['bb', 'a', 'cc'], key=len)", "py.minkw([['bb', 'a', 'cc']], (s) => py.len(s))"), ("max('ab', 'b', key=len)", "py.maxkw(['ab', 'b'], py.len)"),
    ("min(1, 2, default=0)", "py.minkw([1, 2], null, 0)"),
    fn("int", "١٢"), fn("int", " 12　"), fn("int", "0x1f", 16), fn("int", "0x1f", 0), fn("int", "010", 0), fn("int", "1_0"), fn("int", "1__0"),
    fn("int", "12abc"), fn("float", "١.٥"), fn("float", "1_0.5"), fn("float", "\u30002.5\x85"), fn("float", "\x1c2.5"), fn("int", "\x1c12"),
    ("[1, 2].index(3)", "py.index([1, 2], 3)"), ("[1, 2].remove(3)", "py.remove([1, 2], 3)"), ("{}.pop('k')", "py.pop({}, 'k')"),
    ("[].pop()", "py.pop([])"), ("[1].pop(4)", "py.pop([1], 4)"), ("{'k': 1}.pop('k')", "py.pop({k: 1}, 'k')"), ("{}.pop('k', 0)", "py.pop({}, 'k', 0)"),
    ("{'a': 1}.append(3)", "py.append({a: 1}, 3)"), ("None.append(3)", "py.append(null, 3)"), ("'ab'.append('c')", "py.append('ab', 'c')"),
    ("{'a': 1}.extend([3])", "py.extend({a: 1}, [3])"), ("{'a': 1}.insert(0, 3)", "py.insert({a: 1}, 0, 3)"), ("{'a': 1}.remove('a')", "py.remove({a: 1}, 'a')"),
    ("[1].extend(None)", "py.extend([1], null)"), ("[1].extend(5)", "py.extend([1], 5)"), ("[1].get(0)", "py.get([1], 0)"), ("None.get('a')", "py.get(null, 'a')"),
    ("[1].keys()", "py.keys([1])"), ("None.values()", "py.values(null)"), ("'a'.items()", "py.items('a')"), ("[1].update({'a': 1})", "py.update([1], {a: 1})"),
    ("{}.update(None)", "py.update({}, null)"), ("[1].setdefault('a', 1)", "py.setdefault([1], 'a', 1)"), ("'a'.pop()", "py.pop('a')"), ("None.clear()", "py.clear(null)"),
    ("'a'.copy()", "py.copy('a')"), ("{'a': 1}.sort()", "py.sort({a: 1})"), ("{**None}", "py.dict_lit([...py.unpack_dict(null)])"), ("{**{'a': 1}, 'b': 2}", "py.dict_lit([...py.unpack_dict({a: 1}), ['b', 2]])"),
    ("(lambda xs: (xs.append(3), xs.extend('ab'), xs.insert(0, 9), xs.remove(1), xs.extend(xs), xs))([1])[-1]",
     "((xs) => (py.append(xs, 3), py.extend(xs, 'ab'), py.insert(xs, 0, 9), py.remove(xs, 1), py.extend(xs, xs), xs))([1])"),
    # (an object of the browser's own that has the method)
    ("7", "py.get(new Map([['a', 7]]), 'a')"), ("['x']", "((set) => (py.clear(set), [...set, 'x']))(new Set([1]))"),
    ("'a' + 1", "py.add('a', 1)"), ("[1] + 'a'", "py.add([1], 'a')"), ("None + 1", "py.add(null, 1)"), ("True + 1", "py.add(true, 1)"),
    ("'ab' * 2.5", "py.mul('ab', 2.5)"), ("'ab' * True", "py.mul('ab', true)"), ("1 in 'abc'", "py.contains('abc', 1)"),
    fn("abs", None), fn("len", None), fn("len", 5),
    ("'%d' % 'x'", "py.mod('%d', ['x'])"), ("'%s %s' % ('a',)", "py.mod('%s %s', ['a'])"), ("'%s' % ('a', 'b')", "py.mod('%s', ['a', 'b'])"),
    ("'%(a)s' % {'b': 1}", "py.mod('%(a)s', {b: 1})"),
    ("[0, 1, 2][::0]", "py.slice([0, 1, 2], null, null, 0)"), ("list(range(1, 5, 0))", "py.range(1, 5, 0)"),
]

# DC-10: format specs, %-formatting, repr() and sum()
FORMATS = [
    fmt(1e21, ".2f"), fmt(255, "#b"), fmt(255, "#o"), fmt(255, "#X"), fmt(255, "x"), fmt(1234.5, "e"), fmt(1234.5, ".2E"), fmt(0.0, "e"),
    fmt(2.5, ".0e"), fmt(-2.25, ".1f"), fmt(2.675, ".2f"), fmt(0.125, ".2f"), fmt(-0.001, ".2f"), fmt(-0.0, "f"), fmt(1e-7, "f"),
    fmt(123.0, ".3"), fmt(1.0, ".3"), fmt(100.0, ".3"), fmt(0.0001, ".3"), fmt(0.5, "g"), fmt(1e-5, "g"), fmt(123456789, "g"), fmt(1234567.0, "G"),
    fmt(0.00001234, ".2g"), fmt(1.5, "%"), fmt(0.25, ".0%"), fmt(12345.678, "_.2f"), fmt(255, "_x"), fmt(65535, "_b"), fmt(1234567, ","),
    fmt(1234, "08,"), fmt(-5, "05"), fmt(-5, "=+8"), fmt(5, "+"), fmt(5, " "), fmt(-5, " "), fmt(3.14159, "*^12.3f"), fmt(42, "<6"),
    fmt("ab", "5"), fmt("ab", ">5"), fmt("ab", "^6"), fmt("abcdef", ".3"), fmt("ab", "*<5"), fmt(True, ">5"), fmt(True, ""), fmt(None, ""),
    fmt(None, ">5"), fmt([1], ">5"), fmt(65, "c"), fmt(1.5, "d"), fmt(5, ".2d"), fmt("x", "d"), fmt(5, "s"), fmt("x", "+"), fmt(7, "03d"),
    fmt(float("inf"), "f"), fmt(float("-inf"), ">6"), fmt(float("nan"), "F"), fmt(1e300, "f"), fmt(5e-324, "e"), fmt(1.5, ""), fmt(0.1 + 0.2, ""),
    fmt(12.0, ".2"), fmt(9.999, ".3"), fmt(9.9999, ".3g"), fmt(0.0, "g"), fmt(0.0, ".3"), fmt(123, "n"), fmt(1.5, "n"), fmt(5, "#x"),
    pct("%s|%5.1f", ("x", 3.14159)), pct("%s|%5.1f", (None, -2.25)), pct("%d", (3.7,)), pct("%-5d|", (3,)), pct("%05d", (-3,)),
    pct("%+d %x %#o %X", (4, 255, 8, 255)), pct("%c%c", (65, "b")), pct("%r %a", ("é", "é")), pct("%5s|%-5s|%.2s", ("ab", "ab", "xyz")),
    pct("%e %g %G %.3f", (1234.5, 0.00001, 1e20, 2.0005)), pct("%(a)s-%(b)03d", {"a": "x", "b": 7}), pct("100%%", ()),
    pct("%.1f", (0.25,)), pct("%.0f", (2.5,)), pct("%*d", (5, 42)), pct("%s", "solo"), pct("%i", (True,)),
    fn("repr", "​x​"), fn("repr", "\x7f\x85\xa0é😀 \t\n\\'"), fn("repr", "it's \"q\""), fn("repr", "\x00\x1b"), fn("repr", ["a "]),
    fn("ascii", "é😀​"), fn("ascii", {"k": "ü"}), fn("repr", 1e-7), fn("repr", -0.0), fn("str", 1e-5), fn("str", 0.1 + 0.2), fn("str", 123456789.123456789),
    ("'{} {x!r:>5} {0}'.format(1, x='a')", "py.sformat('{} {x!r:>5} {0}', [1], {x: 'a'})"),
    ("'{} {x!r:>5}'.format(1, x='a')", "py.sformat('{} {x!r:>5}', [1], {x: 'a'})"),
    ("'{0:{1}}|{{}}|{d[k]}'.format(3.14159, '.2f', d={'k': 'v'})", "py.sformat('{0:{1}}|{{}}|{d[k]}', [3.14159, '.2f'], {d: {k: 'v'}})"),
    ("'{:>{}}'.format('a', 4)", "py.sformat('{:>{}}', ['a', 4])"), ("'{} {}'.format(1)", "py.sformat('{} {}', [1])"),
    ("'{z}'.format()", "py.sformat('{z}', [])"), ("'{'.format()", "py.sformat('{', [])"), ("'{!a}'.format('é')", "py.sformat('{!a}', ['é'])"),
    fn("sum", [1, 2, 3]), fn("sum", [True, True]), fn("sum", [1, 2], 10), fn("sum", [[1], [2]], []), fn("sum", ["a", "b"]), fn("sum", ["a"], ""),
    fn("sum", [1, "a"]), ("sum([float('inf'), 1.0])", "py.sum([Infinity, 1.0])"), fn("sum", [1e308, 1e308, -1e308]), fn("sum", []),
]

# CPython 3.12+ adds floats with compensation; 3.10 and 3.11 don't (docs/browser-stdlib.md)
COMPENSATED_SUMS = [
    fn("sum", [0.1] * 10), fn("sum", [1, 0.1, 0.2]), fn("sum", [1e16, 1.0, -1e16]), fn("sum", [0.1, 0.2, 0.3, -0.6]),
]

# Exceptions: py.exc() makes them, py.exc_match() is `except ...:`, str(e) is the message
EXCEPTIONS = [
    ("str(KeyError('k'))", "py.str(py.exc('KeyError', ['k']))"), ("str(ValueError('bad'))", "py.str(py.exc('ValueError', ['bad']))"),
    ("str(ValueError())", "py.str(py.exc('ValueError', []))"), ("str(ValueError('a', 2))", "py.str(py.exc('ValueError', ['a', 2]))"),
    ("repr(ValueError('x'))", "py.repr(py.exc('ValueError', ['x']))"), ("type(KeyError()).__name__", "py.type_name(py.exc('KeyError', []))"),
    ("isinstance(KeyError(), LookupError)", "py.exc_match(py.exc('KeyError', []), ['LookupError'])"),
    ("isinstance(ZeroDivisionError(), (ValueError, ArithmeticError))", "py.exc_match(py.exc('ZeroDivisionError', []), ['ValueError', 'ArithmeticError'])"),
    ("isinstance(TypeError(), ValueError)", "py.exc_match(py.exc('TypeError', []), ['ValueError'])"),
    ("isinstance(RecursionError(), RuntimeError)", "py.exc_match(py.exc('RecursionError', []), ['RuntimeError'])"),
    ("isinstance(TypeError(), Exception)", "py.exc_match(new TypeError('x'), ['Exception'])"),
    ("isinstance(TypeError(), TypeError)", "py.exc_match(new TypeError('x'), ['TypeError'])"),
    ("isinstance(NameError(), NameError)", "py.exc_match(new ReferenceError('x'), ['NameError'])"),
    ("isinstance(ValueError(), BaseException)", "py.exc_match(new Error('x'), ['BaseException'])"),
    ("isinstance(Exception(), ValueError)", "py.exc_match(new Error('x'), ['ValueError'])"),
    ("[type(x).__name__ for x in (1, 1.5, 'a', True, None, [], {})]", "[1, 1.5, 'a', true, null, [], {}].map(py.type_name)"),
    ("assign('a, b, c = v', [1, 2, 3])", "py.unpack([1, 2, 3], 3, -1)"), ("assign('a, b, c = v', [1, 2, 3, 4])", "py.unpack([1, 2, 3, 4], 3, -1)"),
    ("assign('a, b, c = v', [1, 2])", "py.unpack([1, 2], 3, -1)"), ("assign('a, *b, c = v', [1, 2, 3, 4])", "py.unpack([1, 2, 3, 4], 3, 1)"),
    ("assign('a, *b, c = v', [1])", "py.unpack([1], 3, 1)"), ("assign('*a, b = v', [1])", "py.unpack([1], 2, 0)"),
    ("assign('a, b = v', 'xy')", "py.unpack('xy', 2, -1)"), ("assign('a, b = v', {'k': 1, 'j': 2})", "py.unpack({k: 1, j: 2}, 2, -1)"),
    ("assign('a, b = v', 5)", "py.unpack(5, 2, -1)"), ("assign('a, b = v', None)", "py.unpack(null, 2, -1)"),
]

# list.sort() and list.reverse() (in place)
IN_PLACE = [
    ("(lambda xs: (xs.sort(), xs)[1])([3, 1, 2])", "((xs) => [py.sort(xs), xs][1])([3, 1, 2])"),
    ("(lambda xs: (xs.sort(key=len, reverse=True), xs)[1])(['a', 'ccc', 'bb', 'dd'])", "((xs) => [py.sort(xs, py.len, true), xs][1])(['a', 'ccc', 'bb', 'dd'])"),
    ("(lambda xs: (xs.reverse(), xs)[1])([1, 2, 3])", "((xs) => [py.reverse(xs), xs][1])([1, 2, 3])"),
    ("sorted([(1, 'b'), (1, 'a'), (0, 'z')], reverse=True)", "py.sorted([[1, 'b'], [1, 'a'], [0, 'z']], null, true)"),
    ("sorted(['b', 'B', 'a'], key=str.lower, reverse=True)", "py.sorted(['b', 'B', 'a'], py.lower, true)"),
]


def _evaluate_py(src: str) -> dict[str, Any]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)  # ("None[0]" is meant)
            return {"ok": True, "v": describe(eval(src, {"assign": assign}))}  # noqa: S307 - the test's own expressions
    except Exception as e:  # noqa: BLE001 - an exception is a result to compare
        return {"ok": False, "v": type(e).__name__}


NODE_PRELUDE = r"""
global.window = global;
global.document = { readyState: 'complete', querySelectorAll: () => [], querySelector: () => null, addEventListener() {} };
require(DIST + '/lyn.js');
const php = __pe.php;
const keysOf = php.ownKeys || Object.keys;
function describe(v) {
  if (v === null || v === undefined) return ['None'];
  if (typeof v === 'boolean') return ['bool', v];
  if (typeof v === 'number') return Number.isFinite(v) ? (Number.isInteger(v) ? ['int', v] : ['float', v]) : ['float', Number.isNaN(v) ? 'NaN' : v > 0 ? 'Infinity' : '-Infinity'];
  if (typeof v === 'string') return ['str', v];
  if (Array.isArray(v)) return ['list', v.map(describe)];
  if (typeof v === 'object') return ['dict', keysOf(v).map((k) => [['str', k], describe(v[k])])];
  return ['other', String(v)];
}
"""


def run_node(exprs: list[str], helpers: list[str] | None = None) -> list[dict[str, Any]]:
    cat = BrowserRuntime.py_catalog()
    bundle = BrowserRuntime.py_bundle_for(helpers or list(cat["functions"]))
    script = (
        f"const DIST = {json.dumps(DIST_DIR)};\n" + NODE_PRELUDE + bundle + "\nconst py = __pe.py;\nconst out = [];\n"
        + f"for (const src of {json.dumps(exprs)}) {{\n"
        + "  try { out.push({ ok: true, v: describe(eval(src)) }); }\n"
        + "  catch (e) { out.push({ ok: false, v: (e && e.name) || String(e), msg: String(e && e.message) }); }\n"
        + "}\nconsole.log(JSON.stringify(out));\n"
    )
    res = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=120)
    if res.returncode != 0:
        raise AssertionError("Node failed:\n" + res.stderr[-4000:])
    return json.loads(res.stdout)


def mismatches(cases: list[tuple[str, str]]) -> list[str]:
    got = run_node([js_src for _, js_src in cases])
    out = []
    for (py_src, js_src), js_res in zip(cases, got):
        want = _evaluate_py(py_src)
        if want != {"ok": js_res["ok"], "v": js_res["v"]}:
            out.append(f"{py_src}\n      Python:  {json.dumps(want['v'], ensure_ascii=False)}\n      browser: {json.dumps(js_res, ensure_ascii=False)}  ({js_src})")
    return out


@unittest.skipIf(NODE is None, "node not installed")
class BrowserStdlibTest(unittest.TestCase):
    def check(self, cases: list[tuple[str, str]]) -> None:
        found = mismatches(cases)
        self.assertEqual(found, [], f"{len(found)} of {len(cases)} differ from Python:\n" + "\n".join(found))

    def test_dc07_strings_are_code_points(self) -> None:
        self.check(STRINGS)

    def test_dc08_string_methods_match_python(self) -> None:
        self.check(METHODS)

    def test_dc09_python_errors_are_raised_in_the_browser(self) -> None:
        self.check(ERRORS)

    def test_dc10_format_specs_percent_formatting_repr_and_sum(self) -> None:
        self.check(FORMATS)

    @unittest.skipIf(sys.version_info < (3, 12), "sum() compensates for float rounding from Python 3.12")
    def test_dc10_sum_compensates_like_cpython_312(self) -> None:
        self.check(COMPENSATED_SUMS)

    def test_exceptions_unpacking_and_in_place_list_methods(self) -> None:
        self.check(EXCEPTIONS + IN_PLACE)

    def test_dc08_unicode_predicates_across_the_bmp(self) -> None:
        """isdigit/isdecimal/isnumeric/isalpha/isspace of every assigned BMP character (Python's Unicode version and
        Node's may differ for characters added lately: those count as mismatches only above a small margin)."""
        import unicodedata

        chars = [chr(c) for c in range(0x20, 0x10000) if unicodedata.category(chr(c)) not in ("Cn", "Cs", "Co")]
        names = ["isdigit", "isdecimal", "isnumeric", "isalpha", "isspace", "isupper", "islower"]
        src = (
            f"(() => {{ const chars = {json.dumps(''.join(chars))}; const out = {{}};"
            f" for (const n of {json.dumps(names)}) out[n] = Array.from(chars).filter((c) => py[n](c)).join('');"
            " return out; })()"
        )
        got = run_node([src])[0]
        self.assertTrue(got["ok"], got)
        browser = {k: set(v[1]) for (_, k), v in got["v"][1]}
        for n in names:
            want = {c for c in chars if getattr(c, n)()}
            differ = want ^ browser[n]
            self.assertLess(len(differ), 40, f"{n}: {len(differ)} characters differ, e.g. {sorted(differ)[:10]}")

    def test_dc03_numbers_display_as_python_writes_them(self) -> None:
        """Text bindings and blocks show a number with php.strval() (lyn.js), which must be Python's str() of it:
        the server rendered that text, and hydration must not change it."""
        rng = random.Random(1217)
        values = [0.1 + 0.2, 1e21, 1e22, 1e-7, 1e-5, 0.0001, 123456789.123456789, -0.0, 1.5, -2.5e-10, 2.0 ** 60, 1e16, 3.0,
                  float("inf"), float("-inf"), float("nan"), 5e-324, 1.7976931348623157e308, 9007199254740991, -12, 0]
        values += [rng.uniform(-1e6, 1e6) for _ in range(200)] + [rng.random() * 10 ** rng.randint(-30, 30) for _ in range(200)]
        got = run_node([f"[{', '.join(js(v) for v in values)}].map((v) => [php.strval(v), py.str(v), py.repr(v)])"])[0]
        self.assertTrue(got["ok"], got)
        for v, row in zip(values, got["v"][1]):
            texts = [x[1] for x in row[1]]
            # a whole number is an int in the browser: all its digits, as Python's str() of that int
            want = str(int(v)) if isinstance(v, float) and v.is_integer() and v != 0 else str(v)
            if v == 0 and math.copysign(1, v) > 0:
                want = "0"
            self.assertEqual(texts, [want] * 3, repr(v))

    def test_dc11_strings_sent_to_the_server_are_valid_unicode(self) -> None:
        """A lone surrogate (half an emoji, cut in JS) goes to the server as U+FFFD, as a UTF-8 decoder would read it."""
        got = run_node(["php.json({ a: 'x\\ud83d', b: ['\\ude00y', '😀'], '\\ud800k': 1 })"])[0]
        self.assertTrue(got["ok"], got)
        text = got["v"][1]
        self.assertEqual(json.loads(text)["a"], "x�")
        self.assertEqual(json.loads(text)["b"], ["�y", "😀"])
        text.encode("utf-8")  # (raises for a lone surrogate)

    def test_decision2_one_broken_island_does_not_stop_the_others(self) -> None:
        body = (
            '<!DOCTYPE html><html><head><title>t</title></head><body>'
            '<div data-pe-id="i1" data-pe-comp="Bad"><b>bad</b></div>'
            '<script type="application/json" data-pe-state="i1">{"state": {}, "props": {}}</script>'
            '<div data-pe-id="i2" data-pe-comp="Good"><button data-pe-e="0"><!--pe:t:0-->0<!--/pe:t:0--></button></div>'
            '<script type="application/json" data-pe-state="i2">{"state": {"n": 0}, "props": {}}</script>'
            '<script data-lyn-runtime src="/_lyn/assets/lyn.js"></script>'
            '<script data-lyn-components>'
            '__lyn.register("Bad", { get context() { throw new Error("boom"); } });'
            '__lyn.register("Good", { events: [{ el: 0, event: "click", fn: (s) => { s.n = s.n + 1; } }], texts: { "0": (s) => s.n } });'
            '</script></body></html>'
        )
        self.assertEqual(self._scenario("islands", {"/": {"status": 200, "headers": {"content-type": "text/html"}, "body": body}}), "ok")

    def test_dc13_spa_navigation_swaps_the_page_in_place(self) -> None:
        """navigation 'spa': a click on a link fetches the page and swaps it in below the layout, which keeps its
        state; before, every page was a full page load (the server marked no <lyn-slot>)."""
        root, app = make_app({
            "lyn.json": '{"navigation": "spa"}',
            "ui/pages/layout.lynpy": """\
                def Layout(children=None):
                    n = state(0)
                    return <div><nav><a href="/">Home</a><a href="/about">About</a><button onClick={lambda: (n := n + 1)}>{n}</button></nav><main>{children}</main></div>
                """,
            "ui/pages/index.lynpy": "def Index():\n    Page.title('Home')\n    return <p>Home page</p>\n",
            "ui/pages/about.lynpy": "def About():\n    Page.title('About')\n    return <p>About page</p>\n",
        })
        try:
            pages = {}
            for path in ("/", "/about"):
                res = call(app, "GET", path, {"accept": "text/html"})
                self.assertEqual(res.status, 200, res.body_string)
                pages[path] = {"status": res.status, "headers": dict(res.headers), "body": res.body_string}
            # As PHP's renderer writes it: the body in the slot "", each layout's children in its own slot
            about = pages["/about"]["body"]
            self.assertIn('<body>\n<lyn-slot data-pe-slot=""><div data-pe-id=', about)
            self.assertIn('<main><lyn-slot data-pe-slot="layout:Layout"><p>About page</p></lyn-slot></main>', about)
            self.assertIn('<meta name="lyn-layouts" content="layout:Layout">', about)
            self.assertIn(f'<meta name="lyn-version" content="{BrowserRuntime.version()}">', about)
            self.assertEqual(self._scenario("spa", pages), "ok")
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_dc13_spa_navigation_without_a_layout_and_after_a_runtime_change(self) -> None:
        root, app = make_app({
            "lyn.json": '{"navigation": "spa"}',
            "ui/pages/index.lynpy": "def Index():\n    return <div><a href=\"/about\">About</a><p>Home page</p></div>\n",
            "ui/pages/about.lynpy": "def About():\n    return <div><a href=\"/new\">New</a><p>About page</p></div>\n",
            "ui/pages/new.lynpy": "def New():\n    return <p>New page</p>\n",
        })
        try:
            pages = {}
            for path in ("/", "/about", "/new"):
                res = call(app, "GET", path, {"accept": "text/html"})
                pages[path] = {"status": res.status, "headers": dict(res.headers), "body": res.body_string}
            self.assertIn('<meta name="lyn-layouts" content="">', pages["/about"]["body"])
            pages["/new"]["body"] = pages["/new"]["body"].replace(BrowserRuntime.version(), "another-runtime")
            self.assertEqual(self._scenario("spaWholeBody", pages), "ok")
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def _scenario(self, name: str, pages: dict[str, Any]) -> str:
        script = os.path.join(REPO, "tests", "js", "runtime_hardening.js")
        out = subprocess.run([NODE, script, name, "/dev/stdin", DIST_DIR], input=json.dumps(pages), capture_output=True, text=True, timeout=120)
        return out.stdout.strip() + out.stderr.strip()


if __name__ == "__main__":
    unittest.main()
