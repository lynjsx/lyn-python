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
import sys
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
    # Number display: str() and f-strings write a float as Python does
    'return [str(0.1 + 0.2), str(1e-07), str(-0.0), str(1e15 + 0.5), f"{2 ** 60}", str(5e-324), str(1.5e-300)]',
    'return [str(2 ** 53 + 2), str(-2 ** 60), f"{0.000123}", f"{1.5e-5}", str([0.1, -0.0, 1e-9])]',
    # Strings are code points: an emoji is one character
    's = "a😀b"\nreturn [len(s), s[1], s[-1], s[1:], s.find("b"), s.upper(), s.replace("", "-"), s.count("")]',
    'return [len("👍🏽"), "😀😀x".index("x"), "x😀".zfill(5), "ab😀"[::-1] == "😀ba", "é" in "café", list("a😀")]',
    'return [sorted(["\\uff61", "😀", "a"]), max("\\uffff", "😀"), min(["😀", "\\uffff"])]',
    # String methods: Python's whitespace, Unicode cases and digits
    'return ["\\x1ca b\\u3000".split(), " a  b ".split(None), "a b  c".split(" ", 1), "\\u2028x\\x85".strip(), "xxaxx".strip("x")]',
    'return ["hello world".title(), "they\'re o\'neil".title(), "ǆemal".title(), "ß".upper(), "éLAN".capitalize(), "ΣΑΣ".lower()]',
    'return ["²".isdigit(), "٣".isdigit(), "ßé".isalpha(), "Ⅷ".isalnum(), "\\x1c".isspace(), "".isdigit(), "a1".isalnum()]',
    'return ["a\\r\\nb\\x0bc\\u2028d\\n".splitlines(), "".splitlines(), "x\\n\\n".splitlines()]',
    'return ["abc".replace("", "-"), "aaaa".replace("a", "b", 2), "abab".count("ab"), "abc".find("c", 1, 2), "x".startswith(("a", "x"))]',
    'return ["prefix-x".removeprefix("prefix-"), "a.txt".removesuffix(".txt"), "-5".zfill(4), "+x".zfill(4)]',
    'return [int("١٢"), int(" 12\\u3000"), float(" 2.5\\x85"), int("0b101", 0), int("-0x1f", 16), int("z", 36)]',
    # Formatting: format specs, %-formatting, repr
    'return [f"{1234567.891:,.2f}", f"{-42:08,}", f"{255:#x}", f"{255:#010b}", f"{3.14159:e}", f"{0.000012345:g}", f"{1e21:.2f}"]',
    'return [f"{1234:_}", f"{12:^7}", f"{\'ab\':*>5}", f"{-0.0:>6}", f"{2.5:.0f}", f"{3.5:.0f}", f"{0.125:.2f}", f"{1.5:}"]',
    'return [f"{True:d}", f"{True}", f"{5:+}", f"{-5: }", f"{0.5:%}", f"{123.456:.3}", f"{1e-5:.2}", f"{100:n}"]',
    'return [format(12345.678, ",.1f"), format(10, "b"), format("x", "^5"), format(1e100, "g"), format(1.5, "")]',
    'return ["%5.1f|%-5d|%+d" % (-2.25, 3, 4), "%x %X %o %e" % (255, 255, 8, 12345.678), "%(a)s-%(b)03d" % {"a": "x", "b": 7}]',
    'return ["%r %s %a" % ("it\'s", None, "é"), "%c%c" % (65, "b"), "%%d" % (), "%.3s|%*d" % ("abcdef", 4, 2), "%g" % 1e-5]',
    'return [repr("a\\x00b\\u200bc"), repr("tab\\there"), repr("😀"), repr(\'q"\'), repr("\\\\"), repr(-0.0), repr(1.5e-22)]',
    'return [str(["x", 1.5, None, True, {"k": [-0.0]}]), repr({"a": "b\'"}), f"{[1e-7]}"]',
    # sum adds ints exactly (floats: see below)
    'return [sum([1, 2, 3]), sum([[1], [2]], []), sum(range(101)), sum([2 ** 52, 1, -1]), sum([1.5, 2])]',
    # round() is exact and halves go to even
    'return [round(2.675, 2), round(0.5), round(1.5), round(-0.5), round(1e16 + 2, -1), round(5.5e-5, 5), round(1234.5, -1)]',
    # Errors are Python's, with its class: an except clause catches them as on the server
    'return {"a": 1}["b"]',
    'return [1, 2][5]',
    'return "abc"[9]',
    'return [1, 2].index(3)',
    'return "abc".index("z")',
    'xs = [1]\nxs.remove(2)\nreturn xs',
    'return {}.pop("k")',
    'return [].pop()',
    'return "a" + 1',
    'return 1 + "a"',
    'return [1] + "a"',
    'return None + 1',
    'return len(5)',
    'return len(None)',
    'return ", ".join([1, 2])',
    'return 1 in "abc"',
    'return None[0]',
    'return "x" * "y"',
    'return int("abc")',
    'return int("5", 1)',
    'return float("x1")',
    'return range(1, 5, 0)',
    'return [1, 2, 3][::0]',
    'return "a,b".split("")',
    'return "%d" % "x"',
    'return "%s %s" % ("a",)',
    'return "%s" % ("a", "b")',
    'return f"{1:.2d}"',
    'return format("x", "d")',
    'return format(None, ">5")',
    'return f"{1.5:,d}"',
    'return 7 % 0',
    'return 7.5 % 0',
    'return min([])',
    # <, <=, >, >= are Python's: lists compare item by item, strings by code point, mixed types raise TypeError
    'return [[10] < [9], [1, 2] <= [1, 2], (1, "b") > (1, "a"), "😀" < "\\uffff", 1 < 2.5 <= 2.5, "B" < "a"]',
    'return None < 1',
    'return [1] < "a"',
    # / and //, % and their augmented forms raise ZeroDivisionError
    'return 1 / 0',
    'x = 5\nx /= 0\nreturn x',
    'return 1.5 // 0',
    'return [7 / 2, 7 // 2, -7 // 2, -7 % 3, 7.5 // 2, 2 ** -1]',
    # Statements: tuple swap, unpacking, chained assignment, scoping, loops
    'xs = [1, 2, 3]\ni, j = 0, 2\nxs[i], xs[j] = xs[j], xs[i]\na, b = 1, 2\na, b = b, a\nreturn [xs, a, b]',
    'a, (b, *c) = [1, (2, 3, 4)]\nfirst, *rest = "abc"\n*init, last = [1]\nreturn [a, b, c, first, rest, init, last]',
    'a, b = [1, 2, 3]\nreturn a',
    'a, b, c = [1, 2]\nreturn a',
    'x = y = []\nx.append(1)\nreturn [x, y, x is y]',
    'if len("ab") > 1:\n    v = "yes"\nelse:\n    v = "no"\nfor i in range(3):\n    pass\nreturn [v, i]',
    'n = 0\nwhile True:\n    n += 1\n    if n > 3:\n        break\n    elif n == 2:\n        continue\nreturn n',
    'out = []\nfor i, (k, v) in enumerate({"a": 1, "b": 2}.items(), start=1):\n    out.append(f"{i}{k}{v}")\nreturn out',
    # JS reserved words and the runtime's names are fine as Python names
    'new = 1\ndefault = 2\nthis = 3\ns, p, e = 4, 5, 6\nfunction = [new, default, this]\nreturn function + [s + p + e]',
    'def inner(var, let=2):\n    return var * let\nreturn [inner(3), inner(3, let=4)]',
    # try/except: the first matching clause, a tuple of classes, base classes, else and finally, raise and re-raise
    'out = []\ntry:\n    {}["k"]\nexcept IndexError:\n    out.append("index")\nexcept (TypeError, KeyError) as ex:\n    out.append("key " + str(ex))\nreturn out',
    'try:\n    [][0]\nexcept LookupError as ex:\n    return type(ex).__name__',
    'try:\n    int("x")\nexcept Exception as ex:\n    return str(ex)',
    'out = []\ntry:\n    v = 1\nexcept ValueError:\n    v = 2\nelse:\n    out.append("else")\nfinally:\n    out.append("finally")\nreturn [v, out]',
    'try:\n    try:\n        1 / 0\n    except ZeroDivisionError:\n        raise\nexcept ArithmeticError as ex:\n    return [type(ex).__name__, str(ex)]',
    'raise ValueError("bad value")',
    'raise KeyError("k")',
    'try:\n    raise TypeError("t", 1)\nexcept TypeError as ex:\n    return str(ex)',
    'try:\n    [][1]\nexcept KeyError:\n    return "wrong"',
    'assert 1 + 1 == 3, "maths"',
    'try:\n    assert False\nexcept AssertionError as ex:\n    return ["caught", str(ex)]',
    # keyword arguments
    'return [round(2.567, ndigits=1), list(enumerate("ab", start=5)), int("z", base=36), sum([1], start=2)]',
    'return [min([3, 1], key=lambda v: -v), max([], default="none"), min(3, 1, 2), max("ab", "b", key=len)]',
    'return [sorted([3, 1, 2], reverse=True), sorted(["bb", "a"], key=len), sorted({"b": 1, "a": 2})]',
    'xs = ["bb", "a", "ccc"]\nxs.sort(key=len, reverse=True)\nys = [1, 2, 3]\nys.reverse()\nreturn [xs, ys]',
    'return ["a,b,c".split(",", maxsplit=1), "a b c".rsplit(None, 1), " x ".strip(), "x".center(5, "*")]',
    'return ["{} {}".format(1, "a"), "{1}{0}".format("a", "b"), "{x:>4}|{y!r}".format(x=1, y="q"), "{{}}".format()]',
    'return [dict(a=1, b=2), dict([("x", 1)]), dict({"y": 2}, z=3)]',
    # more str methods, builtins and f-string conversions
    'return ["Ab".swapcase(), "ß".casefold(), "aBc".isupper(), "abc".islower(), "12".isdecimal(), "x".ljust(3, "-"), "x".rjust(3)]',
    'return ["a-b-c".partition("-"), "a-b-c".rpartition("-"), "abcabc".rfind("b"), "abcabc".find("c", 3), "abc".rindex("a")]',
    'return ["a\\nb\\r\\nc".splitlines(), "a\\nb\\n".splitlines(True)]',
    'return [isinstance(1, int), isinstance(True, int), isinstance(1.5, (int, float)), isinstance("s", list), isinstance(None, type(None))]',
    'return [chr(97), ord("a"), hex(-255), bin(5), oct(64), ascii("é"), type([]).__name__, type(1.5).__name__]',
    'return [f"{\'x\'!r}", f"{1.5!s}", f"{\'é\'!a}", f"{\'a\'!r:>5}"]',
    'return "{:d}".format("x")',
    # a def inside a function
    'def add(a, b=10, *rest, **kw):\n    return a + b + len(rest) + len(kw)\nreturn [add(1), add(1, 2), add(1, 2, 3, 4)]',
    'total = 0\ndef bump(n):\n    return n + 1\nfor x in [1, 2]:\n    total += bump(x)\nreturn total',
]

