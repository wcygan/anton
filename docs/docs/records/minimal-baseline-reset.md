---
title: Minimal cluster baseline reset
record_type: retirement
date: 2026-12-29
---

# Minimal cluster baseline reset

## Outcome

In December 2026, stateless public websites were moved off Anton onto free-tier Cloudflare Workers Static Assets, and Anton was stripped in place to a minimal, template-aligned baseline ([ADR 0046](../decisions/0046-reset-to-minimal-cluster-baseline.md)).

- **Workload footprint:** Running pods dropped from 161 to 50 across 11 active namespaces, with 0 persistent volume claims, 102 core CRDs (zero orphans), and 5 admission webhooks.
- **Storage and secondary networking retired:** Longhorn, SeaweedFS, Harbor, CloudNativePG, Dragonfly, `kube-prometheus-stack`, Loki, OpenTelemetry Collector, ntfy, Kyverno, Multus, Whereabouts, and the storage VXLAN overlay were removed cleanly through GitOps (and `prometheus-operator-crds` was subsequently retired in commit `a46f3318`). Cilium returned to exclusive CNI mode, and all six secondary NVMe data disks were wiped cleanly.
- **Security and platform refresh:** Flux Image Automation was removed, the auxiliary Git credential was narrowed to read-only, Kubernetes etcd Secretbox encryption was rotated cleanly to a new key, all kept charts (including External Secrets Operator `3.0.0`) were updated, and all three nodes rolled cleanly to Talos `v1.15.0` and Kubernetes `v1.38.0`.

## What we learned

- When every persistent claim belongs to platform self-hosting rather than user workloads, simplifying the platform cuts upgrade time and failure surface dramatically (a full three-node Talos rolling upgrade took under eight minutes).
- Removing Multus requires switching Cilium back to exclusive CNI mode (`/etc/cni/net.d/05-cilium.conflist`) so Helm uninstall hooks and new pods continue scheduling cleanly.
- Upstream `talhelper` was archived at `v3.1.17` (max Talos `v1.14`); Talos `v1.15.0` and Kubernetes `v1.38.0` upgrades succeeded directly via `talosctl`, and machine config generation was migrated off `talhelper` to native `talosctl` + `scripts/talos-genconfig.py`.

## Limits

Git history preserves older manifests and guides, not deleted cluster data. Re-adopting any retired platform stack requires a new architectural decision rather than replaying archived runbooks.
