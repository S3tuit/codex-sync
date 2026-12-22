"""Per-device SQLite snapshots for deliberate recovery only."""
from contextlib import closing
from datetime import date, datetime, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import sqlite3
import tomllib
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from conversations import safe_path
from sync_store import Head, OBJECT, device_id, write

DATABASES = ("state_5.sqlite", "thread_history_1.sqlite", "turn_metadata_1.sqlite",
             "goals_1.sqlite", "memories_1.sqlite")


def check(db):
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite snapshot failed validation")


def snapshot(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        with closing(sqlite3.connect(":memory:")) as copy:
            db.backup(copy)
            if path.name.startswith("state_"):
                table = copy.execute("SELECT 1 FROM sqlite_master WHERE name='remote_control_enrollments'")
                if table.fetchone() and copy.execute("SELECT 1 FROM remote_control_enrollments LIMIT 1").fetchone():
                    raise ValueError("Refusing to include remote-control enrollment data")
            check(copy)
            return copy.serialize()


def bundle(home):
    config = safe_path(home, "config.toml")
    options = tomllib.loads(config.read_text()) if config.exists() else {}
    base = Path(options.get("sqlite_home", home)).expanduser()
    if not base.is_absolute():
        raise ValueError("Expected an absolute sqlite_home")
    buf = BytesIO()
    with ZipFile(buf, "w", compression=ZIP_STORED) as z:
        for name in DATABASES:
            path = safe_path(base, name)
            if path.exists():
                z.writestr(ZipInfo(name), snapshot(path))
        names = z.namelist()
    return buf.getvalue() if names else None


def extract(raw, directory):
    directory.mkdir(mode=0o700, parents=True)
    with ZipFile(BytesIO(raw)) as z:
        if not z.namelist() or len(set(z.namelist())) != len(z.namelist()):
            raise ValueError("Invalid database set")
        for entry in z.infolist():
            if entry.filename not in DATABASES or entry.compress_type != ZIP_STORED:
                raise ValueError("Unexpected database name or compression")
            path = directory / entry.filename
            write(path, z.read(entry))
            with closing(sqlite3.connect(path.as_uri() + "?immutable=1", uri=True)) as db:
                check(db)


def entries(vault, device):
    label = "backups/" + device
    index = Head(vault, label + "/index")
    data = index.only() or []
    if len(data) > 2 or any(not OBJECT.fullmatch(s["object"]) or
                            date.fromisoformat(s["day"]).isoformat() != s["day"] for s in data):
        raise ValueError("Invalid database snapshot index")
    return index, data, vault.store(label + "/data")


def read_snapshot(vault, store, device, entry):
    name = entry["object"]
    store.fetch({name})
    raw = vault.unpack("sqlite/" + device + "/" + entry["day"], store.read(name))
    if sha256(raw).hexdigest() != entry["digest"]:
        raise ValueError("Database checksum mismatch")
    return raw


def daily(home, state, vault):
    device = vault.keys.device
    today = datetime.now(timezone.utc).date().isoformat()
    receipt = state / "last-sqlite-day"
    if receipt.exists() and receipt.read_text() == today:
        return
    index, previous, store = entries(vault, device)
    if previous and previous[0]["day"] >= today:
        read_snapshot(vault, store, device, previous[0])
        index.replace(previous)
        prune(vault, store, device, previous)
        write(receipt, today.encode())
        return
    raw = bundle(home)
    if not raw:
        return
    if previous:
        read_snapshot(vault, store, device, previous[0])
    name = store.stage(vault.pack("sqlite/" + device + "/" + today, raw))
    store.publish({name})
    latest = dict(day=today, object=name, digest=sha256(raw).hexdigest())
    keep = [latest] + previous[:1]
    index.replace(keep)
    prune(vault, store, device, keep)
    write(receipt, today.encode())
    print(f"Verified daily SQLite backup for {device}, {today} UTC")


def prune(vault, store, device, keep):
    # Also handle a crash after data upload or between index update and cleanup.
    present = store.names()
    required = {entry["object"] for entry in keep}
    if not required <= present:
        raise ValueError("Missing daily snapshot. No backups retired")
    extra = present - required
    store.fetch(extra)
    for name in extra:
        label, _ = vault.keys.open(store.read(name))
        prefix = vault.keys.pair + "/sqlite/" + device + "/"
        if not label.startswith(prefix) or date.fromisoformat(label[len(prefix):]) > date.fromisoformat(keep[0]["day"]):
            raise ValueError("Unexpected database object retained for recovery")
    store.retire(extra)


def restore_sqlite(vault, dest, generation):
    restored = 0
    for device in map(device_id, vault.keys.devices):
        _, snapshots, store = entries(vault, device)
        if len(snapshots) <= generation:
            print(f"No requested SQLite snapshot for {device}")
            continue
        entry = snapshots[generation]
        raw = read_snapshot(vault, store, device, entry)
        extract(raw, dest / device / entry["day"])
        restored += 1
    if not restored:
        raise ValueError("No matching database backups")
