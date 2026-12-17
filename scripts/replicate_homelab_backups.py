#!/usr/bin/env python3
"""Replicate the two existing HomeServer archive formats into a private ext4 repository."""
import argparse
import contextlib
import ctypes
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat

GIB = 1 << 30
CHUNK = 1 << 20
ENTRY_LIMIT = 4096
METADATA_ALLOWANCE = 64 << 10
DIR = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
STAMP = r"[0-9]{8}T[0-9]{6}Z"
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
DIGEST = r"[0-9a-f]{64}"
FAMILIES = ("postgres", "k3s")
RECEIPT = "receipt.json"


class Rejected(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise Rejected(reason)


@contextlib.contextmanager
def opened(path, flags, mode=0o600, *, parent=None):
    fd = os.open(path, flags, mode, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def directory(path):
    """Open every component without following symlinks."""
    with contextlib.ExitStack() as stack:
        fd = stack.enter_context(opened("/", DIR))
        for name in Path(path).parts[1:]:
            fd = stack.enter_context(opened(name, DIR, parent=fd))
        yield fd


def signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def same_entry(parent, name, fd):
    return signature(os.stat(name, dir_fd=parent, follow_symlinks=False)) == signature(os.fstat(fd))


def directory_id(fd):
    s = os.fstat(fd)
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as info:
        for line in info:
            if line.startswith("mnt_id:"):
                return s.st_dev, int(line.split()[1]), s.st_ino
    raise Rejected("descriptor mount ID unavailable")


def on_mount(fd, mount):
    require(directory_id(fd)[:2] == mount[:2], "unexpected nested or replaced mount")


def mount_row(fd):
    _, mount, _ = directory_id(fd)
    with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as mounts:
        for line in mounts:
            fields, fs = line.rstrip().split(" - ", 1)
            parts = fields.split()
            if int(parts[0]) == mount:
                return parts[3], parts[4], fs.split()[0]
    raise Rejected("mount no longer present")


def devnum(path):
    info = os.stat(path)
    require(stat.S_ISBLK(info.st_mode), "configured identity is not a block device")
    return info.st_rdev


def sys_block(dev):
    return Path(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}").resolve(strict=True)


def physical(dev):
    """Resolve a partition or a device-mapper stack to kernel whole-disk leaves."""
    def leaves(node):
        if (node / "partition").exists():
            return leaves(node.parent)
        children = tuple((node / "slaves").iterdir())
        if children:
            require(len(children) == 1 and (node / "dm").is_dir(),
                    "unsupported multi-device or non-mapper stack")
            disks, encrypted = leaves(children[0].resolve(strict=True))
            return disks, encrypted or (node / "dm/uuid").read_text().startswith("CRYPT-LUKS")
        require((node / "device").exists() and not (node / "dm").exists(),
                "unsupported block topology")
        return {node}, False

    return leaves(sys_block(dev))


def check_volume(fd, volume, path, *, encrypted):
    dev, _, _ = directory_id(fd)
    root, target, fstype = mount_row(fd)
    allowed = {("/", path)}
    if encrypted:
        allowed = {("/", "/"), (path, path)}
    require(fstype == "ext4" and (root, target) in allowed,
            "required canonical ext4 attachment unavailable")
    require(dev == devnum("/dev/disk/by-uuid/" + volume["uuid"]), "filesystem UUID changed")
    disks, crypt = physical(dev)
    disk = sys_block(devnum(volume["disk"]))
    require(disks == {disk} and (not encrypted or crypt),
            "physical backing or destination LUKS ancestry changed")
    return disk


def protected(info, *, uid=0, kind=stat.S_IFREG, mode=0o600):
    require(stat.S_IFMT(info.st_mode) == kind and info.st_uid == uid
            and (uid != 0 or info.st_gid == 0) and stat.S_IMODE(info.st_mode) == mode
            and (kind == stat.S_IFDIR or info.st_nlink == 1), "unprotected repository or source object")


def safe_path(value):
    require(isinstance(value, str) and re.fullmatch(r"/[a-zA-Z0-9._/-]+", value)
            and all(p not in ("", ".", "..") for p in value.split("/")[1:]), "invalid configured path")


def safe_ancestors(path):
    """The root-controlled namespace includes the managed path's parent."""
    for ancestor in reversed(Path(path).parents):
        with directory(ancestor) as fd:
            info = os.fstat(fd)
            require(info.st_uid == info.st_gid == 0 and not info.st_mode & 0o022,
                    "untrusted installation or mount ancestor")


def load_config(path):
    safe_ancestors(path)
    with directory(Path(path).parent) as parent, opened(Path(path).name, FILE, parent=parent) as fd:
        protected(os.fstat(fd))
        raw = os.read(fd, 8193)
    require(len(raw) <= 8192, "oversized configuration")
    try:
        cfg = json.loads(raw)
        require(isinstance(cfg, dict)
                and cfg.keys() == {"source", "destination", "limit_bytes", "reserve_bytes", "prune",
                                   "keep", "source_uids"}, "invalid configuration keys")
        for key in ("source", "destination"):
            row = cfg[key]
            require(isinstance(row, dict) and row.keys() == {"path", "uuid", "disk", "inode"},
                    "invalid volume configuration")
            safe_path(row["path"])
            require(isinstance(row["uuid"], str) and re.fullmatch(UUID, row["uuid"]), "invalid UUID pin")
            safe_path(row["disk"])
            require(re.fullmatch(r"/dev/disk/by-id/[A-Za-z0-9._-]+", row["disk"]),
                    "whole-disk by-id path required")
            require(type(row["inode"]) is int and row["inode"] > 0, "directory inode pin required")
        source, destination = (cfg[x]["path"] for x in ("source", "destination"))
        require(source != destination and not Path(source).is_relative_to(destination)
                and not Path(destination).is_relative_to(source), "overlapping source and destination")
        for key in ("limit_bytes", "reserve_bytes"):
            require(type(cfg[key]) is int and 0 < cfg[key] <= 1 << 50, "invalid capacity setting")
        require(cfg["limit_bytes"] >= METADATA_ALLOWANCE and type(cfg["prune"]) is bool,
                "invalid pruning or capacity setting")
        for key in ("keep", "source_uids"):
            require(isinstance(cfg[key], dict) and cfg[key].keys() == set(FAMILIES), "invalid family policy")
        for family in FAMILIES:
            require(type(cfg["keep"][family]) is int and 1 <= cfg["keep"][family] <= 256
                    and type(cfg["source_uids"][family]) is int
                    and 0 <= cfg["source_uids"][family] < 2**32 - 1, "invalid family limits")
    except (TypeError, UnicodeError, json.JSONDecodeError) as exc:
        raise Rejected("invalid configuration") from exc
    return cfg


def entries(fd):
    with os.scandir(fd) as found:
        names = []
        for item in found:
            require(len(names) < ENTRY_LIMIT, "directory entry limit exceeded")
            names.append(item.name)
    return names


def generation(value):
    if not re.fullmatch(STAMP, value):
        return False
    try:
        dt.datetime.strptime(value, "%Y%m%dT%H%M%SZ")
    except ValueError:
        return False
    return True


def names(family, stamp):
    archive = f"immich-{stamp}.dump" if family == "postgres" else "k3s-control-plane.tar"
    return archive, archive + ".sha256"


def expected_digest(fd, sidecar, limit, mount, uid):
    with opened(sidecar, FILE, parent=fd) as side:
        info = os.fstat(side)
        protected(info, uid=uid)
        on_mount(side, mount)
        require(0 < info.st_size <= 256, "invalid checksum sidecar size")
        raw = os.read(side, 257)
        require(len(raw) == info.st_size and signature(info) == signature(os.fstat(side))
                and same_entry(fd, sidecar, side), "checksum sidecar changed")
    match = re.fullmatch(rb"([0-9a-f]{64})  " + re.escape(limit.encode("ascii")) + rb"\n", raw)
    require(match, "invalid checksum sidecar format")
    return match[1].decode("ascii"), raw, signature(info)


def write_all(fd, data):
    while data:
        size = os.write(fd, data)
        require(size > 0, "short destination write")
        data = data[size:]


def stream_digest(fd, size, *, copy=None):
    remaining = size
    digest = hashlib.sha256()
    while remaining:
        chunk = os.read(fd, min(CHUNK, remaining))
        require(chunk, "archive shortened")
        digest.update(chunk)
        if copy is not None:
            copy(chunk)
        remaining -= len(chunk)
    require(not os.read(fd, 1), "archive grew")
    return digest.hexdigest()


def usage(info):
    return max(info.st_blocks * 512, info.st_size)


def emit(outcome, **fields):
    print(json.dumps({"at": dt.datetime.now(dt.timezone.utc).isoformat(),
                      "outcome": outcome, **fields}, sort_keys=True), flush=True)


def rename_new(parent, old, new):
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    require(rename is not None, "atomic no-replace rename unavailable")
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    if rename(parent, os.fsencode(old), parent, os.fsencode(new), 1) != 0:  # RENAME_NOREPLACE
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


@contextlib.contextmanager
def lock(parent, name, mount, uid, flags, *, create=False):
    with opened(name, FILE | (os.O_CREAT if create else 0), parent=parent) as fd:
        protected(os.fstat(fd), uid=uid)
        on_mount(fd, mount)
        try:
            fcntl.flock(fd, flags | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Rejected("repository or backup producer lock busy") from exc
        require(same_entry(parent, name, fd), "lock path changed")
        yield fd


class Repository:
    def __init__(self, cfg, dest, dest_disk):
        self.cfg = cfg
        self.dest = dest
        self.mount = directory_id(dest)
        self.disk = dest_disk

    def check_path(self):
        cfg = self.cfg["destination"]
        with directory(cfg["path"]) as fd:
            require(directory_id(fd) == self.mount, "destination attachment changed")
            require(check_volume(fd, cfg, cfg["path"], encrypted=True) == self.disk,
                    "destination backing changed")
            protected(os.fstat(fd), kind=stat.S_IFDIR, mode=0o700)

    def reserve(self, demand=0):
        space = os.fstatvfs(self.dest)
        require(space.f_bavail * space.f_frsize >= self.cfg["reserve_bytes"] + demand,
                "destination free-space reserve")

    @contextlib.contextmanager
    def folder(self, parent, name, *, create=False):
        if create:
            try:
                os.mkdir(name, 0o700, dir_fd=parent)
                os.fsync(parent)
            except FileExistsError:
                pass
        with opened(name, DIR, parent=parent) as fd:
            protected(os.fstat(fd), kind=stat.S_IFDIR, mode=0o700)
            on_mount(fd, self.mount)
            yield fd

    def remove_partial(self, family_dir, label, family):
        # Only remove names our protocol can create. A mount or unknown file is a hard failure.
        try:
            folder = os.open(label, DIR, dir_fd=family_dir)
        except FileNotFoundError:
            return
        try:
            protected(os.fstat(folder), kind=stat.S_IFDIR, mode=0o700)
            on_mount(folder, self.mount)
            allowed = (r"immich-" + STAMP + r"\.dump(?:\.sha256)?"
                       if family == "postgres" else r"k3s-control-plane\.tar(?:\.sha256)?")
            files = entries(folder)
            for name in files:
                require(name == RECEIPT or re.fullmatch(allowed, name), "unexpected staging contents")
                with opened(name, FILE, parent=folder) as fd:
                    protected(os.fstat(fd))
                    on_mount(fd, self.mount)
                    require(same_entry(folder, name, fd), "staged file changed")
            for name in files:
                os.unlink(name, dir_fd=folder)
            os.fsync(folder)
        finally:
            os.close(folder)
        os.rmdir(label, dir_fd=family_dir)
        os.fsync(family_dir)

    def manifest(self, folder, family, stamp, *, verify):
        archive, sidecar = names(family, stamp)
        require(set(entries(folder)) == {archive, sidecar, RECEIPT}, "incomplete or unexpected replica files")
        expected, _, _ = expected_digest(folder, sidecar, archive, self.mount, 0)
        with opened(RECEIPT, FILE, parent=folder) as receipt, opened(archive, FILE, parent=folder) as fd:
            size = os.fstat(fd).st_size
            for item in (receipt, fd):
                protected(os.fstat(item))
                on_mount(item, self.mount)
            raw = os.read(receipt, 1025)
            require(len(raw) <= 1024 and same_entry(folder, RECEIPT, receipt), "invalid replica receipt")
            try:
                record = json.loads(raw)
                require(isinstance(record, dict)
                        and record.keys() == {"family", "generation", "sha256", "bytes", "verified_at"}
                        and (record["family"], record["generation"], record["sha256"], record["bytes"])
                        == (family, stamp, expected, size) and type(record["bytes"]) is int and size > 0,
                        "invalid replica receipt")
                timestamp = dt.datetime.fromisoformat(record["verified_at"])
                require(timestamp.tzinfo == dt.timezone.utc, "invalid verification time")
            except (TypeError, ValueError) as exc:
                raise Rejected("invalid replica receipt") from exc
            if verify:
                before = signature(os.fstat(fd))
                require(stream_digest(fd, size) == expected and before == signature(os.fstat(fd))
                        and same_entry(folder, archive, fd), "replica checksum or identity mismatch")
            with opened(sidecar, FILE, parent=folder) as side:
                return record, sum(usage(os.fstat(i)) for i in (folder, receipt, fd, side))

    def inventory(self, families):
        total = usage(os.fstat(self.dest))
        require(set(entries(self.dest)) == {*FAMILIES, ".replica.lock"}, "unexpected repository root contents")
        with opened(".replica.lock", FILE, parent=self.dest) as fd:
            total += usage(os.fstat(fd))
        for family, fd in families.items():
            total += usage(os.fstat(fd))
            for stamp in entries(fd):
                require(generation(stamp), "unexpected repository entry")
                with self.folder(fd, stamp) as folder:
                    _, consumed = self.manifest(folder, family, stamp, verify=False)
                    total += consumed
        require(total <= self.cfg["limit_bytes"], "repository capacity exceeded")
        return total

    def publish(self, family_dir, family, stamp, staged, used):
        self.check_path()
        with self.folder(self.dest, family) as current:
            require(directory_id(current) == directory_id(family_dir), "destination family changed")
        _, allocated = self.manifest(staged, family, stamp, verify=False)
        require(used + allocated + METADATA_ALLOWANCE <= self.cfg["limit_bytes"],
                "repository capacity exceeded before publication")
        self.reserve()
        rename_new(family_dir, ".incoming", stamp)

    def retain(self, families):
        for family, fd in families.items():
            stamps = sorted(entries(fd), reverse=True)
            keep = self.cfg["keep"][family]
            if len(stamps) <= keep:
                continue
            for stamp in stamps[:keep]:
                with self.folder(fd, stamp) as folder:
                    self.manifest(folder, family, stamp, verify=True)
            for stamp in stamps[keep:]:
                self.check_path()
                with self.folder(self.dest, family) as current:
                    require(directory_id(current) == directory_id(fd), "destination family changed")
                rename_new(fd, stamp, ".retiring")
                os.fsync(fd)
                self.remove_partial(fd, ".retiring", family)
                emit("pruned", family=family, generation=stamp)


class Source:
    def __init__(self, cfg, directory_fd, disk):
        self.cfg = cfg
        self.fd = directory_fd
        self.mount = directory_id(directory_fd)
        self.disk = disk

    @contextlib.contextmanager
    def folder(self, family):
        with opened("homelab-backups", DIR, parent=self.fd) as base, opened(family, DIR, parent=base) as fd:
            on_mount(base, self.mount)
            on_mount(fd, self.mount)
            protected(os.fstat(fd), uid=self.cfg["source_uids"][family], kind=stat.S_IFDIR, mode=0o700)
            yield fd

    def check_path(self, family, folder):
        cfg = self.cfg["source"]
        with directory(cfg["path"]) as fd, self.folder(family) as current:
            require(directory_id(fd) == self.mount and directory_id(current) == directory_id(folder),
                    "source attachment or directory changed")
            require(check_volume(fd, cfg, cfg["path"], encrypted=False) == self.disk,
                    "source physical backing changed")

    def stamps(self, family, folder, uid):
        with lock(folder, ".backup.lock", self.mount, uid, fcntl.LOCK_SH):
            self.check_path(family, folder)
            found = set(entries(folder))
            if family == "postgres":
                result = [entry[7:-5] for entry in found if entry.startswith("immich-")
                          and entry.endswith(".dump") and generation(entry[7:-5])
                          and entry + ".sha256" in found]
            else:
                result = [entry for entry in found if generation(entry)]
            require(result, "no completed generations in source family")
            return sorted(result)


@contextlib.contextmanager
def source_files(source, family_dir, family, stamp, uid):
    archive, sidecar = names(family, stamp)
    with contextlib.ExitStack() as stack:
        with lock(family_dir, ".backup.lock", source.mount, uid, fcntl.LOCK_SH):
            source.check_path(family, family_dir)
            folder = family_dir
            if family == "k3s":
                folder = stack.enter_context(opened(stamp, DIR, parent=family_dir))
                on_mount(folder, source.mount)
                protected(os.fstat(folder), uid=uid, kind=stat.S_IFDIR, mode=0o700)
            digest, sidecar_bytes, side_signature = expected_digest(folder, sidecar, archive, source.mount, uid)
            fd = stack.enter_context(opened(archive, FILE, parent=folder))
            info = os.fstat(fd)
            protected(info, uid=uid)
            on_mount(fd, source.mount)
            require(info.st_size > 0, "empty archive")
        after_verify = []
        yield fd, info, digest, sidecar_bytes, after_verify
        # A producer can complete or prune during streaming. Only publish if the exact
        # selected files are still attached and unchanged under the same producer lock.
        with lock(family_dir, ".backup.lock", source.mount, uid, fcntl.LOCK_SH):
            source.check_path(family, family_dir)
            if family == "k3s":
                with opened(stamp, DIR, parent=family_dir) as current:
                    require(directory_id(current) == directory_id(folder), "source generation changed")
            require(signature(info) == signature(os.fstat(fd)) and same_entry(folder, archive, fd),
                    "source archive changed")
            require(expected_digest(folder, sidecar, archive, source.mount, uid)
                    == (digest, sidecar_bytes, side_signature), "source checksum sidecar changed")
            for operation in after_verify:
                operation()


def write_file(folder, name, data):
    with opened(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, parent=folder) as fd:
        write_all(fd, data)
        os.fsync(fd)


def replicate(repo, source, family, stamp, family_dir, dest_dir, used):
    uid = repo.cfg["source_uids"][family]
    archive, sidecar = names(family, stamp)
    try:
        with contextlib.ExitStack() as stage:
            with source_files(source, family_dir, family, stamp, uid) as selected:
                src_file, info, digest, sidecar_bytes, after_verify = selected
                try:
                    existing = os.stat(stamp, dir_fd=dest_dir, follow_symlinks=False)
                except FileNotFoundError:
                    existing = None
                if existing is not None:
                    with repo.folder(dest_dir, stamp) as published:
                        record, _ = repo.manifest(published, family, stamp, verify=True)
                    require(record["sha256"] == digest and record["bytes"] == info.st_size,
                            "different data already published under this generation")
                    require(stream_digest(src_file, info.st_size) == digest, "source archive checksum mismatch")
                    status = "already-verified"
                else:
                    required = info.st_size + METADATA_ALLOWANCE
                    require(used + required <= repo.cfg["limit_bytes"], "repository capacity exhausted")
                    repo.reserve(required)
                    os.mkdir(".incoming", 0o700, dir_fd=dest_dir)
                    staged = stage.enter_context(repo.folder(dest_dir, ".incoming"))
                    with opened(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                parent=staged) as fd:
                        def copy(chunk):
                            repo.reserve(len(chunk) + METADATA_ALLOWANCE)
                            write_all(fd, chunk)
                        require(stream_digest(src_file, info.st_size, copy=copy) == digest,
                                "source archive checksum mismatch")
                        os.fsync(fd)
                    with opened(archive, FILE, parent=staged) as output:
                        require(stream_digest(output, info.st_size) == digest, "staged archive checksum mismatch")
                    write_file(staged, sidecar, sidecar_bytes)
                    record = {"family": family, "generation": stamp, "sha256": digest,
                              "bytes": info.st_size, "verified_at": dt.datetime.now(dt.timezone.utc).isoformat()}
                    write_file(staged, RECEIPT, (json.dumps(record, sort_keys=True) + "\n").encode("ascii"))
                    _, charged = repo.manifest(staged, family, stamp, verify=False)
                    os.fsync(staged)
                    after_verify.append(lambda: repo.publish(dest_dir, family, stamp, staged, used))
                    status = "published"
            if status == "published":
                os.fsync(dest_dir)
                used += charged + METADATA_ALLOWANCE
    finally:
        repo.remove_partial(dest_dir, ".incoming", family)
    emit(status, family=family, generation=stamp, bytes=record["bytes"], verified_at=record["verified_at"])
    return used


def verify_generation(repo, family_dir, family, stamp):
    with repo.folder(family_dir, stamp) as folder:
        record, _ = repo.manifest(folder, family, stamp, verify=True)
        require(same_entry(family_dir, stamp, folder), "replica generation changed")
    require(same_entry(repo.dest, family, family_dir), "replica family changed")
    repo.check_path()
    emit("verified", family=family, generation=stamp, bytes=record["bytes"],
         verified_at=record["verified_at"])


def run(cfg, *, verify_only, selection=None):
    if selection is not None:
        family, stamp = selection
        require(verify_only and family in FAMILIES and generation(stamp), "invalid verification selection")
    dest_cfg = cfg["destination"]
    with contextlib.ExitStack() as stack:
        safe_ancestors(dest_cfg["path"])
        dst = stack.enter_context(directory(dest_cfg["path"]))
        protected(os.fstat(dst), kind=stat.S_IFDIR, mode=0o700)
        require(os.fstat(dst).st_ino == dest_cfg["inode"], "destination directory inode changed")
        repo = Repository(cfg, dst, check_volume(dst, dest_cfg, dest_cfg["path"], encrypted=True))
        if not verify_only:
            repo.reserve(METADATA_ALLOWANCE)
            src_cfg = cfg["source"]
            safe_ancestors(src_cfg["path"])
            src = stack.enter_context(directory(src_cfg["path"]))
            require(os.fstat(src).st_ino == src_cfg["inode"], "source directory inode changed")
            source = Source(cfg, src, check_volume(src, src_cfg, src_cfg["path"], encrypted=False))
            require(source.disk != repo.disk, "source and destination share a physical device")
        stack.enter_context(lock(dst, ".replica.lock", repo.mount, 0,
                                 fcntl.LOCK_SH if verify_only else fcntl.LOCK_EX, create=not verify_only))
        if selection is not None:
            with repo.folder(dst, family) as family_dir:
                verify_generation(repo, family_dir, family, stamp)
            return
        families = {}
        for family in FAMILIES:
            fd = stack.enter_context(repo.folder(dst, family, create=not verify_only))
            if not verify_only:
                for scratch in (".incoming", ".retiring"):
                    repo.remove_partial(fd, scratch, family)
            families[family] = fd
        if verify_only:
            # Recovery verification remains available if a killed copy left private staging.
            for family, fd in families.items():
                stamps = [item for item in entries(fd) if item not in (".incoming", ".retiring")]
                require(stamps, "no verified generations in destination family")
                for stamp in sorted(stamps):
                    require(generation(stamp), "unexpected repository entry")
                    verify_generation(repo, fd, family, stamp)
            repo.check_path()
        else:
            used = repo.inventory(families)
            for family, dest_dir in families.items():
                with source.folder(family) as family_dir:
                    stamps = source.stamps(family, family_dir, cfg["source_uids"][family])
                    for stamp in stamps:
                        try:
                            used = replicate(repo, source, family, stamp, family_dir, dest_dir, used)
                        except (OSError, Rejected):
                            emit("generation-failed", family=family, generation=stamp)
                            raise
            repo.inventory(families)
            if cfg["prune"]:
                repo.retain(families)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="/etc/homelab-backup-replica/config.json")
    parser.add_argument("--verify-only", nargs="?", const="all", metavar="FAMILY:GENERATION",
                        help="verify all destination copies or one exact generation without the HDD")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        require(os.geteuid() == os.getegid() == 0, "owner-root execution required")
        safe_path(args.config)
        selection = None
        if args.verify_only not in (None, "all"):
            family, separator, stamp = args.verify_only.partition(":")
            require(separator and family in FAMILIES and generation(stamp), "invalid verification selection")
            selection = (family, stamp)
        run(load_config(args.config), verify_only=args.verify_only is not None, selection=selection)
    except Rejected as exc:
        emit("failed", reason=str(exc))
        return 1
    except OSError as exc:
        emit("failed", errno=exc.errno,
             reason="filesystem or device operation failed")
        return 1
    if selection is not None:
        emit("complete", operation="verify", family=family, generation=stamp)
    else:
        emit("complete", operation="verify" if args.verify_only else "replicate")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
