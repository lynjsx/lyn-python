/*
 * Python-in-the-browser stdlib for lyn-python (.lynpy).
 * Parsed by runtime/build.mjs into runtime/dist/py.json so pages ship ONLY the Python helpers they actually use.
 * (Rules of that parser: a private helper is a `  function name(` block ending at a line `  }`; a helper the compiler
 * calls is a `    name(` member of `py`. Code outside those is not shipped.)
 *
 * Values are what Python would give, with what JS can't tell apart (see docs/browser-stdlib.md): a whole float is an
 * int, a tuple is a list, a dict's keys are strings. Strings are measured and indexed in code points, as in Python,
 * and errors are thrown with Python's class name as err.name (ValueError, KeyError, ZeroDivisionError, ...).
 */
(({ php, global }) => {
  function hasOwn(o, k) {
    return Object.prototype.hasOwnProperty.call(o, k);
  }
  // d[k] = v as an own data property: with k '__proto__' (say, from data) a plain assignment would set the
  // object's prototype, and d['__proto__'][k2] = v would then write to Object.prototype for every object.
  function setOwn(obj, key, val) {
    if (key === '__proto__') Object.defineProperty(obj, key, { value: val, writable: true, enumerable: true, configurable: true });
    else obj[key] = val;
  }
  // A dict keeps its keys in the order they were added, as Python's does. A JS object would list integer-like keys
  // ('10', '2') first, so dicts are read, written and copied through lyn.js's ordered helpers (php.ownKeys,
  // php.setKey, php.delKey), which keep that order. (Without them, as in a bare test harness, plain JS is used.)
  function dkeys(d) {
    return php.ownKeys ? php.ownKeys(d) : Object.keys(d);
  }
  function dset(d, k, v) {
    if (php.setKey) php.setKey(d, k, v);
    else setOwn(d, k, v);
  }
  function ddel(d, k) {
    if (php.delKey) php.delKey(d, k);
    else delete d[k];
  }
  function dcopy(d) {
    const out = {};
    for (const k of dkeys(d)) dset(out, k, d[k]);
    return out;
  }
  // The key a value is in the browser, where a dict's keys are strings: True and False are 1 and 0 (as Python
  // has True == 1), a whole float is its integer (1.0 is the key 1), None is 'null' (as json.dumps writes it).
  function pykey(k) {
    if (k === true) return '1';
    if (k === false) return '0';
    if (k === null || k === undefined) return 'null';
    return String(k);
  }
  function isDict(v) {
    return v !== null && typeof v === 'object' && !Array.isArray(v) && Object.getPrototypeOf(v) === Object.prototype;
  }
  function isNum(v) {
    return typeof v === 'number' || typeof v === 'boolean';
  }
  function toStr(v) {
    if (v === null || v === undefined) return 'None';
    if (v === true) return 'True';
    if (v === false) return 'False';
    if (typeof v === 'number') return numStr(v);
    if (Array.isArray(v) || isDict(v)) return reprOf(v);
    if (v instanceof Error) return v.message; // str(e)
    return String(v);
  }
  // str() of a number as Python writes it: shortest round-trip digits, inf, nan, -0.0, and an exponent below 1e-4
  // (1e-05, 1.5e-07). A whole float (2.0) is a number like 2 in JS, so it is written 2: JS can't tell them apart.
  function numStr(n) {
    if (Number.isNaN(n)) return 'nan';
    if (n === Infinity) return 'inf';
    if (n === -Infinity) return '-inf';
    if (Object.is(n, -0)) return '-0.0';
    if (Number.isInteger(n)) return Number.isSafeInteger(n) ? String(n) : BigInt(n).toString();
    if (Math.abs(n) >= 1e-4) return String(n);
    return n.toExponential().replace(/e([+-])(\d+)$/, (_, sign, d) => 'e' + sign + d.padStart(2, '0'));
  }
  // A character of a repr(): Python escapes what isn't printable (controls, format characters such as U+200B,
  // separators other than the ASCII space, surrogates, private use and unassigned code points)
  function escChar(ch) {
    if (ch === '\n') return '\\n';
    if (ch === '\r') return '\\r';
    if (ch === '\t') return '\\t';
    const c = ch.codePointAt(0);
    if (c < 0x100) return '\\x' + c.toString(16).padStart(2, '0');
    if (c < 0x10000) return '\\u' + c.toString(16).padStart(4, '0');
    return '\\U' + c.toString(16).padStart(8, '0');
  }
  function reprStr(v, asciiOnly) {
    const q = v.includes("'") && !v.includes('"') ? '"' : "'";
    let body = v.replace(/\\/g, '\\\\');
    if (q === "'") body = body.replace(/'/g, "\\'");
    body = body.replace(/(?! )[\p{Cc}\p{Cf}\p{Cs}\p{Co}\p{Cn}\p{Zl}\p{Zp}\p{Zs}]/gu, escChar);
    if (asciiOnly) body = body.replace(/[^\x00-\x7f]/gu, escChar);
    return q + body + q;
  }
  // repr(): a string quoted, a list as [1, 'a'], a dict as {'k': 1} with its keys in their order
  function reprOf(v, asciiOnly) {
    if (typeof v === 'string') return reprStr(v, asciiOnly);
    if (Array.isArray(v)) return '[' + v.map((x) => reprOf(x, asciiOnly)).join(', ') + ']';
    if (isDict(v)) return '{' + dkeys(v).map((k) => reprOf(k, asciiOnly) + ': ' + reprOf(v[k], asciiOnly)).join(', ') + '}';
    if (v instanceof Error) return errName(v) + '(' + (v.args || [v.message]).map((x) => reprOf(x, asciiOnly)).join(', ') + ')';
    return toStr(v);
  }
  function isTruthy(v) {
    if (v === null || v === undefined || v === false || v === 0 || v === '') return false; // (nan is true, as in Python)
    if (Array.isArray(v)) return v.length > 0;
    if (isDict(v)) return Object.keys(v).length > 0;
    return true;
  }
  function toIter(v) {
    if (v === null || v === undefined) return [];
    if (Array.isArray(v)) return v;
    if (typeof v === 'string') return Array.from(v);
    if (isDict(v)) return dkeys(v);
    if (typeof v[Symbol.iterator] === 'function') return Array.from(v);
    return [];
  }
  // Python's name for a value's type, for error messages and type(x).__name__
  function typeName(v) {
    if (v === null || v === undefined) return 'NoneType';
    if (typeof v === 'boolean') return 'bool';
    if (typeof v === 'number') return Number.isInteger(v) ? 'int' : 'float';
    if (typeof v === 'string') return 'str';
    if (Array.isArray(v)) return 'list';
    if (isDict(v)) return 'dict';
    if (v instanceof Error) return errName(v);
    if (typeof v === 'function') return 'function';
    return typeof v;
  }
  // A method called on a value that Python doesn't have it for: one of the browser's own objects may (el.remove(),
  // form.get(name)), else it is Python's AttributeError, with a way out
  function noMethod(obj, name, args) {
    if (obj !== null && typeof obj === 'object' && !Array.isArray(obj) && !isDict(obj) && typeof obj[name] === 'function') return obj[name](...args);
    const toDict = isDict(obj) && ['append', 'extend', 'insert', 'remove'].includes(name) ? ' (a dict gets a key with d[key] = value and loses one with d.pop(key))' : '';
    throw pyError('AttributeError', "'" + typeName(obj) + "' object has no attribute '" + name + "'" + toDict);
  }
  function pyError(type, message) {
    const err = new Error(message);
    err.name = type;
    return err;
  }
  // An exception as Python's KeyError('k') etc.: args kept, message what str(e) gives
  function mkErr(type, args) {
    const a = args === undefined || args === null ? [] : Array.isArray(args) ? args : [args];
    let msg = '';
    if (a.length === 1) msg = type === 'KeyError' ? reprOf(a[0]) : toStr(a[0]);
    else if (a.length > 1) msg = '(' + a.map((x) => reprOf(x)).join(', ') + ')';
    const err = pyError(type, msg);
    err.args = a;
    return err;
  }
  // The Python class an error caught in the browser stands for: the one it was raised as, or a JS error's match
  function errName(err) {
    if (!err || typeof err !== 'object') return 'Exception';
    const n = err.name;
    if (n === 'ReferenceError') return 'NameError';
    if (n === 'RangeError') return /call stack/i.test(err.message || '') ? 'RecursionError' : 'ValueError';
    if (n === 'TypeError' || n === 'SyntaxError') return n;
    // a server call the server refused (__lyn.callServer): RpcError, as the server raised it
    if (n === 'LynServerError') return 'RpcError';
    if (!n || n === 'Error' || n === 'AbortError') return 'Exception';
    return n;
  }
  function excParent(name) {
    const parents = {
      BaseException: null, Exception: 'BaseException',
      ArithmeticError: 'Exception', ZeroDivisionError: 'ArithmeticError', OverflowError: 'ArithmeticError', FloatingPointError: 'ArithmeticError',
      LookupError: 'Exception', KeyError: 'LookupError', IndexError: 'LookupError',
      ValueError: 'Exception', UnicodeError: 'ValueError',
      RuntimeError: 'Exception', RecursionError: 'RuntimeError', NotImplementedError: 'RuntimeError',
    };
    return hasOwn(parents, name) ? parents[name] : 'Exception';
  }
  function hasSurr(s) {
    return /[\uD800-\uDFFF]/.test(s);
  }
  // len() of a string: code points, as in Python ('\u{1f600}' is 1, where JS counts 2 UTF-16 units)
  function cpLen(s) {
    if (!hasSurr(s)) return s.length;
    let n = 0;
    for (const _ of s) n++;
    return n;
  }
  // Strings in Python's order: by code point (JS's < compares UTF-16 units, so '\u{1f600}' < '\uffff' there)
  function strcmp(a, b) {
    if (!hasSurr(a) && !hasSurr(b)) return a < b ? -1 : a > b ? 1 : 0;
    const x = Array.from(a);
    const y = Array.from(b);
    const n = Math.min(x.length, y.length);
    for (let i = 0; i < n; i++) {
      const d = x[i].codePointAt(0) - y[i].codePointAt(0);
      if (d) return d < 0 ? -1 : 1;
    }
    return x.length < y.length ? -1 : x.length > y.length ? 1 : 0;
  }
  // a <op> b as Python decides it: numbers (and bools) with numbers, strings with strings, lists item by item; other
  // pairs can't be ordered (TypeError), where JS would compare them anyway
  function order(a, b, op) {
    if (isNum(a) && isNum(b)) {
      const x = +a;
      const y = +b;
      return op === '<' ? x < y : op === '<=' ? x <= y : op === '>' ? x > y : x >= y;
    }
    if (typeof a === 'string' && typeof b === 'string') {
      const c = strcmp(a, b);
      return op === '<' ? c < 0 : op === '<=' ? c <= 0 : op === '>' ? c > 0 : c >= 0;
    }
    if (Array.isArray(a) && Array.isArray(b)) {
      const n = Math.min(a.length, b.length);
      for (let i = 0; i < n; i++) {
        if (!py.eq(a[i], b[i])) return order(a[i], b[i], op);
      }
      return order(a.length, b.length, op);
    }
    throw pyError('TypeError', "'" + op + "' not supported between instances of '" + typeName(a) + "' and '" + typeName(b) + "'");
  }
  // -1, 0 or 1, for sorted(), min() and max()
  function pycmp(a, b) {
    return order(a, b, '<') ? -1 : order(b, a, '<') ? 1 : 0;
  }
  // Python's whitespace (str.split(), strip(), isspace()): JS's \s misses \x1c-\x1f and \x85, and has
  function isWs(ch) {
    return /^[\t-\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]$/.test(ch);
  }
  // A Unicode decimal digit's value ('\u0663' is 3): they come in runs of ten, 0 to 9
  function ndDigit(ch) {
    const c = ch.codePointAt(0);
    let n = 0;
    while (/\p{Nd}/u.test(String.fromCodePoint(c - n - 1))) n++;
    return String(n % 10);
  }
  // A number written for int() or float(): Python's whitespace around it, any script's decimal digits as 0-9
  // int()/float() strip whitespace, but not the separators \x1c-\x1f that str.isspace() counts
  function numText(v) {
    let s = Array.from(v);
    const ws = (ch) => isWs(ch) && !/[\x1c-\x1f]/.test(ch);
    let a = 0;
    let b = s.length;
    while (a < b && ws(s[a])) a++;
    while (b > a && ws(s[b - 1])) b--;
    s = s.slice(a, b);
    return s.map((ch) => (ch > '\x7f' && /\p{Nd}/u.test(ch) ? ndDigit(ch) : ch)).join('');
  }
  // (start, end) of s[start:end] for a length n, as Python's str methods take them
  function span(n, start, end) {
    let s = start === undefined || start === null ? 0 : Math.trunc(start);
    let e = end === undefined || end === null ? n : Math.trunc(end);
    if (e > n) e = n;
    else if (e < 0) e = Math.max(0, e + n);
    if (s < 0) s = Math.max(0, s + n);
    return [s, e];
  }
  // str.find()/rfind() in code points
  function findIn(s, sub, start, end, last) {
    const t = String(s);
    const needle = String(sub);
    const cps = hasSurr(t) ? Array.from(t) : null;
    const n = cps ? cps.length : t.length;
    const [a, b] = span(n, start, end);
    if (a > n || (b - a) < 0) return -1;
    const hay = cps ? cps.slice(a, b).join('') : t.slice(a, b);
    const i = last ? hay.lastIndexOf(needle) : hay.indexOf(needle);
    if (i < 0) return -1;
    return a + (cps ? cpLen(hay.slice(0, i)) : i);
  }
  function stripChars(s, chars, left, right) {
    const t = Array.from(String(s ?? ''));
    const set = chars === undefined || chars === null ? null : new Set(Array.from(String(chars)));
    const drop = (ch) => (set ? set.has(ch) : isWs(ch));
    let a = 0;
    let b = t.length;
    if (left) while (a < b && drop(t[a])) a++;
    if (right) while (b > a && drop(t[b - 1])) b--;
    return t.slice(a, b).join('');
  }
  // Runs of Python whitespace: [[start, end], ...] in UTF-16 offsets
  function wsWords(t) {
    const out = [];
    const re = /[^\t-\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/g;
    let m;
    while ((m = re.exec(t))) out.push([m.index, m.index + m[0].length]);
    return out;
  }
  // The titlecase form of a character (\u01c6 -> \u01c5, \u00df -> Ss, \ufb01 -> Fi), where it isn't its uppercase
  function titleChar(ch) {
    const special = {
      '\u01c4': '\u01c5', '\u01c5': '\u01c5', '\u01c6': '\u01c5', '\u01c7': '\u01c8', '\u01c8': '\u01c8', '\u01c9': '\u01c8',
      '\u01ca': '\u01cb', '\u01cb': '\u01cb', '\u01cc': '\u01cb', '\u01f1': '\u01f2', '\u01f2': '\u01f2', '\u01f3': '\u01f2',
      '\u00df': 'Ss', '\ufb00': 'Ff', '\ufb01': 'Fi', '\ufb02': 'Fl', '\ufb03': 'Ffi', '\ufb04': 'Ffl', '\ufb05': 'St', '\ufb06': 'St',
      '\u0587': '\u0535\u0582',
    };
    return hasOwn(special, ch) ? special[ch] : ch.toUpperCase();
  }
  function isCased(ch) {
    return /[\p{Lowercase}\p{Uppercase}\p{Lt}]/u.test(ch);
  }
  // Python's isupper()/islower(): at least one cased character, and none of the other case (or titlecase)
  function caseIs(s, upper) {
    let cased = false;
    for (const ch of String(s ?? '')) {
      if (/\p{Lt}/u.test(ch) || (upper ? /\p{Lowercase}/u : /\p{Uppercase}/u).test(ch)) return false;
      if ((upper ? /\p{Uppercase}/u : /\p{Lowercase}/u).test(ch)) cased = true;
    }
    return cased;
  }
  function isDigitCh(ch) {
    return /[\p{Nd}\u{b2}-\u{b3}\u{b9}\u{1369}-\u{1371}\u{19da}\u{2070}\u{2074}-\u{2079}\u{2080}-\u{2089}\u{2460}-\u{2468}\u{2474}-\u{247c}\u{2488}-\u{2490}\u{24ea}\u{24f5}-\u{24fd}\u{24ff}\u{2776}-\u{277e}\u{2780}-\u{2788}\u{278a}-\u{2792}\u{10a40}-\u{10a43}\u{10e60}-\u{10e68}\u{11052}-\u{1105a}\u{1f100}-\u{1f10a}]/u.test(ch);
  }
  function isNumericCh(ch) {
    return /[\p{N}\u{3405}\u{3483}\u{382a}\u{3b4d}\u{4e00}\u{4e03}\u{4e07}\u{4e09}\u{4e24}\u{4e5d}\u{4e8c}\u{4e94}\u{4e96}\u{4eac}\u{4ebf}-\u{4ec0}\u{4edf}\u{4ee8}\u{4f0d}\u{4f70}\u{4fe9}\u{5006}\u{5104}\u{5146}\u{5169}\u{516b}\u{516d}\u{5341}\u{5343}-\u{5345}\u{534c}\u{53c1}-\u{53c4}\u{56db}\u{58f1}\u{58f9}\u{5e7a}\u{5efe}-\u{5eff}\u{5f0c}-\u{5f0e}\u{5f10}\u{62d0}\u{62fe}\u{634c}\u{67d2}\u{6d1e}\u{6f06}\u{7396}\u{767e}\u{7695}\u{79ed}\u{8086}\u{842c}\u{8cae}\u{8cb3}\u{8d30}\u{920e}\u{94a9}\u{9621}\u{9646}\u{964c}\u{9678}\u{96f6}\u{f96b}\u{f973}\u{f978}\u{f9b2}\u{f9d1}\u{f9d3}\u{f9fd}\u{12038}-\u{12039}\u{12079}\u{12226}\u{1222b}\u{1230b}\u{1230d}\u{12399}\u{20001}\u{20064}\u{200e2}\u{20121}\u{2092a}\u{20983}\u{2098c}\u{2099c}\u{20aea}\u{20afd}\u{20b19}\u{22390}\u{22998}\u{23b1b}\u{2626d}\u{2f890}]/u.test(ch);
  }
  function allChars(s, test) {
    const t = Array.from(String(s ?? ''));
    return t.length > 0 && t.every(test);
  }
  function padStr(s, width, fill, align) {
    const n = cpLen(s);
    if (n >= width) return s;
    const diff = width - n;
    if (align === '<') return s + fill.repeat(diff);
    if (align === '^') return fill.repeat(Math.floor(diff / 2)) + s + fill.repeat(diff - Math.floor(diff / 2));
    return fill.repeat(diff) + s;
  }
  // The exact decimal value of x >= 0 (a float is a binary fraction, so it has one): [integer digits, fraction digits]
  function exactDec(x) {
    if (x >= 1e21) return [BigInt(x).toString(), ''];
    const t = x.toFixed(100);
    const dot = t.indexOf('.');
    return [t.slice(0, dot), t.slice(dot + 1)];
  }
  // Whether digits followed by rest round up: half to even, on the exact value (as Python formats floats)
  function roundsUp(digits, rest) {
    if (rest === '' || rest[0] < '5') return false;
    if (rest[0] > '5' || /[1-9]/.test(rest.slice(1))) return true;
    return Number(digits.slice(-1) || '0') % 2 === 1;
  }
  // x >= 0 with p digits after the point ('f')
  function fixedDigits(x, p) {
    const [ip, fp0] = exactDec(x);
    const fp = fp0.padEnd(p + 1, '0');
    const kept = ip + fp.slice(0, p);
    let n = BigInt(kept);
    if (roundsUp(kept, fp.slice(p))) n += 1n;
    const s = n.toString().padStart(p + 1, '0');
    return p > 0 ? s.slice(0, s.length - p) + '.' + s.slice(s.length - p) : s;
  }
  // x > 0 rounded to p significant digits: [digits (p of them), decimal exponent of the first]
  function sigDigits(x, p) {
    let all;
    let exp;
    if (x < 1e-80) {
      const [m, e] = x.toExponential(Math.min(p - 1 + 20, 100)).split('e');
      all = m.replace('.', '');
      exp = Number(e);
    } else {
      const [ip, fp] = exactDec(x);
      const joined = (ip === '0' ? '' : ip) + fp;
      const k = joined.search(/[1-9]/);
      all = joined.slice(k);
      exp = ip === '0' ? -(k + 1) : ip.length - 1;
    }
    const kept = all.slice(0, p).padEnd(p, '0');
    let n = BigInt(kept);
    if (roundsUp(kept, all.slice(p))) n += 1n;
    let s = n.toString();
    if (s.length > p) {
      s = s.slice(0, p);
      exp += 1;
    }
    return [s, exp];
  }
  function expForm(digits, exp, upper) {
    const m = digits.length > 1 ? digits[0] + '.' + digits.slice(1) : digits;
    return m + (upper ? 'E' : 'e') + (exp < 0 ? '-' : '+') + String(Math.abs(exp)).padStart(2, '0');
  }
  // x >= 0 in Python's 'e' (p digits after the point)
  function expDigits(x, p, upper) {
    if (x === 0) return expForm('0'.repeat(p + 1), 0, upper);
    const [d, e] = sigDigits(x, p + 1);
    return expForm(d, e, upper);
  }
  // x >= 0 in Python's 'g' (p significant digits); alt keeps trailing zeros; repr-like (no type) when bare
  function genDigits(x, p, upper, alt, bare) {
    const P = p === 0 ? 1 : p;
    let exp = 0;
    let digits = '0';
    if (x !== 0) [digits, exp] = sigDigits(x, P);
    const limit = bare ? P - 1 : P;
    let s;
    if (exp >= -4 && exp < limit) {
      s = fixedDigits(x, Math.max(P - 1 - exp, 0));
      if (!alt) s = s.includes('.') ? s.replace(/0+$/, '').replace(/\.$/, '') : s;
      if (bare && !s.includes('.')) s += '.0';
    } else {
      s = expForm(x === 0 ? '0'.repeat(P) : digits, exp, upper);
      if (!alt) s = s.replace(/\.?0+(?=[eE])/, '');
    }
    return s;
  }
  // Inserts sep every `every` digits from the right of an integer part
  function groupDigits(s, sep, every) {
    if (!sep) return s;
    const re = new RegExp('\\B(?=(?:[0-9a-fA-F]{' + every + '})+$)', 'g');
    return s.replace(re, sep);
  }
  // A number formatted with a format spec's parts (format(), f-strings, str.format, %-formatting)
  function fmtNumber(v, o) {
    let type = o.type || '';
    const isInt = typeof v === 'boolean' || (Number.isInteger(v) && !Object.is(v, -0));
    if ('bcdoxX'.includes(type) && type !== '' && !isInt) {
      throw pyError('ValueError', "Unknown format code '" + type + "' for object of type 'float'");
    }
    if ('bcdoxX'.includes(type) && type !== '' && o.prec !== undefined) throw pyError('ValueError', 'Precision not allowed in integer format specifier');
    const n = +v;
    let neg = n < 0 || Object.is(n, -0);
    let x = Math.abs(n);
    let body;
    let prefix = '';
    if (!Number.isFinite(n)) {
      body = Number.isNaN(n) ? 'nan' : 'inf';
      neg = n === -Infinity;
      if ('EFG'.includes(type) && type) body = body.toUpperCase();
    } else if (type === 'c') {
      body = String.fromCodePoint(x);
      neg = false;
    } else if ('bBoxX'.includes(type) && type) {
      const base = { b: 2, o: 8, x: 16, X: 16 }[type];
      body = (Number.isSafeInteger(x) ? x : BigInt(x)).toString(base);
      if (type === 'X') body = body.toUpperCase();
      if (o.alt) prefix = '0' + (type === 'X' ? 'X' : type);
      body = groupDigits(body, o.group, 4);
    } else if ((type === 'd' || type === 'n' || type === '') && isInt && o.prec === undefined) {
      body = groupDigits(Number.isSafeInteger(x) ? String(x) : BigInt(x).toString(), o.group, 3);
    } else {
      const p = o.prec === undefined ? 6 : o.prec;
      if (type === 'f' || type === 'F') body = fixedDigits(x, p) + (o.alt && p === 0 ? '.' : '');
      else if (type === '%') body = fixedDigits(x * 100, p) + (o.alt && p === 0 ? '.' : '') + '%';
      else if (type === 'e' || type === 'E') body = expDigits(x, p, type === 'E');
      else if (type === 'g' || type === 'G' || type === 'n') body = genDigits(x, p, type === 'G', o.alt, false);
      else if (o.prec === undefined) body = Object.is(n, -0) ? '0.0' : numStr(x); // no type, no precision: str()
      else body = genDigits(x, p, false, o.alt, true);
      if (o.group) {
        const m = /^(\d+)(.*)$/.exec(body);
        if (m) body = groupDigits(m[1], o.group, 3) + m[2];
      }
    }
    const sign = neg ? '-' : o.sign === '+' ? '+' : o.sign === ' ' ? ' ' : '';
    const head = sign + prefix;
    const width = o.width || 0;
    const fill = o.fill === undefined ? (o.zero ? '0' : ' ') : o.fill;
    const align = o.align || (o.zero ? '=' : '>');
    if (align === '=' && fill === '0' && o.group && /^\d/.test(body)) {
      // Zeros added to a grouped number are grouped too (format(1234, '08,') is '0,001,234')
      const m = /^([\d,_]+)(.*)$/.exec(body);
      let digits = m[1].replace(/[,_]/g, '');
      const every = o.group === '_' && 'boxX'.includes(type) && type ? 4 : 3;
      while (cpLen(head) + groupDigits(digits, o.group, every).length + m[2].length < width) digits = '0' + digits;
      return head + groupDigits(digits, o.group, every) + m[2];
    }
    if (align === '=') return head + padStr(body, width - cpLen(head), fill, '>');
    return padStr(head + body, width, fill, align);
  }
  function parseSpec(spec) {
    const m = /^(?:([\s\S])?([<>=^]))?([+\- ])?(#)?(0)?(\d+)?([,_])?(?:\.(\d+))?([bcdeEfFgGnosxX%])?$/u.exec(spec);
    if (!m) throw pyError('ValueError', 'Invalid format specifier ' + reprOf(spec));
    return {
      fill: m[1], align: m[2], sign: m[3], alt: !!m[4], zero: !!m[5],
      width: m[6] ? parseInt(m[6], 10) : 0, group: m[7], prec: m[8] !== undefined ? parseInt(m[8], 10) : undefined, type: m[9],
    };
  }
  // format(v, spec) as Python's: the format-spec mini-language
  function fmtValue(val, spec) {
    const sp = String(spec ?? '');
    if (sp === '') return toStr(val);
    const o = parseSpec(sp);
    if (typeof val === 'number' || typeof val === 'boolean') {
      if (o.type === 's') throw pyError('ValueError', "Unknown format code 's' for object of type '" + typeName(val) + "'");
      return fmtNumber(typeof val === 'boolean' ? +val : val, o);
    }
    if (typeof val === 'string') {
      if (o.type && o.type !== 's') throw pyError('ValueError', "Unknown format code '" + o.type + "' for object of type 'str'");
      if (o.sign) throw pyError('ValueError', 'Sign not allowed in string format specifier');
      if (o.align === '=') throw pyError('ValueError', "'=' alignment not allowed in string format specifier");
      const s = o.prec !== undefined ? Array.from(val).slice(0, o.prec).join('') : val;
      return padStr(s, o.width, o.fill === undefined ? ' ' : o.fill, o.align || '<');
    }
    throw pyError('TypeError', 'unsupported format string passed to ' + typeName(val) + '.__format__');
  }
  // "%s %5.2f" % args: printf-style formatting as Python's
  function percentFormat(fmt, b) {
    const list = Array.isArray(b) ? b : [b];
    const map = isDict(b) ? b : null;
    let idx = 0;
    const next = () => {
      if (idx >= list.length) throw pyError('TypeError', 'not enough arguments for format string');
      return list[idx++];
    };
    const out = fmt.replace(/%(?:\(([^)]*)\))?([-+ #0]*)(\*|\d+)?(?:\.(\*|\d*))?[hlL]?([diouxXeEfFgGcrsa%])?/g, (all, key, flags, w, prec, kind) => {
      if (kind === undefined) throw pyError('ValueError', 'incomplete format');
      if (kind === '%' && all === '%%') return '%';
      let width = w === '*' ? next() : w ? parseInt(w, 10) : 0;
      let p = prec === '*' ? next() : prec === undefined ? undefined : prec === '' ? 0 : parseInt(prec, 10);
      let val;
      if (key !== undefined) {
        if (!map) throw pyError('TypeError', 'format requires a mapping');
        if (!hasOwn(map, key)) throw mkErr('KeyError', [key]);
        val = map[key];
      } else if (kind !== '%') {
        val = next();
      }
      const left = flags.includes('-');
      if (width < 0) {
        width = -width;
      }
      const o = {
        sign: flags.includes('+') ? '+' : flags.includes(' ') ? ' ' : undefined,
        alt: flags.includes('#'), zero: flags.includes('0') && !left, width, align: left ? '<' : undefined, fill: undefined,
      };
      if (kind === '%') return '%';
      if (kind === 's' || kind === 'r' || kind === 'a') {
        let s = kind === 's' ? toStr(val) : reprOf(val, kind === 'a');
        if (p !== undefined) s = Array.from(s).slice(0, p).join('');
        return padStr(s, width, ' ', left ? '<' : '>');
      }
      if (kind === 'c') {
        const ch = typeof val === 'string' ? val : String.fromCodePoint(+val);
        return padStr(ch, width, ' ', left ? '<' : '>');
      }
      if (!isNum(val)) {
        const what = 'diouxX'.includes(kind) ? (kind === 'd' || kind === 'i' || kind === 'u' ? 'a real number' : 'an integer') : 'a real number';
        throw pyError('TypeError', '%' + kind + ' format: ' + what + ' is required, not ' + typeName(val));
      }
      if ('diu'.includes(kind)) {
        const n = Math.trunc(+val);
        let body = Number.isSafeInteger(Math.abs(n)) ? String(Math.abs(n)) : BigInt(Math.abs(n)).toString();
        if (p !== undefined) body = body.padStart(p, '0');
        const head = n < 0 ? '-' : o.sign || '';
        return o.zero ? head + padStr(body, width - head.length, '0', '>') : padStr(head + body, width, ' ', left ? '<' : '>');
      }
      if ('oxX'.includes(kind) && !Number.isInteger(+val)) throw pyError('TypeError', '%' + kind + ' format: an integer is required, not float');
      if (kind === 'o' || kind === 'x' || kind === 'X') o.type = kind;
      else {
        o.type = kind;
        o.prec = p === undefined ? 6 : p;
      }
      return fmtNumber(typeof val === 'boolean' ? +val : val, o);
    });
    if (!map && idx < list.length) throw pyError('TypeError', 'not all arguments converted during string formatting');
    return out;
  }
  // str.format(): {} {0} {name} {name[key]} {!r} {:spec}, {{ and }}
  function strFormat(s, args, kwargs) {
    const pos = Array.isArray(args) ? args : [];
    const kw = kwargs && typeof kwargs === 'object' ? kwargs : {};
    let auto = 0;
    let manual = false;
    let automatic = false;
    const field = (name) => {
      const m = /^([^.[]*)((?:\[[^\]]*\]|\.[^.[]*)*)$/.exec(name);
      if (!m) throw pyError('ValueError', 'bad field name ' + reprOf(name));
      let v;
      if (m[1] === '') {
        if (manual) throw pyError('ValueError', 'cannot switch from manual field specification to automatic field numbering');
        automatic = true;
        const i = auto++;
        if (i >= pos.length) throw pyError('IndexError', 'Replacement index ' + i + ' out of range for positional args tuple');
        v = pos[i];
      } else if (/^\d+$/.test(m[1])) {
        if (automatic) throw pyError('ValueError', 'cannot switch from automatic field numbering to manual field specification');
        manual = true;
        const i = parseInt(m[1], 10);
        if (i >= pos.length) throw pyError('IndexError', 'Replacement index ' + i + ' out of range for positional args tuple');
        v = pos[i];
      } else {
        if (!hasOwn(kw, m[1])) throw mkErr('KeyError', [m[1]]);
        v = kw[m[1]];
      }
      for (const part of m[2].match(/\[[^\]]*\]|\.[^.[]*/g) || []) {
        if (part[0] === '.') throw pyError('TypeError', 'attribute lookup ' + part + ' is not supported in the browser');
        const k = part.slice(1, -1);
        v = py.getitem(v, /^\d+$/.test(k) && Array.isArray(v) ? parseInt(k, 10) : k);
      }
      return v;
    };
    const render = (src) => {
    let out = '';
    let i = 0;
    while (i < src.length) {
      const ch = src[i];
      if (ch === '{' && src[i + 1] === '{') { out += '{'; i += 2; continue; }
      if (ch === '}' && src[i + 1] === '}') { out += '}'; i += 2; continue; }
      if (ch === '}') throw pyError('ValueError', "Single '}' encountered in format string");
      if (ch !== '{') { out += ch; i++; continue; }
      let depth = 1;
      let j = i + 1;
      while (j < src.length && depth > 0) {
        if (src[j] === '{') depth++;
        else if (src[j] === '}') depth--;
        if (depth > 0) j++;
      }
      if (depth > 0) throw pyError('ValueError', "Single '{' encountered in format string");
      const inner = src.slice(i + 1, j);
      const m = /^([^!:]*)(?:!([rsa]))?(?::([\s\S]*))?$/.exec(inner);
      if (!m) throw pyError('ValueError', 'bad format field ' + reprOf(inner));
      let v = field(m[1]);
      if (m[2] === 'r') v = reprOf(v);
      else if (m[2] === 'a') v = reprOf(v, true);
      else if (m[2] === 's') v = toStr(v);
      const spec = m[3] === undefined ? '' : m[3].includes('{') ? render(m[3]) : m[3];
      out += fmtValue(v, spec);
      i = j + 1;
    }
    return out;
    };
    return render(String(s ?? ''));
  }
  function seqIndex(obj, idx, what) {
    if (typeof idx === 'boolean') return +idx;
    if (typeof idx !== 'number' || !Number.isInteger(idx)) {
      throw pyError('TypeError', what + ' indices must be integers' + (what === 'list' ? ' or slices' : '') + ', not ' + typeName(idx));
    }
    return idx;
  }
  function escapeRe(s) {
    return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  }
  // Not just any value: an element with id="__lynZ" is window.__lynZ until something is assigned there
  function zStore() {
    const z = global.__lynZ;
    if (!z || Object.getPrototypeOf(z) !== Object.prototype) global.__lynZ = {};
    return global.__lynZ;
  }

  function lynPermissions() {
    if (Array.isArray(global.__lyn_permissions)) return global.__lyn_permissions;
    if (global.document && typeof global.document.querySelector === 'function') {
      const meta = global.document.querySelector('meta[name="lyn-permissions"]');
      if (meta) {
        try {
          const parsed = JSON.parse(meta.getAttribute('content') || '[]');
          if (Array.isArray(parsed)) return parsed;
        } catch (_) {}
      }
    }
    return [];
  }
  function minmax(args, key, dflt, name, sign) {
    const items = args.length === 1 ? toIter(args[0]) : args;
    if (dflt !== undefined && args.length > 1) {
      throw pyError('TypeError', 'Cannot specify a default for ' + name + '() with multiple positional arguments');
    }
    if (items.length === 0) {
      if (dflt !== undefined) return dflt;
      throw pyError('ValueError', name + '() iterable argument is empty');
    }
    let best = items[0];
    let bestKey = key ? key(best) : best;
    for (let i = 1; i < items.length; i++) {
      const k = key ? key(items[i]) : items[i];
      if (order(k, bestKey, sign)) {
        best = items[i];
        bestKey = k;
      }
    }
    return best;
  }
  function divZero(b, msg) {
    if (b === 0 || b === false) throw pyError('ZeroDivisionError', msg);
  }
  function numOperands(a, b, op) {
    if (!isNum(a) || !isNum(b)) {
      throw pyError('TypeError', 'unsupported operand type(s) for ' + op + ": '" + typeName(a) + "' and '" + typeName(b) + "'");
    }
  }

  const py = {
    bool(v) {
      return isTruthy(v);
    },
    str(v) {
      return toStr(v);
    },
    fstr(v) {
      return toStr(v);
    },
    repr(v) {
      return reprOf(v);
    },
    ascii(v) {
      return reprOf(v, true);
    },
    type_name(v) {
      return typeName(v);
    },
    // isinstance(v, (int, str)): names is the list of Python type names. A bool is an int too, as in Python; a whole
    // float is an int here (JS can't tell 2.0 from 2); an exception class matches errors of it and its subclasses.
    isinstance(v, names) {
      for (const n of names) {
        if (n === 'NoneType' ? v === null || v === undefined : n === 'int' ? typeof v === 'boolean' || (typeof v === 'number' && Number.isInteger(v)) : n === 'float' ? typeof v === 'number' && !Number.isInteger(v) : n === 'bool' ? typeof v === 'boolean' : n === 'str' ? typeof v === 'string' : n === 'list' ? Array.isArray(v) : n === 'dict' ? isDict(v) : v instanceof Error && py.exc_match(v, [n])) return true;
      }
      return false;
    },
    chr(n) {
      if (typeof n !== 'number' || !Number.isInteger(n)) throw pyError('TypeError', "'" + typeName(n) + "' object cannot be interpreted as an integer");
      if (n < 0 || n > 0x10ffff) throw pyError('ValueError', 'chr() arg not in range(0x110000)');
      return String.fromCodePoint(n);
    },
    ord(c) {
      if (typeof c !== 'string') throw pyError('TypeError', 'ord() expected string of length 1, but ' + typeName(c) + ' found');
      const cps = Array.from(c);
      if (cps.length !== 1) throw pyError('TypeError', 'ord() expected a character, but string of length ' + cps.length + ' found');
      return cps[0].codePointAt(0);
    },
    // raise ValueError("msg") and friends: an Error named as the Python class, with str(e) as its message
    exc(type, args) {
      return mkErr(type, args);
    },
    // except (ValueError, KeyError): whether err is one of these classes, or of a subclass
    exc_match(err, names) {
      for (let n = errName(err); n; n = excParent(n)) {
        if (names.indexOf(n) >= 0) return true;
      }
      return false;
    },
    // int() as Python's: a string must be a whole number in the base ('12abc', '1.5' and '' are ValueErrors)
    int(v, base) {
      if (typeof v === 'boolean') return v ? 1 : 0;
      if (typeof v === 'number') {
        if (!Number.isFinite(v)) throw pyError(Number.isNaN(v) ? 'ValueError' : 'OverflowError', 'cannot convert float ' + (Number.isNaN(v) ? 'NaN' : 'infinity') + ' to integer');
        return Math.trunc(v);
      }
      if (typeof v !== 'string') throw pyError('TypeError', "int() argument must be a string, a bytes-like object or a real number, not '" + typeName(v) + "'");
      let b = base === undefined || base === null ? 10 : base;
      let t = numText(v);
      const sign = t[0] === '-' ? -1 : 1;
      if (t[0] === '-' || t[0] === '+') t = t.slice(1);
      if (b === 0) {
        const pre = /^0([xob])/i.exec(t);
        b = pre ? { x: 16, o: 8, b: 2 }[pre[1].toLowerCase()] : 10;
        if (!pre && /^0+[1-9]/.test(t)) b = -1;
      }
      const prefix = { 16: /^0x_?/i, 8: /^0o_?/i, 2: /^0b_?/i }[b];
      if (prefix) t = t.replace(prefix, '');
      t = /^[0-9a-z]+(_[0-9a-z]+)*$/i.test(t) ? t.replace(/_/g, '') : '';
      const digits = '0123456789abcdefghijklmnopqrstuvwxyz'.slice(0, Math.max(b, 0));
      if (t === '' || ![...t.toLowerCase()].every((c) => digits.includes(c))) {
        throw pyError('ValueError', 'invalid literal for int() with base ' + (base === undefined || base === null ? 10 : base) + ': ' + reprOf(v));
      }
      return sign * parseInt(t, b);
    },
    // float() as Python's: '1.5', ' 1e3 ', 'inf', 'nan', any script's digits; anything else is a ValueError
    float(v) {
      if (typeof v === 'boolean') return v ? 1.0 : 0.0;
      if (typeof v === 'number') return v;
      if (typeof v !== 'string') throw pyError('TypeError', "float() argument must be a string or a real number, not '" + typeName(v) + "'");
      const t = numText(v);
      if (/^[+-]?(\d+(_\d+)*\.?(\d+(_\d+)*)?|\.\d+(_\d+)*)(e[+-]?\d+(_\d+)*)?$/i.test(t)) return Number(t.replace(/_/g, ''));
      if (/^[+-]?(inf|infinity)$/i.test(t)) return t[0] === '-' ? -Infinity : Infinity;
      if (/^[+-]?nan$/i.test(t)) return NaN;
      throw pyError('ValueError', 'could not convert string to float: ' + reprOf(v));
    },
    // len(): a string's length in code points
    len(v) {
      if (v === null || v === undefined) throw pyError('TypeError', "object of type 'NoneType' has no len()");
      if (typeof v === 'string') return cpLen(v);
      if (Array.isArray(v)) return v.length;
      if (isDict(v)) return Object.keys(v).length;
      if (typeof v.size === 'number') return v.size;
      if (typeof v.length === 'number') return v.length;
      throw pyError('TypeError', "object of type '" + typeName(v) + "' has no len()");
    },
    eq(a, b) {
      if (a === b) return true;
      if (a === null || a === undefined || b === null || b === undefined) return a == null && b == null;
      if (typeof a === 'boolean' && typeof b === 'number') return (a ? 1 : 0) === b;
      if (typeof a === 'number' && typeof b === 'boolean') return a === (b ? 1 : 0);
      if (Array.isArray(a) && Array.isArray(b)) {
        if (a.length !== b.length) return false;
        for (let i = 0; i < a.length; i++) {
          if (!py.eq(a[i], b[i])) return false;
        }
        return true;
      }
      if (isDict(a) && isDict(b)) {
        const ka = Object.keys(a);
        const kb = Object.keys(b);
        if (ka.length !== kb.length) return false;
        for (let i = 0; i < ka.length; i++) {
          const k = ka[i];
          if (!Object.prototype.hasOwnProperty.call(b, k) || !py.eq(a[k], b[k])) return false;
        }
        return true;
      }
      return false;
    },
    // a < b, a <= b, a > b, a >= b as Python orders values (TypeError for pairs it can't order)
    lt(a, b) {
      return order(a, b, '<');
    },
    le(a, b) {
      return order(a, b, '<=');
    },
    gt(a, b) {
      return order(a, b, '>');
    },
    ge(a, b) {
      return order(a, b, '>=');
    },
    add(a, b) {
      if (isNum(a) && isNum(b)) return +a + +b;
      if (typeof a === 'string' && typeof b === 'string') return a + b;
      if (Array.isArray(a) && Array.isArray(b)) return a.concat(b);
      if (typeof a === 'string') throw pyError('TypeError', 'can only concatenate str (not "' + typeName(b) + '") to str');
      if (Array.isArray(a)) throw pyError('TypeError', 'can only concatenate list (not "' + typeName(b) + '") to list');
      throw pyError('TypeError', "unsupported operand type(s) for +: '" + typeName(a) + "' and '" + typeName(b) + "'");
    },
    mul(a, b) {
      const times = (n) => {
        if (typeof n === 'boolean') return +n;
        if (!Number.isInteger(n)) throw pyError('TypeError', "can't multiply sequence by non-int of type '" + typeName(n) + "'");
        return Math.max(0, n);
      };
      if (typeof a === 'string' && isNum(b)) return a.repeat(times(b));
      if (typeof b === 'string' && isNum(a)) return b.repeat(times(a));
      if (Array.isArray(a) && isNum(b)) {
        const out = [];
        for (let i = 0, n = times(b); i < n; i++) out.push(...a);
        return out;
      }
      if (Array.isArray(b) && isNum(a)) {
        const out = [];
        for (let i = 0, n = times(a); i < n; i++) out.push(...b);
        return out;
      }
      numOperands(a, b, '*');
      return +a * +b;
    },
    // a / b: ZeroDivisionError for b == 0, as Python
    div(a, b) {
      numOperands(a, b, '/');
      divZero(b, 'division by zero');
      return +a / +b;
    },
    // a // b: floor division as CPython computes it for floats (1 // 0.1 is 9.0, not 10)
    floordiv(a, b) {
      numOperands(a, b, '//');
      divZero(b, 'division by zero');
      const x = +a;
      const y = +b;
      if (Number.isInteger(x) && Number.isInteger(y) && Number.isSafeInteger(x)) return Math.floor(x / y);
      let mod = x % y;
      let d = (x - mod) / y;
      if (mod && (y < 0) !== (mod < 0)) d -= 1;
      if (!d) return Math.sign(x / y) < 0 || Object.is(x / y, -0) ? -0 : 0;
      let f = Math.floor(d);
      if (d - f > 0.5) f += 1;
      return f;
    },
    // a % b: Python's modulo (the sign of b), or printf-style formatting when a is a str
    mod(a, b) {
      if (typeof a === 'string') return percentFormat(a, b);
      numOperands(a, b, '%');
      divZero(b, 'division by zero');
      const x = +a;
      const y = +b;
      let m = x % y;
      if (m) {
        if ((y < 0) !== (m < 0)) m += y;
      } else {
        m = y < 0 ? -0 : 0;
      }
      return m;
    },
    contains(container, item) {
      if (container === null || container === undefined) throw pyError('TypeError', "argument of type 'NoneType' is not iterable");
      if (typeof container === 'string') {
        if (typeof item !== 'string') throw pyError('TypeError', "'in <string>' requires string as left operand, not " + typeName(item));
        return container.includes(item);
      }
      if (Array.isArray(container)) return container.some((x) => py.eq(x, item));
      if (isDict(container)) return hasOwn(container, pykey(item));
      return false;
    },
    // obj[idx]: KeyError, IndexError and TypeError as Python raises them
    getitem(obj, idx) {
      if (obj === null || obj === undefined) throw pyError('TypeError', "'NoneType' object is not subscriptable");
      if (typeof obj === 'string') {
        let i = seqIndex(obj, idx, 'string');
        const cps = hasSurr(obj) ? Array.from(obj) : null;
        const n = cps ? cps.length : obj.length;
        if (i < 0) i += n;
        if (i < 0 || i >= n) throw pyError('IndexError', 'string index out of range');
        return cps ? cps[i] : obj[i];
      }
      if (Array.isArray(obj)) {
        let i = seqIndex(obj, idx, 'list');
        if (i < 0) i += obj.length;
        if (i < 0 || i >= obj.length) throw pyError('IndexError', 'list index out of range');
        return obj[i];
      }
      if (isDict(obj)) {
        // A dict's own keys only: d['__proto__'] must not hand out Object.prototype for a later write to pollute
        const key = pykey(idx);
        if (!hasOwn(obj, key)) throw mkErr('KeyError', [idx]);
        return obj[key];
      }
      if (typeof obj !== 'object' && typeof obj !== 'function') throw pyError('TypeError', "'" + typeName(obj) + "' object is not subscriptable");
      // Another JS object (an event, a DOM node): its property, never __proto__/constructor/prototype
      const key = typeof idx === 'number' ? idx : String(idx);
      if ((key === '__proto__' || key === 'constructor' || key === 'prototype') && !hasOwn(obj, key)) return null;
      const v = obj[key];
      return v === undefined ? null : v;
    },
    setitem(obj, idx, val) {
      if (obj === null || obj === undefined) throw pyError('TypeError', "'NoneType' object does not support item assignment");
      if (typeof obj === 'string') throw pyError('TypeError', "'str' object does not support item assignment");
      if (Array.isArray(obj)) {
        let i = seqIndex(obj, idx, 'list');
        if (i < 0) i += obj.length;
        if (i < 0 || i >= obj.length) throw pyError('IndexError', 'list assignment index out of range');
        obj[i] = val;
      } else if (isDict(obj)) {
        dset(obj, pykey(idx), val); // a new key goes last, an existing one keeps its place
      } else {
        setOwn(obj, typeof idx === 'number' ? idx : String(idx), val);
      }
      return val;
    },
    // del obj[idx]: a list item, or a dict key (which, set again, goes last)
    delitem(obj, idx) {
      if (Array.isArray(obj)) {
        let i = seqIndex(obj, idx, 'list');
        if (i < 0) i += obj.length;
        if (i < 0 || i >= obj.length) throw pyError('IndexError', 'list assignment index out of range');
        obj.splice(i, 1);
      } else if (isDict(obj)) {
        const k = pykey(idx);
        if (!hasOwn(obj, k)) throw mkErr('KeyError', [idx]);
        ddel(obj, k);
      } else {
        throw pyError('TypeError', "'" + typeName(obj) + "' object does not support item deletion");
      }
      return null;
    },
    // a, *b, c = v: v's items for n targets; the one at star (or -1) gets a list of the rest
    unpack(v, n, star) {
      if (v === null || v === undefined || isNum(v)) throw pyError('TypeError', 'cannot unpack non-iterable ' + typeName(v) + ' object');
      const items = toIter(v);
      if (star === undefined || star === null || star < 0) {
        if (items.length < n) throw pyError('ValueError', 'not enough values to unpack (expected ' + n + ', got ' + items.length + ')');
        if (items.length > n) throw pyError('ValueError', 'too many values to unpack (expected ' + n + ')');
        return items.slice();
      }
      if (items.length < n - 1) throw pyError('ValueError', 'not enough values to unpack (expected at least ' + (n - 1) + ', got ' + items.length + ')');
      const after = n - 1 - star;
      return [...items.slice(0, star), items.slice(star, items.length - after), ...items.slice(items.length - after)];
    },
    // A dict display with keys out of JS's order, computed or **spread: [[key, value], ...] in order (a key given
    // twice keeps its first place and its last value, as in Python)
    dict_lit(pairs) {
      const out = {};
      for (const [k, v] of pairs) dset(out, pykey(k), v);
      return out;
    },
    // a | b: two dicts merged (b's values win, a's keys first), else the bitwise or
    bitor(a, b) {
      if (isDict(a) && isDict(b)) {
        const out = dcopy(a);
        for (const k of dkeys(b)) dset(out, k, b[k]);
        return out;
      }
      return a | b;
    },
    slice(obj, start, stop, step) {
      const isStr = typeof obj === 'string';
      const seq = isStr ? Array.from(obj) : (Array.isArray(obj) ? obj : []);
      const n = seq.length;
      const st = step === null || step === undefined ? 1 : Math.trunc(step);
      if (st === 0) throw pyError('ValueError', 'slice step cannot be zero');
      let s;
      let e;
      if (st > 0) {
        s = start === null || start === undefined ? 0 : (start < 0 ? Math.max(0, n + start) : Math.min(n, start));
        e = stop === null || stop === undefined ? n : (stop < 0 ? Math.max(0, n + stop) : Math.min(n, stop));
      } else {
        s = start === null || start === undefined ? n - 1 : (start < 0 ? Math.max(-1, n + start) : Math.min(n - 1, start));
        e = stop === null || stop === undefined ? -1 : (stop < 0 ? Math.max(-1, n + stop) : Math.min(n - 1, stop));
      }
      const out = [];
      if (st > 0) {
        for (let i = s; i < e; i += st) out.push(seq[i]);
      } else {
        for (let i = s; i > e; i += st) out.push(seq[i]);
      }
      return isStr ? out.join('') : out;
    },
    // format(val, spec) and f"{val:spec}": Python's format-spec mini-language
    fmt(val, spec) {
      return fmtValue(val, spec);
    },
    // "{} {name:>5}".format(*args, **kwargs)
    sformat(s, args, kwargs) {
      return strFormat(s, args, kwargs);
    },
    abs(n) {
      if (!isNum(n)) throw pyError('TypeError', "bad operand type for abs(): '" + typeName(n) + "'");
      return Math.abs(+n);
    },
    // round() as Python's: a half goes to the even neighbour (round(2.5) is 2, round(0.125, 2) is 0.12), and a
    // number is rounded by its exact value (round(2.675, 2) is 2.67: 2.675 is 2.67499999... as a float)
    round(n, digits) {
      if (!isNum(n)) throw pyError('TypeError', "type " + typeName(n) + " doesn't define __round__ method");
      const v = +n;
      const d = digits === undefined || digits === null ? 0 : Math.trunc(digits);
      if ((digits === undefined || digits === null) && !Number.isFinite(v)) {
        throw pyError(Number.isNaN(v) ? 'ValueError' : 'OverflowError', 'cannot convert float ' + (Number.isNaN(v) ? 'NaN' : 'infinity') + ' to integer');
      }
      if (d <= 0) {
        const p = Math.pow(10, -d);
        const x = v / p;
        return (Math.abs(x % 1) === 0.5 ? 2 * Math.round(x / 2) : Math.round(x)) * p;
      }
      if (!Number.isFinite(v) || Math.abs(v) >= 1e21 || d > 20) return v;
      const t = Math.abs(v).toFixed(100); // the exact decimal value
      const cut = t.indexOf('.') + 1 + d;
      const rest = t.slice(cut);
      const up = rest[0] > '5' || (rest[0] === '5' && (/[1-9]/.test(rest.slice(1)) || Number(t[cut - 1]) % 2 === 1));
      const r = Number((Number(t.slice(0, cut)) + (up ? Math.pow(10, -d) : 0)).toFixed(d));
      return v < 0 ? -r : r;
    },
    min(...args) {
      return minmax(args, null, undefined, 'min', '<');
    },
    max(...args) {
      return minmax(args, null, undefined, 'max', '>');
    },
    // min(*args, key=..., default=...): args is the list of positional arguments
    minkw(args, key, dflt) {
      return minmax(args, key, dflt, 'min', '<');
    },
    maxkw(args, key, dflt) {
      return minmax(args, key, dflt, 'max', '>');
    },
    // sum() as CPython 3.12+ adds floats: with Neumaier's compensation (sum([0.1] * 10) is 1.0); lists with a list
    // start are joined, strings are a TypeError
    sum(iterable, start) {
      const items = toIter(iterable);
      let acc = start === undefined ? 0 : start;
      if (typeof acc === 'string') throw pyError('TypeError', "sum() can't sum strings [use ''.join(seq) instead]");
      if (Array.isArray(acc)) {
        let out = acc;
        for (const x of items) out = py.add(out, x);
        return out;
      }
      let i = 0;
      // Whole numbers are added exactly, as Python's ints, until a float comes
      for (; i < items.length; i++) {
        const x = items[i];
        if (!isNum(acc) || !isNum(x)) py.add(acc, x);
        if (!Number.isInteger(+x) || !Number.isInteger(+acc) || !Number.isSafeInteger(+acc + +x)) break;
        acc = +acc + +x;
      }
      if (i === items.length) return +acc;
      let f = +acc;
      let c = 0;
      for (; i < items.length; i++) {
        const x = items[i];
        if (!isNum(x)) py.add(f, x);
        const y = +x;
        const t = f + y;
        if (Math.abs(f) >= Math.abs(y)) c += (f - t) + y;
        else c += (y - t) + f;
        f = t;
      }
      return c && Number.isFinite(c) ? f + c : f;
    },
    any(iterable) {
      return toIter(iterable).some(isTruthy);
    },
    all(iterable) {
      return toIter(iterable).every(isTruthy);
    },
    range(a, b, step) {
      let start = 0;
      let stop = a;
      if (b !== undefined) {
        start = a;
        stop = b;
      }
      const st = step === undefined ? 1 : step;
      if (st === 0) throw pyError('ValueError', 'range() arg 3 must not be zero');
      const out = [];
      if (st > 0) {
        for (let i = start; i < stop; i += st) out.push(i);
      } else {
        for (let i = start; i > stop; i += st) out.push(i);
      }
      return out;
    },
    enumerate(iterable, start) {
      const s = start === undefined ? 0 : start;
      return toIter(iterable).map((v, i) => [s + i, v]);
    },
    zip(...iters) {
      const arrs = iters.map(toIter);
      if (arrs.length === 0) return [];
      const n = Math.min(...arrs.map((a) => a.length));
      const out = [];
      for (let i = 0; i < n; i++) out.push(arrs.map((a) => a[i]));
      return out;
    },
    sorted(iterable, keyFn, reverse) {
      const arr = toIter(iterable).slice();
      const keys = keyFn ? arr.map((x) => keyFn(x)) : arr;
      const idx = arr.map((_, i) => i);
      idx.sort((a, b) => {
        const cmp = pycmp(keys[a], keys[b]);
        return reverse ? -cmp : cmp;
      });
      return idx.map((i) => arr[i]);
    },
    // list.sort(key=..., reverse=...): in place
    sort(arr, keyFn, reverse) {
      if (!Array.isArray(arr)) return noMethod(arr, 'sort', []);
      const out = py.sorted(arr, keyFn, reverse);
      for (let i = 0; i < out.length; i++) arr[i] = out[i];
      return null;
    },
    // list.reverse(): in place
    reverse(arr) {
      if (!Array.isArray(arr)) return noMethod(arr, 'reverse', []);
      arr.reverse();
      return null;
    },
    reversed(iterable) {
      return toIter(iterable).slice().reverse();
    },
    list(v) {
      return v === undefined ? [] : toIter(v).slice();
    },
    set(v) {
      const out = [];
      for (const x of toIter(v)) {
        if (!out.some((y) => py.eq(y, x))) out.push(x);
      }
      return out;
    },
    dict(v) {
      if (v === undefined || v === null) return {};
      if (isDict(v)) return dcopy(v);
      if (Array.isArray(v)) {
        const out = {};
        for (const pair of v) {
          if (Array.isArray(pair) && pair.length >= 2) dset(out, pykey(pair[0]), pair[1]);
        }
        return out;
      }
      return {};
    },
    map(fn, iterable) {
      return toIter(iterable).map((x) => fn(x));
    },
    filter(fn, iterable) {
      const items = toIter(iterable);
      return fn ? items.filter((x) => isTruthy(fn(x))) : items.filter(isTruthy);
    },
    upper(s) {
      return String(s ?? '').toUpperCase();
    },
    lower(s) {
      return String(s ?? '').toLowerCase();
    },
    casefold(s) {
      const fold = { '\u00df': 'ss', '\u1e9e': 'ss', '\u03c2': '\u03c3', '\ufb00': 'ff', '\ufb01': 'fi', '\ufb02': 'fl', '\ufb03': 'ffi', '\ufb04': 'ffl', '\ufb05': 'st', '\ufb06': 'st' };
      return Array.from(String(s ?? '').toLowerCase()).map((ch) => (hasOwn(fold, ch) ? fold[ch] : ch)).join('');
    },
    swapcase(s) {
      return Array.from(String(s ?? '')).map((ch) => (/\p{Uppercase}/u.test(ch) ? ch.toLowerCase() : /\p{Lowercase}/u.test(ch) ? ch.toUpperCase() : ch)).join('');
    },
    // capitalize(): the first character in titlecase, the rest in lowercase
    capitalize(s) {
      const t = Array.from(String(s ?? ''));
      return t.length === 0 ? '' : titleChar(t[0]) + t.slice(1).join('').toLowerCase();
    },
    // title(): titlecase after any character that isn't cased ("they're" -> "They'Re", '3rd' -> '3Rd')
    title(s) {
      let prev = false;
      let out = '';
      for (const ch of String(s ?? '')) {
        out += prev ? ch.toLowerCase() : titleChar(ch);
        prev = isCased(ch);
      }
      return out;
    },
    strip(s, chars) {
      return stripChars(s, chars, true, true);
    },
    lstrip(s, chars) {
      return stripChars(s, chars, true, false);
    },
    rstrip(s, chars) {
      return stripChars(s, chars, false, true);
    },
    startswith(s, prefix) {
      const t = String(s ?? '');
      if (Array.isArray(prefix)) return prefix.some((p) => t.startsWith(String(p)));
      return t.startsWith(String(prefix));
    },
    endswith(s, suffix) {
      const t = String(s ?? '');
      if (Array.isArray(suffix)) return suffix.some((p) => t.endsWith(String(p)));
      return t.endsWith(String(suffix));
    },
    split(s, sep, maxsplit) {
      const t = String(s ?? '');
      const max = maxsplit === undefined || maxsplit === null ? -1 : maxsplit;
      if (sep === undefined || sep === null) {
        const words = wsWords(t);
        if (max < 0 || words.length <= max) return words.map(([a, b]) => t.slice(a, b));
        const out = words.slice(0, max).map(([a, b]) => t.slice(a, b));
        if (max < words.length) out.push(t.slice(words[max][0]));
        return out;
      }
      const d = String(sep);
      if (d === '') throw pyError('ValueError', 'empty separator');
      if (max < 0) return t.split(d);
      const out = [];
      let rem = t;
      for (let i = 0; i < max; i++) {
        const idx = rem.indexOf(d);
        if (idx === -1) break;
        out.push(rem.slice(0, idx));
        rem = rem.slice(idx + d.length);
      }
      out.push(rem);
      return out;
    },
    rsplit(s, sep, maxsplit) {
      const t = String(s ?? '');
      const max = maxsplit === undefined || maxsplit === null ? -1 : maxsplit;
      if (max < 0) return py.split(t, sep);
      if (sep === undefined || sep === null) {
        const words = wsWords(t);
        if (words.length <= max) return words.map(([a, b]) => t.slice(a, b));
        const cut = words.length - max;
        return [t.slice(0, words[cut - 1][1]), ...words.slice(cut).map(([a, b]) => t.slice(a, b))];
      }
      const d = String(sep);
      if (d === '') throw pyError('ValueError', 'empty separator');
      const out = [];
      let rem = t;
      for (let i = 0; i < max; i++) {
        const idx = rem.lastIndexOf(d);
        if (idx === -1) break;
        out.unshift(rem.slice(idx + d.length));
        rem = rem.slice(0, idx);
      }
      out.unshift(rem);
      return out;
    },
    // splitlines(): at \n, \r\n, \r, \v, \f, \x1c-\x1e, \x85, \u2028 and \u2029; no empty line after the last one
    splitlines(s, keepends) {
      const t = String(s ?? '');
      const out = [];
      const re = /\r\n|[\n\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]/g;
      let last = 0;
      let m;
      while ((m = re.exec(t))) {
        out.push(t.slice(last, keepends ? m.index + m[0].length : m.index));
        last = m.index + m[0].length;
      }
      if (last < t.length) out.push(t.slice(last));
      return out;
    },
    partition(s, sep) {
      const t = String(s ?? '');
      const d = String(sep);
      if (d === '') throw pyError('ValueError', 'empty separator');
      const i = t.indexOf(d);
      return i < 0 ? [t, '', ''] : [t.slice(0, i), d, t.slice(i + d.length)];
    },
    rpartition(s, sep) {
      const t = String(s ?? '');
      const d = String(sep);
      if (d === '') throw pyError('ValueError', 'empty separator');
      const i = t.lastIndexOf(d);
      return i < 0 ? ['', '', t] : [t.slice(0, i), d, t.slice(i + d.length)];
    },
    join(sep, iterable) {
      const items = toIter(iterable);
      for (let i = 0; i < items.length; i++) {
        if (typeof items[i] !== 'string') throw pyError('TypeError', 'sequence item ' + i + ': expected str instance, ' + typeName(items[i]) + ' found');
      }
      return items.join(String(sep ?? ''));
    },
    // replace(): '' as old inserts new between the characters (code points), and at both ends
    replace(s, oldStr, newStr, count) {
      const t = String(s ?? '');
      const o = String(oldStr);
      const n = String(newStr);
      const max = count === undefined || count === null || count < 0 ? Infinity : count;
      if (o === '') {
        const cps = Array.from(t);
        let out = '';
        let done = 0;
        for (let i = 0; i <= cps.length; i++) {
          if (done < max) {
            out += n;
            done++;
          }
          if (i < cps.length) out += cps[i];
        }
        return out;
      }
      if (max === Infinity) return t.split(o).join(n);
      let rem = t;
      let out = '';
      for (let i = 0; i < max; i++) {
        const idx = rem.indexOf(o);
        if (idx === -1) break;
        out += rem.slice(0, idx) + n;
        rem = rem.slice(idx + o.length);
      }
      return out + rem;
    },
    // find()/rfind(): positions in code points
    find(s, sub, start, end) {
      return findIn(s, sub, start, end, false);
    },
    rfind(s, sub, start, end) {
      return findIn(s, sub, start, end, true);
    },
    rindex(s, sub, start, end) {
      const i = findIn(s, sub, start, end, true);
      if (i < 0) throw pyError('ValueError', 'substring not found');
      return i;
    },
    count(target, sub) {
      if (typeof target === 'string') {
        const needle = String(sub);
        if (needle === '') return cpLen(target) + 1;
        return target.split(needle).length - 1;
      }
      if (Array.isArray(target)) return target.filter((x) => py.eq(x, sub)).length;
      return 0;
    },
    isdigit(s) {
      return allChars(s, isDigitCh);
    },
    isdecimal(s) {
      return allChars(s, (ch) => /\p{Nd}/u.test(ch));
    },
    isnumeric(s) {
      return allChars(s, isNumericCh);
    },
    isalpha(s) {
      return allChars(s, (ch) => /\p{L}/u.test(ch));
    },
    isalnum(s) {
      return allChars(s, (ch) => /\p{L}/u.test(ch) || isNumericCh(ch));
    },
    isspace(s) {
      return allChars(s, isWs);
    },
    isupper(s) {
      return caseIs(s, true);
    },
    islower(s) {
      return caseIs(s, false);
    },
    ljust(s, width, fill) {
      return padStr(String(s ?? ''), width, fill === undefined || fill === null ? ' ' : String(fill), '<');
    },
    rjust(s, width, fill) {
      return padStr(String(s ?? ''), width, fill === undefined || fill === null ? ' ' : String(fill), '>');
    },
    // center() as CPython places an odd padding: the extra one goes left when the width is odd
    center(s, width, fill) {
      const t = String(s ?? '');
      const f = fill === undefined || fill === null ? ' ' : String(fill);
      const marg = width - cpLen(t);
      if (marg <= 0) return t;
      const left = Math.floor(marg / 2) + (marg & width & 1);
      return f.repeat(left) + t + f.repeat(marg - left);
    },
    zfill(s, width) {
      const t = String(s ?? '');
      const n = cpLen(t);
      if (n >= width) return t;
      if (t[0] === '-' || t[0] === '+') return t[0] + '0'.repeat(width - n) + t.slice(1);
      return '0'.repeat(width - n) + t;
    },
    removeprefix(s, p) {
      const t = String(s ?? '');
      const pre = String(p ?? '');
      return pre !== '' && t.startsWith(pre) ? t.slice(pre.length) : t;
    },
    removesuffix(s, suf) {
      const t = String(s ?? '');
      const sf = String(suf ?? '');
      return sf !== '' && t.endsWith(sf) ? t.slice(0, -sf.length) : t;
    },
    get(d, key, fallback) {
      if (!isDict(d)) return noMethod(d, 'get', [key]);
      if (hasOwn(d, pykey(key))) return d[pykey(key)];
      return fallback === undefined ? null : fallback;
    },
    keys(d) {
      return isDict(d) ? dkeys(d) : noMethod(d, 'keys', []);
    },
    values(d) {
      return isDict(d) ? dkeys(d).map((k) => d[k]) : noMethod(d, 'values', []);
    },
    items(d) {
      return isDict(d) ? dkeys(d).map((k) => [k, d[k]]) : noMethod(d, 'items', []);
    },
    // {**d}
    unpack_dict(d) {
      if (!isDict(d)) throw pyError('TypeError', "'" + typeName(d) + "' object is not a mapping");
      return py.items(d);
    },
    update(d, other) {
      if (!isDict(d)) return noMethod(d, 'update', [other]);
      if (isDict(other)) {
        for (const k of dkeys(other)) dset(d, k, other[k]);
      } else if (Array.isArray(other)) {
        for (const pair of other) if (Array.isArray(pair) && pair.length >= 2) dset(d, pykey(pair[0]), pair[1]);
      } else if (other !== undefined) {
        throw pyError('TypeError', "'" + typeName(other) + "' object is not iterable");
      }
      return null;
    },
    setdefault(d, key, fallback) {
      if (!isDict(d)) return noMethod(d, 'setdefault', [key, fallback]);
      const k = pykey(key);
      if (!hasOwn(d, k)) dset(d, k, fallback === undefined ? null : fallback);
      return d[k];
    },
    // pop(): IndexError from an empty list or past its end, KeyError for a missing key without a default
    pop(obj, key, fallback) {
      if (Array.isArray(obj)) {
        if (obj.length === 0) throw pyError('IndexError', 'pop from empty list');
        if (key === undefined) return obj.pop();
        let i = seqIndex(obj, key, 'list');
        if (i < 0) i += obj.length;
        if (i < 0 || i >= obj.length) throw pyError('IndexError', 'pop index out of range');
        return obj.splice(i, 1)[0];
      }
      if (isDict(obj)) {
        const k = pykey(key);
        if (hasOwn(obj, k)) {
          const v = obj[k];
          ddel(obj, k);
          return v;
        }
        if (fallback === undefined) throw mkErr('KeyError', [key]);
        return fallback;
      }
      return noMethod(obj, 'pop', []);
    },
    append(arr, item) {
      if (!Array.isArray(arr)) return noMethod(arr, 'append', [item]);
      arr.push(item);
      return null;
    },
    extend(arr, items) {
      if (!Array.isArray(arr)) return noMethod(arr, 'extend', [items]);
      if (items === null || items === undefined || isNum(items)) throw pyError('TypeError', "'" + typeName(items) + "' object is not iterable");
      for (const x of toIter(items).slice()) arr.push(x);
      return null;
    },
    insert(arr, idx, item) {
      if (!Array.isArray(arr)) return noMethod(arr, 'insert', [idx, item]);
      const i = idx < 0 ? Math.max(0, arr.length + idx) : Math.min(arr.length, idx);
      arr.splice(i, 0, item);
      return null;
    },
    remove(arr, item) {
      if (!Array.isArray(arr)) return noMethod(arr, 'remove', item === undefined ? [] : [item]);
      const idx = arr.findIndex((x) => py.eq(x, item));
      if (idx < 0) throw pyError('ValueError', 'list.remove(x): x not in list');
      arr.splice(idx, 1);
      return null;
    },
    clear(obj) {
      if (Array.isArray(obj)) obj.length = 0;
      else if (isDict(obj)) {
        for (const k of Object.keys(obj)) ddel(obj, k);
      } else return noMethod(obj, 'clear', []);
      return null;
    },
    copy(obj) {
      if (Array.isArray(obj)) return obj.slice();
      if (isDict(obj)) return dcopy(obj);
      return noMethod(obj, 'copy', []);
    },
    // index(): ValueError when it isn't there; a string's position in code points
    index(obj, needle, start, end) {
      if (typeof obj === 'string') {
        const i = findIn(obj, needle, start, end, false);
        if (i < 0) throw pyError('ValueError', 'substring not found');
        return i;
      }
      if (Array.isArray(obj)) {
        const i = obj.findIndex((x) => py.eq(x, needle));
        if (i < 0) throw pyError('ValueError', reprOf(needle) + ' is not in list');
        return i;
      }
      throw pyError('AttributeError', "'" + typeName(obj) + "' object has no attribute 'index'");
    },
    z_index(layer, offset) {
      const base = { base: 0, dropdown: 1000, sticky: 1100, overlay: 1200, modal: 1300, popover: 1400, toast: 1500, tooltip: 1600 };
      const b = base[String(layer || 'base')] ?? 0;
      return b + (Number(offset) || 0);
    },
    z_index_next(layer) {
      const store = zStore();
      const key = String(layer || 'modal');
      const cur = store[key] !== undefined ? store[key] : py.z_index(key, 0);
      const next = cur + 1;
      store[key] = next;
      return next;
    },
    z_index_release(layer, val) {
      const store = zStore();
      const key = String(layer || 'modal');
      if (store[key] === val) store[key] = Math.max(py.z_index(key, 0), val - 1);
      return null;
    },
    is_allowed(permission) {
      const rawKey = String(permission === undefined || permission === null ? '' : permission).trim().toLowerCase();
      if (!rawKey) return false;
      const wanted = rawKey.split(/[|,]+/).map((s) => s.trim()).filter(Boolean);
      if (!wanted.length) return false;
      const grants = lynPermissions();
      for (let i = 0; i < wanted.length; i++) {
        const needle = wanted[i];
        for (let j = 0; j < grants.length; j++) {
          const g = String(grants[j] || '').trim().toLowerCase();
          if (!g) continue;
          if (g === '*' || g === needle) return true;
          if (g.endsWith('.*') && needle.startsWith(g.slice(0, -1))) return true;
          if (g.endsWith(':*') && needle.startsWith(g.slice(0, -1))) return true;
        }
      }
      return false;
    }
  };

  return py;
});
