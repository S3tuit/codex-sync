"""One verified archive object per conversation and a rolling local working set."""
from dataclasses import asdict, dataclass
from datetime import datetime
import fcntl
from hashlib import sha256
import json
import re
import subprocess
import sys
import time

from sync_store import Head, OBJECT, write

UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
ROLLOUT = re.compile(
    r"(?:sessions/[0-9]{4}/[0-9]{2}/[0-9]{2}/|archived_sessions/)"
    rf"rollout-[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}T[0-9]{{2}}-[0-9]{{2}}-[0-9]{{2}}-({UUID})\.jsonl"
)


def thread(path):
    match = ROLLOUT.fullmatch(path)
    if not match:
        raise ValueError(f"Unexpected rollout path: {path!r}")
    return match[1]


def safe_path(home, relative):
    path = home / relative
    if path.resolve() != path or not path.is_relative_to(home):
        raise ValueError("Refusing a symlink or path outside CODEX_HOME")
    return path


def completed(data):
    """Stop at a newline and exclude an unfinished turn, even during hourly runs."""
    end = data.rfind(b"\n") + 1
    while end:
        start = data.rfind(b"\n", 0, end - 1) + 1
        item = json.loads(data[start:end])
        if item["type"] == "event_msg":
            kind = item["payload"].get("type")
            if kind in ("task_complete", "turn_aborted"):
                return data[:end]
        end = start
    return b""


def baseline(data):
    """A read-only resume can append device settings after the last turn."""
    end = len(data)
    if not data.endswith(b"\n"):
        return data
    while end:
        start = data.rfind(b"\n", 0, end - 1) + 1
        item = json.loads(data[start:end])
        if item["type"] != "event_msg" or item["payload"].get("type") != "thread_settings_applied":
            break
        end = start
    return data[:end]


