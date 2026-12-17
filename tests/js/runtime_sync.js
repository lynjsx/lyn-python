'use strict';

// The browser runtime files lyn-python copies from Lyn PHP (blocks.js, call.js, components.js, hmr.js) with
// lyn-python's own lyn.js, on pages the framework rendered.
//   node runtime_sync.js <scenario> <pages.json> <runtime/dist>
// pages.json maps a path to { status, headers, body } as the app answered it (fake-browser.js serves them, for
// fetch() too, whatever the method). Prints "ok", or the failure with exit code 1.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { installBrowser, settle } = require('./fake-browser.js');

const [scenario, pagesFile, dist] = process.argv.slice(2);
const pages = JSON.parse(fs.readFileSync(pagesFile, 'utf8'));
const runtime = path.join(path.resolve(dist), 'lyn.js');
const texts = (b, sel) => b.$$(sel).map((el) => el.textContent);

/** fake-browser.js's installBrowser(), whose $() also takes '#id' (fake-dom.js's selectors have no #). */
function browser(at) {
  const b = installBrowser(pages, at);
  b.$ = (sel) => global.document.querySelector(sel.replace(/^#([\w-]+)$/, '[id="$1"]'));
  return b;
}

const scenarios = {
  // call()'s error_data and code: a 422's per-field errors from an endpoint and from a server function, and the HTTP
  // status of the last response (201, then 0 after a network error)
  async callErrors() {
    const b = browser('/');
    b.start(runtime);
    await settle();
    assert.strictEqual(b.$('#code').textContent, '0', 'before the first response');

    b.$('#save').click();
    await settle(20);
    assert.strictEqual(b.$('#status').textContent, 'error');
    assert.strictEqual(b.$('#err').textContent, 'title must be at least 3 characters');
    assert.strictEqual(b.$('#fields').textContent, 'must be at least 3 characters', 'error_data["errors"]["title"]');
    assert.strictEqual(b.$('#code').textContent, '422');

    b.$('#rename').click();
    await settle(20);
    assert.strictEqual(b.$('#rpc').textContent, '422 is taken', 'a server function\'s ValidationError');

    b.$('#create').click();
    await settle(20);
    assert.strictEqual(b.$('#created').textContent, '201 7 none', 'a success: its status, data, and no error_data');

    b.$('#offline').click();
    await settle(20);
    assert.strictEqual(b.$('#created').textContent, '0 7 none', 'a network error: code 0 (data stays)');

    // A new call resets error_data and code while it loads
    b.$('#save').click();
    for (let i = 0; i < 5; i++) await Promise.resolve(); // (the update, not the response: that takes a timer)
    assert.strictEqual(b.$('#fields').textContent, '', 'error_data is None while loading');
    assert.strictEqual(b.$('#code').textContent, '0', 'code is 0 while loading');
    await settle(20);
    assert.strictEqual(b.$('#code').textContent, '422');
    // (each failed call is reported, as before: the 422s and the network error)
    assert.deepStrictEqual(b.errors.map((e) => e.where), ['call()', 'call()', 'call()', 'call()']);
  },

  // Hydration keeps the server's text of a number the browser writes another way (Python's 2.0 is 2 in JSON, and
  // an int past 2^53 is rounded), in a list and in a condition, until the value changes
  async numbers() {
    const b = browser('/');
    b.start(runtime);
    await settle();
    assert.deepStrictEqual(texts(b, 'li'), ['2.0', '1152921504606846977', '-0.5'], 'a map keeps the server\'s text');
    assert.deepStrictEqual([b.$('b').textContent, b.$('u').textContent], ['2.0', '1152921504606846977'], 'a condition keeps the server\'s text');
    const nodes = (id) => b.$('#' + id).childNodes.map((c) => c.nodeValue);
    assert.deepStrictEqual(nodes('mixed'), ['2.0', ' ', '1152921504606846977'], 'mixed text: the server\'s, one node per value');
    assert.deepStrictEqual(nodes('twice'), ['0', '0'], '{n}{n} with n = 0');
    assert.strictEqual(b.$('#bound').textContent, '2.0', 'a text binding keeps the server\'s text');

    // Other state changes: what the server wrote stays
    b.$('#poke').click();
    await settle();
    assert.strictEqual(b.$('#other').textContent, '1');
    assert.strictEqual(b.$('#bound').textContent, '2.0', 'a text binding keeps it on an unrelated update');
    assert.deepStrictEqual(nodes('mixed'), ['2.0', ' ', '1152921504606846977']);
    b.$('#add').click();
    await settle();
    assert.deepStrictEqual(texts(b, 'li'), ['2.0', '1152921504606846977', '-0.5', '3.5'], 'rows whose value didn\'t change keep it');
    b.$('#inc').click();
    await settle();
    assert.deepStrictEqual(nodes('twice'), ['1', '1'], '{n}{n} updates both');
    assert.deepStrictEqual(nodes('mixed'), ['2.0', ' ', '1152921504606846977']);

    // A changed value is the browser's; the others keep theirs
    b.$('#bump').click();
    await settle();
    assert.deepStrictEqual([b.$('b').textContent, b.$('u').textContent], ['3', '1152921504606846977'], 'a changed value is the browser\'s');
    assert.strictEqual(b.$('#mixed').textContent, '3 1152921504606846977', 'mixed text: only the changed piece');
    assert.strictEqual(b.$('#bound').textContent, '3');
    assert.strictEqual(b.errors.length, 0, JSON.stringify(b.errors));
  },

  // One island whose first render throws (its list's state isn't a list), a component whose code throws while it
  // registers, a definition that isn't one and a runtime module that fails to load are each reported, and the
  // other islands still hydrate and update
  async isolation() {
    const page = pages['/'];
    page.body = page.body.replace('<script data-lyn-components>', '<script data-lyn-components>'
      + '__lyn.extend("broken", () => { throw new Error("module boom"); });'
      + '__lyn.guard("Broken", () => { throw new Error("register boom"); });'
      + '__lyn.register("NotADef", null);');
    const b = browser('/');
    const reported = [];
    global.addEventListener('lyn:error', (ev) => reported.push([ev.detail.component, ev.detail.where, String(ev.detail.error.message)]));
    b.start(runtime);
    await settle();
    assert.deepStrictEqual(reported.slice(0, 3), [
      [null, 'loading the "broken" runtime module', 'module boom'],
      ['Broken', 'registering', 'register boom'],
      ['NotADef', 'registering', 'its browser code is not a component definition'],
    ]);
    assert.ok(reported.slice(3).some(([c, w]) => c === 'Bad' && /block/.test(w)), 'the broken island: ' + JSON.stringify(reported));
    assert.strictEqual(b.$('ul').textContent, 'server', 'the broken island shows what the server rendered');
    for (const id of ['#before', '#after']) {
      b.$(id).click();
      await settle();
      assert.strictEqual(b.$(id).textContent, '1', id + ' island works');
    }
    // An island whose update throws reports it and keeps working afterwards
    const n = reported.length;
    b.$('#div').click();
    await settle();
    assert.ok(reported.slice(n).some(([c]) => c === 'Divide'), 'the failed update is reported: ' + JSON.stringify(reported.slice(n)));
    b.$('#before').click();
    await settle();
    assert.strictEqual(b.$('#before').textContent, '2', 'the others still update');
  },
};

console.error = () => {};
scenarios[scenario]().then(() => console.log('ok'), (e) => { console.log((e && e.stack) || String(e)); process.exit(1); });
