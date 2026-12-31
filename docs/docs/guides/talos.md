---
title: Talos and node health
---

# Talos and node health

Talos nodes are immutable and managed only through their API. This guide covers read-only node investigation and how to choose a target safely. Upgrades, node replacement, and any config apply have their own high-risk procedures.

## Where node configuration comes from

The source of truth is `talos/talconfig.yaml`, `talos/talenv.yaml`, and the files in `talos/patches/`. `scripts/talos-genconfig.py` (invoked via `mise exec -- task talos:generate-config`) drives the pinned `talosctl` binary directly to generate and validate each node's machine configuration; never edit the generated files in `talos/clusterconfig/` by hand. After changing a source file, regenerate and validate:

```sh
mise exec -- task talos:generate-config
```

Use `mise exec -- task talos:check-config` to generate and validate in a temporary directory without overwriting `talos/clusterconfig/`. Generating and reviewing config does not apply it. Applying is a separate, separately approved step.

`talosVersion` selects the installed OS image and configuration pin in `talos/talenv.yaml`. `scripts/talos-genconfig.py` replaced archived `talhelper` (`v3.1.17`, max Talos `v1.14`), emits native Talos `v1.15+` typed configuration documents, keeps `KubeEtcdEncryptionConfig` pinned to `key3` with an `identity` fallback, and validates every generated config with `talosctl validate --mode metal` ([ADR 0046](../decisions/0046-reset-to-minimal-cluster-baseline.md)).

## Choose a target

`scripts/cluster-targets.py` resolves which node a command talks to. The Talos task wrappers and safety checks all use it. The public inventory holds logical node names only; exact fallback endpoints come from ignored private operator configuration.

Inspect the redacted selection before any operation:

```sh
mise exec -- task talos:targets
```

Check which source the target came from and that the membership matches the cluster you expect. If private fallback configuration is missing, you have an access limitation. Do not guess node addresses or copy discovered ones into guides or scripts.

## Investigate a node

Fix the Talos context, the target node, and the time window before you start. Then:

```sh
mise exec -- talosctl health
mise exec -- talosctl get members
mise exec -- talosctl get services
mise exec -- talosctl get disks
```

Start with node readiness and etcd membership. Then look for the earliest relevant evidence in the OS, network interfaces, disks, or services. Line evidence up by node and time rather than by symptom. Avoid broad log dumps, and redact credentials and machine identifiers before sharing.

## Fan telemetry

Physical fan readings come from the host's Nuvoton `nct6775` kernel module,
which `talos/patches/global/machine-kernel.yaml` requests on every node.

