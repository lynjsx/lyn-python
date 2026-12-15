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

Cache.forget("stats:home")
Cache.flush()
```

## Switching Drivers

```python
# File-backed cache
Cache.use(Cache.FileStore(".lyn-cache/store"))

# Pure-Python RESP2 Redis
Cache.use(Cache.RedisStore(host="127.0.0.1", port=6379, prefix="myapp:"))
```
