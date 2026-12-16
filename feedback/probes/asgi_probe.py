import asyncio, os, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from lyn import App, Project, Config
from lyn.runtime.live_hub import LiveHub
d = tempfile.mkdtemp(); os.makedirs(d + "/ui/pages"); open(d + "/ui/pages/index.lynpy", "w").write("def Index():\n    return <p>hi</p>\n")
app = App(Project(Config.load_file(d))); LiveHub.channel("pub", lambda u=None: True)
async def main():
    async def recv(): return {"type": "http.request", "body": b"", "more_body": False}
    async def send(m): pass
    scope = {"type": "http", "method": "GET", "path": "/_lyn/live", "query_string": b"channels=pub&stream=1&timeout=1.5", "headers": []}
    async def other_request():
        t0 = time.monotonic(); await asyncio.sleep(0.05); return time.monotonic() - t0
    t0 = time.monotonic()
    sse = asyncio.create_task(app.asgi(scope, recv, send))
    await asyncio.sleep(0.05)  # another request's 50ms await, while the SSE client is connected
    lat = time.monotonic() - t0
    await sse
    print(f"[{'VULNERABLE' if lat > 1.0 else 'ok'}] asgi-sse-blocks-loop: a 50ms sleep took {lat:.2f}s while one SSE client was connected")
asyncio.run(main())
