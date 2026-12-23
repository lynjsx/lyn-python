'use strict';

// Form fields in blocks, on a page the framework rendered (tests/test_typed_before.py): what a visitor typed or chose
// before the page's scripts ran, in a block (block-…) and in a condition inside another one (nested-…). The blocks take
// the server's elements over. The same rules as lyn-php's tests/js/typed-before.js, which runs them in jsdom too.
//   node typed_before.js <case> <pages.json> <runtime/dist>

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { installBrowser, settle } = require('./fake-browser.js');

const [name, pagesFile, dist] = process.argv.slice(2);
const pages = JSON.parse(fs.readFileSync(pagesFile, 'utf8'));
const runtime = path.join(path.resolve(dist), 'lyn.js');

const SAVED = {
  text: 'saved', search: 'saved', email: 'saved@example.com', number: '5', range: '5', date: '2026-01-02',
  none: '', no: '', zero: '0', half: '2.5', hidden: 'saved', area: 'saved', lines: '\nsecond\nthird', empty: '',
};
const TYPED = {
  text: 'typed', search: 'typed', email: 'typed@example.com', number: '7', range: '7', date: '2026-03-04',
  none: 'typed', no: 'typed', zero: '12', half: '7.5', area: 'typed', lines: 'typed', empty: 'typed',
};
const BOTH = ['block', 'nested'];
const CHOICES = ['on', 'off', 'a', 'b', 'c'];
const ROWS = ['row-1', 'row-2', 'row-3'];

/** Opens the page; before($) is the visitor, who comes before the scripts; edit changes the state it carries. */
async function open(before = () => {}, edit = {}) {
  pages['/'].body = pages['/'].body.replace(/(<script[^>]*data-pe-state="[^"]*"[^>]*>)([\s\S]*?)(<\/script>)/, (all, tag, json, end) => {
    const carried = JSON.parse(json);
    for (const [key, value] of Object.entries(edit)) {
      assert.ok(key in carried.state, 'in the state: ' + key);
      carried.state[key] = value;
    }
    return tag + JSON.stringify(carried) + end;
  });
  const b = installBrowser(pages, '/');
  const $ = (id) => {
    const el = global.document.querySelector('[id="' + id + '"]');
    assert.ok(el, 'on the page: ' + id);
    return el;
  };
  before($);
  const served = BOTH.map((block) => $(block + '-text'));
  b.start(runtime);
  await settle();
  BOTH.forEach((block, i) => assert.strictEqual($(block + '-text'), served[i], 'the server\'s own fields: ' + block));
  const S = global.document.querySelector('[data-pe-id]').__peState;
  assert.ok(S, 'the page has started');
  return { $, S, errors: b.errors };
}

const values = ($, block, of) => Object.fromEntries(Object.keys(of).map((id) => [id, $(block + '-' + id).value]));
const checked = ($, ids) => ids.filter((id) => $(id).checked);
const choices = ($, block) => checked($, CHOICES.map((id) => block + '-' + id)).map((id) => id.slice(block.length + 1));

function type($) {
  for (const block of BOTH) for (const [id, value] of Object.entries(TYPED)) $(block + '-' + id).value = value;
}

function choose($) {
  for (const block of BOTH) {
    $(block + '-on').checked = false;
    $(block + '-off').checked = true;
    $(block + '-c').checked = true;
  }
  $('row-2').checked = true;
  $('both-block').checked = true;
}

