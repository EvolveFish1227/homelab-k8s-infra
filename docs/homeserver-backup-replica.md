# HomeServer NVMe backup replica · owner review

This proposal copies completed PostgreSQL and K3s generations from the canonical ext4 HDD to /var/lib/homelab-backup-replica on the LUKS/LVM NVMe root filesystem. It addresses physical HDD loss. The replica still shares the HomeServer OS, root authority, power, location and NVMe with other services. Root compromise or host loss can affect both copies. Immich media on the HDD, independent-host/offsite protection and actual recoverability retain their separate acceptance gates.

## Boundary and producer contract

| Component | Contract and residual authority |
| --- | --- |
| HDD source | The supplied device mapping identifies /mnt/disk1 on /dev/sda1 (8:1) and the destination root on a Micron NVMe. The candidate requires the exact ext4 mount root at /mnt/disk1, its owner-pinned filesystem UUID, inode and stable whole-disk by-id. It checks the actual descriptor and kernel mount ID, rejects nested source mounts, and reopens the live paths before final publication. A reattachment during an attempt is a failure. A later attempt can use a new attachment to the same pinned disk and filesystem after fresh checks. The systemd dependencies order after the existing mount and assert it exists. |
| NVMe destination | The owner pins the root ext4 UUID, destination inode and whole NVMe by-id. The checker follows sysfs partition and device-mapper parents, requires a single LUKS-backed device chain for the destination, and rejects a shared whole disk. It accepts either the root mount or the protected service bind of the same destination subtree on that root. Symlinks, substituted inodes, nested mounts, path redirection and changed backing fail closed. Confirm the exact live topology; RAID, multipath and multi-device LVM are outside this implementation. |
| Producers | PostgreSQL's final archive and sidecar are renamed separately under its existing .backup.lock. Enumerate exact timestamp pairs while taking a shared lock on the existing file. K3s renames its whole completed timestamp directory while holding its existing .backup.lock. Ignore incomplete names. Take the same existing shared lock during pair capture and the final identity comparison. Release it during bulk copy and digest checks so producers can continue. Both producers use nonblocking exclusive locks; a coincident producer start can still hit the brief shared lock. Commission outside producer and retention windows and record any collision. A busy producer or a missing/replaced pair fails this attempt. |
| Replica service | Run a fixed root service with only CAP_DAC_READ_SEARCH and no new privileges. Root handles both producer-owned 0600 archives and writes the private repository. The manager owns all service configuration and budgets. ProtectSystem, exact writable path, device cgroup policy, private networking and path restrictions limit the process; it retains broad read authority inside the remaining guest filesystem view and can write or retire replicas in its repository. Source read is required; no production storage writes, payload extraction, K3s token inspection, or native SQL/TAR execution occurs. |
| Reviewer and owner access | Only root owns the 0700 repository and generation directories, and the 0600 archived files, sidecars, receipts and lock. Give Hermes and report readers no path access, delegated service or retrieval command. Journald receives fixed status fields, generation, byte count, and UTC verification time. It receives neither payload nor token contents. Receipt digests are private. The existing producers and any principal that can change their archives and sidecars remain trusted for source provenance. SHA-256 detects corruption and transfer differences; the sidecar is not a signature of the producer. |

## Copy, failure and capacity

The worker opens paths without following symlinks, enforces owner/mode/regular-file and single-link checks, holds source file descriptors and checks the strict single lowercase SHA-256 line against the exact archive basename. It hashes during bounded streaming, verifies the staged file by reading it back, then revalidates the live source attachment plus archive and sidecar signatures under the producer lock. It writes and synchronizes all stage files and the directory, publishes by Linux atomic no-replace directory rename and synchronizes the parent before reporting success. No filesystem half-generation occupies a completed name. A kill before rename can leave private .incoming. A kill after rename can leave a complete verified generation without a successful manager result. Require fresh independent verification before relying on that generation. A repeat verifies receipt, source and destination bytes and refuses conflicts. Earlier copies survive a later failure. A run can publish some verified generations before a later family fails. The run-level failed outcome must be retained.

A repository-wide advisory lock spans copy, verification or retention. A subsequent copy cleans recognized staging/tombstones under that lock. Unknown, linked or mounted content fails closed for owner review. Root-owned, persistent destination state is the only write target. The owner must keep authorized maintenance tools on the same lock, and supervise retention and recovery separately.

| Setting | Proposed first production values |
| --- | --- |
| Destination retention policy | 14 PostgreSQL and eight K3s verified generations. First supervised replication has prune=false. |
| Capacity and free-space reserves | 5 GiB repository budget and at least 100 GiB available root space. Owner-supplied approximately 333 GiB available leaves about 233 GiB over reserve at observation. Retained archive payload upper bound is about 764 MiB; sidecars, receipts, filesystem allocation, temporary space and future backups are additional. |
| Enforcement | Account for current entries, staging and conservative per-addition metadata. Check capacity before beginning an addition and again before publish. Check filesystem available space before work and during writes. These are application checks; external root writes can race the check and no filesystem quota is installed. Full budget causes refusal and owner review, not early pruning to make space. |
| Optional later pruning | After the complete batch succeeds, verify all retained generations in the affected family. Retire oldest excess destination generations by their own timestamps under the repository lock. Source deletion alone cannot initiate a prune. If a later source pair fails, do not prune either family on that run. To enable pruning requires an explicit owner change to the protected config after acceptance. |

