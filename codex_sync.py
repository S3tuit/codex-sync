#!/usr/bin/env python3
"""Archive Codex sessions, share recent work, and recover a lost laptop."""
import argparse
import base64
from contextlib import contextmanager
import fcntl
import getpass
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import warnings
from zipfile import BadZipFile

import conversations
import memory_sync
import snapshots
from sync_store import (Keys, Vault, canonical, initialize, parse_keys,
                        private, public_keys, run, write)

DEFAULT_REMOTE = "gdrive-personal:CodexSessions"
ERRORS = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError,
          BadZipFile, sqlite3.Error)


def get_profile(path):
    if not path.is_file():
        raise ValueError(f"No profile at {path}. Run setup or join first")
    return json.loads(path.read_bytes())


def check_profile(info):
    if (not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]*:[a-zA-Z0-9_-]+", info["remote"])
            or not isinstance(info["days"], int) or info["days"] < 1):
        raise ValueError("Expected remote:folder and a positive day count")
    if "devices" in info and set(info) != {"devices", "recovery", "days", "remote"}:
        raise ValueError("Unexpected fields in public profile")


def prompt_code(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt).strip()
        except (getpass.GetPassWarning, EOFError):
            raise ValueError("A private interactive terminal is required") from None


def device_keys(config, info, work):
    local = public_keys(config)
    if "devices" not in info:  # Older two-laptop settings.
        return Keys(config, info["peer"], work)
    devices = [tuple(d) for d in info["devices"]]
    if local not in devices or len(devices) not in (1, 2):
        raise ValueError("This device is not enrolled in that profile")
    devices.remove(local)
    return Keys(config, devices[0] if devices else None, work, info["recovery"])


def decode_code(code, work):
    if not code.startswith("CS1."):
        raise ValueError("Expected a CS1 recovery code")
    try:
        doc = json.loads(base64.b64decode(code[4:], altchars=b"-_", validate=True))
        secret = doc["key"].encode("ascii")
        info = doc["profile"]
        check_profile(info)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("Malformed recovery code") from None
    write(work / "recovery.agekey", secret + b"\n")
    keys = Keys.from_kit(work, info, work)
    return info, keys


def enroll(config, args, work, home):
    path = config / "settings.json"
    if args.action == "join":
        info = get_profile(args.profile)
        if len(info["devices"]) != 2 or not info["recovery"]:
            raise ValueError("Expected the two-laptop public setup profile")
    else:
        peer = parse_keys(args.peer.read_bytes()) if args.peer else None
        devices = [public_keys(config)] + ([peer] if peer else [])
        recipient = None
        if args.action == "setup":
            # Never keep the independent private identity in the installed profile.
            run("age-keygen", "-o", work / "new.agekey")
            recipient = run("age-keygen", "-y", work / "new.agekey").decode().strip()
        info = dict(devices=devices, recovery=recipient, days=args.days, remote=args.remote)
    check_profile(info)
    keys = device_keys(config, info, work)
    if path.exists() and device_keys(config, get_profile(path), work).pair != keys.pair:
        if not getattr(args, "replace", False):
            raise ValueError("Already configured. Changing groups requires --replace")
        # Restore the intended signing allowlist after checking the old group.
        keys = device_keys(config, info, work)
    challenge = keys.seal("self-test", b"verified")
    if keys.open(challenge) != ("self-test", b"verified"):
        raise ValueError("Key self-test failed")
    if args.action == "setup":
        secret, = [line for line in (work / "new.agekey").read_text().splitlines()
                   if line.startswith("AGE-SECRET-KEY-")]
        code = "CS1." + base64.urlsafe_b64encode(canonical(dict(key=secret, profile=info))).decode()
        if args.code_file:
            target = args.code_file.expanduser().absolute()
            if any(target.resolve().is_relative_to(d.resolve()) for d in
                   (config, home, Path(__file__).resolve().parent)):
                raise ValueError("Store the recovery code outside Codex and this checkout")
            with target.open("x", encoding="ascii") as f:
                f.write(code + "\n")
                f.flush()
                os.fsync(f.fileno())
            print("Save the owner-only file in your password manager and verify it before uploading.")
            supplied = target.read_text().strip()
        else:
            with open("/dev/tty", "w") as tty:
                print("Save this single line as a secure note. Keep it private.", file=tty)
                print(code, file=tty, flush=True)
            supplied = prompt_code("Paste the saved code to confirm (hidden): ")
        if supplied != code:
            raise ValueError("Recovery code did not match. Setup cancelled")
        _, rescue = decode_code(supplied, work)
        if rescue.open(challenge) != ("self-test", b"verified"):
            raise ValueError("Recovery key self-test failed")
    elif not info["recovery"]:
        print("No independent recovery key. Use setup for protection against losing both devices.",
              file=sys.stderr)
    write(path, canonical(info) + b"\n")
    print(f"Group {keys.pair}, this device {keys.device}. Public profile: {path}")
    print("No upload yet. Run sync after securing the recovery code.")


