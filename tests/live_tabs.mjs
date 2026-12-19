#!/usr/bin/env node
// live() in the browser, on its own: runtime/dist/live.js with a server that the test plays.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const dist = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../runtime/dist');
const settle = (ms = 20) => new Promise((r) => setTimeout(r, ms));

let passed = 0;
let failed = 0;
async function test(name, fn) {
  try { await fn(); passed++; console.log(`  PASS  ${name}`); } catch (err) { failed++; console.error(`  FAIL  ${name}\n        ${err.stack || err.message}`); }
}

// Loads runtime/dist/<name>.js and gives what the core would have got from it
function part(name, api) {
  const before = global.__lyn;
  let made;
  global.__lyn = { extend: (_, factory) => { made = factory(api); } };
  (0, eval)(fs.readFileSync(path.join(dist, `${name}.js`), 'utf8'));
  global.__lyn = before;
  return made;
}

// --- live() ------------------------------------------------------------------------------------------------------------

// One tab: answers are what the server gives for the next polls, asked is what it was asked
function tab(answers = []) {
  const asked = [];
  const channels = [];
  const sources = [];
  global.document = { hidden: false, addEventListener() {} };
  global.BroadcastChannel = class { constructor() { channels.push(this); this.sent = []; } postMessage(m) { this.sent.push(JSON.parse(JSON.stringify(m))); } };
  global.EventSource = class { constructor(url) { this.url = url; sources.push(this); } close() { this.closed = true; } };
  global.fetch = async (url) => {
    const u = new URL(url, 'http://x');
    asked.push({ since: Number(u.searchParams.get('since')), channels: u.searchParams.get('channels').split(',') });
    const next = answers.shift() || {};
    const body = typeof next === 'function' ? await next() : next;
    return { ok: true, status: 200, headers: { get: () => '' }, text: async () => JSON.stringify({ cursor: 0, events: [], ...body }) };
  };
  const lyn = { callServer: async () => null };
  const live = part('live', { lyn, php: { json: JSON.stringify, parseJson: JSON.parse }, report() {} });
  const el = (connected = true) => ({ isConnected: connected });
  const follow = (channel, cursor, state = {}, element = el()) => { live.bind(state, { v: { channel, cursor } }, element); return { state, el: element }; };
  return { lyn, live, asked, sources, follow, poll: () => lyn.live.refresh(), bc: () => channels[0], hear: (m) => channels[0].onmessage({ data: m }) };
}
const event = (id, channel, payload = id) => ({ id, channel, event: 'change', payload });

await test('live: what another tab heard about its own channels moves nothing here, so no event of ours is lost', async () => {
  const t = tab([{ cursor: 12, events: [event(11, 'b'), event(12, 'a')] }]);
  const a = t.follow('a', 10);
  const b = t.follow('b', 10);
  // The other tab follows only a. Event 11 was about b, and nobody told it
  t.hear({ since: 10, cursor: 12, channels: ['a'], events: [event(12, 'a')] });
  await settle();
  assert.equal(a.state.v, 12);
  await t.poll();
  assert.equal(t.asked[0].since, 10);
  assert.equal(b.state.v, 11);
  // A message as older versions send it says nothing about its channels
  const old = tab();
  old.follow('a', 10);
  old.hear({ cursor: 12, events: [event(12, 'a')] });
  await old.poll();
  assert.equal(old.asked[0].since, 10);
});

await test('live: a tab that follows the same and asked from where we are saves us asking', async () => {
  const t = tab();
  t.follow('a', 10);
  t.hear({ since: 9, cursor: 12, channels: ['a', 'b'], events: [event(12, 'a')] });
  await t.poll();
  assert.equal(t.asked[0].since, 12);
  // But one that started later may have missed what we did
  t.hear({ since: 14, cursor: 15, channels: ['a'], events: [event(15, 'a')] });
  await t.poll();
  assert.equal(t.asked[1].since, 12);
});

await test('live: what is sent to other tabs says for which channels, and since when', async () => {
  const t = tab([{ cursor: 12, events: [event(12, 'a')] }]);
  t.follow('a', 10);
  await t.poll();
  assert.deepEqual(t.bc().sent, [{ since: 10, cursor: 12, etag: '', channels: ['a'], events: [event(12, 'a')] }]);
});

