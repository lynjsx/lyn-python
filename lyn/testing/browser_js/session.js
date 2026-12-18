'use strict';

// The Node side of lyn.testing.Browser: shows one page of the app in the fake browser and does what Python asks, one
// JSON line in, one or more out. Each fetch() of the page goes to Python ({ fetch: ... }), which answers it with the app.
//   node session.js <runtime/dist/lyn.js>   then, on stdin: { html, url }, { op, ... }, { answer: id, ... }

const { installBrowser } = require('./fake-browser.js');

const send = (msg) => process.stdout.write(JSON.stringify(msg) + '\n');
// What the page prints must not end up in the protocol
for (const name of ['log', 'info', 'debug', 'warn']) console[name] = (...args) => process.stderr.write(args.map(String).join(' ') + '\n');
const printed = [];
console.error = (...args) => printed.push(args.map((a) => (a && a.message) || String(a)).join(' '));

let browser = null;
let pending = 0;
let nextId = 0;
const waiting = new Map();
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// Until nothing is on its way: no fetch open, and none started in the last turns of the event loop
async function settle() {
  for (let quiet = 0; quiet < 3;) {
    const before = nextId;
    await sleep(2);
    quiet = pending === 0 && nextId === before ? quiet + 1 : 0;
  }
}

function plainHeaders(headers) {
  if (!headers) return {};
  if (typeof headers.forEach === 'function' && !Array.isArray(headers)) {
    const out = {};
    headers.forEach((v, k) => { out[k] = v; });
    return out;
  }
  return Array.isArray(headers) ? Object.fromEntries(headers) : Object.assign({}, headers);
}

function appFetch(url, opts) {
  const target = new URL(String((url && url.url) || url), global.location.href);
  const body = opts && opts.body;
  if (body !== undefined && body !== null && typeof body !== 'string') {
    return Promise.reject(new Error('Browser sends text bodies only (upload with AppTester.post_multipart)'));
  }
  const id = ++nextId;
  pending++;
  send({ fetch: { id, url: target.href, method: (opts && opts.method) || 'GET', headers: plainHeaders(opts && opts.headers), body: body || '' } });
  return new Promise((resolve) => waiting.set(id, resolve)).then((res) => {
    pending--;
    return {
      ok: res.status >= 200 && res.status < 300,
      status: res.status,
      url: res.url,
      redirected: res.url !== target.href,
      headers: { get: (k) => (k.toLowerCase() in res.headers ? res.headers[k.toLowerCase()] : null) },
      text: async () => res.body,
      json: async () => JSON.parse(res.body),
    };
  });
}

