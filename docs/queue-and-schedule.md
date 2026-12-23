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

### Jobs in the database

```python
# app/bootstrap.py
from lyn import Queue

Queue.use_database()   # the table _lyn_jobs, of SQLite, PostgreSQL or MySQL
```

Web processes and workers on several machines then share one queue. Call it after `Db.connect()`.

### Priority, delay and the user a job is for

```python
from lyn import Auth, Live, Queue

Live.channel("job:*", Queue.job_guard())   # only the user a job was dispatched for sees its progress
Queue.dispatch("export_csv", {"project_id": 1}, owner=Auth.user()["id"], priority=10, delay=60)
```

### Jobs that outlive their worker

```python
from lyn import Queue

@Queue.define("encode", lease_seconds=300)
def encode(payload, job):
    for part in range(payload["parts"]):
        job.extend_lease()   # 300 more seconds
```

A job whose worker died is taken by another one once its lease has run out (`job.progress()` extends it too). It counts as
an attempt, so write jobs that can run twice.

### Workers

```bash
lynpy queue:work            # until SIGTERM or Ctrl+C: the job that runs is finished first
lynpy queue:work --once     # drain due jobs and exit
lynpy queue:status          # how many wait, run, are done, failed
lynpy queue:failed          # the failed ones, with their errors
lynpy queue:retry --all     # or the id of one
```

## Cron Task Scheduler (`lyn.Schedule`)

Define 5-field cron schedules in `app/bootstrap.py`:

```python
from lyn import Schedule

Schedule.every_minute("heartbeat", lambda now: print("tick", now))
Schedule.hourly("cleanup_sessions", lambda: purge_expired(), minute=15)
Schedule.daily_at("nightly_digest", "08:00", lambda: send_digests())
Schedule.weekly("weekly_backup", day=0, hhmm="02:00", fn=lambda: run_backup())
Schedule.cron("custom", "*/10 9-17 * * 1-5", lambda: sync_crm())
```

```python
from lyn import Schedule

Schedule.daily_at("tokyo_report", "08:00", lambda: send_digests(), timezone="Asia/Tokyo")
Schedule.every_minute("sync", lambda: sync_crm(), without_overlapping=True)
Schedule.job("nightly_export", "0 3 * * *", "export_csv", {"project_id": 1})   # runs in lynpy queue:work
```

`without_overlapping` skips a run while the one before goes on, in all processes that share a `Cache` store
([a folder or Redis](cache.md)): with the default store, which is each process's own, `schedule:work`, the system's cron and
**Run now** don't know of each other. A task that
raises is logged, and the others still run.

```bash
lynpy schedule:work         # keeps running, and checks every minute
lynpy schedule:list         # the tasks, and when each runs next
* * * * * cd /srv/app && lynpy schedule:run     # or from the system's cron
```

In development, [Lyn Studio](studio-lsp-testing.md#the-activity-tab) → **Activity → Schedules** shows the tasks with their next and last
run, and **Run now** runs one, due or not, in a process of its own. `lynpy serve` doesn't run tasks when they are due: keep
`lynpy schedule:work` open for that.

An expression has the five fields of cron: minute, hour, day of the month, month and weekday
(0 and 7 are Sunday), as numbers.
With a day of the month and a weekday, either is enough: `0 0 13 * 5` is the 13th and every Friday. `@hourly`, `@daily`, `@weekly`, `@monthly` and
`@yearly` stand for the usual ones. A task whose expression, time or time zone can't be read doesn't run and doesn't stop the app: `lynpy
schedule:list`, Studio and the log show what is wrong with it.

`lynpy schedule:work` runs a task that came due while another one took its time as soon as that ends, once, up to 60 minutes later.

Expressions are read as wall-clock time in the timezone of the datetime they are checked against: the server's
local time for `schedule:run`, or the zone of an aware datetime passed to `Schedule.run_due(dt)` /
`Schedule.matches(expr, dt)`. Daylight-saving changes follow Vixie cron: when clocks go back, a fixed-time entry
(`30 1 * * *`) runs once, not again in the repeated hour; when clocks go forward, an entry whose time was skipped
(`30 2 * * *`) runs in the first minute after the change. Entries whose minute or hour starts with `*` follow the
real clock.