@contextmanager
def workspace(state):
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state / "lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with tempfile.TemporaryDirectory(dir=state) as d:
            yield Path(d)


def active_vault(config, work):
    info = get_profile(config / "settings.json")
    check_profile(info)
    return Vault(device_keys(config, info, work), info["remote"], work), info["days"]


def local_stamp(home, vault, days):
    """Hash metadata only. Never persist plaintext names or file contents."""
    try:
        paths = [home / p for p in conversations.inventory(home).values()]
        paths.extend(memory_sync.memory_files(conversations.safe_path(home, "memories")))
        config = conversations.safe_path(home, "config.toml")
        if config.exists():
            paths.append(config)
        metadata = []
        for path in sorted(paths):
            st = path.stat()
            metadata.append((str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns,
                             st.st_ctime_ns, st.st_mode))
        return conversations.digest(canonical([
            str(home), vault.root, vault.keys.device, days, metadata,
            (home / "memories").exists(), (home / "memories_v2").exists()
        ]))
    except (OSError, ValueError):
        # Racing edits or unsafe paths must take the regular validation path.
        return None


def memory_base(cache):
    base = cache / "memory-base"
    return conversations.digest(base.read_bytes()) if base.is_file() else None


def unchanged(receipt, stamp, vault, home, days, pull_only):
    cache = receipt.parent
    if (not stamp or not (cache / "archive-seen").is_file()
            or (cache / "memory-conflict.json").exists()):
        return False
    try:
        saved = json.loads(receipt.read_bytes())
        if (saved["local"] != stamp or saved["base"] != memory_base(cache)
                or not pull_only and saved["sync_day"] != int(time.time() // 86400)):
            return False
        remote = saved["remote"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if pull_only and len(vault.keys.devices) == 1:
        # The recovery key can decrypt but cannot sign peer updates.
        print("Unchanged locally. Only one laptop enrolled.")
        return True
    if vault.listing_digest() != remote or local_stamp(home, vault, days) != stamp:
        return False
    print("Local files and Drive listing unchanged.")
    return True


def sync(config, home, state, pull_only, full=False):
    if not (home / "sessions").is_dir():
        raise ValueError("Start Codex once and check CODEX_HOME before syncing")
    with workspace(state) as work:
        vault, days = active_vault(config, work)
        cache = state / vault.keys.pair
        cache.mkdir(exist_ok=True, mode=0o700)
        receipt = cache / "checked-v1.json"
        stamp = local_stamp(home, vault, days)
        try:
            skip = not full and unchanged(receipt, stamp, vault, home, days, pull_only)
        except ERRORS:
            receipt.unlink(missing_ok=True)
            raise
        results = []
        operations = []
        if not skip:
            # A timeout, busy file, failed transfer or conflict must force a retry.
            receipt.unlink(missing_ok=True)
            operations.extend([
                ("sessions", lambda: conversations.reconcile(home, cache, vault, days, pull_only)),
                ("memories", lambda: memory_sync.reconcile(home, cache, vault, pull_only)),
            ])
        if not pull_only:
            operations.append(("SQLite", lambda: snapshots.daily(home, cache, vault)))
        for label, fn in operations:
            try:
                results.append(fn() or 0)
            except ERRORS as exc:
                print(f"{label} failed: {exc}", file=sys.stderr)
                results.append(1)
        status = next((code for code in (1, 2, 3) if code in results), 0)
        if status:
            receipt.unlink(missing_ok=True)
        elif not skip and stamp and stamp == local_stamp(home, vault, days):
            # A pull may have observed unsent local work. It cannot certify a sync.
            write(receipt, canonical(dict(local=stamp, remote=vault.observed_digest(),
                                          base=memory_base(cache),
                                          sync_day=None if pull_only else int(time.time() // 86400))))
        return status


def recover(config, state, args):
    dest = args.directory.absolute()
    if dest.exists() or dest.is_symlink():
        raise ValueError("Recovery requires a new directory")
    with workspace(state) as work, tempfile.TemporaryDirectory(dir="/dev/shm") as keys_dir:
        if args.recovery or args.code_file:
            if args.code_file:
                private(args.code_file)
                code = args.code_file.read_text().strip()
            else:
                code = prompt_code("Recovery code (hidden): ")
            info, keys = decode_code(code, Path(keys_dir))
            vault = Vault(keys, info["remote"], work)
        else:
            vault, _ = active_vault(config, work)
        if args.remote:
            check_profile(dict(remote=args.remote, days=1))
            vault = Vault(vault.keys, args.remote, work)
        result = 0
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            staging = Path(tmp) / "recovered"
            staging.mkdir(mode=0o700)
            if args.action == "restore-db":
                snapshots.restore_sqlite(vault, staging, int(args.previous))
            elif args.action == "restore-memories":
                result = memory_sync.restore_memories(vault, staging)
                if not (staging / "memory-settings.toml").exists():
                    raise ValueError("No memory format record in this location")
            else:
                result = conversations.Archive(vault, recovering=True).restore(staging)
                try:
                    result = max(result, memory_sync.restore_memories(vault, staging))
                except ERRORS as exc:
                    print(f"Memory recovery incomplete. Retry restore-memories: {exc}", file=sys.stderr)
                    result = 2
            if dest.exists() or dest.is_symlink():
                raise ValueError("Recovery destination appeared during download")
            staging.rename(dest)
        print(f"Recovered files in {dest}. No existing profile was overwritten.")
        return result


def main():
    os.umask(0o077)
    config = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "codex-sync"
    state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "codex-sync"
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).resolve()
    cli = argparse.ArgumentParser(description=__doc__)
    cmd = cli.add_subparsers(dest="action", required=True)
    cmd.add_parser("init", help="create local keys and device.pub")
    setup = cmd.add_parser("setup", help="create a recovery code for one or two laptops")
    setup.add_argument("--peer", type=Path, help="the other laptop's device.pub")
    setup.add_argument("--code-file", type=Path, help="write a NEW private file instead of prompting")
    pair = cmd.add_parser("pair", help="legacy two-device setup without independent recovery")
    pair.add_argument("peer", type=Path)
    for parser in (setup, pair):
        parser.add_argument("--remote", default=DEFAULT_REMOTE, help="default %(default)s")
        parser.add_argument("--days", type=int, default=30)
    join = cmd.add_parser("join", help="use the public settings.json from setup")
    join.add_argument("profile", type=Path)
    for parser in (setup, join):
        parser.add_argument("--replace", action="store_true", help="switch to a new group")
    pull = cmd.add_parser("pull", help="import recent conversations and memories")
    update = cmd.add_parser("sync", help="sync, maintain the archive and back up SQLite when due")
    for parser in (pull, update):
        parser.add_argument("--full", action="store_true", help="bypass the unchanged-file shortcut")
    resolve = cmd.add_parser("resolve-memories", help="resolve the last reviewed memory conflict")
    resolve.add_argument("choice", choices=["local", "remote"])
    restore = cmd.add_parser("restore", help="recover all conversations and memories to a new directory")
    memories = cmd.add_parser("restore-memories", help="recover memory files and setup instructions only")
    db = cmd.add_parser("restore-db", help="recover databases separately by device")
    db.add_argument("--previous", action="store_true", help="select the preceding daily snapshot")
    for parser in (restore, db, memories):
        parser.add_argument("directory", type=Path)
        parser.add_argument("--remote", help="override rclone remote:folder")
        group = parser.add_mutually_exclusive_group()
        group.add_argument("--recovery", action="store_true", help="prompt for the saved recovery code")
        group.add_argument("--code-file", type=Path, help="read a private recovery-code file")
    args = cli.parse_args()
    if args.action == "init":
        initialize(config)
    elif args.action in ("pair", "setup", "join"):
        with workspace(state), tempfile.TemporaryDirectory(dir="/dev/shm") as keys_dir:
            enroll(config, args, Path(keys_dir), home)
    elif args.action in ("restore", "restore-db", "restore-memories"):
        return recover(config, state, args)
    elif args.action == "resolve-memories":
        with workspace(state) as work:
            vault, _ = active_vault(config, work)
            return memory_sync.reconcile(home, state / vault.keys.pair, vault, False, args.choice)
    else:
        return sync(config, home, state, args.action == "pull", args.full)
    return 0


if __name__ == "__main__":
    try:
        result = main()
    except ERRORS as exc:
        print(f"Codex sync failed: {exc}", file=sys.stderr)
        result = 1
    if result and shutil.which("notify-send") and os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        reason = {2: "Conflicting versions preserved", 3: "Busy files. Will retry."}
        subprocess.run(["notify-send", "Codex sync", reason.get(result, "Sync failed. Check the user journal")],
                       check=False, timeout=5)
    sys.exit(result)
