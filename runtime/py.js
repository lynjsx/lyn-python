/*
 * Python-in-the-browser stdlib for lyn-python (.lynpy).
 * Parsed by runtime/build.mjs into runtime/dist/py.json so pages ship ONLY the Python helpers they actually use.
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
  function toStr(v) {
    if (v === null || v === undefined) return 'None';
    if (v === true) return 'True';
    if (v === false) return 'False';
    if (typeof v === 'number') return numStr(v);
    if (Array.isArray(v) || isDict(v)) return reprOf(v);
    return String(v);
  }
  // str() of a number as Python writes it: inf, nan, 1e-05 (JS writes Infinity, NaN, 0.00001). A whole float
  // (2.0) is a number like 2 in JS, so it is written 2: JS can't tell them apart.
  function numStr(n) {
    if (Number.isNaN(n)) return 'nan';
    if (n === Infinity) return 'inf';
    if (n === -Infinity) return '-inf';
    if (Number.isInteger(n) || Math.abs(n) >= 1e-4) return String(n);
    // below 0.0001 Python writes an exponent, of two digits at least (1e-05); JS does from 1e-7 on (1e-7)
    return n.toExponential().replace(/e([+-])(\d+)$/, (_, sign, d) => 'e' + sign + d.padStart(2, '0'));
  }
  // repr(): a string quoted, a list as [1, 'a'], a dict as {'k': 1} with its keys in their order
  function reprOf(v) {
    if (typeof v === 'string') {
      const q = v.includes("'") && !v.includes('"') ? '"' : "'";
      const body = v.replace(/\\/g, '\\\\').replace(/\n/g, '\\n').replace(/\r/g, '\\r').replace(/\t/g, '\\t');
      return q + (q === "'" ? body.replace(/'/g, "\\'") : body) + q;
    }
    if (Array.isArray(v)) return '[' + v.map(reprOf).join(', ') + ']';
    if (isDict(v)) return '{' + dkeys(v).map((k) => reprOf(k) + ': ' + reprOf(v[k])).join(', ') + '}';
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
  // Python's name for a value's type, for error messages
  function typeName(v) {
    if (v === null || v === undefined) return 'NoneType';
    if (typeof v === 'boolean') return 'bool';
    if (typeof v === 'number') return Number.isInteger(v) ? 'int' : 'float';
    if (typeof v === 'string') return 'str';
    if (Array.isArray(v)) return 'list';
    if (isDict(v)) return 'dict';
    return typeof v;
  }
  function pyError(type, message) {
    const err = new Error(message);
    err.name = type;
    return err;
  }
  // a < b as Python orders values, for sorted(), min() and max(): numbers (and bools) with numbers, strings with
  // strings, lists item by item; other pairs can't be ordered (TypeError), where JS would compare them anyway
  function pycmp(a, b) {
    const ta = typeof a;
    const tb = typeof b;
    if ((ta === 'number' || ta === 'boolean') && (tb === 'number' || tb === 'boolean')) {
      return +a < +b ? -1 : +a > +b ? 1 : 0;
    }
    if (ta === 'string' && tb === 'string') return a < b ? -1 : a > b ? 1 : 0;
    if (Array.isArray(a) && Array.isArray(b)) {
      const n = Math.min(a.length, b.length);
      for (let i = 0; i < n; i++) {
        if (!py.eq(a[i], b[i])) return pycmp(a[i], b[i]);
      }
      return a.length < b.length ? -1 : a.length > b.length ? 1 : 0;
    }
    throw pyError('TypeError', "'<' not supported between instances of '" + typeName(a) + "' and '" + typeName(b) + "'");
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
    // int() as Python's: a string must be a whole number in the base ('12abc', '1.5' and '' are ValueErrors)
    int(v, base) {
      if (typeof v === 'boolean') return v ? 1 : 0;
      if (typeof v === 'number') {
        if (!Number.isFinite(v)) throw pyError(Number.isNaN(v) ? 'ValueError' : 'OverflowError', 'cannot convert float ' + numStr(v) + ' to integer');
        return Math.trunc(v);
      }
      if (typeof v !== 'string') throw pyError('TypeError', "int() argument must be a string or a number, not '" + typeName(v) + "'");
      const b = base === undefined || base === null ? 10 : base;
      let t = v.trim().replace(/(?<=[0-9a-z])_(?=[0-9a-z])/gi, '');
      const sign = t[0] === '-' ? -1 : 1;
      if (t[0] === '-' || t[0] === '+') t = t.slice(1);
      const prefix = { 16: /^0x/i, 8: /^0o/i, 2: /^0b/i }[b];
      if (prefix) t = t.replace(prefix, '');
      const digits = '0123456789abcdefghijklmnopqrstuvwxyz'.slice(0, b);
      if (t === '' || ![...t.toLowerCase()].every((c) => digits.includes(c))) {
        throw pyError('ValueError', 'invalid literal for int() with base ' + b + ': ' + reprOf(v));
      }
      return sign * parseInt(t, b);
    },
    // float() as Python's: '1.5', ' 1e3 ', 'inf', 'nan'; anything else is a ValueError
    float(v) {
      if (typeof v === 'boolean') return v ? 1.0 : 0.0;
      if (typeof v === 'number') return v;
      if (typeof v !== 'string') throw pyError('TypeError', "float() argument must be a string or a real number, not '" + typeName(v) + "'");
      const t = v.trim().replace(/(?<=\d)_(?=\d)/g, '');
      if (/^[+-]?(\d+\.?\d*|\.\d+)(e[+-]?\d+)?$/i.test(t)) return Number(t);
      if (/^[+-]?(inf|infinity)$/i.test(t)) return t[0] === '-' ? -Infinity : Infinity;
      if (/^[+-]?nan$/i.test(t)) return NaN;
      throw pyError('ValueError', 'could not convert string to float: ' + reprOf(v));
    },
    len(v) {
      if (v === null || v === undefined) return 0;
      if (typeof v === 'string' || Array.isArray(v)) return v.length;
      if (isDict(v)) return Object.keys(v).length;
      if (typeof v.size === 'number') return v.size;
      if (typeof v.length === 'number') return v.length;
      return 0;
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
    add(a, b) {
      if (Array.isArray(a) && Array.isArray(b)) return a.concat(b);
      return a + b;
    },
    mul(a, b) {
      if (typeof a === 'string' && typeof b === 'number') return b > 0 ? a.repeat(Math.trunc(b)) : '';
      if (typeof b === 'string' && typeof a === 'number') return a > 0 ? b.repeat(Math.trunc(a)) : '';
      if (Array.isArray(a) && typeof b === 'number') {
        const out = [];
        for (let i = 0; i < Math.trunc(b); i++) out.push(...a);
        return out;
      }
      if (Array.isArray(b) && typeof a === 'number') {
        const out = [];
        for (let i = 0; i < Math.trunc(a); i++) out.push(...b);
        return out;
      }
      return a * b;
    },
    floordiv(a, b) {
      return Math.floor(a / b);
    },
    mod(a, b) {
      if (typeof a === 'string') {
        const args = Array.isArray(b) ? b : [b];
        let idx = 0;
        return a.replace(/%(?:\(([^)]+)\))?([#0 +\-]*)(\d*)(?:\.(\d+))?([dfs%])/g, (_, key, _f, _w, prec, kind) => {
          if (kind === '%') return '%';
          const val = key !== undefined && isDict(b) ? (hasOwn(b, key) ? b[key] : undefined) : args[idx++];
          if (kind === 'd') return String(Math.trunc(Number(val) || 0));
          if (kind === 'f') return (Number(val) || 0).toFixed(prec ? parseInt(prec, 10) : 6);
          return toStr(val);
        });
      }
      return ((a % b) + b) % b;
    },
    contains(container, item) {
      if (container === null || container === undefined) return false;
      if (typeof container === 'string') return container.includes(String(item));
      if (Array.isArray(container)) return container.some((x) => py.eq(x, item));
      if (isDict(container)) return hasOwn(container, pykey(item));
      return false;
    },
    getitem(obj, idx) {
      if (obj === null || obj === undefined) return null;
      if (typeof obj === 'string' || Array.isArray(obj)) {
        const i = idx < 0 ? obj.length + idx : idx;
        return i >= 0 && i < obj.length ? obj[i] : null;
      }
      if (typeof obj !== 'object' && typeof obj !== 'function') return null;
      const key = isDict(obj) ? pykey(idx) : typeof idx === 'number' ? idx : String(idx);
      // A dict's own keys only, and never __proto__/constructor/prototype through any object: d['__proto__']
      // must not hand out Object.prototype for a later write to pollute.
      if (isDict(obj) ? !hasOwn(obj, key) : (key === '__proto__' || key === 'constructor' || key === 'prototype') && !hasOwn(obj, key)) return null;
      const v = obj[key];
      return v === undefined ? null : v;
    },
    setitem(obj, idx, val) {
      if (obj === null || obj === undefined) return val;
      if (Array.isArray(obj) && typeof idx === 'number') {
        obj[idx < 0 ? obj.length + idx : idx] = val;
      } else if (isDict(obj)) {
        dset(obj, pykey(idx), val); // a new key goes last, an existing one keeps its place
      } else {
        setOwn(obj, typeof idx === 'number' ? idx : String(idx), val);
      }
      return val;
    },
    // del obj[idx]: a list item, or a dict key (which, set again, goes last)
    delitem(obj, idx) {
      if (Array.isArray(obj) && typeof idx === 'number') {
        const i = idx < 0 ? obj.length + idx : idx;
        if (i >= 0 && i < obj.length) obj.splice(i, 1);
      } else if (isDict(obj)) {
        const k = pykey(idx);
        if (hasOwn(obj, k)) ddel(obj, k);
      }
      return null;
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
      if (st === 0) return isStr ? '' : [];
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
    fmt(val, spec) {
      const sp = String(spec || '');
      if (sp === '') return toStr(val);
      const m = /^(?:(.)?([<>^]))?([ +\-])?(0)?(\d+)?(,)?(?:\.(\d+))?([dfg%sxXeE])?$/.exec(sp);
      if (!m) return toStr(val);
      const [, fill, align, sign, zero, widthStr, comma, precStr, kind] = m;
      let s;
      if (kind === 'f') {
        const n = Number(val) || 0;
        const p = precStr !== undefined ? parseInt(precStr, 10) : 6;
        s = n.toFixed(p);
      } else if (kind === '%') {
        const n = (Number(val) || 0) * 100;
        const p = precStr !== undefined ? parseInt(precStr, 10) : 6;
        s = n.toFixed(p) + '%';
      } else if (kind === 'd') {
        s = String(Math.trunc(Number(val) || 0));
      } else if (kind === 'x' || kind === 'X') {
        s = Math.trunc(Number(val) || 0).toString(16);
        if (kind === 'X') s = s.toUpperCase();
      } else {
        s = toStr(val);
        if (precStr !== undefined) s = s.slice(0, parseInt(precStr, 10));
      }
      if (comma && (kind === 'd' || kind === 'f' || kind === undefined)) {
        const parts = s.split('.');
        parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ',');
        s = parts.join('.');
      }
      if (sign === '+' && Number(val) >= 0 && !s.startsWith('-')) s = '+' + s;
      if (widthStr) {
        const w = parseInt(widthStr, 10);
        const pad = fill || (zero ? '0' : ' ');
        if (s.length < w) {
          const diff = w - s.length;
          if (align === '<') s = s + pad.repeat(diff);
          else if (align === '^') s = pad.repeat(Math.floor(diff / 2)) + s + pad.repeat(Math.ceil(diff / 2));
          else s = pad.repeat(diff) + s;
        }
      }
      return s;
    },
    abs(n) {
      return Math.abs(Number(n) || 0);
    },
    // round() as Python's: a half goes to the even neighbour (round(2.5) is 2, round(0.125, 2) is 0.12), and a
    // number is rounded by its exact value (round(2.675, 2) is 2.67: 2.675 is 2.67499999... as a float)
    round(n, digits) {
      const v = Number(n) || 0;
      const d = digits === undefined || digits === null ? 0 : Math.trunc(digits);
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
      const items = args.length === 1 ? toIter(args[0]) : args;
      if (items.length === 0) return null;
      return items.reduce((a, b) => (pycmp(b, a) < 0 ? b : a));
    },
    max(...args) {
      const items = args.length === 1 ? toIter(args[0]) : args;
      if (items.length === 0) return null;
      return items.reduce((a, b) => (pycmp(b, a) > 0 ? b : a));
    },
    sum(iterable, start) {
      let acc = start === undefined ? 0 : Number(start);
      for (const x of toIter(iterable)) acc += Number(x) || 0;
      return acc;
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
      if (st === 0) return [];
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
      arr.sort((a, b) => {
        const cmp = pycmp(keyFn ? keyFn(a) : a, keyFn ? keyFn(b) : b);
        return reverse ? -cmp : cmp;
      });
      return arr;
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
    capitalize(s) {
      const t = String(s ?? '');
      return t.length === 0 ? '' : t[0].toUpperCase() + t.slice(1).toLowerCase();
    },
    title(s) {
      return String(s ?? '').replace(/\w\S*/g, (w) => w[0].toUpperCase() + w.slice(1).toLowerCase());
    },
    strip(s, chars) {
      const t = String(s ?? '');
      if (chars === undefined || chars === null) return t.trim();
      const cls = escapeRe(String(chars));
      return t.replace(new RegExp(`^[${cls}]+|[${cls}]+$`, 'g'), '');
    },
    lstrip(s, chars) {
      const t = String(s ?? '');
      if (chars === undefined || chars === null) return t.trimStart();
      const cls = escapeRe(String(chars));
      return t.replace(new RegExp(`^[${cls}]+`, 'g'), '');
    },
    rstrip(s, chars) {
      const t = String(s ?? '');
      if (chars === undefined || chars === null) return t.trimEnd();
      const cls = escapeRe(String(chars));
      return t.replace(new RegExp(`[${cls}]+$`, 'g'), '');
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
      if (sep === undefined || sep === null) {
        const trimmed = t.trim();
        if (trimmed === '') return [];
        if (maxsplit === undefined || maxsplit < 0) return trimmed.split(/\s+/);
        const parts = trimmed.split(/\s+/);
        if (parts.length <= maxsplit) return parts;
        const head = [];
        let rest = trimmed;
        for (let i = 0; i < maxsplit; i++) {
          const m = /^(\S+)\s+([\s\S]*)$/.exec(rest);
          if (!m) break;
          head.push(m[1]);
          rest = m[2];
        }
        head.push(rest);
        return head;
      }
      const d = String(sep);
      if (maxsplit === undefined || maxsplit < 0) return t.split(d);
      const out = [];
      let rem = t;
      for (let i = 0; i < maxsplit; i++) {
        const idx = rem.indexOf(d);
        if (idx === -1) break;
        out.push(rem.slice(0, idx));
        rem = rem.slice(idx + d.length);
      }
      out.push(rem);
      return out;
    },
    splitlines(s) {
      const t = String(s ?? '');
      return t === '' ? [] : t.replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n');
    },
    join(sep, iterable) {
      return toIter(iterable).map((x) => (x == null ? '' : String(x))).join(String(sep ?? ''));
    },
    replace(s, oldStr, newStr, count) {
      const t = String(s ?? '');
      const o = String(oldStr);
      const n = String(newStr);
      if (count === undefined || count < 0) return t.split(o).join(n);
      let rem = t;
      let out = '';
      for (let i = 0; i < count; i++) {
        const idx = rem.indexOf(o);
        if (idx === -1) break;
        out += rem.slice(0, idx) + n;
        rem = rem.slice(idx + o.length);
      }
      return out + rem;
    },
    find(s, sub) {
      return String(s ?? '').indexOf(String(sub));
    },
    count(target, sub) {
      if (typeof target === 'string') {
        const needle = String(sub);
        if (needle === '') return target.length + 1;
        return target.split(needle).length - 1;
      }
      if (Array.isArray(target)) return target.filter((x) => py.eq(x, sub)).length;
      return 0;
    },
    isdigit(s) {
      return /^\d+$/.test(String(s ?? ''));
    },
    isalpha(s) {
      return /^[A-Za-z]+$/.test(String(s ?? ''));
    },
    isalnum(s) {
      return /^[A-Za-z0-9]+$/.test(String(s ?? ''));
    },
    isspace(s) {
      return /^\s+$/.test(String(s ?? ''));
    },
    zfill(s, width) {
      const t = String(s ?? '');
      if (t.length >= width) return t;
      if (t[0] === '-' || t[0] === '+') return t[0] + '0'.repeat(width - t.length) + t.slice(1);
      return '0'.repeat(width - t.length) + t;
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
      if (isDict(d) && hasOwn(d, pykey(key))) return d[pykey(key)];
      return fallback === undefined ? null : fallback;
    },
    keys(d) {
      return isDict(d) ? dkeys(d) : [];
    },
    values(d) {
      return isDict(d) ? dkeys(d).map((k) => d[k]) : [];
    },
    items(d) {
      return isDict(d) ? dkeys(d).map((k) => [k, d[k]]) : [];
    },
    update(d, other) {
      if (!isDict(d)) return null;
      if (isDict(other)) {
        for (const k of dkeys(other)) dset(d, k, other[k]);
      } else if (Array.isArray(other)) {
        for (const pair of other) if (Array.isArray(pair) && pair.length >= 2) dset(d, pykey(pair[0]), pair[1]);
      }
      return null;
    },
    setdefault(d, key, fallback) {
      if (!isDict(d)) return null;
      const k = pykey(key);
      if (!hasOwn(d, k)) dset(d, k, fallback === undefined ? null : fallback);
      return d[k];
    },
    pop(obj, key, fallback) {
      if (Array.isArray(obj)) {
        if (key === undefined) return obj.pop();
        const i = key < 0 ? obj.length + key : key;
        return obj.splice(i, 1)[0];
      }
      if (isDict(obj)) {
        const k = pykey(key);
        if (hasOwn(obj, k)) {
          const v = obj[k];
          ddel(obj, k);
          return v;
        }
        return fallback === undefined ? null : fallback;
      }
      return null;
    },
    append(arr, item) {
      if (Array.isArray(arr)) arr.push(item);
      return null;
    },
    extend(arr, items) {
      if (Array.isArray(arr)) arr.push(...toIter(items));
      return null;
    },
    insert(arr, idx, item) {
      if (Array.isArray(arr)) {
        const i = idx < 0 ? Math.max(0, arr.length + idx) : Math.min(arr.length, idx);
        arr.splice(i, 0, item);
      }
      return null;
    },
    remove(arr, item) {
      if (Array.isArray(arr)) {
        const idx = arr.findIndex((x) => py.eq(x, item));
        if (idx >= 0) arr.splice(idx, 1);
      }
      return null;
    },
    clear(obj) {
      if (Array.isArray(obj)) obj.length = 0;
      else if (isDict(obj)) {
        for (const k of Object.keys(obj)) ddel(obj, k);
      }
      return null;
    },
    copy(obj) {
      if (Array.isArray(obj)) return obj.slice();
      if (isDict(obj)) return dcopy(obj);
      return obj;
    },
    index(obj, needle) {
      if (typeof obj === 'string') return obj.indexOf(String(needle));
      if (Array.isArray(obj)) return obj.findIndex((x) => py.eq(x, needle));
      return -1;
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
