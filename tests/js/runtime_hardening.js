'use strict';

// What navigation swaps in and runs, and what HTML shown with html={...} can reach (hardening round 2).
//   node runtime_hardening.js <scenario> <pages.json> <runtime/dist>
// pages.json maps "/counter" (forms), or "/" and "/about" (navigation), to the pages the framework rendered for the
// app that the calling test describes. Prints "ok", or the failure with exit code 1.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { installBrowser, settle } = require('./fake-browser.js');

const [scenario, pagesFile, dist] = process.argv.slice(2);
const pages = JSON.parse(fs.readFileSync(pagesFile, 'utf8'));
const runtime = path.join(path.resolve(dist), 'lyn.js');

/**
 * A browser's own Element.prototype.closest and Node.prototype.parentElement, which the name of a form control
 * doesn't get in the way of.
 */
function nativeDom() {
  const up = (el) => { const p = el.parentNode; return p && p.nodeType === 1 ? p : null; };
  Object.defineProperty(global.Node.prototype, 'parentElement', { configurable: true, get() { return up(this); } });
  global.Element = class Element {
    closest(selector) {
      for (let el = this; el; el = up(el)) if (el.matches(selector)) return el;
      return null;
    }
  };
}

const scenarios = {
  // <form data-pe-id><input name="getAttribute"></form> in html={...} must not stop the islands of the page
  async forms() {
    const { $, $$, errors, start, document } = installBrowser(pages, '/counter');
    const forms = $$('form');
    assert.strictEqual(forms.length, 2, 'the page shows the HTML it was given');
    for (const form of forms) for (const input of form.querySelectorAll('input')) form[input.getAttribute('name')] = input;
    // Before the island in document order, as a comment shown above it
    const holder = document.createElement('div');
    holder.setAttribute('data-pe-html', '');
    document.body.insertBefore(holder, document.body.childNodes[0]);
    holder.appendChild(forms[0]);
    nativeDom();
    start(runtime);
    $('button').click();
    await settle();
    assert.strictEqual($('button').textContent, '1', 'the island around it hydrated');
    assert.strictEqual(errors.length, 0);
  },

  // Navigation swaps in pages only: not a download, not a sandboxed document, and when the new page's policy has
  // nonces, only its scripts with one run
  async navigation() {
    const pwn = 'global.pwned = (global.pwned || 0) + 1;';
    for (const page of Object.values(pages)) {
      page.headers = Object.fromEntries(Object.entries(page.headers).filter(([k]) => k.toLowerCase() !== 'content-security-policy'));
    }
    // An uploaded file that copies a page of the site, with a script of its own
    const upload = (headers, edit = (body) => body) => ({
      status: 200,
      headers: { ...pages['/about'].headers, ...headers },
      body: edit(pages['/about'].body.replace('</body>', `<script data-lyn-components>${pwn}</script></body>`)),
    });
    pages['/upload'] = upload({ 'Content-Disposition': 'attachment; filename="cv.html"' });
    pages['/sandboxed'] = upload({ 'Content-Security-Policy': "default-src 'none'; sandbox" });
    // A page whose content carries an injected script its own policy blocks: no nonce, or a guessed one
    pages['/injected'] = upload({ 'Content-Security-Policy': "script-src 'self' 'nonce-r4nd0m'" }, (body) => body
      .replace('</head>', `<script>${pwn}</script><script src="/plain.js"></script></head>`)
      .replace('</body>', `<script data-lyn-components nonce="guess">${pwn}</script>`
        + '<script data-lyn-components nonce="r4nd0m">global.allowed = true;</script></body>'));
    pages['/'].body = pages['/'].body.replace('<script data-lyn-runtime', '<script data-lyn-runtime nonce="here"');

    const b = installBrowser(pages, '/');
    b.start(runtime);
    for (const to of ['/upload', '/sandboxed']) {
      await window.__lyn.navigate(to);
      await settle();
      assert.strictEqual(global.pwned, undefined, to + ' runs no script');
      assert.deepStrictEqual(b.fullLoads, ['https://app.test' + to], to + ' is left to the browser');
      assert.strictEqual(location.pathname, '/');
      b.fullLoads.length = 0;
    }
    await window.__lyn.navigate('/injected');
    await settle();
    assert.strictEqual(location.pathname, '/injected', 'the page itself is shown');
    assert.strictEqual(global.pwned, undefined, "a script without the nonce of the page's policy does not run");
    assert.strictEqual(global.allowed, true, 'one with it does');
    const added = b.$$('script[src="/plain.js"]')[0];
    assert.ok(added && added.getAttribute('nonce') === null, "a script file without a nonce does not get this page's");
    assert.ok(!b.$$('script').some((s) => s.parentNode === document.head && /pwned/.test(s.textContent)), 'nor is an inline one added to the head');
    await window.__lyn.navigate('/about');
    await settle();
    assert.strictEqual(location.pathname, '/about');
    assert.strictEqual(b.fullLoads.length, 0, 'pages without such a policy are swapped in as before');
  },

  // An island that throws while it hydrates is reported, and the others on the page still hydrate (decision 2)
  async islands() {
    const b = installBrowser(pages, '/');
    const reported = [];
    global.addEventListener('lyn:error', (ev) => reported.push(ev.detail));
    b.start(runtime);
    await settle();
    b.$('button').click();
    await settle();
    assert.strictEqual(b.$('button').textContent, '1', 'the island after the broken one works');
    assert.deepStrictEqual(reported.map((d) => [d.component, d.where, d.error.message]), [['Bad', 'hydrating', 'boom']]);
  },

  // navigation 'spa' (DC-13): a link to another page swaps the page in place, keeping the layout and its islands
  async spa() {
    const b = installBrowser(pages, '/');
    b.start(runtime);
    // (a navigation waits for each new <script src> to load: nothing to load in this fake DOM)
    if (global.__lyn) global.__lyn.loadScript = () => Promise.resolve();
    await settle();
    b.$('button').click();
    await settle();
    assert.strictEqual(b.$('button').textContent, '1', 'the layout island counts');
    global.marker = 'kept';
    b.$('a[href="/about"]').dispatchEvent({ type: 'click', button: 0 });
    await settle(20);
    assert.deepStrictEqual(b.fullLoads, [], 'no full page load');
    assert.strictEqual(location.pathname, '/about');
    assert.strictEqual(b.fetches.length, 1, 'one request');
    assert.strictEqual(b.fetches[0].headers['X-Lyn-Navigate'], '1');
    assert.ok(/About page/.test(b.$('main').textContent), 'the new page is shown: ' + b.$('main').textContent);
    assert.strictEqual(document.title, 'About');
    assert.strictEqual(b.$('button').textContent, '1', 'the layout island kept its state');
    b.$('button').click();
    await settle();
    assert.strictEqual(b.$('button').textContent, '2', 'and still works');
    assert.strictEqual(global.marker, 'kept');
    assert.strictEqual(b.errors.length, 0, JSON.stringify(b.errors));
  },

  // navigation 'spa' without a layout: the whole body (the slot "") is swapped; after a deploy that changed the
  // runtime (another lyn-version), the next page loads in full
  async spaWholeBody() {
    const b = installBrowser(pages, '/');
    b.start(runtime);
    if (global.__lyn) global.__lyn.loadScript = () => Promise.resolve();
    await settle();
    b.$('a[href="/about"]').dispatchEvent({ type: 'click', button: 0 });
    await settle(20);
    assert.deepStrictEqual(b.fullLoads, [], 'no full page load');
    assert.ok(/About page/.test(document.body.textContent), 'the new page is shown');
    assert.ok(!/Home page/.test(document.body.textContent), 'the old one is gone');
    b.$('a[href="/new"]').dispatchEvent({ type: 'click', button: 0 });
    await settle(20);
    assert.deepStrictEqual(b.fullLoads.map((u) => new URL(u, 'http://x').pathname), ['/new'], 'another runtime: a full load');
  },
};

console.error = () => {};
scenarios[scenario]().then(() => console.log('ok'), (e) => { console.log((e && e.stack) || String(e)); process.exit(1); });
