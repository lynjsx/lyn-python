/*
 * Lyn browser runtime: the core every page with islands loads, one file that stays the same across pages and apps.
 *
 *  - __pe.php.*             PHP semantics compiled browser code relies on (PHP functions come with each page)
 *  - __pe.fn.*              file functions compiled to JS for markup
 *  - window.__lyn           island registry and hydration; the modules below add to it
 *
 * Modules plug in with __lyn.extend(name, factory); a page brings only those it uses (Lyn\Runtime\BrowserRuntime):
 *  - blocks, context, server  with the components that use them: markup built in the browser (__pe.h, lists),
 *                             context(), server function calls
 *  - nav, hmr                 as files of their own: navigation for 'spa' pages, hot reloading in development
 *
 * Errors in event handlers and bindings are reported with console.error and a "lyn:error" event on
 * window ({ detail: { error, component, where } }); they never stop the rest of the page from working.
 */
(function (global) {
  'use strict';

  const BOOL_ATTRS = new Set([
    'disabled', 'checked', 'selected', 'readonly', 'required',
    'multiple', 'hidden', 'open', 'autofocus', 'novalidate'
  ]);
  // As Lyn\Runtime\Html: attributes holding a URL (see safeUrl), and those whose values are "true" and "false"
  const URL_ATTRS = new Set([
    'href', 'xlink:href', 'src', 'action', 'formaction', 'poster', 'cite', 'data', 'codebase',
    'background', 'ping', 'srcset', 'longdesc', 'manifest', 'dynsrc', 'lowsrc'
  ]);
  // Where a data:image/* URL may go (an image can't run script), and the attributes holding a list of URLs
  const IMAGE_URL_ATTRS = new Set(['src', 'poster', 'srcset']);
  const URL_LIST_ATTRS = new Set(['srcset', 'ping']);
  // Attributes parsed as a whole HTML document (as lyn.runtime.raw_html.HTML_ATTRS): never set from data.
  const HTML_ATTRS = new Set(['srcdoc']);
  const SAFE_SCHEMES = new Set(['http', 'https', 'mailto', 'tel', 'sms', 'blob']);
  const STRING_BOOLEANS = new Set(['draggable', 'spellcheck', 'contenteditable']);

  const registry = new Map();
  // Modules added with lyn.extend(), by name
  const modules = Object.create(null);

  // ---------------------------------------------------------------------------------------------
  // Error reporting

  function report(error, component, where) {
    if (typeof console !== 'undefined' && console.error) {
      console.error('[Lyn] ' + (component ? '<' + component + '> ' : '') + where + ' failed:', error);
    }
    try {
      if (typeof global.dispatchEvent === 'function' && typeof global.CustomEvent === 'function') {
        global.dispatchEvent(new global.CustomEvent('lyn:error', { detail: { error, component, where } }));
      }
    } catch (_) { /* reporting must never throw */ }
  }

  function runHandler(fn, args, component, where) {
    try {
      const result = fn.apply(null, args);
      if (result && typeof result.then === 'function') {
        result.then(null, (err) => report(err, component, where));
      }
      return result;
    } catch (err) {
      report(err, component, where);
      return undefined;
    }
  }

  // ---------------------------------------------------------------------------------------------
  // onMount: runs once when an element appears; a function it returns runs when the element goes away

  const mounted = new Set();

  function mount(el, fn, key) {
    const k = key || 'mount';
    const seen = el.__lynMounted || (el.__lynMounted = new Set());
    if (seen.has(k)) return;
    seen.add(k);
    const keep = (cleanup) => {
      if (typeof cleanup !== 'function') return;
      (el.__lynCleanups || (el.__lynCleanups = [])).push(cleanup);
      mounted.add(el);
    };
    const result = fn(el);
    if (result && typeof result.then === 'function') result.then(keep, () => {}); else keep(result);
  }

  /** Runs the cleanups of root and the elements inside it (removed by a re-render or a page swap). */
  function unmount(root) {
    if (mounted.size === 0) return;
    for (const el of Array.from(mounted)) {
      let n = el;
      while (n && n !== root) n = n.parentNode;
      if (!n) continue;
      mounted.delete(el);
      const cleanups = el.__lynCleanups;
      el.__lynCleanups = null;
      for (const cleanup of cleanups) {
        try {
          cleanup();
        } catch (err) {
          report(err, null, 'onMount cleanup');
        }
      }
    }
  }

  // ---------------------------------------------------------------------------------------------
  // Attributes

  /**
   * url, or about:blank when its scheme could run script on the page (javascript:) or open a page of its own
   * (data:text/html): as Lyn\Runtime\Html::safeUrl(), which says what is kept.
   */
  function safeUrl(url, allowImageData = true) {
    const bare = url.replace(/^[\x00-\x20]+/, '').replace(/[\t\n\r]/g, '');
    const m = /^([a-z][a-z0-9+.-]*):/i.exec(bare);
    if (!m) return url;
    const scheme = m[1].toLowerCase();
    return SAFE_SCHEMES.has(scheme) || (allowImageData && scheme === 'data' && /^data:image\//i.test(bare)) ? url : 'about:blank';
  }

  /**
   * An URL attribute's value made safe (as lyn.runtime.raw_html.RawHtml.safe_url_attr): data:image/* only on
   * src, poster and srcset, and every URL of srcset / ping checked; one unsafe URL makes the value about:blank.
   */
  function safeUrlAttr(lower, value) {
    const allowImage = IMAGE_URL_ATTRS.has(lower);
    if (URL_LIST_ATTRS.has(lower)) {
      for (const cand of value.split(',')) {
        const fields = cand.split(/\s+/).filter((f) => f !== '');
        const urls = lower === 'ping' ? fields : fields.slice(0, 1);
        if (urls.some((u) => safeUrl(u, allowImage) !== u)) return 'about:blank';
      }
      return value;
    }
    return safeUrl(value, allowImage);
  }

  /** A ; { or } in a style value stays part of it (as Lyn\Runtime\Html::cssEscape()). */
  function cssEscape(css) {
    return css.replace(/\\[\s\S]?|[;{}]/g, (m) => (m.length === 2 ? m : '\\' + m));
  }

  /** class={['a', 'b' => $on]} and any other attribute given an array: the values, and the keys whose value is truthy. */
  function tokenList(val) {
    if (Array.isArray(val)) return val.filter((v) => php.bool(v)).map(php.strval).join(' ');
    return Object.entries(val).filter(([, v]) => php.bool(v)).map(([k, v]) => (/^\d+$/.test(k) ? php.strval(v) : k)).join(' ');
  }

  // Renders as Lyn\Runtime\Html::attribute() does on the server: what one says about a value, the other does too
  function applyAttr(el, name, val) {
    const attrName = name === 'className' ? 'class' : (name === 'htmlFor' ? 'for' : name);
    const lower = attrName.toLowerCase();

    // html={...}: trusted HTML as the element's content. data-pe-html marks it, so that island markers inside it
    // are never taken for the page's own (see hydrateIsland)
    if (attrName === 'html') {
      const next = val === null || val === undefined || val === false ? '' : php.strval(val);
      if (el.__lynHtml !== next) {
        el.setAttribute('data-pe-html', '');
        el.innerHTML = next;
        el.__lynHtml = next;
      }
      return;
    }

    if (attrName === 'value' && 'value' in el) {
      const next = val === null || val === undefined || val === false ? '' : php.strval(val);
      if (el.value !== next) {
        el.value = next;
      }
      return;
    }

    if (attrName === 'checked' && 'checked' in el) {
      el.checked = php.bool(val);
      return;
    }

    if (BOOL_ATTRS.has(lower)) {
      const boolVal = php.bool(val);
      if (lower in el) {
        el[lower] = boolVal;
      }
      if (boolVal) {
        el.setAttribute(attrName, '');
      } else {
        el.removeAttribute(attrName);
      }
      return;
    }

    if (typeof val === 'boolean' && (STRING_BOOLEANS.has(lower) || lower.startsWith('aria-'))) {
      el.setAttribute(attrName, val ? 'true' : 'false');
      return;
    }

    if (attrName === 'style') {
      if (val && typeof val === 'object') {
        el.setAttribute('style', Object.entries(val)
          .filter(([, v]) => v !== null && v !== undefined && v !== false)
          .map(([k, v]) => cssEscape(k) + ':' + cssEscape(php.strval(v))).join(';'));
      } else if (val === null || val === undefined || val === false) {
        el.removeAttribute('style');
      } else {
        el.setAttribute('style', php.strval(val));
      }
      return;
    }

    if (attrName === 'class') {
      let cls;
      if (val && typeof val === 'object') {
        cls = tokenList(val);
      } else {
        cls = val === null || val === undefined || val === false ? '' : php.strval(val);
      }
      if (cls === '') {
        el.removeAttribute('class');
      } else if (typeof el.className === 'string') {
        el.className = cls;
      } else {
        el.setAttribute('class', cls);
      }
      return;
    }

    if (HTML_ATTRS.has(lower)) {
      report(new Error(attrName + '= is HTML and is never set from browser data'), null, 'attribute');
      return;
    }

    if (val === null || val === undefined || val === false) {
      el.removeAttribute(attrName);
    } else if (val === true) {
      el.setAttribute(attrName, '');
    } else {
      const str = isArrayLike(val) ? tokenList(val) : php.strval(val);
      el.setAttribute(attrName, URL_ATTRS.has(lower) ? safeUrlAttr(lower, str) : str);
    }
  }

  // ---------------------------------------------------------------------------------------------
  // Reactive Page::* helpers (title, head, redirect)

  function escCss(v) {
    return global.CSS && CSS.escape ? CSS.escape(v) : v;
  }

  function headKey(el) {
    const tag = el.tagName.toLowerCase();
    if (tag === 'meta') {
      const name = el.getAttribute('name');
      if (name) return 'meta[name="' + escCss(name) + '"]';
      const prop = el.getAttribute('property');
      if (prop) return 'meta[property="' + escCss(prop) + '"]';
    }
    if (tag === 'link') {
      const rel = (el.getAttribute('rel') || '').toLowerCase();
      if (rel === 'canonical' || rel === 'icon' || rel === 'shortcut icon') {
        return 'link[rel="' + rel + '"]';
      }
    }
    return null;
  }

  function syncHeadEl(dst, src) {
    const keep = new Set();
    for (const attr of Array.from(src.attributes)) {
      keep.add(attr.name);
      dst.setAttribute(attr.name, attr.value);
    }
    for (const attr of Array.from(dst.attributes)) {
      if (!keep.has(attr.name)) dst.removeAttribute(attr.name);
    }
  }

  function parseHead(str) {
    if (str === '') return [];
    const parsed = lyn.parseHtml('<!doctype html><html><head>' + str + '</head><body></body></html>');
    return parsed && parsed.head ? Array.from(parsed.head.children) : [];
  }

  function headStr(html) {
    return html === null || html === undefined || html === false ? '' : php.strval(html).trim();
  }

  function applyHead(html, slot) {
    const head = document.head;
    if (!head) return;
    const str = headStr(html);
    if (slot && slot.html === str) return;
    const prev = slot ? slot.nodes : [];
    const next = [];
    for (const item of parseHead(str)) {
      const key = headKey(item);
      const existing = key ? head.querySelector(key) : null;
      if (existing) {
        syncHeadEl(existing, item);
        next.push(existing);
      } else {
        const clone = item.cloneNode(true);
        head.appendChild(clone);
        next.push(clone);
      }
    }
    if (slot) {
      for (const old of prev) {
        if (next.indexOf(old) < 0 && old.parentNode === head) head.removeChild(old);
      }
      slot.nodes = next;
      slot.html = str;
    }
  }

  function seedHead(html, slot) {
    const head = document.head;
    if (!head) return;
    const str = headStr(html);
    slot.html = str;
    for (const item of parseHead(str)) {
      const key = headKey(item);
      const existing = key
        ? head.querySelector(key)
        : Array.from(head.children).find((c) => c.outerHTML === item.outerHTML);
      if (existing) slot.nodes.push(existing);
    }
  }

  // ---------------------------------------------------------------------------------------------
  // PHP semantics

  // A PHP array is a JS object or array, whose own keys are its keys. Everything else an object answers to is
  // JavaScript's, not the array's: __proto__, constructor, toString and the rest of Object.prototype. Reading one
  // of those as a key, and writing into what came back, would change every object on the page (prototype
  // pollution: $a[$k1][$k2] = $v with $k1 '__proto__' from data), so keys are read and written as own keys only.
  const hasOwn = (o, k) => Object.prototype.hasOwnProperty.call(o, k);

  /** obj[key] = value for a PHP array: '__proto__' is a key like any other, as JSON.parse makes it. */
  function setKey(obj, key, value) {
    if (key === '__proto__') Object.defineProperty(obj, key, { value, writable: true, enumerable: true, configurable: true });
    else obj[key] = value;
  }

  function isPlainObject(v) {
    if (v === null || typeof v !== 'object' || Array.isArray(v)) return false;
    if (v.constructor === Object) return true;
    const proto = Object.getPrototypeOf(v);
    return proto === Object.prototype || proto === null;
  }

  function isArrayLike(v) {
    return Array.isArray(v) || isPlainObject(v);
  }

  function typeName(v) {
    if (v === null || v === undefined) return 'null';
    if (typeof v === 'boolean') return 'bool';
    if (typeof v === 'number') return Number.isInteger(v) ? 'int' : 'float';
    if (typeof v === 'string') return 'string';
    if (isArrayLike(v)) return 'array';
    return typeof v;
  }

  const NUMERIC_RE = /^[ \t\n\r\v\f]*[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?[ \t\n\r\v\f]*$/;
  const LEADING_NUMERIC_RE = /^[ \t\n\r\v\f]*[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?/;

  function isNumericString(s) {
    return typeof s === 'string' && NUMERIC_RE.test(s);
  }

  function keysOf(v) {
    if (Array.isArray(v)) {
      const keys = [];
      v.forEach((_, i) => keys.push(i));
      return keys;
    }
    return Object.keys(v).map((k) => (/^(0|-?[1-9]\d*)$/.test(k) ? Number(k) : k));
  }

  function valuesOf(v) {
    if (v === null || v === undefined) return [];
    const r = raw(v);
    if (Array.isArray(r)) {
      return r.length === Object.keys(r).length ? r.slice() : Object.values(r);
    }
    if (isPlainObject(r)) return Object.values(r);
    return [];
  }

  function entriesOf(v) {
    if (v === null || v === undefined) return [];
    const r = raw(v);
    if (Array.isArray(r)) {
      const out = new Array(r.length);
      for (let i = 0; i < r.length; i++) out[i] = [i, r[i]];
      return out;
    }
    if (isPlainObject(r)) {
      return Object.keys(r).map((k) => [/^(0|-?[1-9]\d*)$/.test(k) ? Number(k) : k, r[k]]);
    }
    return [];
  }

  function fromEntries(entries, preserveKeys) {
    if (!preserveKeys) return entries.map(([, v]) => v);
    const isList = entries.every(([k], i) => k === i);
    if (isList) return entries.map(([, v]) => v);
    const out = {};
    for (const [k, v] of entries) setKey(out, k, v);
    return out;
  }

  function formatFloat(v) {
    if (Number.isNaN(v)) return 'NAN';
    if (v === Infinity) return 'INF';
    if (v === -Infinity) return '-INF';
    // A whole number is written as an int: JSON gives the browser the same number for PHP's 2 and 2.0
    if (Number.isInteger(v) && Math.abs(v) < 1e21) return String(v);
    // Other numbers as PHP writes a float (its precision setting, 14): 14 significant digits, so 0.1 + 0.2 is
    // "0.3", in exponent form below 0.0001 and from 1e14 on ("1.5E-7")
    const [mant, e] = v.toExponential(13).split('e');
    const exp = Number(e);
    if (exp >= -4 && exp < 14) return String(Number(mant + 'e' + exp));
    const digits = mant.replace(/\.?0+$/, '');
    return (digits.includes('.') ? digits : digits + '.0') + 'E' + (exp < 0 ? '-' : '+') + Math.abs(exp);
  }

  function utf8Length(s) {
    let n = 0;
    for (const ch of s) {
      const c = ch.codePointAt(0);
      n += c < 0x80 ? 1 : c < 0x800 ? 2 : c < 0x10000 ? 3 : 4;
    }
    return n;
  }

  function toNumber(v, op) {
    if (typeof v === 'number') return v;
    if (v === null || v === undefined || v === false) return 0;
    if (v === true) return 1;
    if (typeof v === 'string') {
      if (NUMERIC_RE.test(v)) return Number(v.trim());
      const m = v.match(LEADING_NUMERIC_RE);
      if (m) return Number(m[0].trim());
      throw new TypeError('Unsupported operand types: non-numeric string "' + v + '"' + (op ? ' ' + op + ' number' : ''));
    }
    throw new TypeError('Unsupported operand types: ' + typeName(v) + (op ? ' ' + op + ' number' : ''));
  }

  const php = {
    // --- conversion and comparison (used by compiled operators)
    bool(v) {
      if (v === null || v === undefined || v === false) return false;
      if (v === true) return true;
      if (typeof v === 'number') return v !== 0;
      if (typeof v === 'string') return v !== '' && v !== '0';
      const r = raw(v);
      if (Array.isArray(r)) return r.length > 0;
      if (isPlainObject(r)) {
        for (const k in r) return true;
        return false;
      }
      return true;
    },
    strval(v) {
      if (typeof v === 'string') return v;
      if (v === null || v === undefined || v === false) return '';
      if (v === true) return '1';
      if (typeof v === 'number') return formatFloat(v);
      if (isArrayLike(v)) return 'Array';
      return String(v);
    },
    intval(v, base) {
      if (typeof v === 'number') return Number.isFinite(v) ? Math.trunc(v) : 0;
      if (typeof v === 'string') {
        const b = base === undefined ? 10 : base;
        let s = v.trim();
        if (b === 10) {
          const m = s.match(LEADING_NUMERIC_RE);
          return m ? Math.trunc(Number(m[0])) : 0;
        }
        // Prefixes as PHP reads them: 0x with base 16, 0b with base 2, and with base 0 those and a leading 0 (octal)
        let radix = b;
        if ((b === 0 || b === 16) && /^[+-]?0x/i.test(s)) { s = s.replace(/0x/i, ''); radix = 16; }
        else if ((b === 0 || b === 2) && /^[+-]?0b/i.test(s)) { s = s.replace(/0b/i, ''); radix = 2; }
        else if (b === 0) radix = /^[+-]?0/.test(s) ? 8 : 10;
        const n = parseInt(s, radix);
        return n || 0; // not NaN or -0
      }
      if (v === true) return 1;
      if (isArrayLike(v)) return php.bool(v) ? 1 : 0;
      return 0;
    },
    floatval(v) {
      if (typeof v === 'number') return v;
      if (typeof v === 'string') {
        const m = v.match(LEADING_NUMERIC_RE);
        return m ? Number(m[0].trim()) : 0;
      }
      return php.intval(v);
    },
    boolval(v) { return php.bool(v); },
    toArray(v) {
      if (v === null || v === undefined) return [];
      if (isArrayLike(v)) return v;
      return [v];
    },
    add(a, b) {
      if (typeof a === 'number' && typeof b === 'number') return a + b;
      if (isArrayLike(a) && isArrayLike(b)) {
        const out = Array.isArray(a) && Array.isArray(b) ? a.slice() : { ...a };
        for (const [k, v] of entriesOf(b)) {
          if (!hasOwn(out, k)) setKey(out, k, v);
        }
        return out;
      }
      return toNumber(a, '+') + toNumber(b, '+');
    },
    eq(a, b) {
      if (a === undefined) a = null;
      if (b === undefined) b = null;
      if (a === b) return true;
      const ta = typeName(a);
      const tb = typeName(b);
      if (ta === 'null' && tb === 'string') return b === '';
      if (tb === 'null' && ta === 'string') return a === '';
      if (ta === 'bool' || tb === 'bool' || ta === 'null' || tb === 'null') return php.bool(a) === php.bool(b);
      const na = ta === 'int' || ta === 'float';
      const nb = tb === 'int' || tb === 'float';
      if (na && nb) return a === b;
      if (na && tb === 'string') return isNumericString(b) ? a === Number(b.trim()) : php.strval(a) === b;
      if (nb && ta === 'string') return isNumericString(a) ? b === Number(a.trim()) : php.strval(b) === a;
      if (ta === 'string' && tb === 'string') {
        return isNumericString(a) && isNumericString(b) ? Number(a.trim()) === Number(b.trim()) : false;
      }
      if (ta === 'array' && tb === 'array') {
        const ea = entriesOf(a);
        const eb = new Map(entriesOf(b).map(([k, v]) => [String(k), v]));
        if (ea.length !== eb.size) return false;
        return ea.every(([k, v]) => eb.has(String(k)) && php.eq(v, eb.get(String(k))));
      }
      return false;
    },
    same(a, b) {
      if (a === b) return true;
      if (a === undefined) a = null;
      if (b === undefined) b = null;
      if (a === b) return true;
      if (typeof a !== 'object' || typeof b !== 'object' || a === null || b === null) return false;
      if (isArrayLike(a) && isArrayLike(b)) {
        const ea = entriesOf(a);
        const eb = entriesOf(b);
        if (ea.length !== eb.length) return false;
        return ea.every(([k, v], i) => String(k) === String(eb[i][0]) && php.same(v, eb[i][1]));
      }
      return false;
    },
    cmp(a, b) {
      if (a === undefined) a = null;
      if (b === undefined) b = null;
      const sign = (x) => (x < 0 ? -1 : x > 0 ? 1 : 0);
      const ta = typeName(a);
      const tb = typeName(b);
      if (ta === 'null' && tb === 'string') return b === '' ? 0 : -1;
      if (tb === 'null' && ta === 'string') return a === '' ? 0 : 1;
      if (ta === 'bool' || tb === 'bool' || ta === 'null' || tb === 'null') return sign(Number(php.bool(a)) - Number(php.bool(b)));
      const na = ta === 'int' || ta === 'float';
      const nb = tb === 'int' || tb === 'float';
      if (na && nb) return sign(a - b);
      if (na && tb === 'string') return isNumericString(b) ? sign(a - Number(b.trim())) : (php.strval(a) < b ? -1 : php.strval(a) > b ? 1 : 0);
      if (nb && ta === 'string') return isNumericString(a) ? sign(Number(a.trim()) - b) : (a < php.strval(b) ? -1 : a > php.strval(b) ? 1 : 0);
      if (ta === 'string' && tb === 'string') {
        if (isNumericString(a) && isNumericString(b)) return sign(Number(a.trim()) - Number(b.trim()));
        return a < b ? -1 : a > b ? 1 : 0;
      }
      if (ta === 'array' && tb === 'array') {
        const ea = entriesOf(a);
        const eb = new Map(entriesOf(b).map(([k, v]) => [String(k), v]));
        if (ea.length !== eb.size) return sign(ea.length - eb.size);
        for (const [k, v] of ea) {
          if (!eb.has(String(k))) return 1;
          const c = php.cmp(v, eb.get(String(k)));
          if (c !== 0) return c;
        }
        return 0;
      }
      if (ta === 'array') return 1;
      if (tb === 'array') return -1;
      return 0;
    },
    elvis(a, fallback) { return php.bool(a) ? a : fallback(); },
    // $a[$k] in browser code: the array's own key only (see hasOwn), so $a['__proto__'] or $a['constructor'] is
    // null as in PHP, not one of JavaScript's objects. opt: inside isset() or ??, where a missing array is null
    at(o, k, opt) {
      if (o === null || o === undefined) return opt ? undefined : o[k]; // o[k] throws, as reading into null did
      if (typeof o !== 'object') return o[k]; // a string's characters
      return hasOwn(o, k) && !(k === 'length' && Array.isArray(o)) ? o[k] : undefined;
    },
    // PHP arrays are values: assigning one copies it, so changing the copy leaves the original alone
    copy(v) {
      if (v === null || typeof v !== 'object') return v;
      v = raw(v); // copy state's own objects, without wrapping each one in a proxy on the way
      if (Array.isArray(v)) {
        const len = v.length;
        const out = new Array(len);
        for (let i = 0; i < len; i++) {
          const x = v[i];
          out[i] = x !== null && typeof x === 'object' ? php.copy(x) : x;
        }
        return out;
      }
      if (isPlainObject(v)) {
        const out = {};
        for (const k of Object.keys(v)) {
          const x = v[k];
          setKey(out, k, x !== null && typeof x === 'object' ? php.copy(x) : x);
        }
        return out;
      }
      return v;
    },
    // $local[] = $value: in place when the array is a list (the compiler uses it only for a function's own variables)
    push(arr, value) {
      if (Array.isArray(arr)) {
        arr.push(value);
        return arr;
      }
      return php.append(arr, value);
    },
    append(arr, value) {
      if (arr === null || arr === undefined) return [value];
      if (Array.isArray(arr)) return arr.concat([value]);
      if (isPlainObject(arr)) {
        const ints = Object.keys(arr).filter((k) => /^(0|-?[1-9]\d*)$/.test(k)).map(Number);
        const next = ints.length ? Math.max(...ints) + 1 : 0;
        return { ...arr, [next]: value };
      }
      throw new TypeError('Cannot use [] on a value of type ' + typeName(arr));
    },
    // $a[k1][k2]... = value on a function's own array (onlyIfNull: ??=). A list takes a key at or below its
    // length; any other key (a string, or one past its end) turns it into a map, as PHP's arrays work. Returns the
    // array, which is a new object when the outermost list became a map.
    put(root, keys, value, onlyIfNull) {
      const set = (obj, i) => {
        if (obj === null || obj === undefined) obj = [];
        if (typeof obj !== 'object') throw new TypeError('Cannot use a scalar value as an array');
        // PHP's keys: true is 1, false is 0, null is ''
        const key = keys[i] === true ? 1 : keys[i] === false ? 0 : (keys[i] === null || keys[i] === undefined ? '' : keys[i]);
        const last = i === keys.length - 1;
        const cur = hasOwn(obj, key) ? obj[key] : undefined;
        if (last && onlyIfNull && cur !== null && cur !== undefined) return obj;
        const v = last ? value : set(cur, i + 1);
        if (Array.isArray(obj)) {
          const k = typeof key === 'number' ? key : (INDEX.test(String(key)) ? Number(key) : -1);
          if (Number.isInteger(k) && k >= 0 && k <= obj.length) {
            obj[k] = v;
            return obj;
          }
          const map = { ...obj };
          setKey(map, key, v);
          return map;
        }
        setKey(obj, key, v);
        return obj;
      };
      return set(root, 0);
    },
    // The array without obj[key]. A list stays a list when its last item goes; otherwise it becomes a map
    // with its other keys, as in PHP ([2, 1] without key 0 is [1 => 1], not [null, 1])
    unset(obj, key) {
      if (obj === null || typeof obj !== 'object') return obj;
      if (Array.isArray(obj)) {
        const k = String(key);
        if (!INDEX.test(k) || Number(k) >= obj.length) return obj;
        if (Number(k) === obj.length - 1) return obj.slice(0, -1);
        const map = {};
        obj.forEach((v, i) => { if (i !== Number(k)) map[i] = v; });
        return map;
      }
      delete obj[key];
      return obj;
    },
    entries: entriesOf,
    values: valuesOf,
    raise(error) { throw error; },
    unhandledMatch(v) {
      const err = new Error('Unhandled match case ' + JSON.stringify(v));
      err.name = 'UnhandledMatchError';
      throw err;
    },
  };

  // PHP functions (strlen, array_map, ...) aren't defined here: each page brings the ones its components call,
  // from runtime/php.js, by calling php.extend() before its components (see Lyn\Runtime\BrowserFunctions).
  // Functions already defined are kept, so pages, hot reloads and navigations can bring them again.
  php.extend = (factory) => {
    const defs = factory({ php, global, entriesOf, fromEntries, isArrayLike, isNumericString, isPlainObject, keysOf, raw, setKey, toNumber, typeName, utf8Length, valuesOf });
    for (const name of Object.keys(defs)) if (!(name in php)) php[name] = defs[name];
  };

  // ---------------------------------------------------------------------------------------------
  // Reactive state

  /** Wraps state so any change, however deeply nested, schedules one re-render. */
  // Every proxy reactive() made: another island's (or a context's) proxy is used as it is, so changes made
  // through it notify its owner
  // (proxy => the raw object it wraps)
  const allProxies = new WeakMap();
  /** The object a state proxy wraps (anything else as it is): read it without the proxy's bookkeeping. */
  const raw = (v) => (v !== null && typeof v === 'object' && allProxies.get(v)) || v;

  // When state objects last changed, so a list can keep the rows whose item didn't (see blocks.js): each change
  // ticks the clock and stamps the object written and the ones it was reached through, and their proxies (markup
  // reads shared state through them), so a list asks once per row (object => tick)
  let clock = 0;
  const stamps = new WeakMap();
  const parentOf = new WeakMap(); // raw object => the raw object it was last read from
  function stamp(obj, proxies) {
    clock++;
    for (let o = obj; o !== undefined && stamps.get(o) !== clock; o = parentOf.get(o)) {
      stamps.set(o, clock);
      const proxy = proxies.get(o); // (each object on the way has one: it was reached through it)
      if (proxy !== undefined) stamps.set(proxy, clock);
    }
  }
  /** The clock's tick, and whether obj (a state object or its proxy) changed after the given tick. */
  const writes = {
    now: () => clock,
    since: (obj, tick) => stamps.get(obj) > tick
  };

  // A PHP array is a list or a map; JSON gives the browser an Array for a list (and for []), so the first
  // non-numeric key turns it into an object, as PHP's $a['name'] = ... on a list would keep both
  const INDEX = /^(0|[1-9][0-9]*)$/;

  /**
   * @param onRoot called with the replacement when target itself turns from a list into an object
   */
  function reactive(target, onChange, onRoot) {
    const proxies = new WeakMap();
    const raws = new WeakMap();
    const parents = new WeakMap(); // raw list => { obj: raw parent, key }
    const wrap = (obj) => {
      if (obj === null || typeof obj !== 'object' || raws.has(obj) || allProxies.has(obj)) return obj;
      if (!Array.isArray(obj) && !isPlainObject(obj)) return obj; // leave DOM nodes, dates and the like alone
      let proxy = proxies.get(obj);
      if (proxy) return proxy;
      proxy = new Proxy(obj, {
        get(t, key) {
          // Only the array's own keys (see hasOwn): never Object.prototype, or a function to reach it through
          if ((key === '__proto__' || key === 'constructor' || key === 'prototype') && !hasOwn(t, key)) return undefined;
          const value = t[key];
          if (value === null || typeof value !== 'object') return value;
          if (Array.isArray(value) && typeof key === 'string') parents.set(value, { obj: t, key });
          parentOf.set(value, t);
          return wrap(value);
        },
        set(t, key, value) {
          const rawValue = typeof value === 'object' && value !== null ? (raws.get(value) || value) : value;
          if (Array.isArray(t) && typeof key === 'string' && key !== 'length' && !INDEX.test(key)) {
            const map = { ...t };
            setKey(map, key, rawValue);
            const parent = parents.get(t);
            if (parent) {
              parent.obj[parent.key] = map;
              stamp(parent.obj, proxies);
              onChange();
              return true;
            }
            if (t === target && onRoot) {
              onRoot(map);
              return true;
            }
          }
          if (hasOwn(t, key) && t[key] === rawValue && key !== 'length') return true;
          setKey(t, key, rawValue);
          stamp(t, proxies);
          onChange();
          return true;
        },
        deleteProperty(t, key) {
          if (!Object.prototype.hasOwnProperty.call(t, key)) return true;
          const ok = Reflect.deleteProperty(t, key);
          stamp(t, proxies);
          onChange();
          return ok;
        }
      });
      proxies.set(obj, proxy);
      raws.set(proxy, obj);
      allProxies.set(proxy, obj);
      return proxy;
    };
    return wrap(target);
  }

  // ---------------------------------------------------------------------------------------------
  // Islands

  /** What a text binding shows, as the server writes it (Html::text): nothing for a bool, an array's values. */
  function textOf(v) {
    if (typeof v === 'boolean') return '';
    return v !== null && typeof v === 'object' && isArrayLike(v) ? valuesOf(v).map(textOf).join('') : php.strval(v);
  }

  /**
   * Whether node is inside html={...} content. Island markers there (data-pe-id, data-pe-e, data-pe-h, comments) came
   * with that HTML, which sanitizers keep, not from Lyn: taken for real ones, they would hydrate a component or attach
   * a handler wherever the HTML's author put them.
   */
  function inHtml(node) {
    const parent = node.parentElement;
    return !!parent && parent.closest('[data-pe-html]') !== null;
  }

  function findStateScript(id) {
    const sel = 'script[type="application/json"][data-pe-state="' + escCss(id) + '"]';
    return document.querySelector(sel);
  }

  function hydrateIsland(rootEl, def, compName) {
    if (rootEl.__peHydrated) {
      return;
    }
    rootEl.__peHydrated = true;

    const id = rootEl.getAttribute('data-pe-id');
    const stateScript = findStateScript(id);
    let initial = { state: {}, props: {} };
    if (stateScript) {
      try {
        initial = JSON.parse(stateScript.textContent);
      } catch (err) {
        report(err, compName, 'reading the server state (the island stays static)');
        return;
      }
    }

    const props = { ...(initial.props || {}) };
    // Results of server functions its markup calls, as the server rendered them (see the server module)
    if (initial.calls) {
      const server = need('server', compName);
      if (server) server.seed(initial.calls);
    }
    let scheduled = false;
    const schedule = () => {
      if (scheduled) return;
      scheduled = true;
      queueMicrotask(() => {
        scheduled = false;
        update();
      });
    };
    const target = { ...(initial.state || {}) };
    const shared = def.context ? need('context', compName) : null;
    if (shared) shared.bind(target, def.context, rootEl, schedule);
    const state = reactive(target, schedule);
    rootEl.__peState = state;
    if (initial.live) {
      const liveMod = need('live', compName);
      if (liveMod) liveMod.bind(state, initial.live, rootEl);
    }
    const callCtrl = def.calls ? (() => {
      const callMod = need('call', compName);
      return callMod ? callMod.bind(state, target, props, def.calls, rootEl, compName) : null;
    })() : null;

    // Elements owned by this island (not by nested islands)
    const elementsById = new Map();
    if (rootEl.hasAttribute('data-pe-e')) {
      elementsById.set(rootEl.getAttribute('data-pe-e'), rootEl);
    }
    rootEl.querySelectorAll('[data-pe-e]').forEach((el) => {
      if (el.closest('[data-pe-id]') === rootEl && !inHtml(el)) {
        elementsById.set(el.getAttribute('data-pe-e'), el);
      }
    });

    const mounts = [];
    for (const ev of def.events || []) {
      const target = elementsById.get(String(ev.el));
      if (!target) continue;
      if (ev.event === 'mount') {
        mounts.push([target, (el) => runHandler(ev.fn, [state, props, el], compName, 'onMount')]);
      } else {
        target.addEventListener(ev.event, (e) => runHandler(ev.fn, [state, props, e], compName, ev.event + ' handler'));
      }
    }

    // Handlers this island passed to child components as props: the children mark the elements they
    // attach to with data-pe-h="<island id>:<handler id>:<event>"
    if (def.handlers) {
      const marked = Array.from(rootEl.querySelectorAll('[data-pe-h]')).filter((el) => !inHtml(el));
      if (rootEl.hasAttribute('data-pe-h')) marked.push(rootEl);
      for (const el of marked) {
        for (const token of el.getAttribute('data-pe-h').split(/\s+/)) {
          const parts = token.split(':');
          if (parts.length !== 3 || parts[0] !== id) continue;
          // The compiler gives def.handlers every handler id this island's markup marks elements with
          const fn = def.handlers[parts[1]];
          el.addEventListener(parts[2], (e) => runHandler(fn, [state, props, e], compName, parts[2] + ' handler'));
        }
      }
    }

    // Comment markers owned by this island
    const textSlots = new Map();
    const blockStarts = new Map();
    const blockSlots = new Map();

    const walker = document.createTreeWalker(rootEl, NodeFilter.SHOW_COMMENT);
    let comment;
    while ((comment = walker.nextNode())) {
      const parentEl = comment.parentElement;
      if (parentEl && (parentEl.closest('[data-pe-id]') !== rootEl || inHtml(comment))) {
        continue;
      }
      const text = comment.nodeValue;
      if (text.startsWith('pe:t:')) {
        const slotId = text.slice(5);
        let next = comment.nextSibling;
        if (!next || next.nodeType !== Node.TEXT_NODE) {
          const tn = document.createTextNode('');
          comment.parentNode.insertBefore(tn, next);
          next = tn;
        }
        textSlots.set(slotId, next);
      } else if (text.startsWith('pe:b:')) {
        blockStarts.set(text.slice(5), comment);
      } else if (text.startsWith('/pe:b:')) {
        const slotId = text.slice(6);
        const start = blockStarts.get(slotId);
        if (start) {
          blockSlots.set(slotId, { start, end: comment });
        }
      }
    }

    function updateTexts() {
      if (!def.texts) return;
      for (const [slotId, fn] of Object.entries(def.texts)) {
        const node = textSlots.get(slotId);
        if (!node) continue;
        try {
          const str = textOf(fn(state, props));
          if (node.nodeValue !== str) {
            node.nodeValue = str;
          }
        } catch (err) {
          report(err, compName, 'updating text binding ' + slotId);
        }
      }
    }

    function updateAttrs() {
      if (!def.attrs) return;
      for (const item of def.attrs) {
        const el = elementsById.get(String(item.el));
        if (!el) continue;
        try {
          applyAttr(el, item.attr, item.fn(state, props));
        } catch (err) {
          report(err, compName, 'updating attribute ' + item.attr);
        }
      }
    }

    const blocks = def.blocks && Object.keys(def.blocks).length > 0 ? need('blocks', compName) : null;
    function updateBlocks() {
      return blocks ? blocks.update(def.blocks, blockSlots, state, props, compName, target) : false;
    }

    const pageSlots = (def.page || []).map(() => ({ nodes: [] }));
    function updatePage() {
      if (!def.page) return;
      for (let i = 0; i < def.page.length; i++) {
        const item = def.page[i];
        const slot = pageSlots[i];
        try {
          const val = item.fn(state, props);
          if (item.kind === 'title') {
            if (val !== null && val !== undefined && val !== false) {
              if (slot.saved === undefined) slot.saved = document.title;
              const next = php.strval(val);
              if (document.title !== next) document.title = next;
            } else if (slot.saved !== undefined) {
              document.title = slot.saved;
              slot.saved = undefined;
            }
          } else if (item.kind === 'head') {
            applyHead(val, slot);
          } else if (item.kind === 'redirect') {
            if (val !== null && val !== undefined && val !== false && val !== '') {
              const dest = php.strval(val);
              if (slot.last !== dest) {
                slot.last = dest;
                lyn.navigate(dest, { replace: true });
              }
            } else {
              slot.last = undefined;
            }
          }
        } catch (err) {
          report(err, compName, 'updating Page::' + item.kind);
        }
      }
    }

    // While it renders, the island is lyn.rendering: a server function its markup calls updates it when its
    // value arrives (see the server module)
    const renderer = { update: schedule, name: compName };
    function rendering(fn) {
      const prev = lyn.rendering;
      lyn.rendering = renderer;
      try {
        return fn();
      } finally {
        lyn.rendering = prev;
      }
    }

    function update() {
      const blocksChanged = rendering(() => {
        updateTexts();
        updatePage();
        updateAttrs();
        return updateBlocks();
      });
      if (blocksChanged) hydrateAll();
    }

    rootEl.__peUpdate = update;

    // Blocks are rendered by the browser on mount so their elements get event handlers
    rendering(updateBlocks);
    if (def.page) {
      for (let i = 0; i < def.page.length; i++) {
        if (def.page[i].kind === 'head') {
          try {
            seedHead(def.page[i].fn(state, props), pageSlots[i]);
          } catch (err) {
            report(err, compName, 'seeding Page::head');
          }
        }
      }
    }
    if (def.nav && typeof document.addEventListener === 'function') {
      const onNav = () => schedule();
      document.addEventListener('lyn:navigated', onNav);
      mounts.push([rootEl, () => () => document.removeEventListener('lyn:navigated', onNav), 'nav']);
    }
    if (callCtrl) {
      mounts.push([rootEl, () => { callCtrl.start(); return callCtrl.stop; }, 'call']);
    }
    for (const [el, fn, key] of mounts) mount(el, fn, key);
  }

  function hydrateAll() {
    const roots = document.querySelectorAll('[data-pe-id]');
    roots.forEach((root) => {
      const compName = root.getAttribute('data-pe-comp');
      if (compName && registry.has(compName) && !inHtml(root)) {
        hydrateIsland(root, registry.get(compName), compName);
      }
    });
  }

  /** A module an island needs; a missing one means the page left out code it uses, so say which. */
  function need(name, compName) {
    if (!modules[name]) report(new Error('the "' + name + '" runtime module is not on the page'), compName, 'hydrating');
    return modules[name] || null;
  }

  /** Runs fn once the document is parsed (now, if it already is). */
  function whenReady(fn) {
    if (typeof document !== 'undefined' && document.readyState === 'loading' && typeof document.addEventListener === 'function') {
      document.addEventListener('DOMContentLoaded', fn);
    } else if (typeof document !== 'undefined') {
      fn();
    }
  }

  // ---------------------------------------------------------------------------------------------
  // Server functions: where calls go (the server module makes them; navigation leaves this URL alone)

  /**
   * href as a URL navigate() may go to, or null (reported): one a link could go to (see safeUrl), or this page's own
   * scheme on its origin. A javascript: URL would run as script on the page, and a handler that calls
   * Page::redirect($next) with ?next= from a link someone sent is how one gets there.
   */
  function pageUrl(href) {
    const here = new URL(global.location.href);
    const url = new URL(href, here.href);
    if (safeUrl(url.href) === url.href || (url.protocol === here.protocol && url.origin === here.origin)) return url;
    report(new Error('a ' + url.protocol + ' URL is not a page to go to'), null, 'navigate()');
    return null;
  }

  function rpcUrl() {
    if (lyn.rpcUrl) return lyn.rpcUrl;
    if (typeof document !== 'undefined' && typeof document.querySelector === 'function') {
      const meta = document.querySelector('meta[name="lyn-rpc"]');
      if (meta && meta.getAttribute('content')) return meta.getAttribute('content');
    }
    return '/_lyn/rpc';
  }

  const lyn = {
    /** Overrides the RPC endpoint (default: <meta name="lyn-rpc">, then /_lyn/rpc). */
    rpcUrl: null,
    // The island whose markup is being rendered: { update, name }
    rendering: null,
    register(name, def) {
      registry.set(name, def);
      if (document.readyState !== 'loading') {
        hydrateAll();
      }
    },
    hydrateAll,
    /** Runs the onMount cleanups of root and the elements inside it, before root leaves the page. */
    unmount,
    /**
     * Adds a module: factory gets the runtime's internals and returns what other modules may use. A module
     * already added is kept, so pages, hot reloads and navigations can bring it again.
     */
    extend(name, factory) {
      if (modules[name]) return;
      modules[name] = factory({ global, lyn, php, modules, report, runHandler, applyAttr, isPlainObject, reactive, raw, writes, hydrateAll, rpcUrl, pageUrl, whenReady, mount, unmount }) || {};
    },
    // Shows another page of the app: a normal page load, done in place by the nav module on 'spa' pages.
    // With { shallow: true } on the same origin, updates the URL via the History API without loading.
    navigate(href, options) {
      const opts = options || {};
      const here = new URL(global.location.href);
      const url = pageUrl(href);
      if (!url) return;
      if (opts.shallow && !opts.reload && url.origin === here.origin && global.history) {
        const state = Object.assign({}, global.history.state || {}, { lyn: true, shallow: true });
        if (opts.replace) global.history.replaceState(state, '', url.href);
        else global.history.pushState(state, '', url.href);
        if (opts.title != null) document.title = String(opts.title);
        if (typeof document.dispatchEvent === 'function' && typeof global.CustomEvent === 'function') {
          document.dispatchEvent(new global.CustomEvent('lyn:navigated', { detail: { url: url.href, status: 200, shallow: true } }));
        }
        return;
      }
      if (opts.replace) global.location.replace(url.href); else global.location.assign(url.href);
    },
    /** Updates or appends <head> elements (used by Page::head() inside event handlers). */
    head(html) {
      applyHead(html, null);
    },
    // 'push' or 'poll' with the hmr module: how this page hears about changes (null when hot reloading is off)
    hmrMode: () => null,
    // How fetched pages are parsed; replaceable for tests
    parseHtml(html) {
      return new DOMParser().parseFromString(html, 'text/html');
    },
    evalScript: null
  };

  global.__lyn = lyn;
  global.__pe = Object.assign(global.__pe || {}, { php, fn: (global.__pe && global.__pe.fn) || {} });

  whenReady(hydrateAll);
})(typeof window !== 'undefined' ? window : globalThis);