def install(home, path, expected, data, state, updated):
    """Recheck the file under the same advisory writer lock as Codex CLI."""
    tid = thread(path)
    target = safe_path(home, path)
    lock = safe_path(home, f"thread-writer-locks/{tid}.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("ab") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        if path.startswith("sessions/") and any(safe_path(home, "archived_sessions").rglob(f"*-{tid}.jsonl")):
            return False
        current = target.read_bytes() if target.exists() else None
        if current != expected or not data.startswith(baseline(current or b"")):
            return False
        if current and not data.startswith(current):
            write(state / "prior-settings" / f"{tid}.jsonl", current[len(baseline(current)):])
        write(target, data, mtime=updated)
        return True


@dataclass(frozen=True)
class Record:
    path: str
    size: int
    digest: str
    updated: float
    finished: int
    finished_hash: str
    base_size: int
    base_hash: str
    parent: str | None
    offset: int

    def prefix_of(self, data):
        return len(data) >= self.base_size and digest(data[:self.base_size]) == self.base_hash


def digest(data):
    return sha256(data).hexdigest()


def record(path, data):
    if not data.endswith(b"\n"):
        raise ValueError("Unterminated rollout")
    first = json.loads(data[:data.index(b"\n")])
    meta = first["payload"]
    if first["type"] != "session_meta" or meta["id"] != thread(path):
        raise ValueError("Session ID and file name disagree")
    base = meta.get("history_base") or {}
    parent = base.get("thread_id")
    offset = base.get("end_byte_offset", 0)
    if parent and (not re.fullmatch(UUID, parent) or offset < 0):
        raise ValueError("Invalid source rollout")
    done = completed(data)
    updated = 0
    if done:
        event = json.loads(done[done.rfind(b"\n", 0, len(done) - 1) + 1:])
        when = datetime.fromisoformat(event["timestamp"])
        if when.tzinfo is None:
            raise ValueError("Missing UTC offset")
        updated = when.timestamp()
    prefix = baseline(data)
    return Record(path, len(data), digest(data), updated, len(done), digest(done),
                  len(prefix), digest(prefix), parent, offset)


def inventory(home):
    files = {}
    for folder in ("sessions", "archived_sessions"):
        for p in safe_path(home, folder).rglob("rollout-*.jsonl"):
            path = p.relative_to(home).as_posix()
            safe_path(home, path)
            tid = thread(path)
            if tid in files:
                raise ValueError(f"Duplicate local rollout {tid}")
            files[tid] = path
    return files


def read_local(home, path):
    return safe_path(home, path).read_bytes()


def recent(records, cutoff):
    """Select complete turns plus the transitive sources needed to replay forks."""
    targets = {}
    visiting = set()

    def include(tid, required=0):
        if tid in visiting:
            raise ValueError("Cyclic conversation ancestry")
        rec = records.get(tid)
        if not rec or rec.size < required:
            raise ValueError(f"Missing or incomplete source rollout {tid}")
        if tid not in targets:
            visiting.add(tid)
            if rec.parent:
                include(rec.parent, rec.offset)
            visiting.remove(tid)
        targets[tid] = max(targets.get(tid, 0), rec.finished, required) or rec.size

    for tid, rec in records.items():
        if rec.finished and rec.updated >= cutoff and rec.path.startswith("sessions/"):
            include(tid)
    return targets


class Archive:
    def __init__(self, vault, *, recovering=False):
        self.vault = vault
        try:
            self.index = Head(vault, "sessions")
            entries = self.index.only()
        except (ValueError, KeyError, subprocess.SubprocessError) as exc:
            if not recovering:
                raise
            print(f"Index unavailable. Recovering individually signed files: {exc}", file=sys.stderr)
            self.index = entries = None
        self.store = vault.store("archive")
        self.names = {}
        self.records = {}
        self.missing = set()
        self.present = self.store.names()
        if entries is not None:
            for tid, entry in entries.items():
                rec = Record(**entry["record"])
                name = entry["object"]
                if thread(rec.path) != tid or not OBJECT.fullmatch(name):
                    raise ValueError("Invalid archive index")
                if name not in self.present:
                    if not recovering:
                        raise ValueError(f"Missing archived object for {tid}")
                    self.missing.add(tid)
                    continue
                self.names[tid], self.records[tid] = name, rec
        self.pending = set()
        self.detached = self.present - set(self.names.values())

    def unpack(self, name):
        label, data = self.vault.keys.open(self.store.read(name))
        prefix = self.vault.keys.pair + "/archive/"
        if not label.startswith(prefix):
            raise ValueError("Unexpected archive group or object type")
        path = label[len(prefix):]
        return thread(path), path, data

    def read(self, tid):
        name = self.names[tid]
        if not (self.store.incoming / name).exists():
            self.store.fetch({name})
        found, _, data = self.unpack(name)
        rec = self.records[tid]
        if found != tid or record(rec.path, data) != rec:
            raise ValueError(f"Archive verification failed for {tid}")
        return data

    def stage(self, tid, rec, data):
        # Also bind the path to the ciphertext so an interrupted first upload
        # can be recovered even if its index was never published.
        name = self.store.stage(self.vault.pack("archive/" + rec.path, data))
        self.pending.add(name)
        self.names[tid], self.records[tid] = name, rec

    def commit(self):
        # A failed check cannot remove the prior good index or its payload.
        self.store.publish(self.pending)
        docs = {tid: dict(record=asdict(rec), object=self.names[tid])
                for tid, rec in self.records.items()}
        self.index.replace(docs)
        # Discard detached, verified replacements left by failed uploads only
        # when this archive now contains their exact bytes or a continuation.
        stale = self.present - set(self.names.values())
        self.store.retire(stale - self.detached)
        self.store.fetch(self.detached)
        for name in self.detached:
            tid, path, data = self.unpack(name)
            record(path, data)
            if tid not in self.names or not self.read(tid).startswith(baseline(data)):
                raise ValueError(f"Unindexed version retained for {tid}. Retry on the source or run restore")
        self.store.retire(self.detached)

    def restore(self, dest):
        if not (self.index and self.index.tips) and not self.detached:
            raise ValueError("No verified archive index in this location")
        self.store.fetch(self.present)
        for tid in self.missing:
            print(f"Missing archived object for {tid}", file=sys.stderr)
        issues = bool(self.missing)
        restored = set()
        for tid, rec in self.records.items():
            try:
                data = self.read(tid)
            except (ValueError, KeyError, subprocess.SubprocessError) as exc:
                print(f"Skipping unverified conversation {tid}: {exc}", file=sys.stderr)
                issues = True
                continue
            write(safe_path(dest, rec.path), data, mtime=rec.updated or None)
            restored.add(tid)
        print(f"Recovered {len(restored)} conversations")
        for name in self.detached:
            try:
                tid, path, data = self.unpack(name)
                rec = record(path, data)
            except (ValueError, KeyError, subprocess.SubprocessError) as exc:
                print(f"Skipping unverified object {name}: {exc}", file=sys.stderr)
                issues = True
                continue
            if tid in restored and self.read(tid).startswith(baseline(data)):
                continue
            write(safe_path(dest / "unindexed" / name, path), data, mtime=rec.updated or None)
            issues = True
        if (dest / "unindexed").exists():
            print("Interrupted uploads recovered separately under unindexed/", file=sys.stderr)
        for rec in self.records.values():
            if rec.parent and (rec.parent not in restored or self.records[rec.parent].size < rec.offset):
                print(f"Missing or incomplete source rollout {rec.parent}", file=sys.stderr)
                issues = True
        return 2 if issues else 0


def reconcile(home, state, vault, days, pull_only):
    archive = Archive(vault)
    seen = state / "archive-seen"
    if not archive.index.tips and (pull_only or seen.exists()):
        raise ValueError("No archive index. Check the Drive account, OAuth client and group")
    local = inventory(home)
    cutoff = time.time() - days * 86400
    selected = recent(archive.records, cutoff) if pull_only else {}
    pending = {}
    conflicts = busy = imported = 0
    # Compare local snapshots without staging plaintext in the upload folder.
    for tid, path in local.items():
        old = archive.records.get(tid)
        if pull_only and tid not in selected:
            continue
        data = read_local(home, path)
        data = data[:data.rfind(b"\n") + 1]
        if not data:
            continue
        checksum = digest(data)
        if old and old.digest == checksum:
            if path != old.path and path.startswith("archived_sessions/") and not pull_only:
                archive.records[tid] = record(path, data)
            continue
        if not old or old.prefix_of(data):
            if not pull_only:
                rec = record(path, data)
                if old and old.base_hash == rec.base_hash:
                    continue
                archive.stage(tid, rec, data)
        elif old.finished_hash != checksum:
            pending[tid] = path

    if not pull_only:
        selected = recent(archive.records, cutoff)
    for tid in selected.keys() - local.keys():
        pending[tid] = None
    to_fetch = {archive.names[tid] for tid in pending
                if tid in selected or not pull_only}
    archive.store.fetch(to_fetch)
    for tid, path in pending.items():
        if tid not in selected and pull_only:
            continue
        rec = archive.records[tid]
        remote = archive.read(tid)
        current = read_local(home, path) if path else None
        if current and not remote.startswith(baseline(current)):
            directory = state / "conflicts" / tid
            write(directory / (rec.digest + ".jsonl"), remote)
            print(f"Independent changes. Local file untouched. See {directory}", file=sys.stderr)
            conflicts += 1
            continue
        if tid not in selected or (path and path.startswith("archived_sessions/")):
            continue
        target = remote[:selected[tid]]
        if not target.endswith(b"\n"):
            # A fork can refer to an offset inside a JSONL record. Preserve
            # enough source bytes without leaving a truncated final record.
            target = remote[:remote.index(b"\n", selected[tid]) + 1]
        if current and len(baseline(current)) >= len(target):
            continue
        if install(home, path or rec.path, current, target, state, rec.updated or None):
            imported += 1
        else:
            busy += 1
    if not pull_only:
        archive.commit()
    if not seen.exists():
        write(seen, b"1")
    print(f"Imported {imported}, published {len(archive.pending)}, "
          f"recent including sources {len(selected)}, archive {len(archive.records)}, "
          f"busy {busy}, conflicts {conflicts}")
    return 2 if conflicts else (3 if busy else 0)
