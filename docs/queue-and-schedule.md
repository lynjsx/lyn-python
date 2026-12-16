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
