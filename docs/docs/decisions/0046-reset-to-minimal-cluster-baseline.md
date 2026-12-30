---
status: Accepted
date: 2026-12-29
deciders: ['@wcygan']
affects: all
intent: concrete-need
supersedes: []
superseded-by: null
retrospective: false
slug: /decisions/0046-reset-to-minimal-cluster-baseline
---

# 0046 — Reset Anton to a minimal cluster baseline

> Move stateless public websites off the cluster to Cloudflare Workers Static Assets and strip Anton in place to a minimal, template-aligned platform baseline.

## Status

`Accepted`

## Context

After retiring the lakehouse and Temporal ([ADR 0040](0040-retire-lakehouse-and-temporal.md)), an audit of Anton's live workloads showed that every remaining persistent volume claim belonged to platform self-hosting (Longhorn, SeaweedFS, Harbor, Loki, Prometheus, Grafana, and ntfy), while the only user-facing applications were stateless static websites. Carrying a full storage, database, registry, secondary CNI, admission policy, and monitoring stack solely to support itself created ongoing Renovate churn, maintenance risk, and upgrade friction without an active stateful consumer.

At the same time, several core capabilities remained genuinely useful: Talos Linux on bare metal with hardware stability mitigations and 10 Gbit SFP+ inter-node links, Flux with the Deploy Gate and the authenticated auxiliary Git source, Cilium exclusive CNI, Tailscale operator access, Envoy Gateway plus Cloudflare Tunnel for the primary domain, cert-manager, and External Secrets Operator backed by 1Password.

## Decision

We reset Anton in place via GitOps to a minimal platform baseline and move stateless public static websites to free-tier Cloudflare Workers Static Assets.

### Move off cluster

- Convert dynamic static-file serving wrappers into pure static builds and deploy all public static websites directly on Cloudflare Workers Static Assets.
- Remove secondary domains from Envoy Gateway listeners, TLS certificates, Cloudflare Tunnel ingress, and external-dns domain filters so cluster ingress is scoped to the primary domain only.

### Keep in the cluster

- **Node and OS layer:** Talos Linux (`v1.15.0`), Kubernetes (`v1.38.0`), hardware watchdog, idle mitigations, Nuvoton fan module, and the 10 Gbit SFP+ inter-node `/31` links.
- **Networking and ingress:** Cilium as exclusive CNI (with automated 365-day Hubble certificate renewal), CoreDNS, `k8s-gateway`, Envoy Gateway (`envoy-internal` and `envoy-external`), Cloudflare Tunnel, `external-dns`, `cert-manager`, and Tailscale operator.
- **Delivery and secrets:** Flux (`flux-operator`, `flux-instance`, Deploy Gate, and the read-only authenticated auxiliary Git source), SOPS with age, External Secrets Operator (`3.0.0`) with the 1Password SDK, `spegel`, `reloader`, `metrics-server`, and `prometheus-operator-crds`.

### Retire from the cluster

- Flux Image Automation (`image-reflector-controller`, `image-automation-controller`, and write-scoped Git credentials).
- Observability workloads (`kube-prometheus-stack`, Loki, OpenTelemetry Collector, ntfy, `smartctl-exporter`, NVMe power collector, and Talos log sinks).
- Harbor registry, CloudNativePG, and Dragonfly operators.
- Longhorn, SeaweedFS, `snapshot-controller`, Multus, Whereabouts, and the storage VXLAN overlay (wiping the six secondary NVMe data disks and removing their machine mounts).
- Kyverno, `pod-gc`, `priority-classes`, and `playground`.
- All orphaned CustomResourceDefinitions, stale admission webhooks, and retired namespaces.

Re-adopting any retired platform component requires a new ADR through the intake process; older guides remain archived for reference only.

## Alternatives considered

- **Do nothing:** Keep maintaining ~160 pods, 19 self-hosting PVCs, Multus/VXLAN plumbing, and two storage layers with no active stateful application workload.
- **Wipe and re-bootstrap from scratch:** Cleaner on paper, but unnecessarily risks cluster identity, Tailscale state, SOPS/ESO wiring, and hardware mitigations when an ordered in-place GitOps teardown plus disk wipe achieves the same end state cleanly.
- **Also remove Tailscale, Cloudflare ingress, ESO, or the auxiliary Git source:** Rejected because those remain active operational foundations for future workloads.

## Consequences

### Accepted costs
- No in-cluster metrics history, log aggregation, alert routing, persistent CSI storage, managed databases, or private OCI registry until a concrete workload justifies re-adopting one.
- Static public websites deploy through Wrangler/Cloudflare rather than Flux.
- Existing guides for Longhorn, SeaweedFS, Harbor, Alertmanager/ntfy, and Loki are marked retired rather than removed so historical redirects stay valid.

### Follow-ups
- [x] Migrate Talos machine config generation off `talhelper` (archived upstream at `v3.1.17`, max Talos `v1.14`) to native `talosctl` + templating before the next machine-config regeneration.
- [ ] Re-evaluate local or replicated storage only when a concrete stateful workload needs persistent volumes on the six wiped NVMe disks.
