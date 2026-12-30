---
title: SeaweedFS object storage
---

# SeaweedFS object storage

:::info Retired in December 2026
SeaweedFS was retired in [ADR 0046](../decisions/0046-reset-to-minimal-cluster-baseline.md) ([baseline reset record](../records/minimal-baseline-reset.md)). This page is retained as a retirement tombstone so historical links and redirects remain valid.
:::

Anton previously ran SeaweedFS on Longhorn volumes as shared internal S3-compatible object storage for Harbor, Loki, and workloads ([ADR 0016](../decisions/0016-adopt-seaweedfs-today-via-filerspec-s3.md), [ADR 0043](../decisions/0043-keep-two-seaweedfs-copies-for-maintenance.md), [ADR 0044](../decisions/0044-use-stock-shared-s3-with-planned-downtime.md)).

No in-cluster object store runs today. Re-adopting in-cluster object storage requires a new architectural decision through the intake process rather than replaying archived runbooks.
