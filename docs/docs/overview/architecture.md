---
title: Platform architecture
---

# Platform architecture

Anton has three ownership layers. Talos owns the machines, a one-time bootstrap gets Kubernetes to the point where Flux can run, and Flux owns everything committed under `kubernetes/` after that. Knowing which layer owns a component tells you where to change it and which procedure applies.

```mermaid
flowchart TB
  subgraph Machines["Talos layer"]
    Inputs[("Talos config inputs")]:::storage -->|generates machine config| Talos["Three Talos nodes"]:::control
  end
  subgraph Start["Bootstrap · helmfile"]
    Core["Cilium, CoreDNS, cert-manager, Flux"]:::control
  end
  subgraph Steady["Steady state · Flux"]
    Flux["Flux"]:::control -->|reconciles| Platform["Platform services"]:::control
    Platform -->|routes, DNS, secrets| Apps["Workloads"]:::processing
  end
  Talos -->|runs Kubernetes| Core
  Core -->|starts| Flux
  Git[("Git repository")]:::storage -->|source revision| Flux
```

## Layers

| Layer | Source | Changed by | Guide |
| --- | --- | --- | --- |
| Machines | `talos/talconfig.yaml`, `talos/talenv.yaml`, and patches | Generating config via `scripts/talos-genconfig.py`, then a separately approved Talos apply | [Talos and node health](../guides/talos.md) |
| Bootstrap | `bootstrap/helmfile.d/` | Rebuilding the cluster from scratch | — |
| Steady state | `kubernetes/apps/` | A commit on `main` that passes the [deploy gate](../guides/deploys.md), which Flux then reconciles (along with the read-only authenticated auxiliary Git source) | [Flux remediation](../guides/flux.md) |

Bootstrap installs the network, DNS, certificate issuer, and Flux so the cluster can start. Flux then manages those same components from Git along with everything else. Generated Talos machine configuration is never edited by hand.

A merged change records intent. It proves nothing about the live cluster until the owning layer has applied it and the result has been observed.

## How workloads use the platform

Workloads do not provision infrastructure directly. They declare what they need, and shared platform services supply it:

- **Exposure:** an `HTTPRoute` on the internal or external gateway (scoped to the primary domain, with an explicit `DNSEndpoint` for public routes), or a Tailscale ingress. See [secrets and exposure](../guides/secrets-and-exposure.md).
- **Credentials:** an `ExternalSecret` that External Secrets Operator fills from 1Password, or SOPS-encrypted infrastructure secrets in Git.
- **Configuration reloads:** Reloader restarts annotated workloads when a ConfigMap or Secret changes.

In December 2026 Anton retired its in-cluster storage, database, registry, secondary CNI, observability, and Flux Image Automation stacks ([ADR 0046](../decisions/0046-reset-to-minimal-cluster-baseline.md)), followed by `spegel` ([ADR 0048](../decisions/0048-retire-spegel-on-minimal-baseline.md)). Cilium now runs as the exclusive CNI while the 10 Gbit SFP+ inter-node links remain provisioned at the host layer as idle cold reserve.
