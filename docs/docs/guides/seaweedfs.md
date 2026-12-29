---
title: SeaweedFS object storage
---

# SeaweedFS object storage

:::info Retired in December 2026
SeaweedFS was retired in [ADR 0046](../decisions/0046-reset-to-minimal-cluster-baseline.md). This guide is retained for historical reference and redirect stability only; re-adopting in-cluster object storage requires a new ADR.
:::

SeaweedFS provides Anton's internal S3-compatible object storage, shared by applications, Harbor (image blobs), and Loki (log chunks). It is not published to the internet. Since the October 2026 cutover it runs unmodified upstream releases, and planned S3 downtime is an accepted cost ([ADR 0044](../decisions/0044-use-stock-shared-s3-with-planned-downtime.md)).

## Committed shape

The `Seaweed` resource in `kubernetes/apps/storage/seaweedfs-config/` declares:

| Component | Replicas | Storage |
| --- | --- | --- |
| Master | 3 | — |
| Volume server | 3, one per node | 160 GiB Longhorn claim each |
| Filer | 2 | 4 GiB Longhorn claim each, for the filer index |
| S3 gateway | 2 | — |

The image is stock SeaweedFS 4.48, pinned by digest. Default placement is `001`: each volume keeps two copies on different volume servers, and therefore on different nodes ([ADR 0043](../decisions/0043-keep-two-seaweedfs-copies-for-maintenance.md)). Longhorn also replicates every claim underneath.

These are committed settings. They do not show where pods are running right now or whether stored data is intact.

```mermaid
flowchart TB
  Client["Apps / Harbor / Loki"]:::processing -->|S3 API| S3["S3 gateways"]:::processing
  S3 --> Filer["Filer index"]:::control
  S3 --> Volume["Volume servers, two copies"]:::processing
  Filer -->|PVC| Longhorn[("Longhorn")]:::storage
  Volume -->|PVC| Longhorn
```

An object is readable only when both the filer index and the volume data are intact. A healthy Longhorn volume does not prove the object store is consistent, and two copies do not make SeaweedFS available while a node is down.

## Connect a client

| Client | Endpoint |
| --- | --- |
| A workload in the cluster | The in-cluster S3 service |
| A LAN client | The internal gateway route, over HTTPS |

Signed S3 requests break across redirects, so point clients at the final endpoint. Each consumer has its own scoped S3 identity, delivered through External Secrets. Do not print the generated S3 configuration.

Buckets and identities are declared in the shared storage configuration and created by the `seaweedfs-buckets-ensure` CronJob.

## Integrity and read alerts

Alerts detect problems; none of them repairs data or restores writability.

| Alert | Fires when | Severity |
| --- | --- | --- |
| `SeaweedFSReadOnlyVolumes` | A volume server reports read-only volumes for 5 minutes | critical |
| `SeaweedFSVolumeMetricsUnavailable` | Fewer volume metrics targets than volume servers for 10 minutes | critical |
| `SeaweedFSVolumeIntegrityFailure` | Volume logs report an integrity, index, or CRC failure | critical |
| `SeaweedFSS3ReadProbeFailed` | A gateway's built-in probe fails two verified reads in a row | critical |
| `SeaweedFSS3ReadFailures` | Repeated transport or streaming failures on reads | warning |
| `SeaweedFSS3Read5xx` | Repeated 5xx responses to reads | warning |
| `SeaweedFSS3MonitoringUnavailable` | Gateway metrics or probe results are missing or stale | warning |

Each S3 gateway runs a sidecar that reads a fixed 64 KiB object every minute and checks its length and hash. One fixture cannot cover every stored object, so after maintenance also check a cold Harbor pull and a historical Loki query.

Read-only volumes are not proof of corruption; full slots or deliberate maintenance also cause them. For an integrity failure, record the status and logs, preserve the original files outside the affected system, and rehearse any repair on a disposable copy before seeking approval. Never force a volume writable to silence an alert.

When an abrupt kill leaves one copy of a two-copy volume read-only and its peer writable, `scripts/seaweedfs-readonly-repair.py` does this work: `plan`, `preserve`, `rehearse`, `apply`, `verify`. `plan` and `verify` only read. `apply` previews its commands and runs them only after explicit approval, a passing Docker rehearsal on the preserved files, and a check that the live files still match the planned hashes.

Two writable copies can also hold different needles after a replicated write fails partway. `plan` checks each differing needle against every filer. When no filer references any of them, nothing needs repair: `verify` reads every referenced needle from both copies, and the placement audit accepts the unequal copy sizes only with that recent evidence.

## Volume slot capacity

Each volume server holds at most `maxVolumeCounts` logical volumes, whatever their size. Slots can run out while the Longhorn claims still have free bytes, so check both limits.

- A new two-copy volume needs a free slot on each of two servers.
- While one server is down, volumes with a copy on it stop taking writes. For any bucket with no writable volume on the other two servers, the master creates one there, even if nothing is writing. Each bucket therefore settles at one or more volumes per server pair: at least three volumes and six slots. Budget six slots for every new bucket.
- Repairing a damaged copy from its healthy peer onto a third server needs a free slot on that server.
- Keep `maxVolumeCounts` × `volumeSizeLimitMB` below the claim's filesystem size, minus 1% (the volume server's minimum free space) and room for one volume to compact. Then the disk cannot fill before the slots do.

| Alert | Fires when | Severity |
| --- | --- | --- |
| `SeaweedFSVolumeSlotsLow` | A volume server has fewer than two free slots for 30 minutes | warning |
| `SeaweedFSVolumeSlotsExhausted` | Fewer than two volume servers have a free slot for 5 minutes, so no new two-copy volume fits | critical |

To add slots, raise `maxVolumeCounts` within that byte budget. The change restarts the three volume servers one at a time, so plan it as storage maintenance. Deleting empty volumes frees slots only until the next node maintenance, when the master recreates them.

## Node maintenance

Plan node work as S3 downtime. Two copies remain, but uninterrupted service during a node outage is not promised.

1. Run the read-only placement audit, `scripts/verify-seaweedfs-maintenance.py`, and confirm quorum, Longhorn health, and free capacity. If copies report different sizes, check them with the repair tool first.
2. Confirm a tested, independent recovery point exists for any unique uploads.
3. Fence writers: pause Harbor's jobs and front door, flush and stop Loki cleanly, and hold application writers.
4. Maintain one node with the matching Talos procedure, and wait for it and its storage workloads to recover before touching another.
5. Restore the gateways and writers, then verify known objects, a Harbor pull and push, and fresh Loki ingestion.

Stop if previously readable data is missing, quorum is lost, or a PVC changes identity. Every step needs its own approved targets.

## Detailed procedures

The `seaweedfs-ops` skill holds the full procedures:

- [Node maintenance](https://github.com/wcygan/anton/blob/main/.agents/skills/seaweedfs-ops/references/node-maintenance.md)
- [Integrity alerts and durability review](https://github.com/wcygan/anton/blob/main/.agents/skills/seaweedfs-ops/references/health-alerts.md)
- [The completed stock cutover and its rollback](https://github.com/wcygan/anton/blob/main/.agents/skills/seaweedfs-ops/references/stock-cutover.md)

Do not change PVCs, volume collections, filer data, or the runtime image without a fresh, approved recovery plan.
