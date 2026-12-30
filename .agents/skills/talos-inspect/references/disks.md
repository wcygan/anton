# Disk inventory and storage inspection

Read-only storage inspection at the Talos layer. Good for: `add-or-replace-node` pre-flight, capacity planning, NVMe health triage, install-disk selection, volume sanity. All commands use the shape from `SKILL.md`:

```sh
TALOS="mise exec -- talosctl --talosconfig ./talos/clusterconfig/talosconfig"
NODES="$(python3 scripts/cluster-targets.py resolve --format addresses --show-addresses)"
K8S1="${NODES%%,*}"
```

Use the same Tailscale IP for `--endpoints` and `--nodes` in direct queries.
For the standard all-node check, run `mise exec -- task talos:health` first so
an unreachable node is reported instead of omitted.

## Fleet-wide inventory

```sh
$TALOS -e "$K8S1" -n "$NODES" get disks                  # block devices: name, size, model, serial
$TALOS -e "$K8S1" -n "$NODES" get systemdisk             # which disk holds the Talos install
$TALOS -e "$K8S1" -n "$NODES" get discoveredvolumes      # detected volumes (partitions, filesystems)
$TALOS -e "$K8S1" -n "$NODES" get volumemountstatus      # what is actually mounted where
```

What to look for:

| Query | Healthy output |
| --- | --- |
| `get disks` | All three nodes report the same install disk model/size. Serials differ (expected). No `ReadOnly` flag set. |
| `get systemdisk` | Exactly one disk flagged; matches the one named in `talos/talconfig.yaml` under `installDiskSelector`. |
| `get discoveredvolumes` | `META`, `STATE`, `EPHEMERAL` partitions present on the install disk. |
| `get volumemountstatus` | `EPHEMERAL` mounted at `/var`; no errors. |

## Picking an install disk (pre `add-or-replace-node`)

Before joining a new node, capture the serial of the disk you intend to install onto. Serials are safe to commit — they are not secrets.

```sh
# From a Talos maintenance-mode boot on the new hardware:
mise exec -- talosctl -n <new-node-ip> --insecure get disks
```

Use the serial (preferred) in `installDiskSelector:` in `talos/talconfig.yaml`. Model-only selection is possible but fragile when you have two identical drives.

## NVMe / storage health signals

Talos doesn't ship `smartctl` in the default image. You have two options:

1. **Kernel signals** (always available). Grep `dmesg` for hardware-level errors:
   ```sh
   $TALOS -n "$K8S1" dmesg | rg -i 'nvme|ata|scsi|i/o error|medium error|bad block|timeout'
   ```
   Patterns that matter:

   - `nvme: I/O timeout` / `nvme: controller is down` — drive about to fail, or PCIe issue. Cross-check `etcd` slow-apply logs in `references/health.md`.
   - `Buffer I/O error on device` — hardware fault. Do not assume transient.
   - `EXT4-fs error` — filesystem corruption. Not a recovery you run from here.

2. **SMART via extension** (optional). The `util-linux-tools` and `iscsi-tools` extensions in the Talos factory provide richer disk tooling. Adding extensions is not in this skill's scope — it requires a new schematic ID and a rolling Talos upgrade.

## Disk pressure and free space

```sh
$TALOS -n "$K8S1" mounts                               # mounted filesystems (os:reader safe)
$TALOS -n "$K8S1" usage /var                           # space used by path
$TALOS -n "$K8S1" usage /var/lib/containerd            # images + snapshots
$TALOS -n "$K8S1" usage /var/lib/kubelet               # kubelet pod volumes
```

The `EPHEMERAL` partition holds `/var` and is the most common culprit for disk pressure. Top three causes:

1. **Runaway container images** under `/var/lib/containerd`. Kubelet image GC is controlled by `imageMaximumGCAge` and `evictionHard` in `talos/patches/global/machine-kubelet.yaml` (inspect the committed source patch, not live `machineconfig`).
2. **Pod ephemeral / `emptyDir` volumes** under `/var/lib/kubelet/pods/*/volumes/`. Anton currently runs with no persistent CSI driver (0 PVCs under ADR 0046), so growth here comes from ephemeral volumes or failed pod cleanup.
3. **Log floods** from a crash-looping pod writing to `/var/log/pods/*`.

When a node reports `DiskPressure` in `kubectl describe node`, this is where to look first.

## Container image storage (read-only triage)

```sh
$TALOS -n "$K8S1" containers                           # containers + image IDs on this node
mise exec -- kubectl get pods -A -o jsonpath='{..image}' | tr ' ' '\n' | sort -u | wc -l
```

Expect the number of unique images in-use to match roughly what `/var/lib/containerd` holds. A big divergence means old images are pinned; image GC needs a closer look (kubelet config, not this skill).

## Secondary NVMe disks (unused baseline)

Under ADR 0046, Longhorn and SeaweedFS were retired and the six secondary NVMe data disks across `k8s-1/2/3` were wiped and unmounted from Talos machine configs. `get disks` will still list the physical block devices alongside each node's install disk, while `get volumemountstatus` should show only the Talos system mounts (`EPHEMERAL` at `/var`, etc.) and no secondary data mounts. Re-using those disks requires a new ADR through `cluster-intake`.

## Docs — WebFetch when unsure

- `https://docs.siderolabs.com/talos/v1.15/learn-more/resources` — resource schemas (`Disks`, `DiscoveredVolumes`, `VolumeMountStatus`, `SystemDisk`)
- `https://docs.siderolabs.com/talos/v1.15/talos-guides/install/` — install disk selection semantics