A 25-minute owner-manager deadline, 20% of one CPU, MemoryHigh 96 MiB, MemoryMax 160 MiB, zero swap and TasksMax 8 bound the operation. The proposed per-charge-device limits are 4 MiB/s HDD reads and 8 MiB/s NVMe reads plus 4 MiB/s NVMe writes. Select actual chargeable device paths before installation; ext4 device identity and Linux I/O charge path can differ under LUKS/LVM. Read live io.max and io.stat during the owner run. At 4 MiB/s, 764 MiB of HDD reads or NVMe writes takes about 191 seconds per pass at sustained ceiling. Cache, repeated destination readback, CPU and competing I/O determine actual elapsed time. The deadline can stop a larger batch with only some generations published, including near the 5 GiB ceiling. [systemd I/O controls and device-path caveats](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html)

The source tree defines the PostgreSQL calendar as daily at local midnight with up to 15 minutes of jitter, and K3s on Sunday at 03:30 local with up to 30 minutes. Both producer timers catch up after downtime. Proposed replica window is daily at 06:00 local with up to 15 minutes of jitter and no catch-up trigger. Actual completion and pruning windows were unavailable for this candidate. Before selecting a schedule, review recent successful and failed invocations in James's user manager and the system manager, including boot catch-up and ownership of manual execution. Choose a representative quiet 25-minute window after both producers on Sundays and normal PostgreSQL completion on other days. Keep the timer disabled through supervised acceptance.

## Owner first production replication

This is a procedure for a separately authorized change. The repository candidate has no activation hooks. No live identity should be inferred from the sample config.

1. Reconcile the Git bundle with the reviewed base and candidate. Verify the handoff SHA-256 manifest and compare the installed payload files with the reviewed source and approved local config/drop-in. Read the canonical mount and destination parent first, adapting the command only to the verified owner route:

   ~~~sh
   findmnt -n -M /mnt/disk1 -o TARGET,SOURCE,FSTYPE,UUID,FSROOT,MAJ:MIN
   findmnt -n -T /var/lib -o TARGET,SOURCE,FSTYPE,UUID,FSROOT,MAJ:MIN
   lsblk -s -o NAME,PATH,TYPE,MAJ:MIN,MODEL /dev/sda1 VERIFIED_ROOT_BLOCK_NODE
   stat -c '%n inode=%i uid=%u gid=%g mode=%a' /mnt/disk1 \
     /mnt/disk1/homelab-backups/{postgres,k3s} \
     /mnt/disk1/homelab-backups/{postgres,k3s}/.backup.lock
   df -B1 --output=source,size,used,avail,target /var/lib
   ~~~

   Inspect /dev/disk/by-id and resolve the HDD and NVMe whole-disk links, then compare the kernel major/minor and mapper chain. Collect the owner-approved UUIDs and mounted inode. Confirm archive ownership, expected root-only structure and James's actual UID through existing authorized metadata readback. Preserve all source paths and modes. Review the source activity windows and select the first manually observed quiet period. Confirm empty preexisting diagnostic paths or record their exact state and retain earlier replica data if present. Verify root Python, required Linux facilities, systemd and I/O controller support.
2. Stage the exact script, service and timer from the reviewed source in a protected owner staging directory. Prepare a filled copy of config.example.json and the I/O drop-in. Create /var/lib/homelab-backup-replica root:root 0700 on the confirmed root filesystem, or verify an existing approved repository before reuse. Reject symlinks, nested mounts and non-root writable ancestors. Obtain its inode by stat and fill the config. Keep prune=false. Validate effective approved device limits and config. Stage twice: source-pinned bytes, then site-specific config with separate exact digests. Use these owner-root installation commands only after the prechecks:

   ~~~sh
   install -d -o root -g root -m 0700 /etc/homelab-backup-replica
   test -d /usr/local/libexec || install -d -o root -g root -m 0755 /usr/local/libexec
   install -d -o root -g root -m 0755 /etc/systemd/system/homelab-backup-replica.service.d
   install -o root -g root -m 0644 scripts/replicate_homelab_backups.py \
     /usr/local/libexec/homelab-backup-replica.py
   install -o root -g root -m 0600 APPROVED_CONFIG.json /etc/homelab-backup-replica/config.json
   install -o root -g root -m 0644 APPROVED_IO.conf \
     /etc/systemd/system/homelab-backup-replica.service.d/20-io.conf
   install -o root -g root -m 0644 systemd/homelab-backup-replica.service \
     systemd/homelab-backup-replica.timer /etc/systemd/system/
   systemd-analyze verify /etc/systemd/system/homelab-backup-replica.{service,timer}
   systemctl daemon-reload
   systemctl is-enabled homelab-backup-replica.timer
   ~~~

   Require disabled timer state. Check the loaded unit, validated paths, controls, effective drop-ins and assertions using systemctl cat/show. Keep privileges with the owner. Initial first run is a manual oneshot.