Talos 1.14 changed this driver from built-in to a loadable module. Anton's
earlier module list did not request it, so the upgrade removed the fan device
from sysfs. The
[upstream change](https://github.com/siderolabs/pkgs/commit/c5a168538eac21a4b4cfab4cd2c08eb8fdcd05af)
explains why an explicit module declaration is required.

In-cluster fan scraping (`node-exporter`), Grafana dashboards, and ntfy-routed
fan alerts were retired with `kube-prometheus-stack` in
[ADR 0046](../decisions/0046-reset-to-minimal-cluster-baseline.md). For the
historical cooling investigation, see
[Reboot and thermal investigation](../records/reboot-and-thermal-investigation.md).

To inspect fan hardware directly on a node, resolve the target with
`mise exec -- task talos:targets` and run read-only `talosctl` checks:

```sh
mise exec -- talosctl -n <node> get kernelmodulespecs
mise exec -- talosctl -n <node> read /proc/modules
mise exec -- talosctl -n <node> list /sys/class/hwmon
mise exec -- talosctl -n <node> dmesg
```

Inspect `/sys/class/hwmon/hwmon*/name` and the matching `fan1_input` /
`fan2_input` files with `mise exec -- talosctl -n <node> read <path>`. Seeing
other `hwmon` entries does not prove the fan device is present, because CPU and
NVMe temperature sensors still appear when `nct6775` is missing. If `nct6775` is
requested but not loaded, inspect the module status and bounded `dmesg` logs
before changing anything.

Linux's sysfs package thermal-throttle counters report thermal-status
transitions, not CFS throttling or PL1/PL2 power-limit events. Compare per-core
counts and sysfs thermal-duration counters; a short thermal excursion can occur
between point-in-time reads. See the
[Linux thermal reporting reference](https://www.kernel.org/doc/html/next/admin-guide/thermal/intel_thermal_throttle.html).

Loading the driver restores sysfs visibility; it does not repair a physical fan
or prove cooling is adequate. Module changes, node maintenance, and physical
work need the separate approval described below. Verify both fan channels after
an approved apply and across the next planned reboot.

## Shutdown order

Since the December 2026 minimal-cluster reset ([ADR 0046](../decisions/0046-reset-to-minimal-cluster-baseline.md)), Anton no longer runs custom storage `PriorityClass` tiers or in-cluster CSI volumes; standard Kubernetes `system-cluster-critical` and `system-node-critical` classes remain for core platform services. Planned node upgrades drain workloads gracefully through `mise exec -- task drain:node` (relocating the Tailscale API proxy pod off the target first) before calling `talosctl upgrade`.

## Changing a node

Every Talos apply, reboot, reset, upgrade, or replacement needs:

1. The matching high-risk skill's preconditions.
2. An etcd quorum check.
3. A rollback plan.
4. Explicit operator approval.

For a reboot or upgrade, `mise exec -- task -x talos:node-gate NODE=<node> PHASE=<phase>` checks the first two for one node and changes nothing. Run `PHASE=pre` before cordon, `PHASE=return` before uncordon and `PHASE=post` after uncordon, and stop at any failure. The [upgrade skill](https://github.com/wcygan/anton/blob/main/.agents/skills/upgrade-talos-or-k8s/SKILL.md#node-gate) lists the checks and what to do when one fails.

For Kubernetes API access during this work, prefer the Tailscale operator context. Use the documented administrator fallback only after confirming which identity it uses.

## etcd health

Every node runs an etcd member, and each node's API server talks only to its local member. Three members tolerate one failure. Losing a second member loses quorum, and the Kubernetes API stops.

### etcd metrics

Each member serves plain-HTTP `/metrics` and `/health` on port 2381, set by `listen-metrics-urls` in `talos/patches/controller/cluster.yaml` (`EtcdMemberConfig`). The listener binds every host interface and has no authentication. It serves metrics and health checks, never keys or values.

Automated Prometheus scraping, Grafana's etcd dashboard, and the Prometheus etcd alert rules were retired with `kube-prometheus-stack` in [ADR 0046](../decisions/0046-reset-to-minimal-cluster-baseline.md). Inspect etcd health directly through `talosctl` rather than an in-cluster monitoring stack.

Changing etcd's `extraArgs` does not restart etcd. Talos applies the new configuration at once, but the etcd service reads its arguments only when it starts, and Talos cannot restart etcd through its API. The change takes effect at each node's next reboot or upgrade.

### Direct etcd health checks

Start every etcd investigation read-only:

```sh
mise exec -- talosctl etcd status
mise exec -- talosctl etcd members
mise exec -- talosctl etcd alarm list
mise exec -- talosctl logs etcd
```

Healthy members report one leader, matching raft indexes, no active alarms, and a physical database size far below the 2 GiB quota. For taking and verifying off-cluster age-encrypted etcd snapshots, see [Off-cluster resilience](resilience.md#off-cluster-encrypted-etcd-snapshots).

| Observation | First response |
| --- | --- |
| A member has no leader | Check `mise exec -- talosctl etcd status`, that node's network, and `mise exec -- talosctl logs etcd`. If two members have no leader, quorum is lost: reboot or reset nothing, and plan recovery from Talos's etcd disaster-recovery guide with the operator. |
| A member is unreachable or stopped | Check the node and `mise exec -- talosctl -n <node> service etcd`. Hold all other node maintenance until the member is back. |
| Frequent leader changes or slow `fdatasync` / commit warnings in etcd logs | Check recent reboots and look for contention or errors on that node's system disk. |
| Physical DB size nearing the 2 GiB quota or `NOSPACE` alarm | Compare DB size with DB size in use in `mise exec -- talosctl etcd status`. If most is free, plan a defragmentation; if most is in use, find the controller or workload writing in a loop. At 100% etcd raises `NOSPACE` and rejects writes. |

### Defragmentation

etcd reuses free pages, so fragmentation alone does not grow the database, and defragmenting does not change what etcd stores. It only gives back quota and disk space, and the database grows back toward its working size afterwards. While it runs, the member blocks reads and writes, which pauses that node's API server for a few seconds.

Defragment when `mise exec -- talosctl etcd status` shows the physical DB size approaching the 2 GiB quota with most of it free (DB size far larger than size in use), or after a `NOSPACE` alarm. Do not schedule it. Defragmenting is a live change and needs operator approval:

1. Confirm three healthy members and one leader with `mise exec -- talosctl etcd status`, no unexpected alarm in `mise exec -- talosctl etcd alarm list`, and no other node maintenance in progress. Note which member leads.
2. Defragment one follower with `mise exec -- talosctl -n <node> etcd defrag`. Name exactly one node: `talosctl` runs the command on every node you list at the same time.
3. Before the next member, check `mise exec -- talosctl etcd status` again: three members, one leader, matching raft indexes, no errors, and the defragmented member's DB size close to its size in use. The Kubernetes API must answer, and `mise exec -- talosctl etcd alarm list` must show no new alarm. Stop at the first failure.
4. Repeat for the other follower, then defragment the leader last.
5. If etcd had raised `NOSPACE`, clear it with `mise exec -- talosctl etcd alarm disarm` once every member is below its quota.

Defragmentation rewrites the same data, so there is nothing to roll back. If a member does not return healthy, stop and treat it as a member failure. Never defragment a member while another is unhealthy.
