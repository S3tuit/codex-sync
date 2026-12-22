"""Encrypted, signed objects in a dedicated rclone directory."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

NAMESPACE = "codex-session-sync-v1"
OBJECT = re.compile(r"[0-9a-f]{64}\.age")
SHARED = ("sessions", "archive", "memory-format", "memories")


def run(*args, data=b"", timeout=120, stderr=None):
    return subprocess.run(args, input=data, stdout=subprocess.PIPE,
                          stderr=stderr, timeout=timeout, check=True).stdout


def write(path, data, *, mtime=None):
    """Publish a complete file with owner-only permissions."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(data)
            f.flush()
            if mtime is not None:
                os.utime(f.name, (mtime, mtime))
            os.fsync(f.fileno())
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def public_keys(directory):
    recipient = run("age-keygen", "-y", directory / "identity").decode().strip()
    signer = run("ssh-keygen", "-y", "-P", "", "-f", directory / "signing").decode()
    return recipient, " ".join(signer.split()[:2])


def initialize(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not (directory / "identity").exists():
        run("age-keygen", "-o", directory / "identity")
    if not (directory / "signing").exists():
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", NAMESPACE,
            "-f", directory / "signing")
    public = directory / "device.pub"
    keys = ("\n".join(public_keys(directory)) + "\n").encode()
    if public.exists() and public.read_bytes() != keys:
        raise ValueError("Existing device.pub disagrees with local keys")
    write(public, keys)
    print(f"Exchange only {public} with the other laptop")


def parse_keys(data):
    recipient, signer = data.decode("ascii").splitlines()
    if not re.fullmatch(r"age1[a-z0-9]+", recipient) or not re.fullmatch(
            r"ssh-ed25519 [A-Za-z0-9+/]+=*", signer):
        raise ValueError("Expected a codex-sync device.pub file")
    return recipient, signer


def private(path):
    if (path.is_symlink() or not path.is_file() or path.stat().st_uid != os.getuid()
            or path.stat().st_mode & 0o077):
        raise ValueError(f"Expected owner-only private key: {path}")


def device_id(device):
    return sha256(device[1].encode()).hexdigest()[:16]


class Keys:
    """Every device has a native age identity and an independent signing key."""

    def __init__(self, directory, peer, work, recovery=None):
        self.identity = directory / "identity"
        self.signing = directory / "signing"
        for key in (self.identity, self.signing):
            private(key)
        local = public_keys(directory)
        if parse_keys((directory / "device.pub").read_bytes()) != local:
            raise ValueError("Local key mismatch")
        self.device = device_id(local)
        self.configure([local, peer] if peer else [local], recovery, work)

    @classmethod
    def from_kit(cls, directory, info, work):
        self = cls.__new__(cls)
        self.identity = directory / "recovery.agekey"
        private(self.identity)
        recipient = run("age-keygen", "-y", self.identity).decode().strip()
        if info["recovery"] != recipient:
            raise ValueError("Recovery identity does not match the offline descriptor")
        self.configure(info["devices"], recipient, work)
        return self

    def configure(self, devices, recovery, work):
        if not 1 <= len(devices) <= 2:
            raise ValueError("Expected one or two laptops")
        devices = [parse_keys(("\n".join(d) + "\n").encode()) for d in devices]
        self.devices = sorted(devices)
        self.recipients = [d[0] for d in devices]
        if recovery:
            if not re.fullmatch(r"age1[a-z0-9]+", recovery):
                raise ValueError("Invalid recovery recipient")
            self.recipients.append(recovery)
        if (len(set(self.recipients)) != len(self.recipients) or
                len({d[1] for d in devices}) != len(devices)):
            raise ValueError("Each device must have independent keys")
        self.allowed = work / "allowed"
        self.signature = work / "signature"
        write(self.allowed, "".join(f"sync {d[1]}\n" for d in devices).encode())
        material = sorted([*self.recipients, *(d[1] for d in devices)])
        self.pair = sha256("\n".join(material).encode()).hexdigest()[:24]

    def seal(self, relative, raw):
        packed = relative.encode("ascii") + b"\n" + run("zstd", "-q3c", data=raw)
        signature = run("ssh-keygen", "-q", "-Y", "sign", "-n", NAMESPACE,
                        "-f", self.signing, data=packed)
        flags = [arg for recipient in self.recipients for arg in ("-r", recipient)]
        return run("age", *flags, data=signature + b"\0" + packed)

    def open(self, encrypted):
        signed = run("age", "-d", "-i", self.identity, data=encrypted)
        signature, packed = signed.split(b"\0", 1)
        write(self.signature, signature)
        run("ssh-keygen", "-q", "-Y", "verify", "-I", "sync", "-n", NAMESPACE,
            "-f", self.allowed, "-s", self.signature, data=packed)
        relative, compressed = packed.split(b"\n", 1)
        return relative.decode("ascii"), run("zstd", "-qdc", data=compressed)


