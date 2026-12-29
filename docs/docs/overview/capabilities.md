---
title: Platform capabilities
---

# Platform capabilities

This map lists the shared services Anton currently provides and the component behind each one. It is built from the bootstrap and Flux registrations in Git, so it describes what is committed, not what is currently healthy.

## Delivery and access

<div className="capability-map">

| Capability | Provider and role |
| --- | --- |
| Node operating system | **Talos Linux** — immutable, API-managed bare-metal nodes with hardware watchdog and idle mitigations. |
| GitOps | **Flux CD** — `flux-operator` and `flux-instance` reconciling the validated `deploy` branch plus a read-only authenticated auxiliary Git source. |
| Pod networking | **Cilium** — exclusive CNI (`05-cilium.conflist`), kube-proxy replacement, L2 announcements, network policy enforcement, and Hubble flow inspection with automated CronJob TLS rotation. |
| Internal DNS | **CoreDNS** for cluster names; **k8s-gateway** for split-horizon answers on the LAN. |
| Private remote access | **Tailscale** — operator Kubernetes API proxy, direct Talos node access, and selected private service ingress. |
| Public ingress | **Cloudflare Tunnel + Envoy Gateway** — explicitly declared public routes on the primary domain. |
| Internal ingress | **Envoy Gateway** — internal Gateway API routes on the primary domain. |
| DNS and certificates | **external-dns + cert-manager** — `DNSEndpoint` CRD-only primary-domain DNS records and automated TLS certificate issuance. |
| Secret delivery | **SOPS with age** for encrypted repository files; **External Secrets Operator + 1Password SDK** (`ClusterSecretStore` `onepassword-connect`) for application credentials. |

</div>

Operators reach the Kubernetes API and each node's Talos API through Tailscale. These are separate endpoints with separate credentials. Applications have their own private, LAN, and public paths; [remote access](../guides/remote-access.md) shows all of them.

## Node and cluster utilities

<div className="capability-map">

| Capability | Provider and role |
| --- | --- |
| Peer image cache | **Spegel** — shares already-pulled OCI layers between nodes' local containerd stores. |
| Resource metrics | **metrics-server** — live pod and node CPU/memory readings for `kubectl top` and autoscaling. |
| Configuration reloads | **Reloader** — restarts annotated workloads when a declared Secret or ConfigMap changes. |
| Monitoring CRDs | **prometheus-operator-crds** — standalone `ServiceMonitor` / `PodMonitor` / `PrometheusRule` CRDs so core charts keep monitoring declarations without an active Prometheus stack. |
| Inter-node fabric | **10 Gbit SFP+ full-mesh links** — direct `/31` links preserved between nodes at the Talos host layer. |

</div>

## Retired stacks

In December 2026 ([ADR 0046](../decisions/0046-reset-to-minimal-cluster-baseline.md)), Anton moved stateless public websites to Cloudflare Workers Static Assets and retired its in-cluster storage, database, registry, secondary CNI, admission policy, and observability stacks (Longhorn, SeaweedFS, Harbor, CloudNativePG, Dragonfly, `kube-prometheus-stack`, Loki, OpenTelemetry Collector, ClickStack, ntfy, Kyverno, Multus, Whereabouts, `storage-vxlan`, `snapshot-controller`, `pod-gc`, `priority-classes`, `playground`, and Flux Image Automation).

See [Minimal cluster baseline reset](../records/minimal-baseline-reset.md) and [Investigations and lessons](../records/index.md) for historical records. Re-adopting any retired component requires a new architectural decision.
