#!/usr/bin/env python3
"""Validate and install the persistent Hermes firewall and its systemd unit."""

import argparse
from contextlib import ExitStack
import fcntl
import os
from pathlib import Path
import pwd
import subprocess
import sys
import stat

SOURCE = Path(__file__).resolve().parent
FIREWALL = Path("/etc/hermes-mtls/firewall.nft")
UNIT = Path("/etc/systemd/system/hermes-mtls-firewall.service")


def render(template, substitutions):
    content = (SOURCE / template).read_text(encoding="utf-8")
    for token, uid in substitutions.items():
        if content.count(token) != 1:
            raise ValueError(f"{template} must contain exactly one {token}")
        content = content.replace(token, str(uid))
    if "__" in content:
        raise ValueError(f"{template} contains an unresolved placeholder")
    return content


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def workdir(target):
    return target.parent / ("." + target.name + ".install")


def recover(targets, marker):
    # A durable marker means both backups (including recorded absence) are ready.
    if marker.exists():
        for target in targets:
            area = workdir(target)
            backup = area / "previous"
            if backup.exists():
                if not target.exists() or not target.samefile(backup):
                    restored = area / "restore"
                    restored.unlink(missing_ok=True)
                    os.link(backup, restored)
                    restored.replace(target)
            else:
                target.unlink(missing_ok=True)
            sync_directory(target.parent)
        marker.unlink()
    if marker.parent.exists():
        # Make the marker's absence durable before discarding either backup.
        sync_directory(marker.parent)

    # An unmarked area holds only pre-publication or post-commit scratch files.
    for target in targets:
        area = workdir(target)
        if area.exists():
            for name in (target.name, "previous", "restore"):
                (area / name).unlink(missing_ok=True)
            area.rmdir()
            sync_directory(target.parent)


def prepare(target, content):
    area = workdir(target)
    area.mkdir(mode=0o700)
    sync_directory(target.parent)
    try:
        existing = target.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(existing.st_mode):
            raise ValueError(f"Expected a regular installed file: {target}")
        os.link(target, area / "previous")
    candidate = area / target.name
    with candidate.open("x", encoding="utf-8") as output:
        output.write(content)
        output.flush()
        os.fchmod(output.fileno(), 0o644)
        os.fsync(output.fileno())
    sync_directory(area)
    return candidate


def install(stack):
    directory = os.open(FIREWALL.parent, os.O_RDONLY | os.O_DIRECTORY)
    stack.callback(os.close, directory)
    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
    targets = (FIREWALL, UNIT)
    marker = workdir(FIREWALL) / "pending"
    recover(targets, marker)
    hermes = pwd.getpwnam("hermes").pw_uid
    stunnel = pwd.getpwnam("hermes-mtls").pw_uid
    if not (0 < hermes < 2**32 - 1 and 0 < stunnel < 2**32 - 1
            and hermes != stunnel):
        raise ValueError("hermes and hermes-mtls require distinct non-root UIDs")

    firewall = render("firewall.nft.in", {
        "__HERMES_UID__": hermes,
        "__STUNNEL_UID__": stunnel,
    })
    unit = render("hermes-mtls-firewall.service.in", {"__HERMES_UID__": hermes})
    options = dict(stdin=subprocess.DEVNULL, check=True, timeout=15)
    try:
        firewall_path = prepare(FIREWALL, firewall)
        unit_path = prepare(UNIT, unit)
        subprocess.run(["/usr/sbin/nft", "--check", "-f", firewall_path], **options)
        subprocess.run([
            "/usr/bin/systemd-analyze", "--man=no", "--generators=no",
            "--recursive-errors=no", "verify", unit_path,
            UNIT.with_name("hermes-mtls.service"),
        ], **options)
        marker.touch(exist_ok=False)
        sync_directory(marker.parent)
        for candidate, target in zip((firewall_path, unit_path), targets):
            candidate.replace(target)
            sync_directory(target.parent)
        marker.unlink()
        sync_directory(marker.parent)
    except (OSError, ValueError, subprocess.SubprocessError):
        recover(targets, marker)
        raise
    recover(targets, marker)


def main(argv=None):
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    try:
        with ExitStack() as staged:
            install(staged)
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Firewall installation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