const cases = {
  async untouched() {
    const p = await open();
    for (const n of [0, 1]) { // the first render, and another
      p.S.n = n;
      await settle();
      for (const block of BOTH) {
        assert.deepStrictEqual(values(p.$, block, SAVED), SAVED, block);
        assert.strictEqual(p.$(block + '-yes').value, '1', 'the server writes value={True} without a text: the state counts');
        assert.deepStrictEqual(choices(p.$, block), ['on', 'a'], block);
      }
      assert.deepStrictEqual(checked(p.$, ROWS), ['row-1']);
    }
    Object.assign(p.S, { text: 'new', none: 'x', pick: 'b', yes: false, zero: 2, lines: null });
    await settle();
    for (const block of BOTH) {
      assert.deepStrictEqual(['text', 'none', 'no', 'yes', 'hidden', 'area', 'lines', 'empty'].map((id) => p.$(block + '-' + id).value),
        ['new', 'x', '', '', 'new', 'new', '', 'x'], block);
      assert.deepStrictEqual(choices(p.$, block), ['b'], block);
    }
    assert.deepStrictEqual(checked(p.$, ROWS), ['row-3']);
    return p;
  },

  // Also what a browser fills in after a reload: it sets the values the same way, without an event
  async typed() {
    const p = await open(($) => {
      type($);
      for (const block of BOTH) $(block + '-yes').value = 'typed';
    });
    for (const block of BOTH) {
      assert.deepStrictEqual(values(p.$, block, TYPED), TYPED, block + ': kept');
      assert.strictEqual(p.$(block + '-yes').value, '1', 'the server\'s markup has another value: the state counts');
      assert.strictEqual(p.$(block + '-hidden').value, 'saved');
    }
    p.S.n = 1; // nothing told the state
    await settle();
    for (const block of BOTH) assert.deepStrictEqual(values(p.$, block, SAVED), SAVED, block + ': the next render shows the state');
    return p;
  },

  // The same in markup that is rendered once (plain-…)
  async outside() {
    const p = await open(($) => {
      for (const [id, value] of Object.entries(TYPED)) $('plain-' + id).value = value;
      $('plain-on').checked = false;
      $('plain-c').checked = true;
    });
    assert.deepStrictEqual(values(p.$, 'plain', TYPED), TYPED, 'kept');
    assert.deepStrictEqual(choices(p.$, 'plain'), ['c'], 'kept');
    p.$('plain-text').dispatchEvent({ type: 'input' });
    assert.strictEqual(p.S.text, 'typed');
    await settle();
    assert.deepStrictEqual(values(p.$, 'plain', SAVED), { ...SAVED, text: 'typed', search: 'typed', hidden: 'typed', area: 'typed' }, 'the next update shows the state');
    assert.deepStrictEqual(choices(p.$, 'plain'), ['on', 'a']);
    return p;
  },

  async reported() {
    const p = await open(type);
    p.$('nested-text').dispatchEvent({ type: 'input' }); // (typing on: the event says what the field shows)
    assert.strictEqual(p.S.text, 'typed');
    p.$('nested-number').dispatchEvent({ type: 'input' });
    assert.strictEqual(p.S.num, 7);
    await settle();
    for (const block of BOTH) {
      assert.deepStrictEqual(['text', 'search', 'number', 'range', 'hidden', 'area'].map((id) => p.$(block + '-' + id).value),
        ['typed', 'typed', '7', '7', 'typed', 'typed'], block);
    }
    return p;
  },

  async chosen() {
    const p = await open(choose);
    for (const block of BOTH) assert.deepStrictEqual(choices(p.$, block), ['off', 'c'], block + ': kept');
    assert.deepStrictEqual(checked(p.$, ROWS), ['row-2'], 'a group over the rows of a list');
    assert.deepStrictEqual(checked(p.$, ['both-block', 'both-nested']), ['both-block'], 'a group over two blocks');
    p.$('nested-on').dispatchEvent({ type: 'change' });
    assert.strictEqual(p.S.yes, false, 'the first handler sees what was chosen before');
    await settle();
    for (const block of BOTH) assert.deepStrictEqual(choices(p.$, block), ['a'], block + ': the next render shows the state');
    return p;
  },

  // A page whose markup isn't of its state (one cached before a change): the state counts, whatever was typed
  async anotherState() {
    const p = await open(($) => { type($); choose($); }, { text: 'newer', num: 6, none: 'some', zero: 2, yes: false, no: true });
    for (const block of BOTH) {
      assert.deepStrictEqual(['text', 'search', 'number', 'range', 'none', 'zero', 'hidden', 'area', 'empty'].map((id) => p.$(block + '-' + id).value),
        ['newer', 'newer', '6', '6', 'some', '2', 'newer', 'newer', 'some'], block);
      assert.deepStrictEqual(['email', 'half', 'lines'].map((id) => p.$(block + '-' + id).value), ['typed@example.com', '7.5', 'typed'],
        block + ': the ones of the same value keep theirs');
      assert.deepStrictEqual(choices(p.$, block).slice(0, 1), ['off'], block);
      assert.strictEqual(p.$(block + '-alone').checked, false, block);
    }
    assert.deepStrictEqual(checked(p.$, ROWS), ['row-3']);
    return p;
  },

  async anotherChoice() {
    const p = await open(($) => { for (const block of BOTH) $(block + '-c').checked = true; }, { pick: 'b' });
    for (const block of BOTH) assert.deepStrictEqual(choices(p.$, block), ['on', 'b'], block + ': one is checked, the state\'s');
    return p;
  },

  // No script can choose a file: nothing touches the field
  async chosenFile() {
    const p = await open(($) => {
      for (const block of BOTH) {
        Object.defineProperty($(block + '-file'), 'value', { get: () => 'C:\\fakepath\\a.txt', set() { throw new Error('InvalidStateError'); } });
      }
    });
    p.S.n = 1;
    await settle();
    assert.deepStrictEqual(BOTH.map((block) => p.$(block + '-file').value), ['C:\\fakepath\\a.txt', 'C:\\fakepath\\a.txt']);
    return p;
  },

  // What form.reset() goes back to: the text the server wrote, then the state's last value
  async reset() {
    const p = await open(type);
    for (const block of BOTH) {
      assert.deepStrictEqual(['text', 'area', 'lines', 'empty'].map((id) => p.$(block + '-' + id).defaultValue), ['saved', 'saved', '\nsecond\nthird', ''], block);
    }
    p.S.text = 'new';
    await settle();
    for (const block of BOTH) assert.deepStrictEqual(['text', 'area'].map((id) => p.$(block + '-' + id).defaultValue), ['new', 'new'], block);
    return p;
  },
};

cases[name]().then((p) => {
  assert.deepStrictEqual(p.errors, []);
  console.log('ok');
  process.exit(0);
}).catch((e) => {
  console.log(e && e.stack || String(e));
  process.exit(1);
});
