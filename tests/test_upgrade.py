"""A database that lyn-python 0.7.3 made and filled is opened by this version: nothing in it is lost, and it goes on.

The other tests all begin with a new database, so they can't see a table or a row that only an older version made."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import time
import unittest

from lyn import Auth, Db, Live, Permissions, Queue
from lyn.migrations import Migrator

# What an app of `lynpy new --preset=saas` left behind with 0.7.3; {now} is the clock when the test runs
OLD = r"""
CREATE TABLE _lyn_migrations (name VARCHAR(255) PRIMARY KEY, applied_at TEXT NOT NULL,
  batch INTEGER NOT NULL DEFAULT 1);
CREATE TABLE "users" ("id" INTEGER PRIMARY KEY AUTOINCREMENT, "email" VARCHAR(255) NOT NULL UNIQUE,
  "password_hash" VARCHAR(255) NOT NULL, "role" VARCHAR(40) NOT NULL DEFAULT 'member',
  "created_at" DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "updated_at" DATETIME NULL);
CREATE TABLE "lyn_permission_objects" (id INTEGER PRIMARY KEY AUTOINCREMENT, perm_key TEXT NOT NULL UNIQUE,
  label TEXT NOT NULL DEFAULT '', category TEXT NOT NULL DEFAULT 'General', description TEXT,
  is_custom INTEGER NOT NULL DEFAULT 1, created_at TEXT, updated_at TEXT);
CREATE TABLE "lyn_roles" (id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
  description TEXT, is_system INTEGER NOT NULL DEFAULT 0, created_at TEXT, updated_at TEXT);
CREATE TABLE "lyn_role_permissions" (id INTEGER PRIMARY KEY AUTOINCREMENT, role_id INTEGER NOT NULL,
  permission_key TEXT NOT NULL, UNIQUE(role_id, permission_key));
