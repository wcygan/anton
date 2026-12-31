---
title: Routine operations
sidebar_position: 1
---

# Routine operations

Use this guide for a read-only health pass or to find where a failure starts. It ends where a change would begin: every live action needs approval and its own procedure.

## Before you start

Confirm which cluster you are talking to, and use the repository's tool versions:

```sh
mise exec -- kubectl config current-context
mise exec -- task --list
```

Run commands through `mise exec --` so they use the pinned versions. Take task names from `mise exec -- task --list`, not from old notes.

## Read-only health pass

Check from the bottom up: nodes, then Flux, then the workload you care about.

```sh
mise exec -- kubectl get nodes
mise exec -- flux get sources all -A
mise exec -- flux get kustomizations -A
mise exec -- flux get helmreleases -A
mise exec -- kubectl -n <namespace> get pods,events
```

For the object that looks wrong, run `kubectl describe` and a time-bounded `kubectl logs --since=<window>`. Write down the condition reason and message, the generation, the restart count, and the event times before anything changes them. Redact anything secret before sharing output.

## Find the first failing layer

A broken pod is often a symptom. Walk down the chain and stop at the first layer that is not healthy:

```mermaid
flowchart TB
  Git[("Git revision")]:::storage --> Flux["Reconciliation"]:::control
  Flux --> Object["Applied object"]:::control
  Object --> Controller["Controller"]:::processing
  Controller --> Workload["Workload"]:::processing
  Workload --> Result["User-visible result"]:::flow
```

Then use the guide for that layer:

| Symptom | Guide |
| --- | --- |
| Node not Ready, disk, interface, or etcd trouble | [Talos and node health](talos.md) |
| Kustomization or HelmRelease not Ready | [Flux remediation](flux.md) |
| Commit not yet promoted to `deploy` | [Deploying changes](deploys.md) |
| Off-LAN kubectl or talosctl failure | [Remote access](remote-access.md) |
| Route, DNS, certificate, or ExternalSecret failure | [Secrets and exposure](secrets-and-exposure.md) |
| External outage alerts or encrypted etcd backups | [Off-cluster resilience](resilience.md) |

## Rebuild readiness

Rebuilding Anton from scratch requires both committed repository sources (`talos/`, `bootstrap/helmfile.d/`, and `kubernetes/apps/`) and external operator-held inputs (Talos secrets, the SOPS age identity, 1Password credentials, and upstream OCI charts and images). Git alone cannot prove external availability, and a committed-source audit is not a restore test.

The current baseline has no in-cluster storage, registry, or persistent workloads, so rebuilding from scratch requires only the committed repository, the encrypted SOPS inputs, `age.key`, and the 1Password service-account token ([ADR 0046](../decisions/0046-reset-to-minimal-cluster-baseline.md)). For external dead-man's switch alerts and off-cluster age-encrypted etcd snapshots, see [Off-cluster resilience](resilience.md).

## Changing anything

Force reconciliation, restarts, port-forwards, debug pods, node maintenance, and Talos applies are live actions. Each needs explicit operator approval, the matching subsystem procedure, and a stated expected result. A passing repository validation is not, by itself, a reason to apply.
