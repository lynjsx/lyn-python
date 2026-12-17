'use strict';

// Loads a page the framework rendered, in the fake browser, and clicks through it: what does a visitor see after each
// step?
//   node drive.js /dev/stdin <runtime/dist>   with { pages, start, clicks: [id, ...] } as JSON
// `pages` maps a path to { status, headers, body } as the app answered it. Prints a JSON list, one entry for the page
// as loaded and one per click: { html, title, head, errors, left } (html: <main>, without comments and the attributes
// and wrappers of islands; left: the URLs the page went to; { missing: id } when there is no such element).

const fs = require('fs');
const path = require('path');
const { installBrowser, settle, serialize } = require('./fake-browser.js');

const job = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const runtime = path.join(path.resolve(process.argv[3]), 'lyn.js');
const clean = (html) => html.replace(/<script[^]*?<\/script>|<!--[^]*?-->/g, '').replace(/ data-[\w-]+="[^"]*"/g, '');

console.error = () => {};
(async () => {
  const b = installBrowser(job.pages, job.start);
  b.start(runtime);
  await settle();
  const seen = () => ({
    html: clean(serialize(document.querySelector('main'))),
    title: document.title,
    head: clean(serialize(document.head)),
    errors: b.errors.map((e) => String((e.error && e.error.message) || e.message)),
    left: [...b.fullLoads],
  });
  const out = [seen()];
  for (const id of job.clicks) {
    const el = document.querySelector('[id="' + id + '"]');
    if (el) el.click();
    await settle(8);
    out.push(el ? seen() : { missing: id });
  }
  console.log(JSON.stringify(out));
})().catch((e) => { console.log((e && e.stack) || String(e)); process.exit(1); });