// "form input[name=\"x\"]", "#total", ".row button": the fake DOM's simple selectors, plus ids and descendants
function queryAll(selector) {
  const out = [];
  for (const part of splitOutside(selector, ',')) {
    const steps = splitOutside(part.trim(), ' ').filter(Boolean).map((s) => s.replace(/(^|[^\]"=])#([\w-]+)/g, '$1[id="$2"]').replace(/\[([\w-]+)=([^"'\]]+)\]/g, '[$1="$2"]'));
    if (steps.length === 0 || steps.includes('>')) throw new Error('Unsupported selector ' + selector);
    // (a class after an attribute isn't a form the fake DOM reads: put the classes first)
    const simple = steps.map((s) => {
      const attrs = s.match(/\[[^\]]*\]/g) || [];
      return s.replace(/\[[^\]]*\]/g, '') + attrs.join('');
    });
    for (const el of global.document.querySelectorAll(simple[simple.length - 1])) {
      let i = simple.length - 2;
      for (let up = el.parentElement; up && i >= 0; up = up.parentElement) if (up.matches(simple[i])) i--;
      if (i < 0 && !out.includes(el)) out.push(el);
    }
  }
  return out;
}

function splitOutside(text, sep) {
  const parts = [''];
  let depth = 0;
  for (const ch of text) {
    if (ch === '[') depth++;
    if (ch === ']') depth--;
    if (ch === sep && depth === 0) parts.push('');
    else parts[parts.length - 1] += ch;
  }
  return parts;
}

const oneLine = (s) => s.replace(/\s+/g, ' ').trim();

function find(step) {
  let els = queryAll(step.selector || 'button,a,[role="button"],summary,input[type="submit"]');
  if (step.text !== undefined && step.text !== null) {
    const label = (e) => oneLine(e.tagName === 'INPUT' ? e.value : e.textContent);
    const exact = els.filter((e) => label(e) === step.text);
    els = exact.length ? exact : els.filter((e) => label(e).includes(step.text));
  }
  const el = els[step.index || 0];
  if (!el) throw new Error('No element ' + [step.selector, step.text !== undefined && step.text !== null ? JSON.stringify(step.text) : ''].filter(Boolean).join(' with the text ') + ' on ' + global.location.pathname);
  return el;
}

function fire(el, type, extra) {
  const ev = Object.assign({ type, button: 0 }, extra);
  el.dispatchEvent(ev);
  return ev;
}

const named = (form) => queryAllIn(form, ['input', 'select', 'textarea']).filter((e) => e.getAttribute('name') && !e.disabled);
function queryAllIn(root, tags) {
  return root.querySelectorAll(tags.join(','));
}

function valueOf(el) {
  if (el.tagName !== 'SELECT') return el.value;
  if (el.lynPicked !== undefined) return el.lynPicked;
  const options = el.querySelectorAll('option');
  const picked = options.find((o) => o.getAttribute('selected') !== null) || options[0];
  return picked ? (picked.getAttribute('value') ?? picked.textContent) : '';
}

let navigation = null; // a page load the last step caused, for Python to do

function submitForm(form, button) {
  if (fire(form, 'submit', { submitter: button || null }).defaultPrevented) return;
  const fields = named(form).filter((e) => !['checkbox', 'radio'].includes(e.getAttribute('type')) || e.checked)
    .filter((e) => !['submit', 'button', 'file'].includes(e.getAttribute('type')));
  const data = new URLSearchParams(fields.map((e) => [e.getAttribute('name'), e.getAttribute('type') === 'checkbox' ? (e.getAttribute('value') || 'on') : valueOf(e)]));
  if (button && button.getAttribute('name')) data.append(button.getAttribute('name'), button.value);
  const action = new URL(form.getAttribute('action') || global.location.href, global.location.href);
  const method = (form.getAttribute('method') || 'GET').toUpperCase();
  if (method === 'GET') {
    action.search = data.toString();
    navigation = { url: action.href, method };
  } else {
    navigation = { url: action.href, method, body: data.toString() };
  }
}

const STEPS = {
  click(step) {
    const el = find(step);
    if (el.disabled) return;
    const type = el.getAttribute('type');
    if (el.tagName === 'INPUT' && (type === 'checkbox' || type === 'radio')) return STEPS.check(Object.assign({ on: type === 'radio' || !el.checked }, step));
    const ev = fire(el, 'click');
    if (ev.defaultPrevented) return;
    const link = el.closest('a');
    if (link && link.getAttribute('href') !== null && !link.getAttribute('href').startsWith('#')) {
      navigation = { url: new URL(link.getAttribute('href'), global.location.href).href, method: 'GET' };
      return;
    }
    const button = el.closest('button,input');
    const kind = button && (button.getAttribute('type') || (button.tagName === 'BUTTON' ? 'submit' : ''));
    const form = kind === 'submit' && button.closest('form');
    if (form) submitForm(form, button);
  },
  fill(step) {
    const el = find(step);
    if (el.focus) el.focus();
    el.value = step.value;
    fire(el, 'input');
    fire(el, 'change');
  },
  select(step) {
    const el = find(step);
    const options = el.querySelectorAll('option');
    const hit = options.find((o) => (o.getAttribute('value') ?? oneLine(o.textContent)) === step.value) || options.find((o) => oneLine(o.textContent) === step.value);
    if (!hit) throw new Error('No option ' + JSON.stringify(step.value) + ' in ' + step.selector);
    el.lynPicked = el.value = hit.getAttribute('value') ?? oneLine(hit.textContent);
    fire(el, 'input');
    fire(el, 'change');
  },
  check(step) {
    const el = find(step);
    if (el.checked === step.on) return;
    el.checked = step.on;
    fire(el, 'click');
    fire(el, 'input');
    fire(el, 'change');
  },
  submit(step) { submitForm(find(step), null); },
  press(step) { fire(find(step), 'keydown', { key: step.key }); },
  drag(step) {
    const from = find({ selector: step.selector });
    const to = find({ selector: step.to });
    const store = {};
    const dataTransfer = { effectAllowed: 'all', dropEffect: 'move', setData: (k, v) => { store[k] = String(v); }, getData: (k) => store[k] || '' };
    fire(from, 'dragstart', { dataTransfer });
    fire(to, 'dragover', { dataTransfer });
    fire(to, 'drop', { dataTransfer });
    fire(from, 'dragend', { dataTransfer });
  },
  back() { global.history.back(); },
  async wait(step) { await sleep(step.ms); },
  // What the page's next live() poll would bring, now
  async live() {
    if (!global.__lyn.live) throw new Error('This page has no live() value');
    await global.__lyn.live.refresh();
    await sleep(170); // live.js spreads its refresh calls over up to 150 ms
  },
  query(step) {
    return queryAll(step.selector).map((e) => ({ text: oneLine(e.textContent), value: e.tagName === 'SELECT' ? valueOf(e) : e.value, checked: e.checked, disabled: e.disabled, attributes: Object.fromEntries(e.attributes.map((a) => [a.name, a.value])), html: e.outerHTML }));
  },
};

async function run(step) {
  navigation = null;
  const loads = browser.fullLoads.length;
  const result = await STEPS[step.op](step);
  await settle();
  if (!navigation && browser.fullLoads.length > loads) navigation = { url: browser.fullLoads[browser.fullLoads.length - 1], method: 'GET' };
  return result;
}

function visible(node) {
  if (node.nodeType === 3) return node.nodeValue;
  if (node.nodeType !== 1 || ['SCRIPT', 'STYLE', 'TEMPLATE'].includes(node.tagName)) return '';
  return node.childNodes.map(visible).join('') + (/^(P|DIV|LI|TR|TD|TH|H[1-6]|SECTION|OPTION|BR|BUTTON)$/.test(node.tagName) ? ' ' : '');
}

function state() {
  const { document } = global;
  return {
    url: global.location.pathname + global.location.search + global.location.hash,
    title: document.title,
    text: oneLine(visible(document.body || document.documentElement)),
    errors: [...new Set([...printed, ...browser.uncaught.map((e) => e.message), ...browser.errors.map((d) => String((d && d.error && d.error.message) || (d && d.message) || d))])],
    navigation,
  };
}

async function open(msg) {
  const here = new URL(msg.url);
  browser = installBrowser({ [here.pathname + here.search]: { status: 200, headers: {}, body: msg.html } }, here.pathname + here.search, here.origin);
  global.fetch = appFetch;
  browser.start(process.argv[2]);
  await settle();
}

async function handle(msg) {
  if (msg.answer) {
    const resolve = waiting.get(msg.answer);
    waiting.delete(msg.answer);
    if (resolve) resolve(msg);
    return;
  }
  try {
    const result = msg.html !== undefined ? await open(msg) : await run(msg);
    send({ done: true, result: result === undefined ? null : result, state: state() });
  } catch (err) {
    send({ done: true, error: err.message, state: browser ? state() : null });
  }
}

let buffer = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', (chunk) => {
  buffer += chunk;
  for (let nl = buffer.indexOf('\n'); nl >= 0; nl = buffer.indexOf('\n')) {
    const line = buffer.slice(0, nl);
    buffer = buffer.slice(nl + 1);
    if (line) handle(JSON.parse(line));
  }
});
process.stdin.on('end', () => process.exit(0));
