"""Integration tests with real age, ssh-keygen, zstd and a local rclone alias."""
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import codex_sync
import conversations
import sync_store

ROOT = Path(__file__).resolve().parent
CLI = ROOT / "codex_sync.py"


def event(kind, days=0, **payload):
    timestamp = datetime.now(timezone.utc) - timedelta(days=days)
    return (json.dumps(dict(timestamp=timestamp.isoformat(), type=kind, payload=payload)) + "\n").encode()


def turn(text, days=0):
    return event("event_msg", type="task_started", days=days) + event(
        "event_msg", type="task_complete", last_agent_message=text, days=days)


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.drive = self.root / "drive"
        self.drive.mkdir()
        self.conf = self.root / "rclone.conf"
        self.conf.write_text(f"[gdrive-personal]\ntype = alias\nremote = {self.drive}\n")
        self.a, self.b = self.root / "a", self.root / "b"
        self.tid = str(uuid4())
        self.path = Path(f"sessions/2026/12/21/rollout-2026-12-21T11-00-00-{self.tid}.jsonl")
        self.raw = event("session_meta", id=self.tid) + turn("private text")
        for home in self.a, self.b:
            (home / ".codex/sessions").mkdir(parents=True)
            self.cli(home, "init")
        for home, peer in ((self.a, self.b), (self.b, self.a)):
            self.cli(home, "pair", peer / ".config/codex-sync/device.pub")
        self.left = self.a / ".codex" / self.path
        self.left.parent.mkdir(parents=True)
        self.left.write_bytes(self.raw)
        self.right = self.b / ".codex" / self.path

    def env(self, home):
        return dict(HOME=str(home), PATH=os.environ["PATH"], LANG="C.UTF-8",
                    CODEX_HOME=str(home / ".codex"), RCLONE_CONFIG=str(self.conf))

    def cli(self, home, *args, status=0):
        result = subprocess.run([CLI, *args], env=self.env(home), capture_output=True, text=True)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result.stdout

    def objects(self):
        return list(self.drive.rglob("archive/*.age"))

    def start(self):
        self.cli(self.a, "sync")
        self.cli(self.b, "pull")
        self.assertEqual(self.raw, self.right.read_bytes())


