// Minimal Chrome DevTools Protocol driver (Node 22+, global WebSocket).
// usage: node cdp.mjs steps.json   (steps: [{"nav": url} | {"eval": js} | {"sleep": ms}])
// Chrome must be listening on 127.0.0.1:9239 (started by run-chrome.sh).
import fs from 'node:fs';
const steps = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const list = await (await fetch('http://127.0.0.1:9239/json/new?about:blank', { method: 'PUT' })).json();
const ws = new WebSocket(list.webSocketDebuggerUrl);
await new Promise(r => ws.addEventListener('open', r));
let id = 0; const pending = new Map(); const logs = []; let loadWaiters = [];
ws.addEventListener('message', ev => {
  const m = JSON.parse(ev.data);
  if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); return; }
  if (m.method === 'Runtime.consoleAPICalled') logs.push('console.' + m.params.type + ': ' + m.params.args.map(a => a.value ?? a.description).join(' '));
  if (m.method === 'Runtime.exceptionThrown') logs.push('EXCEPTION: ' + (m.params.exceptionDetails.exception?.description || m.params.exceptionDetails.text));
  if (m.method === 'Page.loadEventFired') { loadWaiters.forEach(f => f()); loadWaiters = []; }
});
const send = (method, params = {}) => new Promise(r => { const i = ++id; pending.set(i, r); ws.send(JSON.stringify({ id: i, method, params })); });
await send('Page.enable'); await send('Runtime.enable');
const out = [];
for (const s of steps) {
  if (s.nav) { const p = new Promise(r => loadWaiters.push(r)); await send('Page.navigate', { url: s.nav }); await Promise.race([p, new Promise(r => setTimeout(r, 15000))]); out.push({ nav: s.nav }); }
  else if (s.sleep) await new Promise(r => setTimeout(r, s.sleep));
  else if (s.eval) {
    const r = await send('Runtime.evaluate', { expression: '(async()=>{' + s.eval + '})()', awaitPromise: true, returnByValue: true, timeout: 120000 });
    out.push(r.result?.exceptionDetails ? { error: r.result.exceptionDetails.exception?.description } : { value: r.result?.result?.value });
  }
}
console.log(JSON.stringify({ out, logs }, null, 1));
await send('Target.closeTarget', { targetId: list.id }).catch(() => {});
ws.close(); process.exit(0);
