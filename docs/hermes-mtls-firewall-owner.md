# Owner runbook for the Hermes mTLS firewall

Use this procedure for first installation, upgrades, reinstalls and guest recovery. It supersedes the firewall rendering, systemd firewall unit installation and local-client acceptance instructions in the original mTLS owner handoff. In that handoff's unit-copy command, omit `guest/hermes-mtls-firewall.service`. The installer below renders its replacement from the same account lookup as the firewall. Use the rest of the mTLS handoff for non-firewall setup.

## Install and load during an approved change

Confirm the guest, the default Hermes profile, the native loopback listener and the dedicated `hermes-mtls.service` account. Ensure `hermes` exists and the original sysusers step has created `hermes-mtls`. Compare `id -u hermes` and `id -u hermes-mtls` with the actual service and CLI accounts. Keep an independent owner SSH path and retain a verified copy of the current persistent policy and unit before replacing them. Both deployment destination directories must already exist and be owner-controlled.

### Stage the approved source

On an independent trusted review machine, select the full accepted infrastructure commit from the owner review record. In a trusted copy of the infrastructure repository, generate a manifest of the three exact commit blobs. Transfer the manifest and reviewed commit ID through the owner's authenticated channel. Place the manifest at `/root/hermes-firewall-approved.sha256` under exclusive root control. Repeat the independent verification for each new revision.

```bash
set -euo pipefail
: "${revision:?set the independently approved full commit ID}"
test "$(git rev-parse --verify "${revision}^{commit}")" = "$revision"
for file in install-firewall.py firewall.nft.in hermes-mtls-firewall.service.in; do
    git cat-file blob "$revision:host/ai-dev/hermes-mtls/$file" |
        sha256sum | awk -v name="$file" '{print $1 "  " name}'
done > hermes-firewall-approved.sha256
```

On the guest, run the following in an owner shell with the same approved full commit ID and the infrastructure repository available for unprivileged Git reads. Create a fresh root-only staging directory under the root-controlled `/run`. Copy only the named blobs as data. The privileged subshell verifies every staged byte against the independently delivered manifest immediately before executing the staged installer with isolated system Python. Any error stops the sequence.

```bash
set -euo pipefail
: "${revision:?set the independently approved full commit ID}"
stage=$(sudo /usr/bin/mktemp -d /run/hermes-firewall.XXXXXXXX)
for file in install-firewall.py firewall.nft.in hermes-mtls-firewall.service.in; do
    git cat-file blob "$revision:host/ai-dev/hermes-mtls/$file" |
        sudo /usr/bin/tee "$stage/$file" >/dev/null
done
sudo /usr/bin/env -i PATH=/usr/sbin:/usr/bin /bin/sh -ec '
    cd "$1"
    /usr/bin/sha256sum --check --strict /root/hermes-firewall-approved.sha256
    exec /usr/bin/python3 -I -B ./install-firewall.py
' sh "$stage"
```

### Persistent files and interruption recovery

Complete the original listener-unit copy first. The installer checks the rendered rules with nft and passes the correctly named staged firewall unit and the installed `/etc/systemd/system/hermes-mtls.service` to offline `systemd-analyze verify`. The nft and stunnel executables and host system units must be installed. Validation precedes either destination replacement.

Under the installer lock, previous regular files are hard-linked in private sibling staging directories on their own filesystems. A durable pending marker covers both replacements. On an ordinary replacement error the installer restores both previous files or their prior absence. After both destination directories are synchronized it clears the marker. This procedure requires local filesystems supporting hard links, atomic rename and directory fsync.

If interrupted, keep systemd activation, reload and reboot on hold. Preserve the two hidden installer directories. Rerun the verified installer with the same staging procedure. Under the lock it first restores any pending pair, even if account lookup or validation subsequently fails. It then attempts a fresh install. If recovery reports a filesystem error, resolve the error and retry with the backups in place. After a successful return, check both files before activating them. The files can differ in generation between replacements until recovery runs.

After a successful exit, compare the persistent allow rules to both resolved UIDs and confirm `Before=` names the corresponding Hermes user manager. Then, during the approved window, use `sudo systemctl daemon-reload` and `sudo systemctl enable --now hermes-mtls-firewall.service`. For an already active firewall unit also run `sudo systemctl reload hermes-mtls-firewall.service`. Its reload replaces the dedicated nft table in a single nft transaction. Confirm existing admin SSH. Check persistent syntax, enabled/active state and runtime ordering before proceeding.

```bash
sudo /usr/sbin/nft --check -f /etc/hermes-mtls/firewall.nft
systemctl is-enabled hermes-mtls-firewall.service
systemctl is-active hermes-mtls-firewall.service
sudo /usr/sbin/nft -a list table inet hermes_mtls_guard
```

Before accepting a reinstall, upgrade or recovery, repeat the installer and read back the persistent files. With the same accounts, their bytes should match the first installation. After an approved reload or boot, repeat the runtime checks below. If validation or post-load acceptance fails, stop the cutover and use the last verified two-identity rules and unit for recovery.

## Acceptance after install, upgrade or recovery

Use fresh checks under the indicated identities and record the host, profile, resolved UIDs, results and exit statuses. For HTTP checks use `curl --noproxy '*' --max-time 3 --silent --show-error --output /dev/null --write-out '%{http_code}\n' URL` and record curl's exit status directly. Use the owner's authorized account switch for service-account probes. Check counters before and after the probes when attributing a denial to the filter.

| Context and target | Expected result |
| --- | --- |
| Guest, `hermes`, `http://127.0.0.1:9120/` | HTTP 302, curl exit 0 |
| Guest, `hermes-mtls`, `http://127.0.0.1:9120/` | HTTP 302, curl exit 0 |
| Guest, unrelated user such as `james`, `http://127.0.0.1:9120/` | HTTP 000, curl exit 28, loopback drop increment |
| HomeServer, `http://192.168.122.10:9120/` | HTTP 000, curl exit 28, non-loopback drop increment when the probe reaches the guest |
| HomeServer, fresh TLS to the backend by its verified DNS name on port 9443, public server CA and no client certificate | TLS certificate-required alert, HTTP 000, curl exit 56 |
| Approved browser path via Traefik | Expected sign-in and authenticated request through the existing verified mTLS route |

For the backend TLS denial, use the verified public server CA with `--cacert` and the backend name with `--resolve hermes-backend.homelab.com:9443:192.168.122.10`. A server-trust error does not establish client-certificate enforcement.

Run the installed **Hermes CLI** as `hermes` in the default profile. Confirm the CLI version and flags with its installed help. For the affected gateway-backed CLI, run one bounded probe with the configured provider using a fresh marker. For example, in the `hermes` login shell:

```bash
probe="HERMES-FIREWALL-$(date -u +%Y%m%dT%H%M%SZ)"
timeout --kill-after=5s 90s "$HOME/.local/bin/hermes" -p default -z "Reply with exactly: $probe"
```

Require exit 0, the marker in the reply, and evidence of a fresh connection to the managed gateway at `127.0.0.1:9120` under the Hermes UID. Correlate the request with the managed gateway's logs or session record and the Hermes allow counter. Use the installed gateway-backed equivalent if the CLI interface changes. A local fallback, an HTTP redirect by itself, a service status command, a timeout or the historical `Gateway connection failed; no local fallback` error leaves CLI acceptance incomplete.

## Offline review

From the infrastructure checkout run `python3 -B -m unittest discover -s tests -v`. The tests assert the complete ordered policy and the installer's persistent output using disposable paths and fixture account records. The nft and systemd validation subprocesses are simulated in this suite. Use the owner checks above for kernel and live CLI evidence.