CREATE TABLE "lyn_user_groups" (id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL, description TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE "lyn_user_group_members" (id INTEGER PRIMARY KEY AUTOINCREMENT, group_id INTEGER NOT NULL,
  user_id TEXT NOT NULL, UNIQUE(group_id, user_id));
CREATE TABLE "lyn_group_roles" (id INTEGER PRIMARY KEY AUTOINCREMENT, group_id INTEGER NOT NULL,
  role_id INTEGER NOT NULL, UNIQUE(group_id, role_id));
CREATE TABLE "lyn_user_roles" (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL,
  role_id INTEGER NOT NULL, UNIQUE(user_id, role_id));
CREATE TABLE "_lyn_jobs" ("id" VARCHAR(40) NOT NULL UNIQUE, "name" VARCHAR(190) NOT NULL,
  "status" VARCHAR(20) NOT NULL, "percent" INTEGER NOT NULL, "attempts" INTEGER NOT NULL,
  "max_attempts" INTEGER NOT NULL, "priority" INTEGER NOT NULL, "available_at" REAL NOT NULL,
  "created_at" REAL NOT NULL, "lease_until" REAL NULL, "unique_key" TEXT NULL,
  "active_key" VARCHAR(64) NULL UNIQUE, "owner" VARCHAR(190) NULL, "payload" TEXT NULL, "message" TEXT NULL,
  "error" TEXT NULL, "public_error" TEXT NULL, "result" TEXT NULL, "extra" TEXT NULL);
CREATE INDEX "_lyn_jobs_status_available_at_index" ON "_lyn_jobs" ("status", "available_at");
CREATE TABLE "_lyn_live_events" ("id" INTEGER PRIMARY KEY AUTOINCREMENT, "channel" VARCHAR(190) NOT NULL,
  "payload" TEXT NULL, "created_at" INTEGER NOT NULL);
CREATE INDEX "_lyn_live_events_channel_id_index" ON "_lyn_live_events" ("channel", "id");
CREATE INDEX "_lyn_live_events_created_at_index" ON "_lyn_live_events" ("created_at");
INSERT INTO _lyn_migrations VALUES ('20261223160735_create_users', '2026-12-23T16:08:19.578036+00:00', 1),
  ('20261224000001_notes', '2026-12-23T16:08:19.578492+00:00', 1);
INSERT INTO users VALUES (1, 'ann@x.example', 'x', 'admin', '2026-12-23 16:08:19', NULL), (2, 'ed@x.example', 'x',
  'editor', '2026-12-23 16:08:19', NULL), (3, 'greta@x.example', 'x', 'member', '2026-12-23 16:08:19', NULL), (4,
  'sue@x.example', 'x', 'support', '2026-12-23 16:08:20', NULL), (5, 'una@x.example', 'x', 'member',
  '2026-12-23 16:08:20', NULL);
INSERT INTO lyn_permission_objects VALUES (1, 'refunds.issue', 'Issue refunds', 'Refunds', '', 1,
  '2026-12-23 16:08:20', NULL);
INSERT INTO lyn_roles VALUES (1, 'editor', 'Editor', 'writes', 0, '2026-12-23 16:08:20', NULL), (2, 'manager',
  'Manager', '', 0, '2026-12-23 16:08:20', NULL);
INSERT INTO lyn_role_permissions VALUES (1, 1, 'pages.edit'), (2, 1, 'reports.view'), (3, 2, 'refunds.*');
INSERT INTO lyn_user_groups VALUES (1, 'helpers', 'Helpers', '', '2026-12-23 16:08:20', NULL);
INSERT INTO lyn_user_group_members VALUES (1, 1, '3');
INSERT INTO lyn_group_roles VALUES (1, 1, 2);
INSERT INTO lyn_user_roles VALUES (1, '5', 2);
INSERT INTO _lyn_jobs VALUES ('job_00d17c4e8ac2fec47f6f7f161a14fb8f', 'boom', 'failed', 0, 1, 1, 0, {now}, {now},
  NULL, NULL, NULL, NULL, '{"x": 1}', 'Failed: no luck', 'no luck', NULL, 'null', 'null'),
  ('job_c2c1d1ead5d8ee8b5b4b83fde3b5226e', 'note', 'queued', 0, 0, 3, 0, {now}, {now}, NULL, NULL, NULL, NULL,
  '{"text": "waiting \u00e9"}', 'Queued', NULL, NULL, 'null', 'null'), ('job_639c2d2a75cfc398ee754dc75a83fa91',
  'note', 'queued', 0, 0, 3, 0, 4102444800, {now}, NULL, NULL, NULL, NULL, '{"text": "delayed"}', 'Queued', NULL,
  NULL, 'null', 'null'), ('job_498a345d8babb8d2eb25d0d130f9596d', 'note', 'queued', 0, 0, 3, 0, {now}, {now}, NULL,
  'u1', 'bb82030dbc2bcaba32a90bf2e207a84a856fc5f033b77c480836ab6f77f40f19', '2', '{"text": "unique"}', 'Queued',
  NULL, NULL, 'null', 'null'), ('job_d6e956f43cd174974a510b569199127b', 'note', 'queued', 0, 0, 3, 5, {now}, {now},
  NULL, NULL, NULL, NULL, '{"text": "mails"}', 'Queued', NULL, NULL, 'null', 'null');
INSERT INTO _lyn_live_events VALUES (15, 'news', '{"n": 0}', {now}), (16, 'news', '{"n": 1}', {now}), (17, 'news',
  '{"n": 2}', {now}), (18, 'news', '{"n": 3}', {now}), (19, 'news', '{"n": 4}', {now});
"""


class UpgradeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.reset()
        self.addCleanup(self.reset)
        self.root = tempfile.mkdtemp(prefix="lyn_upgrade_")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.path = os.path.join(self.root, "app.sqlite3")
        old = sqlite3.connect(self.path)
        old.executescript(OLD.replace("{now}", str(int(time.time()))))
        old.close()

    @staticmethod
    def reset() -> None:
        for part in (Queue, Live, Permissions, Auth, Db):
            part.reset()

    def start(self) -> None:
        self.reset()
        Db.connect(self.path, wal=True, foreign_keys=True)
        Queue.use_database()
        Live.use_database()
        Live.channel("news", lambda user, name: True)
        Permissions.ensure_tables()

    def test_roles_jobs_and_events_are_still_there(self) -> None:
        for _ in range(2):  # a start may leave something behind that the next one can't take
            self.start()
            may = {u["email"].split("@")[0]: Permissions.effective_permissions(u) for u in Db.table("users").order_by("id").get()}
            # By the account's role, the group, no role that exists, and a role of their own
            self.assertEqual(may, {"ann": [], "ed": ["pages.edit", "reports.view"], "greta": ["refunds.*"], "sue": [], "una": ["refunds.*"]})
            self.assertEqual([r["groupIds"] for r in Permissions.list_roles()], [[], [1]])
            self.assertEqual([g["memberIds"] for g in Permissions.list_user_groups()], [["3"]])
            self.assertEqual(Queue.manager().counts(), {"pending": 3, "delayed": 1, "reserved": 0, "failed": 1})
            self.assertEqual([(j["error"], j["error_class"]) for j in Queue.failed_jobs()], [("no luck", None)])
            self.assertEqual(Live.cursor(), 19)

    def test_the_jobs_run_once(self) -> None:
        self.start()
        ran: list[str] = []
        Queue.define("note", lambda payload, job: ran.append(payload["text"]))
        Queue.define("boom", lambda payload, job: ran.append("boom"))
        unique = next(j["id"] for j in Queue.manager().records() if j["unique_key"] == "u1")
        self.assertEqual(Queue.dispatch("note", {"text": "again"}, unique_key="u1"), unique)
        self.assertEqual(Queue.manager().owner_of(unique), "2")
        Queue.work_all()
        self.assertEqual((ran[0], sorted(ran)), ("mails", ["mails", "unique", "waiting é"]))  # (the priority first)
        self.assertNotEqual(Queue.dispatch("note", {"text": "again"}, unique_key="u1", delay=60), unique)
        self.assertEqual(Queue.retry_failed(), 1)
        ran.clear()
        Queue.work_all()
        self.assertEqual((ran, Queue.failed_jobs()), (["boom"], []))
        self.assertEqual(Queue.manager().counts()["delayed"], 2)

    def test_a_page_that_was_open_gets_the_next_event_only(self) -> None:
        self.start()
        self.assertGreater(Live.notify("news", {"n": 5}).id, 19)
        self.assertEqual([e["payload"] for e in Live.events_since(19, ["news"])["events"]], [{"n": 5}])

    def test_only_the_waiting_migration_runs(self) -> None:
        self.start()
        folder = os.path.join(self.root, "migrations")
        os.mkdir(folder)
        for name in ("20261223160735_create_users", "20261224000001_notes", "20261224000002_more"):
            with open(os.path.join(folder, f"{name}.sql"), "w", encoding="utf-8") as f:
                f.write(f'CREATE TABLE "made_{name}" (id INTEGER);\n')
        migrator = Migrator(Db.connection())
        self.assertEqual(migrator.run_dir(folder), ["20261224000002_more"])
        self.assertEqual([m["batch"] for m in migrator.status(folder)], [1, 1, 2])
