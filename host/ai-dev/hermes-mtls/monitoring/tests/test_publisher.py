import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[2] / 'check-expiry.py'
POINTS = {
    'check_timestamp_seconds': 1796997000,
    'installed': 0,
    'installed_not_after_seconds': 0,
    'served_verified': 0,
    'transaction_pending': 1,
    'renewal_ok': 0,
    'client_ca_not_after_seconds': 0,
}
PREFIX = 'hermes_mtls_guest_'


def snapshot(points, *, typed=False):
    return ''.join((f'# TYPE {PREFIX}{name} gauge\n' if typed else '') +
                   f'{PREFIX}{name} {value}\n' for name, value in points.items())


class PublisherTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.source = base / 'source' / 'status.prom'
        self.source.parent.mkdir()
        self.dest = base / 'export' / 'status.prom'
        self.dest.parent.mkdir()
        self.source.write_text(snapshot(POINTS), encoding='ascii')

    def publish(self):
        return subprocess.run(
            [sys.executable, '-B', str(SCRIPT), '--relay-guest-status', str(self.source),
             '--output', str(self.dest)], capture_output=True, text=True, timeout=3,
        )

    def test_publishes_exact_unhealthy_snapshot_and_original_timestamp(self):
        run = self.publish()
        self.assertEqual((run.returncode, run.stdout), (0, ''), run.stderr)
        self.assertEqual(self.dest.read_text(), snapshot(dict(sorted(POINTS.items())), typed=True))
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o644)
        previous = self.dest.stat()
        run = self.publish()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.dest.stat().st_mtime_ns, previous.st_mtime_ns)
        self.assertEqual(self.dest.stat().st_ino, previous.st_ino)

    def test_replaces_previous_file_atomically_on_fresh_source(self):
        self.assertEqual(self.publish().returncode, 0)
        with self.dest.open('r') as old:
            self.source.write_text(snapshot(POINTS | {'check_timestamp_seconds': 1796997060}))
            self.assertEqual(self.publish().returncode, 0)
            self.assertIn('1796997000', old.read())
            self.assertIn('1796997060', self.dest.read_text())
            self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])

    def test_invalid_or_unavailable_source_never_refreshes_or_replaces_proof(self):
        self.assertEqual(self.publish().returncode, 0)
        old = self.dest.read_bytes(), self.dest.stat().st_mtime_ns
        for bad in (b'', b'x'*4097, b'\xff', self.source.read_bytes() + b'unrelated 1\n',
                    self.source.read_bytes() + b'hermes_mtls_guest_installed 1\n',
                    snapshot(POINTS | {'installed': 2}).encode()):
            with self.subTest(bad=bad[:32]):
                self.source.write_bytes(bad)
                run = self.publish()
                self.assertIn('FAIL guest snapshot', run.stderr)
                self.assertEqual(run.returncode, 1)
                self.assertEqual((self.dest.read_bytes(), self.dest.stat().st_mtime_ns), old)
        self.source.unlink()
        self.assertEqual(self.publish().returncode, 1)
        os.mkfifo(self.source)
        self.assertEqual(self.publish().returncode, 1)
        self.source.unlink()
        self.source.symlink_to(self.dest)
        self.assertEqual(self.publish().returncode, 1)
        self.assertEqual((self.dest.read_bytes(), self.dest.stat().st_mtime_ns), old)

    def test_does_not_publish_any_output_without_valid_evidence(self):
        self.source.unlink()
        self.assertEqual(self.publish().returncode, 1)
        self.assertFalse(self.dest.exists())

    def test_legacy_stdout_remains_a_valid_relay(self):
        run = subprocess.run([sys.executable, '-B', str(SCRIPT), '--relay-guest-status',
                              str(self.source)], capture_output=True, text=True, timeout=3)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, snapshot(dict(sorted(POINTS.items()))))


if __name__ == '__main__':
    unittest.main()
