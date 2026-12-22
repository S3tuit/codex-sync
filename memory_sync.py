"""Synchronize a complete v1 Markdown memory snapshot. Never copy Codex's Git state."""
from contextlib import contextmanager
import ctypes
import fcntl
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import tomllib

from conversations import digest, safe_path
from sync_store import Head, canonical, write

CONFIG = """# Merge these keys into the corresponding sections of CODEX_HOME/config.toml.
# Restore the memories/ directory while Codex is closed.
[features]
memories = true

[memories]
version = "v1"
use_memories = true
"""

ROOT_FILES = {"memory_summary.md", "MEMORY.md", "raw_memories.md"}
SUBTREES = {"rollout_summaries", "extensions", "skills"}


def allowed(name):
    parts = Path(name).parts
    return (name in ROOT_FILES or
            (len(parts) > 1 and parts[0] in SUBTREES and name.endswith(".md") and
             all(not p.startswith(".") for p in parts) and "/".join(parts) == name))


def validate(files):
    for name, value in files.items():
        if not allowed(name) or not isinstance(value, str):
            raise ValueError("Invalid memory snapshot")
    return files


def memory_files(root):
    for entry in ROOT_FILES | SUBTREES:
        path = safe_path(root, entry)
        for f in (path.rglob("*.md") if entry in SUBTREES else [path]):
            name = f.relative_to(root).as_posix()
            if allowed(name) and safe_path(root, name).is_file():
                yield f


def collect(root):
    return {f.relative_to(root).as_posix(): f.read_bytes().decode("utf-8")
            for f in memory_files(root)}


def materialize(root, files):
    for name, text in validate(files).items():
        write(safe_path(root, name), text.encode())


def check_format(home):
    path = safe_path(home, "config.toml")
    options = tomllib.loads(path.read_text()) if path.exists() else {}
    version = options.get("memories", {}).get("version")
    if version not in (None, "v1") or (not version and
            safe_path(home, "memories_v2").exists() and not (home / "memories").exists()):
        raise ValueError("Memory version mismatch. Review the v1 setup file before syncing")


@contextmanager
def locked(home):
    with safe_path(home, "memories.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield safe_path(home, "memories")


def replace_tree(home, root, old, new):
    # A running conversation can be using these memories. Defer the import
    # until exit. Outbound snapshots still run while a conversation is open.
    for path in safe_path(home, "thread-writer-locks").glob("*.lock"):
        with safe_path(home, path.relative_to(home)).open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    # Stage a sibling on the same filesystem and keep all local-only metadata.
    with tempfile.TemporaryDirectory(dir=home, prefix=".sync-memory-") as work:
        staging = Path(work) / "memories"
        if root.exists():
            shutil.copytree(root, staging, symlinks=True)
        else:
            staging.mkdir(mode=0o700)
        for name in old.keys() - new.keys():
            safe_path(staging, name).unlink()
        materialize(staging, new)
        if collect(staging) != new or collect(root) != old:
            raise BlockingIOError("Memory files changed during import")
        if not root.exists():
            os.rename(staging, root)
            return
        # Linux renameat2(AT_FDCWD, ..., RENAME_EXCHANGE) is atomic for directories.
        exchange = ctypes.CDLL(None, use_errno=True).renameat2
        if exchange(-100, os.fsencode(staging), -100, os.fsencode(root), 2):
            raise OSError(ctypes.get_errno(), "Cannot atomically exchange memory directories")


def get_format(vault, create=False):
    head = Head(vault, "memory-format")
    config = head.only()
    expected = {"directory": "memories", "memory-settings.toml": CONFIG}
    if config is None and create:
        head.replace(expected)
        config = expected
    if config is not None and config != expected:
        raise ValueError("Unknown memory format")
    return config


def restore_memories(vault, dest):
    config = get_format(vault)
    if config:
        write(dest / "memory-settings.toml", config["memory-settings.toml"].encode())
    data = Head(vault, "memories")
    if data.tips and not config:
        raise ValueError("Missing memory format record")
    if len(data.tips) > 1:
        for name, files in data.tips.items():
            materialize(dest / "memory-conflicts" / name, files)
        print("Multiple generations recovered under memory-conflicts", file=sys.stderr)
        return 2
    if data.tips:
        materialize(dest / "memories", data.only())
    return 0


def reconcile(home, state, vault, pull_only, resolution=None):
    """Three-way comparison against the last common snapshot, independent of mtimes."""
    check_format(home)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = state / "memory-base"
    base = path.read_text() if path.exists() else None
    fmt = get_format(vault, create=not pull_only)
    head = Head(vault, "memories")
    if head.tips and not fmt:
        raise ValueError("Missing memory format record")
    try:
        with locked(home) as root:
            local = collect(root)
            if local != collect(root):
                return 3
    except BlockingIOError:
        print("Codex is writing memories. Deferred.", file=sys.stderr)
        return 3
    left = digest(canonical(local))
    others = {digest(canonical(files)): validate(files) for files in head.tips.values()}
    right = next(iter(others), None)
    if not others and not local and not base:
        return 0
    ticket = state / "memory-conflict.json"
    if left == right and len(others) == 1:
        if not pull_only and len(head.names) > 1:
            head.replace(local)
        write(path, left.encode())
        ticket.unlink(missing_ok=True)
        return 0
    # An uninitialized laptop may accept its first generation. Never infer
    # permission to erase a whole store from an empty or missing directory.
    upload = local and (right == base)
    accept = right and (left == base or (not local and base is None))
    hashes = {"local": left, "remote": sorted(others)}
    if resolution:
        if not ticket.exists() or json.loads(ticket.read_bytes()) != hashes:
            raise ValueError("Conflict changed. Run sync again and review the new copies")
        upload = resolution == "local" and bool(local)
        accept = resolution == "remote" and len(others) == 1
        if not upload and not accept:
            raise ValueError("Cannot select an empty local or ambiguous remote snapshot")
    elif len(others) > 1 or not (upload or accept):
        directory = state / "memory-conflicts"
        materialize(directory / left, local)
        for key, files in others.items():
            materialize(directory / key, files)
        write(ticket, canonical(hashes))
        print(f"Memory conflict. Both versions preserved in {directory}. See {ticket}", file=sys.stderr)
        return 2
    if upload:
        if pull_only:
            return 0
        head.replace(local)
        write(path, left.encode())
        print(f"Published {len(local)} memory files")
    else:
        try:
            with locked(home) as root:
                if local != collect(root):
                    return 3
                replace_tree(home, root, local, others[right])
        except BlockingIOError:
            print("Codex is busy or memories changed. Import deferred.", file=sys.stderr)
            return 3
        write(path, right.encode())
        print(f"Imported {len(others[right])} memory files")
    ticket.unlink(missing_ok=True)
    return 0