class SyncTest(Fixture):
    def test_solo_launch_is_local_but_full_pull_and_sync_contact_drive(self):
        self.cli(self.a, "setup", "--code-file", self.root / "safe", "--replace")
        self.cli(self.a, "sync")
        self.conf.rename(self.root / "offline")
        self.assertIn("one laptop", self.cli(self.a, "pull"))
        self.cli(self.a, "pull", "--full", status=1)
        self.cli(self.a, "pull", status=1)  # failure invalidated the shortcut
        (self.root / "offline").rename(self.conf)
        self.assertIn("Imported", self.cli(self.a, "sync"))
        self.assertIn("one laptop", self.cli(self.a, "pull"))
        self.conf.rename(self.root / "offline")
        self.cli(self.a, "sync", status=1)

    def test_paired_launch_lists_once_and_notices_peer_edits(self):
        left = self.a / ".codex/memories/MEMORY.md"
        left.parent.mkdir()
        left.write_text("shared")
        self.start()
        self.cli(self.b, "sync")
        real_call = sync_store.Store.call
        calls = []

        def count(store, *args):
            calls.append(args[0])
            return real_call(store, *args)

        with patch.dict(os.environ, self.env(self.b)), patch.object(sync_store.Store, "call", count), \
                patch.object(conversations, "read_local", side_effect=AssertionError("read transcript")), \
                patch.object(codex_sync.memory_sync, "collect", side_effect=AssertionError("read memories")):
            for pull in (True, False):
                calls.clear()
                with patch.object(codex_sync.snapshots, "daily") as daily:
                    result = codex_sync.sync(self.b / ".config/codex-sync", self.b / ".codex",
                                             self.b / ".local/state/codex-sync", pull)
                    self.assertEqual(result, 0)
                    self.assertEqual(daily.call_count, int(not pull))
                self.assertEqual(calls, ["lsf"])
        left.write_text("peer memory only")
        self.cli(self.a, "sync")
        self.cli(self.b, "pull")
        self.assertEqual((self.b / ".codex/memories/MEMORY.md").read_text(), left.read_text())
        self.cli(self.b, "sync")
        self.left.write_bytes(self.raw + turn("new from A"))
        self.cli(self.a, "sync")
        self.cli(self.b, "pull")
        self.assertEqual(self.left.read_bytes(), self.right.read_bytes())

    def test_local_changes_and_pull_do_not_suppress_uploads(self):
        self.start()
        self.cli(self.b, "sync")
        self.right.write_bytes(self.raw + turn("edited on B"))
        self.cli(self.b, "pull")
        self.assertIn("published 1", self.cli(self.b, "sync"))
        self.cli(self.a, "pull")
        self.assertEqual(self.left.read_bytes(), self.right.read_bytes())
        self.right.unlink()
        self.cli(self.b, "pull")
        self.assertEqual(self.left.read_bytes(), self.right.read_bytes())
        self.cli(self.b, "sync")
        before = self.right.stat()
        self.right.write_bytes(self.right.read_bytes().replace(b"edited on B", b"edited on X"))
        os.utime(self.right, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.cli(self.b, "pull", status=2)
        self.cli(self.b, "pull", status=2)

    def test_receipt_recheck_and_expiry(self):
        self.start()
        path, = self.a.rglob("checked-v1.json")
        self.assertNotIn(self.tid, path.read_text())
        self.assertIn("listing unchanged", self.cli(self.a, "pull"))
        self.assertIn("Imported", self.cli(self.a, "sync", "--full"))
        data = json.loads(path.read_bytes())
        data["sync_day"] -= 1
        path.write_text(json.dumps(data))
        self.assertIn("Imported", self.cli(self.a, "sync"))
        path.write_bytes(b"{")
        self.assertIn("Imported", self.cli(self.a, "pull"))
        self.conf.rename(self.root / "offline")
        self.cli(self.a, "pull", status=1)
        self.assertFalse(path.exists())

    def test_round_trip(self):
        db = sqlite3.connect(self.a / ".codex/state_5.sqlite")
        db.execute("CREATE TABLE threads(id TEXT)")
        db.close()
        for name in ("auth.json", "history.jsonl", "session_index.jsonl"):
            (self.a / ".codex" / name).write_text("private settings")
        self.start()
        self.assertEqual(len(self.objects()), 1)
        original = self.objects()[0]
        self.assertNotIn(self.tid, original.name)
        self.assertNotIn(b"private text", original.read_bytes())
        self.assertFalse((self.b / ".codex/state_5.sqlite").exists())
        self.assertEqual(self.right.stat().st_mode & 0o777, 0o600)
        self.cli(self.b, "sync")
        self.assertEqual(self.objects(), [original])
        self.right.write_bytes(self.raw + turn("continued on B"))
        self.cli(self.b, "sync")
        self.assertEqual(len(self.objects()), 1)
        self.assertFalse(original.exists())
        self.cli(self.a, "sync")
        self.assertEqual(self.left.read_bytes(), self.right.read_bytes())
        self.assertEqual(len(self.objects()), 1)

    def test_conflict(self):
        self.start()
        self.left.write_bytes(self.raw + turn("A only"))
        self.right.write_bytes(self.raw + turn("B only"))
        self.cli(self.a, "sync")
        self.cli(self.b, "sync", status=2)
        self.assertIn(b"B only", self.right.read_bytes())
        saved, = self.b.rglob("conflicts/*/*.jsonl")
        self.assertEqual(self.left.read_bytes(), saved.read_bytes())
        self.assertEqual(len(self.objects()), 1)

    def test_resume_only_appends_settings(self):
        self.start()
        settings = event("event_msg", type="thread_settings_applied", thread_id=self.tid)
        self.right.write_bytes(self.raw + settings)
        self.left.write_bytes(self.raw + turn("new message"))
        self.cli(self.a, "sync")
        self.cli(self.b, "pull")
        self.assertEqual(self.left.read_bytes(), self.right.read_bytes())
        saved, = self.b.rglob("prior-settings/*.jsonl")
        self.assertEqual(saved.read_bytes(), settings)
        self.assertAlmostEqual(self.right.stat().st_mtime,
                               conversations.record(str(self.path), self.left.read_bytes()).updated,
                               places=3)

    def test_unfinished_local_work_is_not_discarded(self):
        self.start()
        pending = self.raw + event("event_msg", type="task_started")
        self.right.write_bytes(pending)
        self.left.write_bytes(self.raw + turn("unrelated continuation"))
        self.cli(self.a, "sync")
        self.cli(self.b, "pull", status=2)
        self.assertEqual(self.right.read_bytes(), pending)

    def test_active_writer_and_partial_turn(self):
        pending = self.raw + event("event_msg", type="task_started")
        self.left.write_bytes(pending + b'{"type":')
        self.start()
        self.left.write_bytes(pending + event("event_msg", type="task_complete"))
        self.cli(self.a, "sync")
        with (self.b / ".codex/thread-writer-locks" / (self.tid + ".lock")).open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.cli(self.b, "pull", status=3)
            self.assertEqual(self.right.read_bytes(), self.raw)
        self.cli(self.b, "pull")
        self.assertEqual(self.right.read_bytes(), self.left.read_bytes())

    def test_old_local_and_archives(self):
        self.left.write_bytes(event("session_meta", id=self.tid) + turn("old", days=91))
        self.cli(self.a, "sync")
        self.assertEqual(len(self.objects()), 1)
        self.cli(self.b, "pull")
        self.assertFalse(self.right.exists())
        self.assertTrue(self.left.exists())
        self.left.write_bytes(self.left.read_bytes() + turn("active again"))
        self.cli(self.a, "sync")
        archived = self.b / ".codex/archived_sessions" / self.path.name
        archived.parent.mkdir()
        archived.write_bytes(self.left.read_bytes())
        self.cli(self.b, "sync")
        self.assertFalse(self.right.exists())
        self.assertEqual(archived.read_bytes(), self.left.read_bytes())

    def test_expire_only_window(self):
        self.left.write_bytes(event("session_meta", id=self.tid) + turn("old", days=5))
        self.cli(self.a, "sync")
        self.assertEqual(len(self.objects()), 1)
        self.cli(self.a, "pair", self.b / ".config/codex-sync/device.pub", "--days", "1")
        self.cli(self.a, "sync")
        self.assertEqual(len(self.objects()), 1)
        self.cli(self.b, "pair", self.a / ".config/codex-sync/device.pub", "--days", "1")
        self.cli(self.b, "pull")
        self.assertFalse(self.right.exists())
        dest = self.root / "all"
        self.cli(self.b, "restore", dest)
        self.assertEqual((dest / self.path).read_bytes(), self.left.read_bytes())

    def test_offline_retry_and_failed_verification(self):
        self.start()
        original, = self.objects()
        self.left.write_bytes(self.raw + turn("unsent"))
        self.conf.rename(self.root / "offline")
        self.cli(self.a, "sync", status=1)
        (self.root / "offline").rename(self.conf)
        real_call = sync_store.Store.call

        def fail_check(store, *args):
            if args[0] == "check" and store.remote.endswith("/archive"):
                raise OSError("connection lost")
            return real_call(store, *args)

        with patch.dict(os.environ, self.env(self.a)), patch.object(sync_store.Store, "call", fail_check):
            result = codex_sync.sync(self.a / ".config/codex-sync", self.a / ".codex",
                                     self.a / ".local/state/codex-sync", False)
            self.assertEqual(result, 1)
        self.assertTrue(original.exists())
        self.assertEqual(len(self.objects()), 2)
        self.cli(self.b, "pull")
        self.assertEqual(self.raw, self.right.read_bytes())
        recovery = self.root / "interrupted"
        self.cli(self.b, "restore", recovery, status=2)
        self.assertEqual((recovery / self.path).read_bytes(), self.raw)
        extra, = (recovery / "unindexed").rglob("*.jsonl")
        self.assertEqual(extra.read_bytes(), self.left.read_bytes())
        self.cli(self.a, "sync")
        self.cli(self.b, "sync")
        self.assertEqual(self.right.read_bytes(), self.left.read_bytes())
        self.assertEqual(len(self.objects()), 1)

    def test_tampering_and_path_escape(self):
        self.cli(self.a, "sync")
        obj, = self.objects()
        backup = obj.read_bytes()
        obj.write_bytes(backup + b"x")
        self.cli(self.b, "pull", status=1)
        self.assertFalse(self.right.exists())
        obj.write_bytes(backup)
        (self.b / ".codex/sessions/2026").symlink_to(self.root, target_is_directory=True)
        self.cli(self.b, "pull", status=1)
        self.assertFalse(self.right.exists())
        with self.assertRaises(ValueError):
            conversations.record("sessions/../../auth.json", self.raw)

    def test_untrusted_signature(self):
        outsider = self.root / "outsider"
        self.cli(outsider, "init")
        peer = sync_store.public_keys(self.b / ".config/codex-sync")
        forged = sync_store.Keys(outsider / ".config/codex-sync", peer, self.root)
        sealed = forged.seal(str(self.path), self.raw)
        other = sync_store.public_keys(self.a / ".config/codex-sync")
        trusted = sync_store.Keys(self.b / ".config/codex-sync", other, self.root)
        with self.assertRaises(subprocess.CalledProcessError):
            trusted.open(sealed)

    def test_shell_before_after(self):
        self.cli(self.a, "sync")
        bindir = self.b / ".local/bin"
        bindir.mkdir(parents=True)
        (bindir / "codex-sync").symlink_to(CLI)
        fake = bindir / "codex"
        fake.write_text("""#!/bin/bash
test "$1" = resume && test "$2" = "name with spaces" && test -f "$ROLLOUT" || exit 99
cat "$HOME/extra" >> "$ROLLOUT"
echo client-output
exit 17
""")
        fake.chmod(0o700)
        env = self.env(self.b)
        env.update(PATH=f"{bindir}:{env['PATH']}", ROLLOUT=str(self.right))
        (self.b / "extra").write_bytes(turn("from wrapper"))
        run = subprocess.run(["bash", "-c", 'source "$1"; codex resume "name with spaces"',
                              "_", ROOT / "codex-sync.bash"], capture_output=True, text=True, env=env)
        self.assertEqual(run.returncode, 17, run.stderr)
        self.assertEqual(run.stdout, "client-output\n")
        self.cli(self.a, "pull")
        self.assertIn(b"from wrapper", self.left.read_bytes())


if __name__ == "__main__":
    unittest.main()