3. Record the source inventory of exact complete generation names and sizes while the producers are inactive. Start the service with systemctl start --no-block homelab-backup-replica.service. While active independently capture systemctl show identity, invocation ID and ControlGroup, and effective cpu.max, memory.high/max/swap.max, pids.max, io.max/io.stat under that group. Confirm actual device charging on the HDD and NVMe stack. Verify an unprivileged local identity and the actual Hermes/report reader identities cannot traverse the repository or receive credentials. Record root space before and after, measured CPU/memory/I/O, both producer outcomes and any application/backup impact. Stop replica work on missing or wrong limits, reserve issue, unexpected device, lock contention or harmful production activity. Use systemctl stop on the replica service only.
4. Require independent manager Result=success and ExecMainStatus=0 and the journal's matching invocation, generation outcomes and complete record, with no credentials in retained output. Reconcile all reviewed source generations, including PostgreSQL and K3s, to verified destination entries. From the trusted owner console independently run:

   ~~~sh
   /usr/bin/python3 -I -B /usr/local/libexec/homelab-backup-replica.py --verify-only
   ~~~

   Require complete SHA-256 readback and reconcile all destination generation IDs against the initial run. Verify the actual repository device and modes, no visible incomplete generation and a drained unit cgroup. This reader works without the source, using the protected configuration and no source path reopen. A failed first run may leave earlier fully verified copies; inspect them and do not accept the run as complete. Repeat the supervised manual copy to check idempotence. Leave pruning and timer disabled through review. Later activation requires approval and review of the observed charge paths and backup windows.

## Owner retrieval, disablement and rollback

1. Select a specific completed family and UTC generation from the owner evidence. Pause the replica schedule if enabled and ensure no copy or retention is active. Hold a shared advisory lease on the existing .replica.lock while verifying and copying. Use a freshly approved encrypted owner import medium with no group or other access. Rehash on the medium and record only generation, digest and receipt provenance in owner retention. Example shape with a preselected directory from the verified private repository and a verified private directory on the encrypted medium:

   ~~~sh
   set -e
   exec 9< /var/lib/homelab-backup-replica/.replica.lock
   flock -sn 9
   /usr/bin/python3 -I -B /usr/local/libexec/homelab-backup-replica.py --verify-only
   install -o root -g root -m 0600 -- \
     APPROVED_GENERATION/EXACT_ARCHIVE APPROVED_GENERATION/EXACT_SIDECAR \
     APPROVED_GENERATION/receipt.json APPROVED_ENCRYPTED_IMPORT_DIRECTORY/
   exec 9<&-
   ~~~

   Stop on any command failure. Verify the medium file against the exact expected digest using the selected basename. Request separate authorization for transfer and recovery. Keep the K3s archive classified as token-bearing. Do not use Hermes, a report-reader identity, email, chat or a production workload as the retrieval route.
2. If enabled later, stop and disable only homelab-backup-replica.timer. Stop the replica service, verify the cgroup drains, and retain checksummed deployment and journal evidence. Withdraw just this deployment's service, timer, drop-in, executable and config after matching installed identities to the deployment record. Reload the manager and confirm both units are absent or disabled as appropriate. If retaining the fixed verifier for owner-only archive custody, preserve the matching protected config and hashes offline and record the decision. Source producer units, schedules, archives, tokens and permissions are outside this rollback.
3. Preserve verified destination copies and the protected repository. On rollback, do not delete or loosen access on the replica or its lock. Protect the LUKS unlock material and site identity record under separate owner custody. Document any terminal disposal or independent copy step as its own owner action. Confirm production backups continue at their prior schedules. Preserve enough verified material to exercise the isolated restore and continue the separate offsite and media backup work.

## Acceptance state at handoff

PASS in the disposable synthetic scope includes copy and repeat, digest rejections, prior-copy preservation, missing or changed source attachment, destination redirection, guest unprivileged read denial, process interruption and private staging recovery, reserve/capacity refusal, producer lock contention, changed inode during streaming, independent retention and cleanup. The tests use a real loop-mounted source ext4 and a bind of the guest root for destination mount checks. The physical-device and LUKS identities are modeled for this guest; the production checker separately walks sysfs and rejects ambiguous graphs. Syntax verification uses the guest systemd 259.

HomeServer prerequisites remain BLOCKED pending final owner readback and approval. The effective installed service sandbox, controller/device throttling, live mount and LUKS/NVMe identity pins, protected production permissions, production outcomes, window and overhead are NOT TESTED. Real archive restore, independent-host/offsite separation and media protection require separate evidence. No HomeServer operations were performed for this candidate.
