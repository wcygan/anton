---
title: Block storage and the storage network
---

# Block storage and the storage network

:::info Retired in December 2026
Longhorn, Multus, Whereabouts, and the storage VXLAN overlay were retired in [ADR 0046](../decisions/0046-reset-to-minimal-cluster-baseline.md) ([baseline reset record](../records/minimal-baseline-reset.md)), and Cilium now runs as exclusive CNI. This page is retained as a retirement tombstone so historical links and redirects remain valid.
:::

Anton previously ran Longhorn for replicated block volumes over a dedicated Multus/Whereabouts VXLAN storage network on the 10 Gbit SFP+ mesh ([ADR 0005](../decisions/0005-adopt-longhorn-for-block-storage.md), [ADR 0017](../decisions/0017-adopt-multus-for-longhorn-storage-network.md), [storage record](../records/storage-reliability-and-capacity.md)).

No in-cluster persistent block storage or secondary CNI runs today; all six secondary NVMe data disks were wiped during the baseline reset. Re-adopting persistent storage requires a new architectural decision through the intake process rather than replaying archived runbooks.