# sum() of floats is compensated, as from Python 3.12 (3.10 and 3.11 add them as they come)
if sys.version_info >= (3, 12):
    CASES.append('return [sum([0.1] * 10), sum([1e100, 1.0, -1e100]), sum([0.1, 0.2, 0.3]), sum([1, 0.1, 0.2])]')

# Fixtures whose results differ because JS can't tell the types apart, with what the browser gives (see
# docs/browser-stdlib.md, "Where the browser differs"). Python's result must differ from it.
KNOWN_DIFFERENCES: list[tuple[str, Any]] = [
    # 1 and "1" are one key in the browser
    ('d = {1: "a", "1": "b"}\nreturn [len(d), d[1]]', [1, "b"]),
    ('return "1" in {1: "a"}', True),
    # keys come back as strings
    ('return list({"b": 1, 10: 2})', ["b", "10"]),
    ('return [k + 1 for k in {1: "a"}]', None),  # "1" + 1: a TypeError
    ('return sorted({"b": 1, 10: 2})', ["10", "b"]),
    # a whole float is an int, with all its digits
    ('return [str(2.0), str(10 / 2), f"{4.0}"]', ["2", "5", "4"]),
    ('return [str(1e16), repr(1e22), f"{1.0:}", str(2.0 ** 70)]', ["10000000000000000", "10000000000000000000000", "1", "1180591620717411303424"]),
    # a tuple is a list
    ('return (1, 2) == [1, 2]', True),
    # so isinstance() can't tell a whole float from an int
    ('return [isinstance(2.0, float), isinstance(2.0, int)]', [False, True]),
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
const pyAll = PY_SOURCE ? eval(PY_SOURCE.replace(/^\/\*[\s\S]*?\*\/\s*/, '').trim().replace(/;$/, ''))({ php, global }) : null;
const typeName = (e) => (pyAll && pyAll.type_name ? pyAll.type_name(e) : String(e && e.name));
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
    // the Python exception class it stands for, by py.type_name() of the whole py.js (a page's bundle may not have it)
    return { ok: false, v: String(e && e.message), name: typeName(e) };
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
        f"const PY_SOURCE = {json.dumps(_py_source())};\n"
        # the py.json helpers the file uses, minified and tree-shaken, as a page gets them
        + BrowserRuntime.py_bundle_for(cf.used_py) + "\n"
        + cf.js_code + "\n"
        + NODE_HELPERS
        + f"const out = {{ cases: [], json: [] }};\nfor (let i = 0; i < {len(bodies)}; i++) out.cases.push(run(i));\n"
        + f"for (const t of {json.dumps(json_texts)}) {{ const v = parseJson(t); out.json.push({{ v: describe(v), back: toJson(v) }}); }}\n"
        + "console.log(JSON.stringify(out));\n"
    )
    res = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True)
    if res.returncode != 0:
        raise AssertionError("Node failed running the parity script:\n" + res.stderr[-4000:])
    out = json.loads(res.stdout)
    out["missing"] = missing
    return out


def _py_source() -> str:
    path = os.path.join(os.path.dirname(DIST_DIR), "py.js")
    if not os.path.exists(path):
        return ""
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def run_in_python(body: str) -> dict[str, Any]:
    ns: dict[str, Any] = {}
    exec(f"def t():\n{textwrap.indent(body, '    ')}\n", ns)
    try:
        return {"ok": True, "value": ns["t"]()}
    except Exception as e:  # noqa: BLE001 - an exception is a result to compare
        return {"ok": False, "v": f"{type(e).__name__}: {e}", "name": type(e).__name__}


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
            # an error must be one in both, and of the same class: an except clause catches it in both or neither
            if py["ok"] != js["ok"] or py["name"] != js.get("name"):
                failures.append(f"{body!r}\n      Python: {py.get('v', describe(py.get('value')))}\n      JS:     {js.get('name')}: {js['v']}")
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
