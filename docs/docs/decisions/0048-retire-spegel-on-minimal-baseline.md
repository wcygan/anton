---
status: Accepted
date: 2026-12-31
deciders: ['@wcygan']
affects: compute
intent: concrete-need
supersedes: []
superseded-by: null
retrospective: false
slug: /decisions/0048-retire-spegel-on-minimal-baseline
---

# 0048 — Retire Spegel on the minimal cluster baseline

> Remove the Spegel peer-to-peer OCI layer cache from Anton's minimal baseline to cut DaemonSet footprint, host-port bindings, bootstrap coupling, and containerd unpacked-layer retention.

## Status

`Accepted`

## Context

When Anton reset to a minimal, stateless baseline ([ADR 0046](0046-reset-to-minimal-cluster-baseline.md)), `spegel` (`oci://ghcr.io/spegel-org/helm-charts/spegel`, `0.8.3`) was initially kept as a peer-to-peer container layer cache. On a cluster that previously ran large, fast-churning data and observability workloads (Spark, Airflow, Trino, Harbor, ClickStack, Loki), sharing pulled OCI layers across nodes saved bandwidth and cushioned registry pulls.

On the minimal baseline, that trade-off no longer holds. Anton runs a small, slow-moving set of core platform services (~17 Flux apps) with no heavy batch or multi-gigabyte images. Keeping Spegel imposes a steady operational tax across every layer of the stack:

- Three DaemonSet pods in `kube-system` binding `hostPort: 29999` and exposing NodePort `30020` on every node.
- An extra bootstrap Helmfile stage in `bootstrap/helmfile.d/01-apps.yaml` (blocking `cert-manager` behind `kube-system/spegel`).
- Containerd registry mirror interception across six upstream registries (`/etc/cri/conf.d/hosts`) that adds another failure mode when debugging image pulls.
- A mandatory Talos containerd override (`discard_unpacked_layers = false` in `talos/patches/global/machine-files.yaml`) that prevents containerd from discarding unpacked OCI layers on each node's root disk.

## Decision

We retire `spegel` from Anton's minimal cluster baseline:

- Delete `kubernetes/apps/kube-system/spegel/` and remove `- ./spegel/ks.yaml` from `kubernetes/apps/kube-system/kustomization.yaml`.
- Remove the `spegel` release from `bootstrap/helmfile.d/01-apps.yaml` so `cert-manager` depends directly on `kube-system/coredns`.
- Remove `discard_unpacked_layers = false` from `talos/patches/global/machine-files.yaml` while preserving `device_ownership_from_security_context = true`, allowing containerd to return to default unpacked-layer garbage collection on the next Talos machine-config apply.

## Alternatives considered

- **Do nothing (keep Spegel):** Retains three DaemonSet pods, `hostPort: 29999` / NodePort `30020`, an extra bootstrap dependency, Renovate chart updates, and extra root-disk layer retention for negligible pull-latency savings on a ~17-app baseline.
- **Replace Spegel with an in-cluster pull-through registry (Harbor or Zot):** Rejected because a self-hosted registry adds persistent storage and maintenance overhead that contradicts [ADR 0046](0046-reset-to-minimal-cluster-baseline.md).

## Consequences

### Accepted costs
- Every node pulls OCI images directly from upstream registries (`ghcr.io`, `quay.io`, `registry.k8s.io`, `docker.io`, etc.) without peer-to-peer layer sharing across nodes.
- Simultaneous three-node rollouts or full cluster bootstraps download shared layers once per node and rely directly on upstream registry availability and rate limits.

### Benefits
- Removes three DaemonSet pods, eliminates `hostPort: 29999` / NodePort `30020` host bindings, drops bootstrap Helmfile releases from six to five, trims Flux apps from 18 to 17, and lets containerd reclaim unpacked layer space on node root disks.

### Re-adoption criteria
Re-evaluate Spegel through `cluster-intake` only if Anton adopts heavy, multi-gigabyte, or high-churn workloads (such as AI/ML images, batch workers, or frequent multi-node rollouts) **or** experiences measurable upstream registry rate-limiting or pull-latency bottlenecks during node rebuilds.

## Follow-ups

- [ ] Confirm `kubectl -n kube-system get ds,pods,svc` reports zero `spegel` resources after Deploy Gate promotion.
- [ ] Apply regenerated Talos machine configurations (without `discard_unpacked_layers = false`) during the next operator-approved Talos maintenance window.
