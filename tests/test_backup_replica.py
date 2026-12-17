"""Synthetic replica tests, with a mount-backed mode on the disposable VM."""
import contextlib
import fcntl
import hashlib
import io
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import replicate_homelab_backups as replica

CHECK_VOLUME = replica.check_volume
PHYSICAL = replica.physical
FIRST = "20261215T010203Z"
SECOND = "20261216T010203Z"


class ReplicationTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        guest = os.getenv("REPLICA_VM_FIXTURE")
        if guest:
            # Paths are precommissioned by the owner-side disposable VM harness.
            root = Path(guest)
            self.src, self.dst = root / "hdd", root / "nvme"
            self.assertEqual(os.getuid(), 0)
            self.assertNotEqual(self.src.stat().st_dev, self.dst.stat().st_dev)
            for folder in (self.src, self.dst):
                for item in folder.iterdir():
                    if item.name != "lost+found":
                        self.fail("VM fixture was not freshly commissioned")
            if (self.src / "lost+found").exists():
                (self.src / "lost+found").rmdir()
            self.stack.callback(self.clean_guest)
            # The ext4 root of the loop source is a real mount. The destination is
            # a bind of a directory on the real guest root, matching the service.
            self.devices = {str(self.src): self.src.stat().st_dev, str(self.dst): self.dst.stat().st_dev}
            self.disk = {"hdd": Path("/synthetic/hdd"), "nvme": Path("/synthetic/nvme")}
            self.stack.enter_context(patch.object(replica, "devnum", side_effect=self.fixture_device))
            self.stack.enter_context(patch.object(replica, "sys_block", side_effect=self.fixture_disk))
            self.stack.enter_context(patch.object(replica, "physical", side_effect=self.fixture_physical))
        else:
            root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
            self.src, self.dst = root / "hdd", root / "nvme"
            self.src.mkdir(mode=0o700)
            self.dst.mkdir(mode=0o700)
            self.volume = self.stack.enter_context(patch.object(
                replica, "check_volume", side_effect=lambda fd, cfg, path, encrypted: Path(path).name))
            self.stack.enter_context(patch.object(replica, "safe_ancestors"))
            self.stack.enter_context(patch.object(replica, "protected", side_effect=self.fixture_permissions))
        self.guest = bool(guest)
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.root = root
        self.cfg = {
            "source": {"path": str(self.src), "inode": self.src.stat().st_ino, "uuid": "synthetic-hdd",
                       "disk": "/dev/disk/by-id/synthetic-hdd"},
            "destination": {"path": str(self.dst), "inode": self.dst.stat().st_ino, "uuid": "synthetic-nvme",
                            "disk": "/dev/disk/by-id/synthetic-nvme"},
            "limit_bytes": 32 * replica.CHUNK, "reserve_bytes": replica.CHUNK, "prune": False,
            "keep": {"postgres": 14, "k3s": 8}, "source_uids": {"postgres": os.getuid(), "k3s": os.getuid()},
        }
        (self.src / "homelab-backups").mkdir(mode=0o700)
        for family in replica.FAMILIES:
            folder = self.src / "homelab-backups" / family
            folder.mkdir(mode=0o700)
            self.put(folder / ".backup.lock", b"")
            self.pair(family, FIRST)

    def clean_guest(self):
        for folder in (self.src, self.dst):
            for item in folder.iterdir():
                if item.is_dir():
                    shutil.rmtree(item)
                else:
                    item.unlink()

    def fixture_device(self, name):
        suffix = name.rsplit("-", 1)[-1]
        if suffix == "wrong":
            suffix = "nvme"
        return self.devices[str(self.root / suffix)]

    def fixture_disk(self, dev):
        return next(self.disk[Path(name).name] for name, value in self.devices.items() if value == dev)

    def fixture_physical(self, dev):
        return {self.fixture_disk(dev)}, dev == self.devices[str(self.dst)]

    @staticmethod
    def fixture_permissions(info, **kwargs):
        import stat
        uid = kwargs.get("uid", 0) or os.getuid()
        mode = kwargs.get("mode", 0o600)
        kind = kwargs.get("kind", stat.S_IFREG)
        replica.require(info.st_uid == uid and stat.S_IMODE(info.st_mode) == mode
                        and stat.S_IFMT(info.st_mode) == kind
                        and (kind == stat.S_IFDIR or info.st_nlink == 1), "fixture permissions")

    @staticmethod
    def put(path, data):
        path.write_bytes(data)
        path.chmod(0o600)

    def pair(self, family, stamp, *, data=None, bad=None):
        parent = self.src / "homelab-backups" / family
        if family == "k3s":
            parent /= stamp
            parent.mkdir(mode=0o700, exist_ok=True)
        archive, sidecar = replica.names(family, stamp)
        data = data if data is not None else (family + stamp).encode() * 64
        self.put(parent / archive, data)
        side = f"{hashlib.sha256(data).hexdigest()}  {archive}\n".encode()
        self.put(parent / sidecar, side if bad is None else bad)
        return parent / archive

    def run_copy(self):
        replica.run(self.cfg, verify_only=False)

    def initial_identity(self):
        return {family: (self.dst / family / FIRST).stat().st_ino for family in replica.FAMILIES}

    def test_copy_repeat_orphan_and_verify_after_hdd_loss(self):
        incomplete = self.pair("postgres", SECOND)
        Path(str(incomplete) + ".sha256").unlink()
        self.run_copy()
        first = self.initial_identity()
        self.run_copy()
        self.assertEqual(self.initial_identity(), first)
        self.assertFalse((self.dst / "postgres" / SECOND).exists())
        self.cfg["source"]["path"] = str(self.root / "absent")
        replica.run(self.cfg, verify_only=True)
        if self.guest:
            root_read = self.dst / "k3s" / FIRST / "k3s-control-plane.tar"
            result = subprocess.run(["runuser", "-u", "nobody", "--", "test", "-r", str(root_read)])
            self.assertEqual(result.returncode, 1)

    def test_corrupt_digest_and_malformed_sidecar_keep_prior(self):
        self.run_copy()
        prior = self.initial_identity()
        for side in (b"0" * 64 + f"  immich-{SECOND}.dump\n".encode(), b"not a sidecar"):
            with self.subTest(side=side[:10]):
                self.pair("postgres", SECOND, bad=side)
                with self.assertRaisesRegex(replica.Rejected, "checksum mismatch|sidecar format"):
                    self.run_copy()
                self.assertEqual(self.initial_identity(), prior)
                self.assertFalse((self.dst / "postgres" / SECOND).exists())
                self.assertFalse((self.dst / "postgres" / ".incoming").exists())

    def test_existing_generation_with_different_bytes_never_replaced(self):
        self.run_copy()
        prior = self.initial_identity()
        self.pair("postgres", FIRST, data=b"replacement")
        with self.assertRaisesRegex(replica.Rejected, "different data"):
            self.run_copy()
        self.assertEqual(self.initial_identity(), prior)
        replica.run(self.cfg, verify_only=True)

    def test_missing_source_and_wrong_pin(self):
        current = self.cfg["source"]["path"]
        self.cfg["source"]["path"] = str(self.root / "missing")
        with self.assertRaises(FileNotFoundError):
            self.run_copy()
        self.cfg["source"]["path"] = current
        self.cfg["source"]["inode"] += 1
        with self.assertRaisesRegex(replica.Rejected, "source directory inode"):
            self.run_copy()
        self.assertEqual(list(self.dst.iterdir()), [])

    def test_destination_symlink_and_wrong_inode(self):
        path = self.root / "redirected"
        path.symlink_to(self.dst)
        self.cfg["destination"]["path"] = str(path)
        with self.assertRaises(OSError):
            self.run_copy()
        self.cfg["destination"]["path"] = str(self.dst)
        self.cfg["destination"]["inode"] += 1
        with self.assertRaisesRegex(replica.Rejected, "destination directory inode"):
            self.run_copy()

    def test_identity_change_during_copy_keeps_prior(self):
        self.run_copy()
        prior = self.initial_identity()
        archive = self.pair("postgres", SECOND)
        real_write = replica.write_all

        def swap(fd, data):
            real_write(fd, data)
            if archive.exists() and not archive.with_suffix(".exchanged").exists():
                archived = archive.read_bytes()
                archive.rename(archive.with_suffix(".exchanged"))
                self.put(archive, archived)

        with patch.object(replica, "write_all", side_effect=swap):
            with self.assertRaisesRegex(replica.Rejected, "source archive changed"):
                self.run_copy()
        self.assertEqual(self.initial_identity(), prior)
        self.assertFalse((self.dst / "postgres" / SECOND).exists())

    def test_killed_copy_can_only_leave_private_staging(self):
        self.run_copy()
        prior = self.initial_identity()
        self.pair("postgres", SECOND, data=b"s" * (replica.CHUNK + 10))
        pid = os.fork()
        if pid == 0:
            real_write = replica.write_all

            def kill_during_write(fd, data):
                real_write(fd, data[:128])
                os.kill(os.getpid(), signal.SIGKILL)

            with patch.object(replica, "write_all", side_effect=kill_during_write):
                self.run_copy()
            os._exit(2)
        _, status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), -signal.SIGKILL)
        self.assertTrue((self.dst / "postgres" / ".incoming").is_dir())
        self.assertFalse((self.dst / "postgres" / SECOND).exists())
        self.assertEqual(self.initial_identity(), prior)
        replica.run(self.cfg, verify_only=True)
        self.run_copy()
        self.assertFalse((self.dst / "postgres" / ".incoming").exists())
        self.assertTrue((self.dst / "postgres" / SECOND / "receipt.json").exists())

    def test_capacity_and_reserve_exhaustion(self):
        self.run_copy()
        prior = self.initial_identity()
        self.pair("postgres", SECOND, data=b"x" * (replica.CHUNK + 8))
        self.cfg["limit_bytes"] = replica.CHUNK
        with self.assertRaisesRegex(replica.Rejected, "capacity exhausted"):
            self.run_copy()
        self.cfg["limit_bytes"] = 32 * replica.CHUNK
        self.cfg["reserve_bytes"] = 1 << 55
        with self.assertRaisesRegex(replica.Rejected, "free-space reserve"):
            self.run_copy()
        self.assertEqual(self.initial_identity(), prior)
        self.assertFalse((self.dst / "postgres" / SECOND).exists())

    def test_retention_independent_and_opt_in(self):
        self.run_copy()
        archive = self.src / "homelab-backups/postgres" / f"immich-{FIRST}.dump"
        archive.unlink()
        Path(str(archive) + ".sha256").unlink()
        self.pair("postgres", SECOND)
        self.cfg["keep"]["postgres"] = 1
        self.run_copy()
        self.assertTrue((self.dst / "postgres" / FIRST).exists())
        self.assertTrue((self.dst / "postgres" / SECOND).exists())
        self.cfg["prune"] = True
        self.run_copy()
        self.assertFalse((self.dst / "postgres" / FIRST).exists())
        self.assertTrue((self.dst / "postgres" / SECOND).exists())
        self.assertTrue((self.dst / "k3s" / FIRST).exists())

    def test_producer_contention_and_source_is_unmodified(self):
        path = self.src / "homelab-backups/postgres/.backup.lock"
        with path.open("rb") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaisesRegex(replica.Rejected, "producer lock busy"):
                self.run_copy()
        self.assertEqual(path.read_bytes(), b"")
        self.run_copy()

    def test_destination_corruption_detected(self):
        self.run_copy()
        archive = self.dst / "k3s" / FIRST / "k3s-control-plane.tar"
        self.put(archive, b"x" * archive.stat().st_size)
        with self.assertRaisesRegex(replica.Rejected, "replica checksum"):
            replica.run(self.cfg, verify_only=True)

    def test_kernel_mount_and_uuid_rejection(self):
        if not self.guest:
            # Bound the exact production comparison without mounting on a development host.
            with patch.object(replica, "directory_id", return_value=(8, 12, 2)), \
                 patch.object(replica, "mount_row", return_value=("/", "/wrong", "ext4")):
                with self.assertRaisesRegex(replica.Rejected, "canonical ext4"):
                    CHECK_VOLUME(9, {}, "/wanted", encrypted=False)
            return
        self.cfg["source"]["uuid"] = "synthetic-wrong"
        with self.assertRaisesRegex(replica.Rejected, "UUID changed"):
            self.run_copy()
        self.cfg["source"]["uuid"] = "synthetic-hdd"
        subprocess.run(["umount", str(self.src)], check=True)
        try:
            self.cfg["source"]["inode"] = self.src.stat().st_ino
            with self.assertRaisesRegex(replica.Rejected, "canonical ext4"):
                self.run_copy()
        finally:
            subprocess.run(["mount", os.environ["REPLICA_VM_LOOP"], str(self.src)], check=True)

    def test_guest_destination_bind_redirection(self):
        if not self.guest:
            return
        redirect = self.root / "unapproved"
        redirect.mkdir(mode=0o700)
        subprocess.run(["mount", "--bind", str(redirect), str(self.dst)], check=True)
        try:
            self.cfg["destination"]["inode"] = self.dst.stat().st_ino
            with self.assertRaisesRegex(replica.Rejected, "canonical ext4"):
                self.run_copy()
        finally:
            subprocess.run(["umount", str(self.dst)], check=True)
            redirect.rmdir()

    def test_mapper_graph_requires_single_luks_backing(self):
        graph = self.root / "fake-sysfs"
        disk = graph / "nvme"
        part = disk / "partition1"
        crypt = graph / "dm-crypt"
        lvm = graph / "dm-lvm"
        (disk / "device").mkdir(parents=True)
        (disk / "slaves").mkdir()
        part.mkdir()
        (part / "partition").touch()
        for node, child, name in ((crypt, part, "CRYPT-LUKS2-fixture"), (lvm, crypt, "LVM-fixture")):
            (node / "dm").mkdir(parents=True)
            (node / "dm/uuid").write_text(name)
            (node / "slaves").mkdir()
            (node / "slaves" / child.name).symlink_to(child)
        # Bypass only the major/minor lookup; follow the actual synthetic sysfs graph.
        with patch.object(replica, "sys_block", return_value=lvm):
            self.assertEqual(PHYSICAL(1), ({disk}, True))
            (crypt / "dm/uuid").write_text("LVM-fixture")
            self.assertEqual(PHYSICAL(1), ({disk}, False))
            (lvm / "slaves/second").symlink_to(part)
            with self.assertRaisesRegex(replica.Rejected, "multi-device"):
                PHYSICAL(1)
        shutil.rmtree(graph)

    def test_no_prune_after_a_family_fails(self):
        self.run_copy()
        self.pair("postgres", SECOND)
        self.pair("k3s", SECOND, bad=b"bad")
        self.cfg["keep"]["postgres"] = 1
        self.cfg["prune"] = True
        with self.assertRaisesRegex(replica.Rejected, "sidecar format"):
            self.run_copy()
        self.assertTrue((self.dst / "postgres" / FIRST).exists())
        self.assertTrue((self.dst / "postgres" / SECOND).exists())
        self.assertTrue((self.dst / "k3s" / FIRST).exists())

    def selected(self, family="postgres", stamp=FIRST):
        replica.run(self.cfg, verify_only=True, selection=(family, stamp))

    def test_selected_after_partial_replication(self):
        self.pair("k3s", FIRST, bad=b"corrupt")
        with self.assertRaisesRegex(replica.Rejected, "sidecar format"):
            self.run_copy()
        self.selected()
        with self.assertRaisesRegex(replica.Rejected, "no verified generations"):
            replica.run(self.cfg, verify_only=True)

    def test_selected_ignores_missing_family(self):
        self.run_copy()
        shutil.rmtree(self.dst / "k3s")
        self.selected()
        with self.assertRaises(FileNotFoundError):
            self.selected("k3s")
        with self.assertRaises(FileNotFoundError):
            replica.run(self.cfg, verify_only=True)

    def test_selected_ignores_unrelated_corruption(self):
        self.pair("postgres", SECOND)
        self.run_copy()
        other = self.dst / "postgres" / SECOND / "receipt.json"
        self.put(other, b"corrupt")
        self.put(self.dst / "k3s" / FIRST / "k3s-control-plane.tar", b"corrupt")
        self.selected()
        with self.assertRaisesRegex(replica.Rejected, "invalid replica receipt"):
            self.selected(stamp=SECOND)
        with self.assertRaisesRegex(replica.Rejected, "invalid replica receipt"):
            replica.run(self.cfg, verify_only=True)

    def test_selected_verification_after_hdd_loss(self):
        self.run_copy()
        if self.guest:
            subprocess.run(["umount", str(self.src)], check=True)
            self.addCleanup(subprocess.run, ["mount", os.environ["REPLICA_VM_LOOP"], str(self.src)], check=True)
        else:
            self.cfg["source"]["path"] = str(self.root / "absent")
        self.selected("k3s")
        self.selected("postgres")

    def test_selected_rejects_archive_sidecar_receipt_and_permissions(self):
        self.run_copy()
        folder = self.dst / "postgres" / FIRST
        archive, sidecar = replica.names("postgres", FIRST)
        for name in (archive, sidecar, "receipt.json"):
            with self.subTest(name=name):
                path = folder / name
                data = path.read_bytes()
                self.put(path, b"x" * len(data))
                try:
                    with self.assertRaises(replica.Rejected):
                        self.selected()
                finally:
                    self.put(path, data)
                path.chmod(0o644)
                try:
                    with self.assertRaises(replica.Rejected):
                        self.selected()
                finally:
                    path.chmod(0o600)
        self.selected()

    def test_selected_rejects_invalid_selectors_and_replication(self):
        for family, stamp in (("../postgres", FIRST), ("postgres", "../" + FIRST),
                              ("k3s", "20261316T010203Z"), ("k3s", ".incoming")):
            with self.subTest(family=family, stamp=stamp):
                with self.assertRaisesRegex(replica.Rejected, "invalid verification selection"):
                    self.selected(family, stamp)
        with self.assertRaisesRegex(replica.Rejected, "invalid verification selection"):
            replica.run(self.cfg, verify_only=False, selection=("postgres", FIRST))

    def test_selected_obeys_shared_repository_lock(self):
        self.run_copy()
        with (self.dst / ".replica.lock").open("rb") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaisesRegex(replica.Rejected, "repository or backup producer lock busy"):
                self.selected()
            fcntl.flock(fd, fcntl.LOCK_SH)
            self.selected()
            with self.assertRaisesRegex(replica.Rejected, "repository or backup producer lock busy"):
                self.run_copy()

    def test_selected_checks_destination_pin(self):
        self.run_copy()
        self.cfg["destination"]["inode"] += 1
        with self.assertRaisesRegex(replica.Rejected, "destination directory inode changed"):
            self.selected()

    def test_shared_disk_rejected(self):
        if self.guest:
            self.disk["hdd"] = self.disk["nvme"]
            with self.assertRaisesRegex(replica.Rejected, "share a physical device"):
                self.run_copy()
        else:
            self.volume.side_effect = None
            self.volume.return_value = Path("same-disk")
            with self.assertRaisesRegex(replica.Rejected, "share a physical device"):
                self.run_copy()


