'use strict';

// The browser runtime files lyn-python copies from Lyn PHP (blocks.js, call.js, components.js, hmr.js) with
// lyn-python's own lyn.js and nav.js, on pages the framework rendered (or, for navigation, hot reloading and tag names
// from data, pages written in the test the way the framework writes them).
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

  // Three component scripts (as while debugging), the middle one doesn't parse: after a navigation the scripts after
  // it still run, so the islands after it work. It is reported once, with its component. First through
  // lyn.evalScript, then as a browser runs an added <script> (its error goes to the window's "error" event).
  async brokenScripts() {
    const b = browser('/');
    b.start(runtime);
    await settle();
    const link = (text) => b.$$('a').find((a) => a.textContent === text);
    const island = (comp) => b.$('[data-pe-comp="' + comp + '"]');
    const works = (comp) => {
      const el = island(comp);
      el.querySelector('button').dispatchEvent({ type: 'click' });
      return !!el.__peState && el.__peState.n === 1;
    };
    const failures = () => b.errors.map((e) => e.component + ': ' + e.where + ': ' + e.error.name);

    link('Eval').dispatchEvent({ type: 'click' });
    await settle(30);
    assert.deepStrictEqual(b.fullLoads, [], 'swapped in place');
    assert.strictEqual(global.location.pathname, '/eval');
    assert.deepStrictEqual(failures(), ['BrokenE: navigating: SyntaxError'], 'the broken script is reported once, with its component');
    assert.ok(works('FirstE'), 'the island before it works');
    assert.ok(works('ThirdE'), 'the island after it works');
    assert.strictEqual(island('BrokenE').__peState, undefined, 'the broken one stays static');

    // As a browser runs an added <script>: its error isn't thrown to the code that added it, but fired on the window
    global.__lyn.evalScript = null;
    const errorListeners = new Map();
    const addEventListener = global.addEventListener;
    global.addEventListener = (type, fn) => {
      if (type === 'error') errorListeners.set(fn, true);
      else addEventListener(type, fn);
    };
    global.removeEventListener = (type, fn) => { if (type === 'error') errorListeners.delete(fn); };
    const body = global.document.body;
    const appendChild = body.appendChild;
    const prevented = [];
    body.appendChild = function (node) {
      const out = appendChild.call(this, node);
      if (node.tagName === 'SCRIPT' && !node.hasAttribute('type')) {
        try {
          (0, eval)(node.textContent);
        } catch (error) {
          const event = { type: 'error', error, message: String(error), defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } };
          for (const fn of [...errorListeners.keys()]) fn(event);
          prevented.push(event.defaultPrevented);
        }
      }
      return out;
    };
    b.errors.length = 0;
    link('Browser').dispatchEvent({ type: 'click' });
    await settle(30);
    assert.strictEqual(global.location.pathname, '/browser');
    assert.deepStrictEqual(failures(), ['BrokenB: navigating: SyntaxError'], 'reported once, from the error event');
    assert.deepStrictEqual(prevented, [true], 'and not also left to the browser as uncaught');
    assert.strictEqual(errorListeners.size, 0, 'the listener is gone once the script ran');
    assert.ok(works('FirstB'), 'the island before it works');
    assert.ok(works('ThirdB'), 'the island after it works');
    // An error event without an error (a script from elsewhere, its details hidden) is reported too
    body.appendChild = function (node) {
      const out = appendChild.call(this, node);
      if (node.tagName === 'SCRIPT' && !node.hasAttribute('type')) {
        for (const fn of [...errorListeners.keys()]) fn({ type: 'error', message: 'Script error.' });
      }
      return out;
    };
    b.errors.length = 0;
    link('Eval').dispatchEvent({ type: 'click' });
    await settle(30);
    assert.deepStrictEqual(b.errors.map((e) => e.component + ': ' + e.error.message), ['FirstE: Script error.', 'BrokenE: Script error.', 'ThirdE: Script error.']);
  },

  // A hot reload whose edited page has a script that throws ahead of the islands after it: those still get their code
  async brokenScriptsHot() {
    const b = browser('/');
    b.start(runtime);
    assert.strictEqual(global.__lyn.hmrMode(), 'poll');
    await settle(10);
    global.__lyn.hmrInterval = 1e9;
    assert.deepStrictEqual(b.errors, []);
    pages['/'] = pages['edited'];
    pages['/_lyn/hmr'].body = '{"code":"b","css":"a"}';
    assert.strictEqual(await global.__lyn.hmrCheck(), 'code');
    assert.strictEqual(global.__brokenRuns, 1);
    assert.deepStrictEqual(b.errors.map((e) => e.component + ': ' + e.where + ': ' + e.error.message), ['null: hot reload: broken'], 'reported once');
    for (const comp of ['FirstHot', 'ThirdHot']) {
      const el = b.$('[data-pe-comp="' + comp + '"]');
      el.querySelector('button').dispatchEvent({ type: 'click' });
      assert.strictEqual(el.__peState && el.__peState.n, 1, comp + ' works');
    }
    assert.strictEqual(b.$('[data-pe-comp="BrokenHot"]').__peState, undefined);
  },

  // SPA navigation from a page whose islands need no runtime module to one whose island needs blocks.js and call.js:
  // lyn-python writes those modules into the page's components script (not as <script src> files), so they arrive
  // and run with the new page's components, and its island works
  async spaModules() {
    const b = browser('/');
    b.start(runtime);
    await settle();
    assert.ok(!global.__pe.h, 'the first page has no blocks module');
    b.$('#a').click();
    await settle();
    assert.strictEqual(b.$('#a').textContent, '1');
    b.$$('a').find((a) => a.textContent === 'B').dispatchEvent({ type: 'click' });
    await settle(30);
    assert.deepStrictEqual(b.fullLoads, [], 'swapped in place');
    assert.strictEqual(global.location.pathname, '/b');
    assert.strictEqual(b.$('#shown'), null);
    b.$('#t').click();
    await settle();
    assert.strictEqual(b.$('#shown') && b.$('#shown').textContent, 'shown', 'the block (blocks.js) renders');
    b.$('#go').click();
    await settle(20);
    assert.strictEqual(b.$('#st').textContent, 'success', 'the call (call.js) runs');
    assert.ok(b.fetches.some((f) => f.url === '/api/ping'));
    assert.deepStrictEqual(b.errors, []);
  },

  // An island whose blocks take their tag names from state (compiled Python names its tags in its source; this is
  // what a hand-written definition could do): <script> (any case, also in SVG), <base> and what is not a tag name
  // render nothing and are reported once each; a template holding one gets an inert <template>
  async tagsFromData() {
    const b = browser('/');
    const made = [];
    const doc = global.document;
    const createElement = doc.createElement.bind(doc);
    const createElementNS = doc.createElementNS.bind(doc);
    doc.createElement = (t) => { made.push(String(t).toLowerCase()); return createElement(t); };
    doc.createElementNS = (ns, t) => { made.push(String(t).toLowerCase()); return createElementNS(ns, t); };
    b.start(runtime);
    await settle();
    const tpl = JSON.stringify({ tree: ['div', {}, ['SCRIPT', {}, 'window.ran = true'], ['b', {}, 0]], parts: [[[1, 0], 2, null]] });
    global.__lyn.register('Port', {
      blocks: {
        0: (s) => __pe.h(s.tag, null, s.text),
        1: (s) => __pe.frag(__pe.h('b', null, 'before'), __pe.h(s.tag, null, s.text), __pe.h('i', null, 'after')),
        2: (s) => (s.on ? __pe.t(tpl, null, [s.text]) : null),
        3: (s) => __pe.h(s.svgTag, { r: '1' }, s.text),
      },
    }); // (registering hydrates it)
    await settle();
    const island = b.$('[data-pe-comp="Port"]');
    const P = island.__peState;
    const errors = b.errors;
    const reports = () => errors.map((e) => e.component + ': ' + e.where);
    const tags = (node = island) => node.childNodes.filter((n) => n.nodeType === 1).flatMap((el) => [el.tagName.toLowerCase(), ...tags(el)]);
    assert.ok(P, 'the island hydrated');
    assert.deepStrictEqual(tags(), ['p', 'b', 'p', 'i', 'svg', 'circle']);

    P.tag = 'script';
    P.text = 'window.ran = true';
    await settle();
    assert.deepStrictEqual(tags(), ['b', 'i', 'svg', 'circle'], 'a <script> from data renders nothing; what is around it stays');
    assert.deepStrictEqual(reports(), ['Port: rendering <script>'], 'reported once');
    for (const tag of ['SCRIPT', 'ScRiPt']) {
      P.tag = tag;
      P.text = 'window.ran = "' + tag + '"';
      await settle();
      assert.deepStrictEqual(tags(), ['b', 'i', 'svg', 'circle'], 'in any case');
    }
    assert.strictEqual(errors.length, 1, 'still reported once');
    P.tag = 'base';
    P.text = '';
    await settle();
    assert.deepStrictEqual(tags(), ['b', 'i', 'svg', 'circle'], 'nor a <base>');
    P.tag = '#node';
    await settle();
    P.tag = 42;
    await settle();
    assert.deepStrictEqual(tags(), ['b', 'i', 'svg', 'circle'], 'nor what is not a tag name');
    P.svgTag = 'script';
    await settle();
    P.svgTag = 'svg:script';
    await settle();
    assert.deepStrictEqual(tags(), ['b', 'i', 'svg'], 'nor an SVG script');

    // A template that holds one keeps its shape, with an inert <template> where the script was
    P.on = true;
    P.text = 'hole';
    await settle();
    const div = island.querySelector('div');
    assert.deepStrictEqual(div.childNodes.map((n) => n.tagName.toLowerCase()), ['template', 'b']);
    assert.strictEqual(div.querySelector('b').textContent, 'hole', "the template's values still go where they belong");

    // The island goes on working
    P.tag = 'p';
    P.text = 'back';
    P.svgTag = 'circle';
    await settle();
    assert.deepStrictEqual(tags(), ['p', 'b', 'p', 'i', 'div', 'template', 'b', 'svg', 'circle']);
    assert.strictEqual(island.querySelector('p').textContent, 'back');
    assert.ok(!made.includes('script') && !made.includes('base') && !made.includes('svg:script'), 'no such element was ever made: ' + made.join(','));
    assert.strictEqual(global.ran, undefined);
    assert.deepStrictEqual(reports(), [
      'Port: rendering <script>', 'Port: rendering <base>', 'Port: rendering <#node>', 'Port: rendering <42>', 'Port: rendering <svg:script>',
    ], 'each refused name once (any case)');
    assert.ok(/could run data as code/.test(errors[0].error.message));
    assert.ok(/not a tag name/.test(errors[2].error.message));
  },
};

console.error = () => {};
scenarios[scenario]().then(() => console.log('ok'), (e) => { console.log((e && e.stack) || String(e)); process.exit(1); });
