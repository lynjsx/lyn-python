"""The queue's leases, priorities, owners and stores: memory, a folder, a table."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Any

from lyn import Db, Live, Queue
from lyn.errors import RpcError

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class QueueCases:
    """The same tests for each store."""

    def use(self) -> None:
        raise NotImplementedError

    def setUp(self) -> None:
        Db.reset()
        Live.reset()
        Queue.reset()
        self.root = tempfile.mkdtemp(prefix="lyn_queue_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.use()
        Queue.define("echo", lambda payload, job: payload)

    def tearDown(self) -> None:
        Queue.reset()
        Live.reset()
        Db.reset()

    def claim(self, now: float) -> None:
        with Queue.manager()._guard:
            self.assertIsNotNone(Queue.manager()._claim(now))

    def test_a_job_runs_and_keeps_its_result(self) -> None:
        Queue.define("double", lambda payload, job: (job.progress(40, "half"), {"n": payload["n"] * 2})[1])
        job = Queue.dispatch("double", {"n": 21})
        self.assertEqual(Queue.progress(job)["status"], "queued")
        done = Queue.work_next()
        self.assertEqual((done["id"], done["status"], done["result"]), (job, "completed", {"n": 42}))
        self.assertEqual((Queue.progress(job)["percent"], Queue.progress(job)["message"]), (100, "half"))
        self.assertIsNone(Queue.work_next())
        self.assertIsNone(Queue.progress("job_none"))

    def test_the_highest_priority_first_then_the_oldest(self) -> None:
        ran: list[str] = []
        Queue.define("note", lambda payload, job: ran.append(payload))
        for name, priority in (("a", 0), ("b", 0), ("urgent", 10), ("later", -1)):
            Queue.dispatch("note", name, priority=priority)
        Queue.work_all()
        self.assertEqual(ran, ["urgent", "a", "b", "later"])

    def test_a_job_whose_worker_died_runs_again(self) -> None:
        Queue.define("slow", lambda payload, job: "done", lease_seconds=60, max_attempts=2)
        job = Queue.dispatch("slow")
        now = time.time()
        self.claim(now)  # a worker takes it, and is never heard of again
        self.assertIsNone(Queue.work_next(now=now + 59))
        self.assertEqual(Queue.work_next(now=now + 61)["status"], "completed")
        self.assertEqual(Queue.progress(job)["attempts"], 2)

    def test_a_job_that_kills_its_workers_ends_as_failed(self) -> None:
        Queue.define("killer", lambda payload, job: None, lease_seconds=1, max_attempts=1)
        job = Queue.dispatch("killer")
        self.claim(time.time())
        self.assertEqual(Queue.work_next(now=time.time() + 2)["status"], "failed")
        self.assertEqual((Queue.progress(job)["attempts"], Queue.failed_jobs()[0]["id"]), (1, job))

    def test_progress_and_extend_lease_keep_the_job(self) -> None:
        seen: list[Any] = []

        def long(payload: Any, job: Any) -> None:
            with Queue.manager()._guard:
                rec = Queue.manager()._load(job.id)
                rec["lease_until"] = 1.0
                Queue.manager()._persist(rec)
            job.progress(10) if payload == "progress" else job.extend_lease()
            seen.append(Queue.work_next())  # another worker

        Queue.define("long", long)
        for how in ("progress", "extend"):
            Queue.dispatch("long", how)
            self.assertEqual(Queue.work_next()["status"], "completed")
        self.assertEqual(seen, [None, None])

    def test_a_worker_that_lost_its_job_does_not_write_over_the_other(self) -> None:
        def slow(payload: Any, job: Any) -> str:
            if job.attempts == 1:
                self.assertEqual(Queue.work_next(now=time.time() + 400)["result"], "second")
                return "first"
            return "second"

        Queue.define("slow", slow)
        job = Queue.dispatch("slow")
        Queue.work_next()
        self.assertEqual(Queue.progress(job)["result"], "second")

    def test_unique_keys(self) -> None:
        first = Queue.dispatch("echo", 1, unique_key="k")
        self.assertEqual(Queue.dispatch("echo", 2, unique_key="k"), first)
        self.assertNotEqual(Queue.dispatch("echo", 3, unique_key="other"), first)
        Queue.work_all()
        second = Queue.dispatch("echo", 4, unique_key="k")
        self.assertNotEqual(second, first)

    def test_failures_retry_and_come_back(self) -> None:
        def boom(payload: Any, job: Any) -> None:
            raise RpcError("no rows")

        Queue.define("boom", boom, max_attempts=2)
        job = Queue.dispatch("boom", unique_key="b")
        with self.assertLogs("lyn", "WARNING"):
            self.assertEqual(Queue.work_next()["status"], "queued")
            self.assertEqual(Queue.work_next(now=time.time() + 10)["status"], "failed")
        self.assertEqual([j["error"] for j in Queue.failed_jobs()], ["no rows"])
        again = Queue.dispatch("boom", unique_key="b")
        self.assertEqual(Queue.retry_failed(job), 0)  # a job with that key waits already
        Queue.define("boom", lambda payload, j: "fine")
        Queue.work_all()
        self.assertEqual((Queue.progress(again)["result"], Queue.retry_failed(job)), ("fine", 1))
        self.assertEqual([j["result"] for j in Queue.work_all()], ["fine"])
        self.assertEqual({k: v for k, v in Queue.stats().items() if k != "recent"},
                         {"queued": 0, "running": 0, "completed": 2, "failed": 0})

    def test_a_result_that_is_not_json_does_not_stop_the_worker(self) -> None:
        loop: list[Any] = []
        loop.append(loop)
        Queue.define("loop", lambda payload, job: loop)
        Queue.dispatch("loop")
        self.assertEqual((Queue.work_next()["status"], Queue.stats()["completed"]), ("completed", 1))

    def test_only_the_owner_hears_of_a_job(self) -> None:
        Live.channel("job:*", Queue.job_guard())
        mine = Queue.dispatch("echo", owner=7)
        nobodys = Queue.dispatch("echo")
        self.assertTrue(Live.authorized(f"job:{mine}", {"id": 7}))
        self.assertTrue(Live.authorized(f"job:{mine}", {"id": "7"}))
        for user in ({"id": 8}, {}, None):
            self.assertFalse(Live.authorized(f"job:{mine}", user))
        self.assertFalse(Live.authorized(f"job:{nobodys}", {"id": 7}))
        self.assertFalse(Live.authorized("job:job_none", {"id": 7}))


class MemoryQueueTest(QueueCases, unittest.TestCase):
    def use(self) -> None:
        self.assertFalse(Queue.is_shared())


class SharedQueue(QueueCases):
    SETUP = ""

    def child(self, code: str) -> subprocess.Popen[str]:
        env = {**os.environ, "PYTHONPATH": REPO, "PYTHONDONTWRITEBYTECODE": "1"}
        text = f"import sys, time\nfrom lyn import Db, Live, Queue\nroot = {self.root!r}\n{self.SETUP}\n{code}"
        return subprocess.Popen([sys.executable, "-c", text], env=env, stdout=subprocess.PIPE, text=True)

    def test_jobs_are_each_run_once_by_several_workers(self) -> None:
        self.assertTrue(Queue.is_shared())
        jobs = [Queue.dispatch("echo", i) for i in range(30)]
        worker = "Queue.define('echo', lambda p, j: (time.sleep(0.002), p)[1])\nprint(len(Queue.work_all()))"
        workers = [self.child(worker) for _ in range(3)]
        counts = [int(w.communicate(timeout=60)[0]) for w in workers]
        self.assertEqual(sum(counts), 30, counts)
        self.assertEqual([Queue.progress(j)["result"] for j in jobs], list(range(30)))
        self.assertEqual({Queue.progress(j)["attempts"] for j in jobs}, {1})

    def test_a_killed_worker_s_job_goes_to_another(self) -> None:
        job = Queue.dispatch("long")
        child = self.child(
            "def long(p, j):\n    print('started', flush=True)\n    time.sleep(60)\nQueue.define('long', long, lease_seconds=0.2)\n"
            "Queue.work_next()"
        )
        self.assertEqual(child.stdout.readline(), "started\n")
        child.kill()
        child.communicate()
        Queue.define("long", lambda payload, j: "saved")
        deadline = time.time() + 10
        while Queue.work_next() is None and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual((Queue.progress(job)["result"], Queue.progress(job)["attempts"]), ("saved", 2))


class FolderQueueTest(SharedQueue, unittest.TestCase):
    SETUP = "Queue.use_directory(root + '/jobs')"

    def use(self) -> None:
        Queue.use_directory(os.path.join(self.root, "jobs"))


class DatabaseQueueTest(SharedQueue, unittest.TestCase):
    SETUP = "Db.connect(root + '/app.sqlite3', wal=True)\nQueue.use_database()\nLive.use_database()"

    def use(self) -> None:
        Db.connect(os.path.join(self.root, "app.sqlite3"), wal=True)
        Queue.use_database()
        Live.use_database()

    def test_a_worker_s_progress_reaches_the_web_process(self) -> None:
        Live.channel("job:*", lambda user, ch: True)
        job = Queue.dispatch("report")
        start = Live.cursor()
        child = self.child("Queue.define('report', lambda p, j: (j.progress(50, 'half'), 'ok')[1])\nQueue.work_next()")
        child.communicate(timeout=30)
        events = Live.events_since(start, [f"job:{job}"])["events"]
        self.assertEqual([(e["payload"]["status"], e["payload"]["percent"]) for e in events],
                         [("running", 0), ("running", 50), ("completed", 100)])

    def test_a_job_follows_the_transaction_it_is_dispatched_in(self) -> None:
        with self.assertRaises(KeyError):
            with Db.transaction():
                Queue.dispatch("echo", "undone", unique_key="k")
                raise KeyError
        self.assertIsNone(Queue.work_next())
        with Db.transaction():
            first = Queue.dispatch("echo", "kept", unique_key="k")
            self.assertEqual(Queue.dispatch("echo", "twice", unique_key="k"), first)
        self.assertEqual([j["result"] for j in Queue.work_all()], ["kept"])

    def test_dispatching_in_a_transaction_while_a_worker_runs(self) -> None:
        stop = threading.Event()
        worker = threading.Thread(target=lambda: Queue.work(stop=stop.is_set, sleep=0.001), daemon=True)
        worker.start()
        jobs = []
        for i in range(40):
            with Db.transaction():
                jobs.append(Queue.dispatch("echo", i))
        deadline = time.time() + 20
        while Queue.stats()["completed"] < 40 and time.time() < deadline:
            time.sleep(0.005)
        stop.set()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual([Queue.progress(j)["result"] for j in jobs], list(range(40)))

    def test_a_key_held_by_another_process_is_found(self) -> None:
        manager = Queue.manager()
        first = Queue.dispatch("echo", 1, unique_key="k")
        manager._with_key = lambda key, real=manager._with_key, calls=[]: (calls.append(1), None if len(calls) == 1 else real(key))[1]
        self.assertEqual(Queue.dispatch("echo", 2, unique_key="k"), first)  # seen only by the database's own index


if __name__ == "__main__":
    unittest.main()
