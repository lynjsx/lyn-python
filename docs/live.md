# Realtime `live()` Subscriptions & `LiveHub`

Subscribe any component variable to live server updates with zero WebSocket glue code.

## Explicit or Auto-Tracked `live()`

```python
def list_tasks():
    return Task.all()

def Board():
    # Explicit channel:
    tasks = live("tasks", list_tasks())
    # Or auto-tracked from Db.Model / Db.table reads during SSR:
    # tasks = live(list_tasks())
    return <ul>{[<li key={t["id"]}>{t["title"]}</li> for t in tasks]}</ul>
```

A write with `Db.table("tasks")` in any server function, job or command is an event on `"tasks"` too. `live()` takes no
keyword arguments.

When the browser receives an event on `"tasks"`, `live.js` automatically refreshes `tasks` by calling `list_tasks()` over `/_lyn/rpc` (or directly applies the event payload if no RPC was attached).

## Deny-by-Default Channel Authorization

Register channel guards in `app/bootstrap.py` (supports exact names and `*` wildcards):

```python
from lyn import Live

Live.channel("tasks", lambda user=None: True)
Live.channel("org:*", lambda user, ch: user is not None and ch == f"org:{user['org_id']}")
```

A subscription to a table's channel needs its guard like every other one: `Live.channel("tasks", ...)`.
Unauthorized channels are silently excluded from both polling and SSE streams.

## Publishing Updates

```python
Live.notify("tasks", {"action": "create", "id": 5})
# Or from any .lynpy file:
live_notify("tasks", {"action": "create", "id": 5})
```

## Several processes

```python
# app/bootstrap.py
from lyn import Live

Live.use_database()                  # a table of your Db connection
Live.use_redis(host="127.0.0.1")     # or Redis
```

Without either, an event reaches only the pages open on the process that published it: with several web workers, or jobs in
`lynpy queue:work`, choose one.

Of a transaction that changes thousands of rows, open pages are told the first 1,000 events, then only the last one of each channel.

In development, [Lyn Studio](studio-lsp-testing.md#the-activity-tab) → **Activity → Live Hub** lists the channels and the last 50
events, whichever process published them, and can send one. For a transport of your own (`Live.use_transport(...)`), add
`listing(events, among)`, which returns the last `events` events, newest first (`{"id", "channel", "payload", "ts"}`, the payload
as JSON text), and the channel names of the last `among`; and `shared()`, which says whether other processes see them.

## Transport: Multiplexed ETag `304` + Native SSE

- `GET /_lyn/live?channels=tasks&since=0` returns `{cursor, etag, events}` with `ETag` / `If-None-Match` `304 Not Modified` support and cross-tab `BroadcastChannel` sharing.
- `GET /_lyn/live?channels=tasks&since=0&stream=1` upgrades to a live Server-Sent Events (`text/event-stream`) connection.
- One process keeps at most `max_live_streams` (200) streams open and answers `503` past that, and one client address `max_live_streams_per_client` (20), then `429`; both are `lyn.json` keys. An `EventSource` doesn't reconnect after those, so fall back to polling. The limit per client isn't applied to visitors behind a proxy that isn't in `trusted_proxies`, since they share one address.
- A stream whose client stops reading is dropped once its queue of waiting events is full.
- A stream with no authorized channel ends at once. A guard that raises an exception denies the channel.
