---
status: Accepted
date: 2026-12-24
deciders: ['@wcygan']
affects: observability, storage
intent: concrete-need
supersedes: []
superseded-by: null
retrospective: false
slug: /decisions/0046-keep-monitoring-data-on-local-disks
---

# 0046 — Keep monitoring data on local disks

> Prometheus, Loki, Grafana, and the Talos log sink each store data in a directory on one node's data drive instead of on replicated Longhorn volumes and SeaweedFS.

## Context

The applications that needed replicated storage are gone or keep their data elsewhere. By December 2026 the storage stack mainly served monitoring and an image registry that no public site uses. It still cost dozens of pods, a dedicated storage network, an extra etcd load, and most of the maintenance work in this repository.

Monitoring also depended on the systems it watches. Loki needed SeaweedFS, SeaweedFS needed Longhorn, and Longhorn needed the storage network, so a storage failure could take the evidence with it.

The data itself is small and replaceable: about 34 GB of metrics kept for 30 days, and logs kept for 1 to 30 days.

## Decision

Monitoring data lives on the first data drive of each node, provisioned by the local-path provisioner through the `local-path` StorageClass.

- **Prometheus, Loki, Grafana, and the Talos log sink** use one local volume each. Loki stores its chunks on that volume instead of in S3.
- **Alertmanager and ntfy** use temporary storage, so they can move to another node when one fails.
- **Deleting a claim keeps its directory.** An operator removes the data by hand.
- **The system disks are never a fallback.** The provisioner refuses nodes that are not listed.

This replaces the part of [ADR 0044](0044-use-stock-shared-s3-with-planned-downtime.md) that keeps Loki's chunks in shared S3. Longhorn, SeaweedFS, and Harbor stay in place under their own decisions until later changes retire them.

## Alternatives considered

- **Do nothing:** keeps the full storage stack running for data that does not need it.
- **Longhorn with one replica:** removes the replication but keeps every component.
- **Hand-written local volumes:** no new component, but each directory must be created on its node first, and every new application repeats the work.
- **Temporary storage for everything:** a pod restart on another node would lose metrics and logs, including the evidence for the failure that moved it.

## Consequences

- Losing a data drive loses the metrics or logs stored on it. There is no second copy and no backup.
- Prometheus, Loki, Grafana, and the log sink each run on one node. While that node is down, that part of monitoring is down too, and an outage of the Prometheus node sends no alerts.
- Restarting Alertmanager on another node forgets active silences. Moving ntfy forgets up to 12 hours of cached notifications.
- The provisioner ignores the requested volume size. Prometheus keeps its own size limit, and the disk-space alerts cover the drive.
- The monthly storage recovery checkpoint is paused, because it needs Loki's volume on Longhorn.
- The provisioner is one more component for Renovate to update.
