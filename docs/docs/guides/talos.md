---
title: Talos and node health
---

# Talos and node health

Talos nodes are immutable and managed only through their API. This guide covers read-only node investigation and how to choose a target safely. Upgrades, node replacement, and any config apply have their own high-risk procedures.

## Where node configuration comes from

The source of truth is `talos/talconfig.yaml`, `talos/talenv.yaml`, and the files in `talos/patches/`. Talhelper generates the machine configuration from them; never edit the generated files by hand. After changing a source file, regenerate and review the diff:

```sh
mise exec -- task talos:generate-config
```

Generating and reviewing config does not apply it. Applying is a separate, separately approved step.

`talosVersion` selects the installed OS image and configuration pin in `talos/talenv.yaml`. Upstream `talhelper` was archived at `v3.1.17` (max Talos `v1.14`), so Talos `v1.15.0` and Kubernetes `v1.38.0` upgrades run directly through `talosctl` against configs validated with `talosctl validate --mode metal`. Future machine-config generation changes should migrate from `talhelper` to native `talosctl` templating ([ADR 0046](../decisions/0046-reset-to-minimal-cluster-baseline.md)).

When using `talhelper 3.1.17` on legacy v1.14 configs, note that it does not copy `additionalApiServerCertSans` into `KubeAPIServerConfig` (set `certExtraSANs` explicitly in `talos/patches/controller/cluster.yaml`), and `mise exec -- task talos:generate-config` rewrites the generated `KubeEtcdEncryptionConfig` key name and `identity` fallback.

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

Physical fan readings come from the host's Nuvoton `nct6775` driver through
node-exporter's hwmon collector. The Talos source requests this module in
`talos/patches/global/machine-kernel.yaml`. A successful hwmon scrape does not
prove that the fan device exists: other temperature sensors can still be scraped
when the Nuvoton driver is missing.

