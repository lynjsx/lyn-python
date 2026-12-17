# Durable Job Queue, Live `job_progress()` & Cron Scheduler

## Durable Job Queue (`lyn.Queue`)

Run background jobs with retries, exponential backoff, `unique_key` deduplication, dead-letter tracking, and live UI progress streaming over `LiveHub`.

```python
from lyn import Queue, Live

# Optional: persist jobs as JSON files across restarts
Queue.use_directory(".lyn-cache/jobs")
# A job's progress (and result) goes to the channel "job:<id>". Job ids are 128-bit random, but authorize the
# channel for the user who started the job rather than for everyone, e.g. by keeping job ids in their session:
Live.channel("job:*", lambda user, ch: user is not None and ch[4:] in user.get("jobs", []))

@Queue.define("export_csv", max_attempts=3)
def export_csv(payload, job):
    job.progress(25, "Querying rows...")
    job.progress(75, "Writing CSV...")
    job.progress(100, "Ready!")
    return {"file": f"/exports/{payload['project_id']}.csv"}
```

Dispatch from a server function and stream live progress in `.lynpy`:

```python
def start_export(project_id: int) -> str:
    return dispatch_job("export_csv", {"project_id": project_id}, unique_key=f"export:{project_id}")

def ExportProgress(job_id: str):
    status = live(f"job:{job_id}", job_progress(job_id))
    return <progress max="100" value={status["percent"] if status else 0} />
```

In production (`LYN_ENV` / `APP_ENV` = `production`) `job_progress()` and the `job:<id>` channel give a failed job's
error as `Internal Server Error`, because the exception's text can hold a path, SQL or a password. Raise
`lyn.errors.RpcError("The file has no rows")` for a message the visitor should see. `Queue.failed_jobs()` and
`Queue.stats()` have the real error.

Several worker processes may share one `Queue.use_directory()` folder: each job is claimed by one of them, and
`unique_key` holds across all of them (on Windows, only within one process).

Run workers via CLI:

```bash
lynpy queue:work            # continuous worker
lynpy queue:work --once     # drain due jobs and exit
```

## Cron Task Scheduler (`lyn.Schedule`)

Define 5-field cron schedules in `bootstrap.py`:

```python
from lyn import Schedule

Schedule.every_minute("heartbeat", lambda now: print("tick", now))
Schedule.hourly("cleanup_sessions", lambda: purge_expired(), minute=15)
Schedule.daily_at("nightly_digest", "08:00", lambda: send_digests())
Schedule.weekly("weekly_backup", day=0, hhmm="02:00", fn=lambda: run_backup())
Schedule.cron("custom", "*/10 9-17 * * 1-5", lambda: sync_crm())
```

Invoke from system cron or a container sidecar:

```bash
* * * * * cd /srv/app && lynpy schedule:run
```

Expressions are read as wall-clock time in the timezone of the datetime they are checked against: the server's
local time for `schedule:run`, or the zone of an aware datetime passed to `Schedule.run_due(dt)` /
`Schedule.matches(expr, dt)`. Daylight-saving changes follow Vixie cron: when clocks go back, a fixed-time entry
(`30 1 * * *`) runs once, not again in the repeated hour; when clocks go forward, an entry whose time was skipped
(`30 2 * * *`) runs in the first minute after the change. Entries whose minute or hour starts with `*` follow the
real clock.