class VerificationUnitTests(unittest.TestCase):
    def test_verifier_keeps_resource_bounds_and_has_no_source_requirement(self):
        root = Path(__file__).resolve().parents[1]
        units = root / "systemd"
        worker = (units / "homelab-backup-replica.service").read_text().splitlines()
        verifier = (units / "homelab-backup-verify@.service").read_text().splitlines()
        controls = ("CPUQuota=", "MemoryHigh=", "MemoryMax=", "MemorySwapMax=", "TasksMax=",
                    "TimeoutStartSec=", "TimeoutStartFailureMode=", "TimeoutStopSec=", "KillMode=")
        self.assertEqual([line for line in worker if line.startswith(controls)],
                         [line for line in verifier if line.startswith(controls)])
        self.assertIn("User=root", verifier)
        self.assertIn("NoNewPrivileges=yes", verifier)
        self.assertIn("CapabilityBoundingSet=", verifier)
        self.assertIn("ProtectSystem=strict", verifier)
        self.assertIn("ReadOnlyPaths=/var/lib/homelab-backup-replica", verifier)
        self.assertNotIn("[Install]", verifier)
        self.assertFalse(any(line.startswith(("AssertPathIsMountPoint=", "ReadWritePaths=", "RequiresMountsFor=",
                                              "After=mnt-disk1.mount")) for line in verifier))
        site = root / "host/homeserver/backup-replica"
        copy_io = (site / "20-io.conf.example").read_text().splitlines()
        verify_io = (site / "20-verify-io.conf.example").read_text().splitlines()
        self.assertEqual([line for line in copy_io if "NVME_CHARGE_DEVICE" in line],
                         [line for line in verify_io if line.startswith(("IOReadBandwidthMax=", "IOWriteBandwidthMax="))])


if __name__ == "__main__":
    unittest.main()