Talos 1.14 changed this driver from built-in to a module. Anton's earlier module
list did not request it, so the upgrade removed the fan device from sysfs.
The [upstream change](https://github.com/siderolabs/pkgs/commit/c5a168538eac21a4b4cfab4cd2c08eb8fdcd05af)
explains why an explicit module declaration is now needed.

`NodePhysicalFanTelemetryMissing` warns after a reachable node-exporter has lacked
either expected `fan1` or `fan2` reading for ten minutes. The warning is explicitly
routed to ntfy. Unreachable exporters are covered by `TargetDown` instead.
`NodePhysicalFanStoppedOrUnstable` remains a separate critical alert for repeated
zero-RPM readings. The fan graph preserves zero values; absent data means unknown
health, not a stopped or healthy fan.

After resolving the node through `scripts/cluster-targets.py`, inspect its
`kernelmodulespecs`, `/proc/modules`, and `/sys/class/hwmon/*/name` using read-only
Talos commands. If `nct6775` is requested but not loaded, inspect the module status
and bounded kernel logs before changing anything. If the host exposes fan inputs,
check node-exporter's hwmon collector, mounts, and scrape filters next.

Collect the two fan channels and package-throttle counters over a bounded window:

```sh
mise exec -- python3 scripts/collect-cooling-wal-evidence.py --window 24
```

Linux's `node_cpu_package_throttles_total` reports thermal-status transitions, not
CFS throttling or PL1/PL2 power-limit events. Compare per-core counts and sysfs
thermal-duration counters; a short thermal excursion can occur between temperature
scrapes. Correlation with package power alone does not identify its cause. See the
[Linux thermal reporting reference](https://www.kernel.org/doc/html/next/admin-guide/thermal/intel_thermal_throttle.html).

Restoring the driver restores visibility; it does not repair a physical fan or
prove cooling is adequate. Module loading, node maintenance, and physical work
need the separate approval described below. Verify both channels after an approved
apply and across the next planned reboot, then retain a full observation window
before closing a cooling investigation.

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

Each member serves plain-HTTP `/metrics` and `/health` on port 2381, set by `listen-metrics-urls` in the controller patch. kube-prometheus-stack scrapes the node addresses in `kubeEtcd.endpoints` as job `kube-etcd`, sends them no credentials, and provides Grafana's etcd dashboard. Keep those endpoints equal to the control-plane nodes in `talconfig.yaml`; `scripts/tests/test_etcd_monitoring.py` fails when they differ.

The listener binds every host interface and has no authentication. It serves metrics and health checks, never keys or values.

Changing etcd's `extraArgs` does not restart etcd. Talos applies the new configuration at once, but the etcd service reads its arguments only when it starts, and Talos cannot restart etcd through its API. The change takes effect at each node's next reboot or upgrade.

### etcd alerts

The rules live in `kubernetes/apps/observability/kube-prometheus-stack/app/prometheusrule-etcd.yaml`. `scripts/verify-etcd-alerts.py` replays them against three synthetic members with promtool. Healthy members have one leader, WAL fsync and backend commit p99 near 10–20 ms, and a database far below the 2 GiB quota.

| Alert | Severity | Fires when | First response |
| --- | --- | --- | --- |
| `EtcdNoLeader` | critical | A member has had no leader for 1 minute | Read members and leader with `talosctl etcd status`. For one member, check that node's network and etcd logs. If two members have no leader, quorum is lost: reboot or reset nothing, and plan recovery from Talos's etcd disaster-recovery guide with the operator. |
| `EtcdMembersDown` | warning | Scrapes of a member fail in every 5-minute window for 15 minutes | Check the node and `talosctl service etcd`. Hold all other node maintenance until the member is back. |
| `EtcdFrequentLeaderChanges` | warning | Four or more elections in 15 minutes | Check the latency alerts, recent reboots, and etcd logs for slow `fdatasync` or missed heartbeats. |
| `EtcdHighFsyncDurations` | warning | WAL fsync p99 above 500 ms for 10 minutes | Look for contention or errors on that node's system disk. |
| `EtcdHighCommitDurations` | warning | Backend commit p99 above 250 ms for 10 minutes | Look for contention or errors on that node's system disk. |
| `EtcdDatabaseNearQuota` | warning above 50%, critical above 80% | The physical database nears its quota | Compare DB size with size in use in `talosctl etcd status`. If most is free, defragment; if most is in use, find the writer. At 100% etcd raises `NOSPACE` and rejects writes. |
| `EtcdDatabaseGrowingFast` | warning | Growth over 4 hours would reach the quota within 4 hours | Find the controller or workload writing in a loop. Defragmenting only buys time. |
| `EtcdDatabaseFragmented` | info, never pages | Free pages exceed a quarter of the quota for 1 hour | Plan a defragmentation. |
| `EtcdMetricsUnavailable` | warning | Fewer etcd scrape targets than control-plane nodes for 15 minutes | Compare `kubeEtcd.endpoints` with the nodes, and check the `kube-etcd` target in Prometheus. |

Start every investigation read-only:

```sh
mise exec -- talosctl etcd status
mise exec -- talosctl etcd alarm list
mise exec -- talosctl logs etcd
```

`SilentRebootPrecursor` also reads etcd's failed-proposal counter, so it depends on this scrape too.

### Defragmentation

etcd reuses free pages, so fragmentation alone does not grow the database, and defragmenting does not change what etcd stores. It only gives back quota and disk space, and the database grows back toward its working size afterwards. While it runs, the member blocks reads and writes, which pauses that node's API server for a few seconds.

Defragment when `EtcdDatabaseFragmented` fires, when `EtcdDatabaseNearQuota` fires and most of the database is free, or after a `NOSPACE` alarm. Do not schedule it. Defragmenting is a live change and needs operator approval:

1. Confirm three healthy members and one leader with `talosctl etcd status`, no alarm in `talosctl etcd alarm list`, no other etcd alert except the one that prompted this, and no other node maintenance in progress. Note which member leads.
2. Defragment one follower with `mise exec -- talosctl -n <node> etcd defrag`. Name exactly one node: `talosctl` runs the command on every node you list at the same time.
3. Before the next member, check `talosctl etcd status` again: three members, one leader, matching raft indexes, no errors, and the defragmented member's DB size close to its size in use. The Kubernetes API must answer, and no new etcd alert may fire. Stop at the first failure.
4. Repeat for the other follower, then defragment the leader last.
5. If etcd had raised `NOSPACE`, clear it with `talosctl etcd alarm disarm` once every member is below its quota.

Defragmentation rewrites the same data, so there is nothing to roll back. If a member does not return healthy, stop and treat it as a member failure. Never defragment a member while another is unhealthy.
