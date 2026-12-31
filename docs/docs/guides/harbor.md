---
title: Harbor registry
---

# Harbor registry

:::info Retired in December 2026
Harbor was retired in [ADR 0046](../decisions/0046-reset-to-minimal-cluster-baseline.md) ([baseline reset record](../records/minimal-baseline-reset.md)), and Spegel was subsequently retired in [ADR 0048](../decisions/0048-retire-spegel-on-minimal-baseline.md). This page is retained as a retirement tombstone so historical links and redirects remain valid.
:::

Anton previously ran Harbor as an internal OCI registry backed by SeaweedFS and exposed privately over Tailscale ([ADR 0015](../decisions/0015-adopt-harbor-for-image-registry.md)).

No private in-cluster container registry or peer layer cache runs today; workloads pull directly from upstream OCI registries. Re-adopting an in-cluster registry requires a new architectural decision through the intake process rather than replaying archived runbooks.