await test('live: a new page next to a kept layout, or one that comes during a request, loses nothing', async () => {
  let answer;
  const t = tab([{}, () => new Promise((r) => { answer = r; })]);
  t.follow('layout', 10);
  t.follow('page', 15); // rendered later: events 11 to 15 may be the layout's
  await t.poll();
  assert.equal(t.asked[0].since, 10);
  const asking = t.poll();
  await settle();
  t.follow('third', 10);
  answer({ cursor: 30, events: [] });
  await asking;
  await t.poll();
  assert.equal(t.asked[2].since, 10);
  assert.deepEqual(t.asked[2].channels, ['layout', 'page', 'third']);
});

await test('live: a page that replaces the last one starts where it was rendered', async () => {
  const t = tab();
  const first = t.follow('a', 10);
  first.el.isConnected = false;
  t.follow('b', 20);
  await t.poll();
  assert.deepEqual(t.asked[0], { since: 20, channels: ['b'] });
});

await test('live: pushed events come over the address the server gave, and a channel that it lacks is asked for', async () => {
  const t = tab([{ cursor: 10, hubUrl: '/_lyn/live?stream=1&channels=a&since=10' }]);
  const a = t.follow('a', 10);
  await t.poll();
  assert.equal(t.sources.length, 1);
  assert.equal(t.sources[0].url, '/_lyn/live?stream=1&channels=a&since=10');
  t.sources[0].onmessage({ data: JSON.stringify(event(11, 'a', 'pushed')) });
  await settle();
  assert.equal(a.state.v, 'pushed');
  await t.poll();
  assert.equal(t.asked.length, 1, 'no polling while events are pushed');

  t.follow('b', 11);
  assert.equal(t.sources[0].closed, true);
  await t.poll();
  assert.deepEqual(t.asked[1], { since: 11, channels: ['a', 'b'] });
});

await test('live: an event that comes while the last one is being fetched is fetched too', async () => {
  const t = tab();
  let calls = 0;
  const done = [];
  const el = { isConnected: true };
  t.lyn.callServer = () => { calls++; return new Promise((r) => done.push(r)); };
  const state = {};
  t.live.bind(state, { v: { channel: 'a', cursor: 1, rpc: 'list' } }, el);
  t.hear({ since: 1, cursor: 2, channels: ['a'], events: [event(2, 'a')] });
  await settle(200);
  assert.equal(calls, 1);
  t.hear({ since: 2, cursor: 3, channels: ['a'], events: [event(3, 'a')] });
  t.hear({ since: 3, cursor: 4, channels: ['a'], events: [event(4, 'a')] });
  done[0]('old');
  await settle(200);
  assert.equal(calls, 2);
  done[1]('new');
  await settle();
  assert.equal(state.v, 'new');
});

await test('live: a new page that was rendered before the last pushed event hears of it', async () => {
  const t = tab([{ cursor: 10, hubUrl: '/x' }, { cursor: 11, events: [event(11, 'a')] }]);
  t.follow('a', 10);
  await t.poll();
  t.sources[0].onmessage({ data: JSON.stringify(event(11, 'a')) });
  const late = t.follow('a', 10);
  await settle(60);
  assert.equal(t.asked[1].since, 10);
  assert.equal(late.state.v, 11);
});

await test('live: after a connection that was open, asking starts again at the fastest pace; a dead address keeps its pause', async () => {
  const push = { cursor: 10, hubUrl: '/_lyn/live?stream=1&channels=a&since=10' };
  const real = global.setTimeout;
  const waits = [];
  const t = tab([{}, {}, {}, push, push]);
  t.follow('a', 10);
  for (let i = 0; i < 4; i++) await t.poll();
  global.setTimeout = (fn, ms) => { waits.push(ms); return real(() => {}, 0); };
  try {
    t.sources[0].onerror();
    assert.ok(waits.at(-1) > 5000, `${waits}`);
    await t.poll();
    t.sources[1].onopen();
    t.sources[1].onerror();
    assert.ok(waits.at(-1) < 2000, `${waits}`);
  } finally {
    global.setTimeout = real;
  }
});

console.log(`${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
