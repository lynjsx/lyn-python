'use strict';

// Enough of a browser to test page navigation in Node: whole documents (head and body), events that bubble
// to the document, history and location, scrolling, focus, and a fetch() answered from pages rendered by PHP.

const { parseHtml, FakeElement, FakeText, FakeComment, FakeFragment, FakeNode } = require('./fake-dom.js');

// Events bubble from the target up to the document, like the real DOM.
FakeElement.prototype.dispatchEvent = function dispatchEvent(ev) {
  ev.target = ev.target || this;
  if (!ev.preventDefault) {
    ev.defaultPrevented = false;
    ev.preventDefault = () => { ev.defaultPrevented = true; };
  }
  if (ev.button === undefined) ev.button = 0;
  for (let node = this; node; node = node.parentNode) {
    ev.currentTarget = node;
    const listeners = node.listeners ? node.listeners.get(ev.type) || [] : [];
    for (const fn of [...listeners]) fn(ev);
  }
  return !ev.defaultPrevented;
};
FakeElement.prototype.focus = function focus() { global.document.activeElement = this; };
// Scrolling an element into view: recorded in global.scrolls, with the scrollTo() calls
FakeElement.prototype.scrollIntoView = function scrollIntoView() { global.scrolls.push(this); };

const VOID = new Set(['area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'source', 'track', 'wbr']);
const escText = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const escAttr = (s) => s.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;');

function serialize(node) {
  if (node.nodeType === 3) {
    const parent = node.parentNode && node.parentNode.tagName;
    return parent === 'SCRIPT' || parent === 'STYLE' ? node.nodeValue : escText(node.nodeValue);
  }
  if (node.nodeType === 8) return '<!--' + node.nodeValue + '-->';
  if (node.nodeType === 11) return node.childNodes.map(serialize).join('');
  const tag = node.tagName.toLowerCase();
  let out = '<' + tag;
  for (const [k, v] of node.attrs) out += v === '' ? ' ' + k : ' ' + k + '="' + escAttr(v) + '"';
  out += '>';
  if (VOID.has(tag)) return out;
  return out + node.childNodes.map(serialize).join('') + '</' + tag + '>';
}

Object.defineProperty(FakeElement.prototype, 'outerHTML', { get() { return serialize(this); } });
Object.defineProperty(FakeElement.prototype, 'children', { get() { return this.childNodes.filter((c) => c.nodeType === 1); } });
Object.defineProperty(FakeElement.prototype, 'attributes', { get() { return [...this.attrs].map(([name, value]) => ({ name, value })); } });
FakeElement.prototype.cloneNode = function cloneNode(deep) {
  const el = new FakeElement(this.tagName, this.namespaceURI);
  for (const [k, v] of this.attrs) el.setAttribute(k, v);
  if (deep) {
    for (const c of this.childNodes) {
      el.appendChild(c.nodeType === 1 ? c.cloneNode(true) : c.nodeType === 3 ? new FakeText(c.nodeValue) : new FakeComment(c.nodeValue));
    }
  }
  return el;
};
Object.defineProperty(FakeElement.prototype, 'textContent', {
  get() { return Object.getOwnPropertyDescriptor(FakeNode.prototype, 'textContent').get.call(this); },
  set(v) { this.childNodes = []; this.appendChild(new FakeText(String(v))); },
});

class FakeDocument {
  constructor(html) {
    const root = new FakeElement('#root');
    parseHtml(html, root);
    this.documentElement = root.querySelector('html') || root;
    this.documentElement.parentNode = this;
    this.readyState = 'complete';
    this.listeners = new Map();
    this.activeElement = null;
    const own = (node) => { node.ownerDocument = this; node.childNodes.forEach(own); };
    own(this.documentElement);
  }
  get head() { return this.documentElement.querySelector('head'); }
  get body() { return this.documentElement.querySelector('body'); }
  get title() { const t = this.documentElement.querySelector('title'); return t ? t.textContent : ''; }
  set title(v) { const t = this.documentElement.querySelector('title'); if (t) t.textContent = v; }
  get childNodes() { return [this.documentElement]; }
  querySelectorAll(sel) { return [this.documentElement, ...this.documentElement.querySelectorAll(sel)].filter((n) => n.matches(sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  getElementById(id) { return this.querySelector('[id="' + id + '"]'); }
  createElement(t) { const el = new FakeElement(t); el.ownerDocument = this; return el; }
  createElementNS(ns, t) { const el = new FakeElement(t, ns); el.ownerDocument = this; return el; }
  createTextNode(v) { return new FakeText(String(v)); }
  createComment(v) { return new FakeComment(String(v)); }
  createDocumentFragment() { return new FakeFragment(); }
  createTreeWalker(root) {
    const comments = [];
    const walk = (n) => n.childNodes.forEach((c) => { if (c.nodeType === 8) comments.push(c); if (c.nodeType === 1 || c.nodeType === 11) walk(c); });
    walk(root);
    let idx = 0;
    return { nextNode: () => (idx < comments.length ? comments[idx++] : null) };
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  removeEventListener(type, fn) {
    const list = this.listeners.get(type);
    if (!list) return;
    const idx = list.indexOf(fn);
    if (idx >= 0) list.splice(idx, 1);
  }
  dispatchEvent(ev) {
    ev.target = ev.target || this;
    for (const fn of [...(this.listeners.get(ev.type) || [])]) fn(ev);
    return !ev.defaultPrevented;
  }
}

/**
 * Installs a browser showing `pages[startUrl]`. `pages` maps a path (with query) to
 * { status, headers: {name: value}, body } as PHP rendered it (or to a list of them, answered in turn); 3xx responses
 * are followed.
 */
function installBrowser(pages, startUrl, origin) {
  origin = origin || 'https://app.test';
  const errors = [];
  const fullLoads = [];
  const fetches = [];
  const windowListeners = new Map();
  const entries = [{ url: origin + startUrl, state: null }];
  let index = 0;

  global.window = global;
  global.Node = FakeNode;
  global.NodeFilter = { SHOW_COMMENT: 128 };
  global.CSS = { escape: (s) => s };
  global.CustomEvent = class CustomEvent {
    constructor(type, init) {
      this.type = type;
      this.detail = init && init.detail;
      this.cancelable = !!(init && init.cancelable);
      this.defaultPrevented = false;
    }
    preventDefault() { if (this.cancelable) this.defaultPrevented = true; }
  };
  global.addEventListener = (type, fn) => {
    if (!windowListeners.has(type)) windowListeners.set(type, []);
    windowListeners.get(type).push(fn);
  };
  global.removeEventListener = (type, fn) => {
    const list = windowListeners.get(type) || [];
    if (list.indexOf(fn) >= 0) list.splice(list.indexOf(fn), 1);
  };
  global.dispatchEvent = (ev) => { for (const fn of windowListeners.get(ev.type) || []) fn(ev); return true; };
  global.addEventListener('lyn:error', (ev) => errors.push(ev.detail));

  const loc = () => new URL(entries[index].url);
  global.location = {
    get href() { return loc().href; },
    get origin() { return loc().origin; },
    get pathname() { return loc().pathname; },
    get search() { return loc().search; },
    get hash() { return loc().hash; },
    assign(url) { fullLoads.push(new URL(url, loc().href).href); },
    replace(url) { fullLoads.push(new URL(url, loc().href).href); },
    reload() { fullLoads.push(loc().href); },
  };
  global.history = {
    scrollRestoration: 'auto',
    get state() { return entries[index].state; },
    get length() { return entries.length; },
    pushState(state, _title, url) {
      entries.splice(index + 1);
      entries.push({ url: new URL(url, loc().href).href, state });
      index = entries.length - 1;
    },
    replaceState(state, _title, url) {
      entries[index] = { url: url ? new URL(url, loc().href).href : entries[index].url, state };
    },
    back() {
      if (index === 0) return;
      index--;
      global.dispatchEvent({ type: 'popstate', state: entries[index].state });
    },
  };
  global.scrollX = 0;
  global.scrollY = 0;
  global.scrolls = [];
  global.scrollTo = (x, y) => { global.scrollX = x; global.scrollY = y; global.scrolls.push([x, y]); };

  global.fetch = async (url, opts) => {
    let target = new URL(url, loc().href);
    fetches.push({ url: target.pathname + target.search, headers: (opts && opts.headers) || {} });
    for (let hops = 0; hops < 5; hops++) {
      // (a list: the answers to give in turn, the last one again once the others are given)
      const listed = pages[target.pathname + target.search];
      const page = Array.isArray(listed) ? (listed.length > 1 ? listed.shift() : listed[0]) : listed;
      if (!page) throw new Error('fake-browser: no page rendered for ' + target.pathname + target.search);
      if (page.status >= 300 && page.status < 400 && page.headers.Location) {
        target = new URL(page.headers.Location, target.href);
        continue;
      }
      const headers = Object.fromEntries(Object.entries(page.headers).map(([k, v]) => [k.toLowerCase(), v]));
      await new Promise((r) => setTimeout(r, 1));
      return {
        ok: page.status < 300,
        status: page.status,
        url: target.href.replace(/#.*$/, ''), // a response's URL has no #fragment
        headers: { get: (k) => headers[k.toLowerCase()] || null },
        text: async () => page.body,
        json: async () => JSON.parse(page.body),
      };
    }
    throw new Error('fake-browser: too many redirects');
  };

  const first = pages[startUrl];
  const doc = new FakeDocument(first.body);
  global.document = doc;

  const uncaught = [];
  const runComponents = (d) => {
    // Each component script in order, as a browser runs them: each on its own, so one that throws (an uncaught
    // error, kept in uncaught) doesn't stop the others
    for (const s of d.querySelectorAll('script[data-lyn-components]')) {
      try {
        (0, eval)(s.textContent);
      } catch (err) {
        uncaught.push(err);
      }
    }
  };
  return {
    document: doc,
    errors,
    uncaught,
    fullLoads,
    fetches,
    history: global.history,
    $: (sel) => global.document.querySelector(sel),
    $$: (sel) => global.document.querySelectorAll(sel),
    // Runs the page's runtime scripts (the core, then nav and hmr: /_lyn/assets/nav.js, or ?part=nav) from the
    // folder runtimePath is in
    start(runtimePath) {
      const dir = require('path').dirname(runtimePath);
      const tags = doc.querySelectorAll('script[data-lyn-runtime]');
      if (tags.length === 0) require(runtimePath);
      for (const tag of tags) {
        const src = tag.getAttribute('src') || '';
        const part = /[?&]part=([a-z]+)/.exec(src) || /\/([a-z]+)\.js(?:[?#]|$)/.exec(src);
        require(dir + '/' + (part ? part[1] : 'lyn') + '.js');
      }
      global.__lyn.parseHtml = (html) => new FakeDocument(html);
      global.__lyn.evalScript = (code) => (0, eval)(code);
      runComponents(doc);
    },
  };
}

function settle(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms || 5));
}

module.exports = { installBrowser, FakeDocument, settle, serialize };
