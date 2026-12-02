# Incident: Ubuntu 26.04 Kernel 7.0.0-44 Breaks K3s Containers via AppArmor Stacked Profiles

**Date:** 2026-12-01  
**Host:** `HomeServer`  
**Status:** Resolved with local AppArmor compatibility profile  
**Severity:** High — multiple K3s workloads affected, including Immich PostgreSQL  
**Related upstream:** [containerd/containerd#14485](https://github.com/containerd/containerd/issues/14485), fix [#14487](https://github.com/containerd/containerd/pull/14487)

## Summary

After rebooting `HomeServer` into Ubuntu kernel `7.0.0-44-generic`, multiple K3s workloads began experiencing AppArmor signal denials.

The most visible failure was Immich PostgreSQL. The PostgreSQL container remained `Running` but failed its startup probe and never progressed past:

```text
Using SSD storage
```

Immich Server subsequently entered `CrashLoopBackOff` because it could not connect to PostgreSQL on port `5432`.

The underlying problem was not PostgreSQL corruption, storage failure, PVC configuration, or Immich itself.

The host kernel/AppArmor combination caused container processes to receive a stacked AppArmor label:

```text
cri-containerd.apparmor.d//&unconfined
```

while containerd's default AppArmor policy only allowed signal and ptrace operations against the non-stacked profile:

```text
cri-containerd.apparmor.d
```

As a result, processes inside the same container could be denied signals to each other.

Rolling the host back to kernel `7.0.0-31-generic` immediately restored all K3s workloads.

A narrow AppArmor compatibility profile was then installed and loaded before K3s startup. After rebooting back into `7.0.0-44-generic`, Immich and PostgreSQL started normally with AppArmor still enforcing.

---

## Environment

```text
OS: Ubuntu 26.04
Host: HomeServer
K3s: v1.36.3+k3s1
Embedded containerd: v2.3.2-k3s2
AppArmor parser: 5.0.2

Affected kernel:
7.0.0-44-generic

Known-good rollback kernel:
7.0.0-31-generic

kernel.apparmor_restrict_unprivileged_unconfined = 1
kernel.apparmor_restrict_unprivileged_userns = 1
```

Immich stack at the time of the incident:

```text
Immich: v3.4.2
PostgreSQL: 18.4
PostgreSQL image:
ghcr.io/immich-app/postgres:18-vectorchord1.1.1
```

PostgreSQL data resides on the local PV:

```text
/srv/immich-postgres
```

No database files, PVCs, or PostgreSQL recovery metadata were modified during recovery.

---

## Symptoms

After the host reboot, Immich showed:

```text
immich-machine-learning   Running
immich-valkey             Running
immich-postgresql         0/1 Running
immich-server             CrashLoopBackOff
```

PostgreSQL logs stopped after:

```text
Using SSD storage
```

The container remained alive, but PostgreSQL itself never reached normal startup.

Immich Server consequently failed with connection errors to:

```text
immich-postgresql:5432
```

The PostgreSQL container restarted periodically because its startup probe continued to fail.

---

## Initial Investigation

The PostgreSQL container process showed:

```text
gosu postgres /usr/local/bin/docker-entrypoint.sh postgres ...
```

but `gosu` never completed the expected transition into the PostgreSQL process.

The process remained unexpectedly at UID 0.

Storage was checked and appeared healthy:

- `/srv/immich-postgres` existed.
- PostgreSQL data existed under `/srv/immich-postgres/18/docker`.
- Permissions were consistent with the container.
- The database had been operating normally before the reboot.
- No evidence indicated PostgreSQL corruption.

This shifted the investigation from PostgreSQL/storage to process execution and host security policy.

---

## Root Cause

Kernel audit logs showed repeated AppArmor denials such as:

```text
apparmor="DENIED"
operation="signal"
profile="cri-containerd.apparmor.d"
peer="cri-containerd.apparmor.d//&unconfined"
```

The denials were not limited to Immich.

Affected processes included components such as:

```text
PostgreSQL
Grafana
Prometheus
CoreDNS
Argo CD
metrics-server
Traefik
Valkey
Redis
```

This established that the issue was host-wide.

The important profile mismatch was:

```text
sender/expected peer:
cri-containerd.apparmor.d

actual stacked peer:
cri-containerd.apparmor.d//&unconfined
```

containerd's default profile allowed same-profile signaling against:

```text
peer=cri-containerd.apparmor.d
```

but did not allow the stacked variant.

This prevented legitimate signals between processes belonging to the same container.

PostgreSQL relies heavily on inter-process signals, which made it one of the first workloads to fail visibly.

---

## Kernel Rollback Test

The host had both kernels installed:

```text
7.0.0-31-generic
7.0.0-44-generic
```

A one-time GRUB boot into the older kernel was configured:

```bash
sudo grub-reboot \
  'Advanced options for Ubuntu>Ubuntu, with Linux 7.0.0-31-generic'
```

After reboot:

```bash
uname -r
```

returned:

```text
7.0.0-31-generic
```

Immich was checked:

```bash
kubectl -n immich get pods
```

All workloads recovered.

PostgreSQL started normally again.

This strongly isolated the regression to the newer host kernel/AppArmor behavior rather than K3s configuration, Immich, or PostgreSQL data.

---

## Workaround

Instead of disabling AppArmor or changing the pods to `Unconfined`, a narrow compatibility rule was added for the stacked containerd profile.

A persistent profile was created:

```text
/etc/apparmor.d/cri-containerd.apparmor.d
```

The important additional rules are:

```text
signal (send,receive) peer="cri-containerd.apparmor.d//&unconfined",

ptrace (trace,tracedby,read,readby) peer="cri-containerd.apparmor.d//&unconfined",
```

The resulting profile preserves normal containerd confinement while allowing the stacked form of the same profile to perform the signal and ptrace operations that the original profile already intended to allow between same-profile processes.

AppArmor was not disabled.

The following remained enabled:

```text
kernel.apparmor_restrict_unprivileged_unconfined = 1
kernel.apparmor_restrict_unprivileged_userns = 1
```

---

## Persistent K3s Integration

containerd dynamically creates `cri-containerd.apparmor.d`; no corresponding profile originally existed under:

```text
/etc/apparmor.d
```

The corrected host profile therefore has to be loaded before K3s/containerd starts.

A systemd override was added:

```text
/etc/systemd/system/k3s.service.d/10-apparmor-profile.conf
```

Contents:

```ini
[Service]
ExecStartPre=/sbin/apparmor_parser -r /etc/apparmor.d/cri-containerd.apparmor.d
```

Then:

```bash
sudo systemctl daemon-reload
```

This ensures the corrected profile is loaded before K3s starts after every host reboot.

---

## Pre-Reboot Validation

The profile was syntax checked and loaded:

```bash
sudo apparmor_parser -Q \
  /etc/apparmor.d/cri-containerd.apparmor.d

sudo apparmor_parser -r \
  /etc/apparmor.d/cri-containerd.apparmor.d
```

A controlled signal test was then executed:

```bash
sudo setpriv \
  --reuid 65534 \
  --regid 65534 \
  --clear-groups \
  aa-exec -p cri-containerd.apparmor.d -- \
  sh -c \
  'sleep 30 & p=$!; kill -URG "$p"; rc=$?; kill "$p" 2>/dev/null; exit "$rc"'
```

Return code:

```text
0
```

The kernel log was checked:

```bash
sudo journalctl -k --since "2 minutes ago" \
  | grep -E 'apparmor="DENIED".*cri-containerd.*signal'
```

No denials were returned.

---

## Validation on Kernel 7.0.0-44

The next boot was explicitly set back to the affected kernel:

```bash
sudo grub-reboot \
  'Advanced options for Ubuntu>Ubuntu, with Linux 7.0.0-44-generic'
```

After reboot:

```bash
uname -r
```

returned:

```text
7.0.0-44-generic
```

Immich status:

```text
NAME                                       READY   STATUS
immich-machine-learning-...                1/1     Running
immich-postgresql-...                      1/1     Running
immich-server-...                          1/1     Running
immich-valkey-...                          1/1     Running
```

No relevant AppArmor denials were observed:

```bash
sudo journalctl -k --since "5 minutes ago" \
  | grep -Ei \
  'apparmor="DENIED".*(signal|ptrace).*cri-containerd'
```

Output:

```text
<none>
```

---

## PostgreSQL Validation

PostgreSQL now progressed beyond the previous hang:

```text
Using SSD storage

PostgreSQL Database directory appears to contain a database;
Skipping initialization

starting PostgreSQL 18.4
listening on IPv4 address "0.0.0.0", port 5432
listening on IPv6 address "::", port 5432
listening on Unix socket "/var/run/postgresql/.s.PGSQL.5432"

database system is ready to accept connections
```

This is the key validation that distinguished the repaired state from the failure state.

Before the AppArmor correction:

```text
Using SSD storage
[hang]
```

After the correction:

```text
Using SSD storage
→ PostgreSQL startup
→ port 5432 listening
→ database ready
```

---

## Persistent Profile Validation

After reboot:

```bash
systemctl cat k3s | grep -A3 -B2 apparmor_parser
```

returned:

```text
# /etc/systemd/system/k3s.service.d/10-apparmor-profile.conf
[Service]
ExecStartPre=/sbin/apparmor_parser -r /etc/apparmor.d/cri-containerd.apparmor.d
```

The AppArmor profile was also confirmed loaded:

```bash
sudo aa-status | grep '^   cri-containerd.apparmor.d'
```

Output:

```text
cri-containerd.apparmor.d
```

---

## What Was Not Done

Several more invasive recovery options were deliberately avoided.

No PVCs were deleted.

No PostgreSQL data directory was recreated.

No `postmaster.pid` was manually removed.

No `pg_resetwal` operation was performed.

No ownership or permission changes were made to the PostgreSQL volume.

AppArmor was not disabled.

K3s workloads were not switched globally to `Unconfined`.

The Ubuntu AppArmor hardening sysctls were not disabled.

This was important because the database and persistent storage were healthy; the failure occurred before PostgreSQL could start normally.

---

## Temporary Alternative Workarounds

### Roll back the kernel

Booting:

```text
7.0.0-31-generic
```

immediately restored normal K3s behavior and remains a viable emergency rollback.

### Disable the Ubuntu restriction

Another possible workaround is:

```bash
sudo sysctl -w \
  kernel.apparmor_restrict_unprivileged_unconfined=0
```

This was **not used**, because it weakens the host's AppArmor hardening more broadly than necessary.

### Run affected containers unconfined

Affected pods could also potentially be assigned:

```yaml
securityContext:
  appArmorProfile:
    type: Unconfined
```

This was also rejected because the problem was host-wide and affected many containers, not only Immich.

---

## Current State

The system is currently operating with:

```text
Kernel:
7.0.0-44-generic

K3s:
v1.36.3+k3s1

containerd:
v2.3.2-k3s2

AppArmor:
Enforcing

Immich:
Healthy

PostgreSQL:
Healthy

kernel.apparmor_restrict_unprivileged_unconfined:
1
```

The custom profile is loaded automatically before K3s starts.

---

## Monitoring

After kernel/runtime upgrades, check for recurrence:

```bash
sudo journalctl -k --since "30 minutes ago" \
  | grep -Ei \
  'apparmor="DENIED".*(signal|ptrace).*cri-containerd'
```

K3s workloads:

```bash
kubectl get pods -A
```

Immich specifically:

```bash
kubectl -n immich get pods
```

PostgreSQL:

```bash
kubectl -n immich logs deployment/immich-postgresql \
  --timestamps \
  --tail=100
```

---

## Future Kernel Upgrade Validation

Future Ubuntu kernel upgrades should be treated as controlled compatibility tests until the upstream AppArmor/containerd fix is confirmed in the actual K3s runtime in use.

Before upgrading:

1. Check whether the installed or target K3s/containerd version includes the upstream fix for `containerd/containerd#14485/#14487`.
2. Review the Ubuntu kernel/AppArmor changelog for relevant stacked-profile, signal, or ptrace changes.
3. Confirm the current workaround is still installed and active:

```bash
systemctl cat k3s | grep -A3 -B2 apparmor_parser
sudo aa-status | grep cri-containerd
```

4. Keep the current known-good kernel installed as a rollback option.

For the first boot into a new kernel, use a one-time GRUB boot rather than permanently changing the default.

After booting the new kernel, validate:

```bash
uname -r
kubectl get pods -A
kubectl -n immich get pods

kubectl -n immich logs deployment/immich-postgresql \
  --timestamps \
  --tail=100

sudo journalctl -k --since "10 minutes ago" \
  | grep -Ei 'apparmor="DENIED".*(signal|ptrace).*cri-containerd'
```

Run the explicit AppArmor signal test:

```bash
sudo setpriv --reuid 65534 --regid 65534 --clear-groups \
  aa-exec -p cri-containerd.apparmor.d -- \
  sh -c 'sleep 30 & p=$!; kill -URG "$p"; rc=$?; kill "$p" 2>/dev/null; exit "$rc"'

echo $?
```

Expected result:

```text
0
```

If the new kernel works with the compatibility profile in place, do **not** immediately remove the workaround. First verify that the K3s/containerd version actually contains the upstream fix.

To determine whether the workaround is no longer required, test removal only during a maintenance window:

1. Keep a known-good kernel installed.
2. Temporarily disable the K3s AppArmor systemd drop-in and custom profile loading.
3. Restart/reboot into the target kernel.
4. Repeat the pod, PostgreSQL, signal-test, and AppArmor-denial checks above.
5. If signal/ptrace denials or PostgreSQL startup failures return, restore the workaround immediately.
6. If all tests remain healthy without the custom profile, the workaround can be retired.

The key rule is: **a newer kernel or K3s version alone is not proof that the issue is fixed. Validate the actual runtime behavior before removing the compatibility profile.**

---

## Future Cleanup

This local AppArmor profile is a compatibility workaround and should not become permanent configuration without review.

Once the K3s embedded containerd version contains the upstream stacked-profile fix:

1. Upgrade K3s/containerd.
2. Verify the vendor profile includes support for stacked peers.
3. Remove:

```text
/etc/systemd/system/k3s.service.d/10-apparmor-profile.conf
```

4. Remove the locally maintained profile if no longer required:

```text
/etc/apparmor.d/cri-containerd.apparmor.d
```

5. Run:

```bash
sudo systemctl daemon-reload
```

6. Reboot or restart K3s during a maintenance window.
7. Verify that containers are healthy.
8. Confirm there are no new AppArmor signal/ptrace denials.

Do not remove the workaround solely because a newer K3s/containerd version exists. Verify that the actual upstream fix is included in the installed runtime first.

---

## Root Cause in One Sentence

Ubuntu's newer AppArmor/kernel behavior stacked the container profile as:

```text
cri-containerd.apparmor.d//&unconfined
```

while containerd's default policy only permitted signals and ptrace against:

```text
cri-containerd.apparmor.d
```

causing legitimate inter-process signaling inside containers to be denied and preventing PostgreSQL from starting.

---

## References

- [containerd/containerd#14485](https://github.com/containerd/containerd/issues/14485) — default AppArmor profile does not match stacked `//&unconfined` peer.
- [containerd/containerd#14487](https://github.com/containerd/containerd/pull/14487) — upstream fix for stacked AppArmor profile peers.
