"""Simulate device loss, memory divergence and online SQLite backups without Drive."""
from contextlib import closing
import fcntl
import os
from pathlib import Path
import shutil
import sqlite3
import unittest
from unittest.mock import patch
from uuid import uuid4

import codex_sync
import memory_sync
import snapshots
from test_sync import Fixture, event, turn


class RecoveryTest(Fixture):
    def setUp(self):
        super().setUp()
        self.c = self.root / "replacement"
        self.safe = self.root / "password-manager"
        self.profile = self.a / ".config/codex-sync/settings.json"
        self.mem = Path(".codex/memories/MEMORY.md")
        self.ma = self.a / self.mem
        self.mb = self.b / self.mem
        self.ma.parent.mkdir()
        self.ma.write_text("shared v1 notes")

    def setup_group(self):
        self.cli(self.a, "setup", "--peer", self.b / ".config/codex-sync/device.pub",
                 "--code-file", self.safe, "--replace")
        self.cli(self.b, "join", self.profile, "--replace")

    def test_loss_of_both_laptops(self):
        self.setup_group()
        self.assertEqual(self.safe.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.safe.read_text().startswith("CS1."))
        for home in self.a, self.b:
            profile = home / ".config/codex-sync/settings.json"
            self.assertEqual(profile.read_bytes(), self.profile.read_bytes())
            self.assertNotIn(b"AGE-SECRET", profile.read_bytes())
            self.assertNotIn(b"CS1.", profile.read_bytes())
        third = self.root / "stranger"
        self.cli(third, "init")
        self.cli(third, "join", self.profile, status=1)
        hidden = self.ma.parent / ".git/config"
        hidden.parent.mkdir()
        hidden.write_text("local only")
        nested = self.ma.parent / "extensions/ad_hoc/notes/one.md"
        nested.parent.mkdir(parents=True)
        nested.write_text("private note")
        self.start()
        self.assertFalse((self.mb.parent / ".git").exists())
        self.assertEqual(self.mb.read_bytes(), self.ma.read_bytes())
        self.right.write_bytes(self.raw + turn("last turn on B"))
        self.mb.write_text("latest from B")
        expected = self.right.read_bytes()
        self.cli(self.b, "sync")
        self.assertEqual(len(self.objects()), 1)
        for obj in self.drive.rglob("*.age"):
            self.assertFalse(any(x in obj.read_bytes() for x in
                                 (b"private note", b"latest from B", b"last turn on B")))
        shutil.rmtree(self.a)
        shutil.rmtree(self.b)
        dest = self.c / ".codex"
        self.cli(self.c, "restore", dest, "--code-file", self.safe)
        self.assertEqual((dest / self.path).read_bytes(), expected)
        self.assertEqual((self.c / self.mem).read_text(), "latest from B")
        self.assertEqual((dest / nested.relative_to(self.a / ".codex")).read_text(), "private note")
        self.assertEqual((dest / "memory-settings.toml").read_text(), memory_sync.CONFIG)
        self.assertFalse((dest / "config.toml").exists())
        self.assertFalse((self.c / ".config/codex-sync").exists())
        self.cli(self.c, "restore", dest, "--code-file", self.safe, status=1)

    def test_solo_then_two_devices(self):
        solo = self.root / "solo"
        older = str(uuid4())
        path = self.path.with_name(self.path.name.replace(self.tid, older))
        old = event("session_meta", id=older) + turn("only in the old archive", days=130)
        (self.a / ".codex" / path).write_bytes(old)
        self.cli(self.a, "setup", "--code-file", solo, "--replace")
        self.cli(self.a, "sync")
        (self.a / ".codex" / path).unlink()
        self.cli(self.a, "sync")
        staged = self.root / "migration"
        self.cli(self.a, "restore", staged)
        self.cli(self.a, "setup", "--code-file", self.safe, status=1)
        self.assertFalse(self.safe.exists())
        self.setup_group()
        with patch.dict(os.environ, self.env(self.a)):
            self.assertEqual(codex_sync.sync(self.profile.parent, staged,
                                            self.a / ".local/state/codex-sync", False), 0)
        self.start()
        self.assertEqual(len(self.objects()), 4)  # separate groups, both recoverable
        self.assertFalse((self.b / ".codex" / path).exists())
        self.cli(self.c, "restore", self.root / "second", "--code-file", self.safe)
        self.assertEqual((self.root / "second" / path).read_bytes(), old)
        self.cli(self.c, "restore", self.root / "first", "--code-file", solo)
        self.assertEqual((self.root / "first" / self.path).read_bytes(), self.raw)
        self.cli(self.b, "restore-memories", self.root / "notes")
        self.assertEqual((self.root / "notes/memory-settings.toml").read_text(), memory_sync.CONFIG)
        self.assertFalse((self.root / "notes/sessions").exists())
        self.safe.chmod(0o644)
        self.cli(self.c, "restore", self.root / "bad", "--code-file", self.safe, status=1)
        self.assertFalse((self.root / "bad").exists())

    def test_dependency_and_full_archive(self):
        parent = str(uuid4())
        ancestor = Path("archived_sessions") / self.path.name.replace(self.tid, parent)
        old = event("session_meta", id=parent) + turn("source", days=110)
        data = (event("session_meta", id=self.tid,
                      history_base=dict(thread_id=parent, end_byte_offset=len(old))) +
                turn("child"))
        self.left.write_bytes(data + event("event_msg", type="task_started") + b'{"partial":')
        a = self.a / ".codex"
        (a / ancestor).parent.mkdir()
        (a / ancestor).write_bytes(old)
        other = str(uuid4())
        archived = Path("archived_sessions") / self.path.name.replace(self.tid, other)
        (a / archived).write_bytes(event("session_meta", id=other) + turn("archived"))
        self.cli(self.a, "sync")
        self.cli(self.b, "pull")
        self.assertEqual(self.right.read_bytes(), data)
        self.assertEqual((self.b / ".codex" / ancestor).read_bytes(), old)
        self.assertFalse((self.b / ".codex" / archived).exists())
        out = self.root / "rescue"
        self.cli(self.b, "restore", out)
        self.assertEqual((out / self.path).read_bytes(), self.left.read_bytes().split(b'{"partial":')[0])
        self.assertEqual((out / archived).read_bytes(), (a / archived).read_bytes())
        self.assertEqual(len(self.objects()), 3)

    def test_divergence_and_resolution(self):
        self.start()
        self.ma.write_text("A version")
        self.mb.write_text("B version")
        self.cli(self.a, "sync")
        self.cli(self.b, "sync", status=2)
        copies = list(self.b.rglob("memory-conflicts/*/MEMORY.md"))
        self.assertCountEqual([c.read_text() for c in copies], ["A version", "B version"])
        self.assertEqual(self.mb.read_text(), "B version")
        self.ma.write_text("A changed again")
        self.cli(self.a, "sync")
        self.cli(self.b, "resolve-memories", "remote", status=1)
        self.assertEqual(self.mb.read_text(), "B version")
        self.cli(self.b, "pull", status=2)
        self.cli(self.b, "resolve-memories", "local")
        self.cli(self.a, "pull")
        self.assertEqual(self.ma.read_text(), "B version")
        self.ma.write_text("local A")
        self.mb.write_text("chosen B")
        self.cli(self.b, "sync")
        self.cli(self.a, "pull", status=2)
        self.cli(self.a, "resolve-memories", "remote")
        self.assertEqual(self.ma.read_text(), "chosen B")
        self.assertEqual(len(list(self.drive.rglob("memories/*.age"))), 1)
        self.assertEqual(len(list(self.drive.rglob("memory-format/*.age"))), 1)

    def test_partial_recovery_and_missing_index(self):
        self.setup_group()
        other = str(uuid4())
        second = self.path.with_name(self.path.name.replace(self.tid, other))
        (self.a / ".codex" / second).write_bytes(event("session_meta", id=other) + turn("second"))
        self.cli(self.a, "sync")
        damaged = self.objects()[0]
        original = damaged.read_bytes()
        damaged.write_bytes(b"damaged")
        out = self.root / "partial"
        self.cli(self.c, "restore", out, "--code-file", self.safe, status=2)
        self.assertEqual(len(list(out.rglob("*.jsonl"))), 1)
        self.assertTrue((out / "memories/MEMORY.md").is_file())
        damaged.write_bytes(original)
        index, = self.drive.rglob("sessions/*.age")
        index.unlink()
        self.cli(self.b, "pull", status=1)
        self.cli(self.a, "sync", status=1)
        out = self.root / "unindexed-restore"
        self.cli(self.c, "restore", out, "--code-file", self.safe, status=2)
        self.assertEqual(len(list((out / "unindexed").rglob("*.jsonl"))), 2)

    def test_memory_guards(self):
        self.start()
        self.ma.write_text("changed")
        self.cli(self.a, "sync")
        local = self.mb.parent / ".git/config"
        local.parent.mkdir()
        local.write_text("keep local")
        with (self.b / ".codex/memories.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.cli(self.b, "pull", status=3)
            self.assertEqual(self.mb.read_text(), "shared v1 notes")
        with (self.b / ".codex/thread-writer-locks" / (self.tid + ".lock")).open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.cli(self.b, "pull", status=3)
            self.assertEqual(self.mb.read_text(), "shared v1 notes")
        cfg = self.b / ".codex/config.toml"
        cfg.write_text('[memories]\nversion = "v2"\n')
        self.cli(self.b, "pull", status=1)
        self.assertEqual(self.mb.read_text(), "shared v1 notes")
        cfg.write_text(memory_sync.CONFIG)
        self.cli(self.b, "pull")
        self.assertEqual(self.mb.read_text(), "changed")
        self.assertEqual(local.read_text(), "keep local")
        self.mb.unlink()
        self.cli(self.b, "sync", status=2)
        self.cli(self.b, "resolve-memories", "remote")
        self.assertEqual(self.mb.read_text(), "changed")

    def test_sqlite_wal_rotation_and_recovery(self):
        self.setup_group()
        a = self.a / ".codex"
        (a / "logs_2.sqlite").write_text("excluded")
        for name in snapshots.DATABASES[1:]:
            with closing(sqlite3.connect(a / name)) as db:
                db.execute("CREATE TABLE info(x)")
        with closing(sqlite3.connect(a / "state_5.sqlite")) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE info(x)")
            for day in (1, 1, 2, 3):
                db.execute("INSERT INTO info VALUES (?)", (day,))
                db.commit()
                with patch.dict(os.environ, self.env(self.a)), patch.object(snapshots, "datetime") as clock:
                    clock.now.return_value.date.return_value.isoformat.return_value = f"2026-12-0{day}"
                    code = codex_sync.sync(self.profile.parent, a, self.a / ".local/state/codex-sync", False)
                    self.assertEqual(code, 0)
                self.assertEqual(len(list(self.drive.rglob("data/*.age"))), min(day, 2))
                if day == 1 and db.execute("SELECT COUNT(*) FROM info").fetchone()[0] == 2:
                    self.cli(self.b, "restore-db", self.root / "once")
                    once, = (self.root / "once").rglob("state_5.sqlite")
                    with closing(sqlite3.connect(once)) as check:
                        self.assertEqual(check.execute("SELECT x FROM info").fetchall(), [(1,)])
        self.cli(self.b, "pull")
        self.assertFalse(list((self.b / ".codex").glob("*.sqlite")))
        with closing(sqlite3.connect(self.b / ".codex/goals_1.sqlite")) as db:
            db.execute("CREATE TABLE other(x)")
        self.cli(self.b, "sync")
        self.assertEqual(len(list(self.drive.rglob("data/*.age"))), 3)
        shutil.rmtree(self.a)
        shutil.rmtree(self.b)
        for day, flags in [(3, []), (2, ["--previous"])]:
            out = self.root / f"db-{day}"
            self.cli(self.c, "restore-db", out, "--code-file", self.safe, *flags)
            self.assertEqual(len(list(out.iterdir())), 2 if day == 3 else 1)
            path, = out.rglob("state_5.sqlite")
            self.assertEqual(path.parent.name, f"2026-12-0{day}")
            self.assertCountEqual([x.name for x in path.parent.iterdir()], snapshots.DATABASES)
            with closing(sqlite3.connect(path)) as check:
                self.assertEqual(check.execute("SELECT x FROM info").fetchall(),
                                 [(1,), (1,), (2,), (3,)][:day+1])
        self.assertFalse((self.c / ".codex").exists())

    def test_enrollment_guard_does_not_block_sessions(self):
        with closing(sqlite3.connect(self.a / ".codex/state_5.sqlite")) as db:
            db.execute("CREATE TABLE remote_control_enrollments(token)")
            db.execute("INSERT INTO remote_control_enrollments VALUES ('private')")
            db.commit()
        self.cli(self.a, "sync", status=1)
        self.assertFalse(list(self.drive.rglob("data/*.age")))
        self.cli(self.b, "pull")
        self.assertEqual(self.right.read_bytes(), self.raw)


if __name__ == "__main__":
    unittest.main()
