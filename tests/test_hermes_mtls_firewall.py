"""Offline acceptance for the dedicated Hermes mTLS filter."""

from contextlib import redirect_stderr
import fcntl
from io import StringIO
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

GUEST = Path(__file__).resolve().parents[1] / "host/ai-dev/hermes-mtls"
HERMES = 20341
STUNNEL = 20342


class FirewallTest(unittest.TestCase):
    def assert_policy(self, rules, hermes=HERMES, stunnel=STUNNEL):
        # Match the entire ruleset in order, including the fallback drops.
        self.assertEqual(
            [line.strip() for line in rules.splitlines() if line.strip()],
            [
                "destroy table inet hermes_mtls_guard",
                "table inet hermes_mtls_guard {",
                "chain input {",
                "type filter hook input priority filter; policy accept;",
                'iifname != "lo" tcp dport 9120 counter drop',
                'iifname "lo" ip daddr 192.168.122.10 tcp dport 9443 counter accept',
                'iifname "ens2" ip saddr 192.168.122.1 ip daddr 192.168.122.10 tcp dport 9443 counter accept',
                "tcp dport 9443 counter drop",
                "}",
                "chain output {",
                "type filter hook output priority filter; policy accept;",
                f'oifname "lo" ip daddr 127.0.0.1 tcp dport 9120 meta skuid {stunnel} counter accept',
                f'oifname "lo" ip daddr 127.0.0.1 tcp dport 9120 meta skuid {hermes} counter accept',
                'oifname "lo" tcp dport 9120 counter drop',
                'oifname "lo" ip daddr 192.168.122.10 tcp dport 9443 meta skuid != 0 counter drop',
                "}",
                "}",
            ],
        )

    def test_native_policy(self):
        rules = (GUEST / "firewall.nft.in").read_text()
        self.assert_policy(rules.replace("__HERMES_UID__", str(HERMES))
                           .replace("__STUNNEL_UID__", str(STUNNEL)))


    def setUp(self):
        installer = runpy.run_path(str(GUEST / "install-firewall.py"))
        self.main = installer["main"]
        self.settings = self.main.__globals__
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.firewall = root / "hermes-mtls/firewall.nft"
        self.unit = root / "systemd/system/hermes-mtls-firewall.service"
        self.firewall.parent.mkdir()
        self.unit.parent.mkdir(parents=True)
        self.settings.update(FIREWALL=self.firewall, UNIT=self.unit)
        self.accounts = {"hermes": HERMES, "hermes-mtls": STUNNEL}
        self.enterContext(patch("pwd.getpwnam", side_effect=self.lookup))
        self.validation = self.enterContext(
            patch("subprocess.run", side_effect=self.check_candidate)
        )
        self.stderr = self.enterContext(redirect_stderr(StringIO()))

    def installed_files(self):
        return set(self.firewall.parent.iterdir()) | set(self.unit.parent.iterdir())

    def lookup(self, name):
        return SimpleNamespace(pw_uid=self.accounts[name])

    def check_candidate(self, args, **options):
        if args[0] == "/usr/bin/systemd-analyze":
            self.assertEqual(args[1:5], ["--man=no", "--generators=no", "--recursive-errors=no", "verify"])
            candidate, listener = args[5:]
            self.assertEqual(listener, self.unit.with_name("hermes-mtls.service"))
            self.assertEqual(candidate.name, self.unit.name)
            self.assertNotEqual(candidate, self.unit)
            self.assertIn(f'user@{self.accounts["hermes"]}.service', candidate.read_text())
            self.assertEqual(options, dict(stdin=subprocess.DEVNULL, check=True, timeout=15))
            return
        self.assertEqual(args[:3], ["/usr/sbin/nft", "--check", "-f"])
        self.assertEqual(options, dict(stdin=subprocess.DEVNULL, check=True, timeout=15))
        self.assertNotEqual(args[3], self.firewall)
        self.assert_policy(args[3].read_text(), self.accounts["hermes"],
                           self.accounts["hermes-mtls"])

    def assert_install(self, hermes, stunnel):
        self.assertEqual(self.main([]), 0, self.stderr.getvalue())
        self.assert_policy(self.firewall.read_text(), hermes, stunnel)
        self.assertEqual(self.firewall.stat().st_mode & 0o777, 0o644)
        self.assertEqual(self.unit.stat().st_mode & 0o777, 0o644)
        self.assertIn(
            f"Before=network-pre.target hermes-mtls.service user@{hermes}.service shutdown.target",
            self.unit.read_text(),
        )
        for action in ("Start", "Reload"):
            self.assertIn(f"Exec{action}=/usr/sbin/nft -f /etc/hermes-mtls/firewall.nft",
                          self.unit.read_text())
        self.assertEqual(self.installed_files(), {self.firewall, self.unit})
        return self.firewall.read_bytes(), self.unit.read_bytes()

    def test_initial_install_reinstall_and_uid_change(self):
        initial = self.assert_install(HERMES, STUNNEL)
        self.assertEqual(self.assert_install(HERMES, STUNNEL), initial)
        self.accounts.update(hermes=30341, **{"hermes-mtls": 30342})
        self.assert_install(30341, 30342)
        self.assertEqual(self.validation.call_count, 6)

    def test_reinstall_replaces_stunnel_only_policy(self):
        self.firewall.write_text(
            (GUEST / "firewall.nft.in").read_text()
            .replace("__STUNNEL_UID__", str(STUNNEL))
            .replace('    oifname "lo" ip daddr 127.0.0.1 tcp dport 9120 meta skuid '
                     '__HERMES_UID__ counter accept\n', "")
        )
        self.unit.write_text("previous installed unit")
        self.assert_install(HERMES, STUNNEL)

    def test_bad_accounts_preserve_existing_install(self):
        original = self.assert_install(HERMES, STUNNEL)
        for uids in ({}, {"hermes": 0, "hermes-mtls": STUNNEL},
                     {"hermes": HERMES, "hermes-mtls": HERMES},
                     {"hermes": HERMES, "hermes-mtls": 2**32 - 1}):
            with self.subTest(uids=uids):
                self.accounts = uids
                self.assertEqual(self.main([]), 1)
                self.assertEqual((self.firewall.read_bytes(), self.unit.read_bytes()), original)
        self.assertEqual(self.validation.call_count, 2)

    def test_concurrent_install_is_refused(self):
        original = self.assert_install(HERMES, STUNNEL)
        directory = os.open(self.firewall.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            self.assertEqual(self.main([]), 1)
        finally:
            os.close(directory)
        self.assertEqual((self.firewall.read_bytes(), self.unit.read_bytes()), original)
        self.assertEqual(self.validation.call_count, 2)

    def test_systemd_rejection_preserves_install(self):
        previous = self.assert_install(HERMES, STUNNEL)
        self.accounts["hermes"] += 100

        def reject_unit(args, **options):
            self.check_candidate(args, **options)
            if args[0] == "/usr/bin/systemd-analyze":
                raise subprocess.CalledProcessError(1, args)

        self.validation.side_effect = reject_unit
        self.assertEqual(self.main([]), 1)
        self.assertEqual(self.validation.call_count, 4)
        self.assertEqual((self.firewall.read_bytes(), self.unit.read_bytes()), previous)
        self.assertEqual(self.installed_files(), {self.firewall, self.unit})

    def test_publication_errors_restore_old_pair_or_absence(self):
        replace = Path.replace
        for existing in (False, True):
            if existing:
                self.firewall.write_text("old firewall")
                self.unit.write_text("old unit")
                self.unit.chmod(0o640)
            for failed in (self.firewall, self.unit):
                with self.subTest(existing=existing, failed=failed):
                    def fail(candidate, target):
                        if target == failed and candidate.name == failed.name:
                            raise OSError("injected publication failure")
                        return replace(candidate, target)
                    with patch.object(Path, "replace", fail):
                        self.assertEqual(self.main([]), 1)
                    expected = {self.firewall, self.unit} if existing else set()
                    self.assertEqual(self.installed_files(), expected)
                    if existing:
                        self.assertEqual(self.firewall.read_text(), "old firewall")
                        self.assertEqual(self.unit.read_text(), "old unit")
                        self.assertEqual(self.unit.stat().st_mode & 0o777, 0o640)

    def test_failed_rollback_is_retried(self):
        original = self.assert_install(HERMES, STUNNEL)
        self.accounts["hermes"] += 100
        replace = Path.replace

        def fail(candidate, target):
            if target == self.unit or candidate.name == "restore":
                raise OSError("injected write error")
            return replace(candidate, target)

        with patch.object(Path, "replace", fail):
            self.assertEqual(self.main([]), 1)
        self.assertNotEqual(self.firewall.read_bytes(), original[0])
        self.accounts.clear()  # Stop the retry after recovery.
        self.assertEqual(self.main([]), 1)
        self.assertEqual((self.firewall.read_bytes(), self.unit.read_bytes()), original)
        self.assertEqual(self.installed_files(), {self.firewall, self.unit})

    def test_process_exit_between_replacements_recovers_before_new_validation(self):
        self.firewall.write_text("old firewall")
        self.unit.write_text("old unit")
        replace = Path.replace

        def interrupt(candidate, target):
            if target == self.unit:
                os._exit(77)
            return replace(candidate, target)

        child = os.fork()
        if child == 0:
            with patch.object(Path, "replace", interrupt):
                os._exit(self.main([]))
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 77)
        self.assert_policy(self.firewall.read_text())
        self.assertEqual(self.unit.read_text(), "old unit")
        self.accounts.pop("hermes")
        self.assertEqual(self.main([]), 1)
        self.assertEqual(self.firewall.read_text(), "old firewall")
        self.assertEqual(self.unit.read_text(), "old unit")
        self.assertEqual(self.installed_files(), {self.firewall, self.unit})
        self.accounts["hermes"] = HERMES
        self.assert_install(HERMES, STUNNEL)

    def test_failed_validation_preserves_existing_install(self):
        original = self.assert_install(HERMES, STUNNEL)
        for error in (subprocess.CalledProcessError(1, "nft"),
                      subprocess.TimeoutExpired("nft", 15)):
            with self.subTest(error=error):
                self.validation.side_effect = error
                self.assertEqual(self.main([]), 1)
                self.assertEqual((self.firewall.read_bytes(), self.unit.read_bytes()), original)
                self.assertEqual(self.installed_files(), {self.firewall, self.unit})


if __name__ == "__main__":
    unittest.main()