class Store:
    """Only ciphertext enters upload/download directories. Never mirror deletions."""

    def __init__(self, remote, work):
        self.remote = remote
        self.work = work
        self.observed = None
        self.incoming = work / "in"
        self.outgoing = work / "out"
        self.incoming.mkdir()
        self.outgoing.mkdir()

    def call(self, *args):
        try:
            return run("rclone", "--retries", "1", "--low-level-retries", "2",
                       "--contimeout", "6s", "--timeout", "30s", "--log-level", "ERROR",
                       "--drive-skip-shortcuts", "--drive-use-trash=true", *args,
                       stderr=subprocess.PIPE, timeout=600)
        except subprocess.CalledProcessError as exc:
            if args[0] == "lsf" and exc.returncode == 3:
                return b""  # missing directory on first use
            raise OSError(exc.stderr.decode(errors="replace").strip() or str(exc)) from exc

    def names(self):
        listing = self.call("lsf", self.remote, "--files-only", "--max-depth", "1")
        names = listing.decode().splitlines()
        if len(set(names)) != len(names) or any(not OBJECT.fullmatch(n) for n in names):
            raise ValueError("Unexpected or duplicate Drive objects. Check the sync folder")
        self.observed = set(names)
        return set(names)

    def subset(self, names):
        if not all(OBJECT.fullmatch(n) for n in names):
            raise ValueError("Invalid object name")
        path = self.work / "selection"
        write(path, "".join(n + "\n" for n in sorted(names)).encode())
        return "--files-from-raw", path

    def fetch(self, names):
        if names:
            self.call("copy", self.remote, self.incoming, *self.subset(names))

    def read(self, name):
        data = (self.incoming / name).read_bytes()
        if sha256(data).hexdigest() + ".age" != name:
            raise ValueError("Corrupt download")
        return data

    def stage(self, data):
        name = sha256(data).hexdigest() + ".age"
        write(self.outgoing / name, data)
        return name

    def publish(self, names):
        if names:
            self.call("copy", self.outgoing, self.remote, "--immutable",
                      *self.subset(names))
            # Verify uploaded bytes before retiring a predecessor.
            self.call("check", self.outgoing, self.remote, "--one-way", "--download",
                      *self.subset(names))
            if self.observed is not None:
                self.observed.update(names)

    def retire(self, names):
        if names:
            self.call("delete", self.remote, "--max-depth", "1", "--max-delete",
                      str(len(names)), *self.subset(names))
            if self.observed is not None:
                self.observed.difference_update(names)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


class Vault:
    """One namespace for a fixed set of verified recipients and signing keys."""

    def __init__(self, keys, remote, work):
        self.keys = keys
        self.root = remote + "/" + keys.pair
        self.work = work
        self.shared = {}

    def store(self, label):
        store = Store(self.root + "/" + label, Path(tempfile.mkdtemp(dir=self.work)))
        if label in SHARED:
            self.shared[label] = store
        return store

    def observed_digest(self):
        # Record precisely what we reconciled, including verified publications.
        # A fresh list *after* sync could silently include an unseen peer update.
        return sha256(canonical(sorted(f"{label}/{name}" for label in SHARED
                                       for name in self.shared[label].observed))).hexdigest()

    def listing_digest(self):
        store = Store(self.root, Path(tempfile.mkdtemp(dir=self.work)))
        filters = [arg for label in SHARED for arg in ("--include", f"/{label}/*")]
        listing = store.call("lsf", self.root, "--recursive", "--max-depth", "2",
                             "--files-only", *filters)
        # Keep duplicate entries. Any discrepancy requires full reconciliation.
        return sha256(canonical(sorted(listing.decode().splitlines()))).hexdigest()

    def pack(self, label, content):
        return self.keys.seal(self.keys.pair + "/" + label, content)

    def unpack(self, label, data):
        path, raw = self.keys.open(data)
        if path != self.keys.pair + "/" + label:
            raise ValueError("Unexpected object type or recovery group")
        return raw


class Head:
    """Publish a signed replacement before retiring its predecessor.

    An interrupted commit can leave two objects. Only collapse them when one
    explicitly names the other as its predecessor. Never trust Drive mtimes.
    """

    def __init__(self, vault, label):
        self.vault, self.label = vault, label
        self.store = vault.store(label)
        self.names = self.store.names()
        self.store.fetch(self.names)
        versions = {}
        parents = set()
        for name in self.names:
            doc = json.loads(vault.unpack(label, self.store.read(name)))
            versions[name] = doc["data"]
            parents.update(doc["parents"])
        self.tips = {k: v for k, v in versions.items() if k not in parents}
        if self.names and not self.tips:
            raise ValueError("Invalid snapshot ancestry")

    def only(self):
        if len(self.tips) > 1:
            raise ValueError(f"Concurrent {self.label} publications. All copies retained")
        return next(iter(self.tips.values()), None)

    def replace(self, content):
        if len(self.tips) == 1 and self.only() == content:
            self.store.retire(self.names - self.tips.keys())
            return
        raw = canonical(dict(parents=sorted(self.tips), data=content))
        name = self.store.stage(self.vault.pack(self.label, raw))
        if self.store.names() != self.names:
            raise ValueError(f"{self.label} changed during sync. Retry")
        self.store.publish({name})
        if self.store.names() != self.names | {name}:
            raise ValueError(f"Concurrent {self.label} update. All copies retained")
        self.store.retire(self.names)
