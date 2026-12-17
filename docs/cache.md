# Cache & Zero-Dep Redis (`lyn.Cache`)

`lyn.Cache` ships three zero-dependency stores behind one API:

- `Cache.MemoryStore()` — default thread-safe in-process store with TTL
- `Cache.FileStore(dir)` — disk-backed JSON cache across restarts
- `Cache.RedisStore(host, port, password, prefix)` — pure-Python TCP RESP2 Redis client (no `redis-py` required!)

## Basic Usage

```python
from lyn import Cache

Cache.put("stats:home", {"users": 42}, ttl=60)
stats = Cache.get("stats:home")

# Compute and cache on miss
report = Cache.remember("report:daily", lambda: build_daily_report(), ttl=300)

# Atomic counters
hits = Cache.increment("page:hits", by=1, ttl=3600)

# Set only if the key isn't there yet, in one step: one of several callers gets True
if Cache.add(f"used-token:{token_id}", 1, ttl=3600):
    accept_single_use_token()

Cache.forget("stats:home")
Cache.flush()
```

`Cache.flush()` keeps the entries that hold a refusal (logged-out sessions, used service mesh nonces, `@rate_limit` and
login counts), so clearing the
cache never lets one back in. `increment` and `add` are atomic across processes with `FileStore` and `RedisStore`
(on Windows, `FileStore` locks between threads only). A custom store passed to `Cache.use()` should have `add` too.
`FileStore` deletes expired files as it writes, at most once a minute.

## Switching Drivers

```python
# File-backed cache
Cache.use(Cache.FileStore(".lyn-cache/store"))

# Pure-Python RESP2 Redis
Cache.use(Cache.RedisStore(host="127.0.0.1", port=6379, prefix="myapp:"))
```
