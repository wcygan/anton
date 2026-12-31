---
status: Deferred
date: 2026-12-31
deciders: ['@wcygan']
affects: compute
intent: concrete-need
supersedes: []
superseded-by: null
retrospective: false
slug: /decisions/0050-defer-persistent-sandbox-runtime
---

# 0050 — Defer a persistent sandbox runtime until isolation and recovery are proven

> Keep ephemeral sandboxes available while evaluating whether a stateful runtime can safely restore a workspace on another worker.

## Status

`Deferred`

## Context

[ADR 0049](0049-adopt-agent-sandbox-gvisor-kata.md) covers disposable
execution. Recovering a changed working tree on another host would require
durable metadata, retained object contents and a matching guest image.
That gives storage a concrete consumer under
[ADR 0046](0046-reset-to-minimal-cluster-baseline.md). It also creates
a recovery obligation that the current sandbox service does not have.

The reviewed [Substrate chart](https://github.com/agent-substrate/substrate/blob/e25999d9378a3ea22b66ef61b6bc9bb90c92c818/charts/substrate/README.md)
is a new-install preview. Its [credential provider](https://github.com/agent-substrate/substrate/blob/e25999d9378a3ea22b66ef61b6bc9bb90c92c818/charts/substrate/templates/k8s-credential-provider.yaml)
and [controller](https://github.com/agent-substrate/substrate/blob/e25999d9378a3ea22b66ef61b6bc9bb90c92c818/charts/substrate/templates/role.yaml)
request wider permissions than a dedicated worker namespace needs.
A namespace filter on a controller does not narrow its Kubernetes permissions.
The [generated workers](https://github.com/agent-substrate/substrate/blob/e25999d9378a3ea22b66ef61b6bc9bb90c92c818/cmd/atecontroller/internal/controllers/workerpool_apply.go)
also depend on a host directory that must resolve to the intended device.

## Decision

Defer adopting Substrate and its supporting stateful services. Keep the
existing sandbox path and require a tested installation, containment and
recovery procedure before reconsidering deployment.

## Alternatives considered

- **Stay with ephemeral execution.** Retain this option for disposable
  workloads. It cannot recover arbitrary working state after host loss.
- **Install the preview with its defaults.** Reject cluster-wide Secret
  reads and workload write access for this use case.
- **Add a database operator and replicated storage first.** Defer these
  choices until the runtime proves which capabilities and failure modes
  it actually needs. An additional replica cannot substitute for a tested
  recovery copy.

## Consequences

### Accepted costs

- Persistent workspaces stay unavailable while these checks remain open.
- A future installation needs compatible versions, scoped privileges,
  a maintenance budget and a rehearsed recovery procedure. It must keep
  bulk writes off system drives.

## Follow-ups

- [ ] Pin one compatible release across the chart, components, client API
  and guest assets. Demonstrate installation and rollback in isolation.
- [ ] Verify generated workers as well as chart resources. Deny unrelated
  Secret reads, writes outside the worker namespace and guest access to
  host credentials. Document and limit any cluster-scoped signer rights.
- [ ] Demonstrate that a missing secondary mount blocks startup. Measure
  writes on system and data devices during idle, build, checkpoint and
  recovery tests against agreed budgets.
- [ ] Interrupt a checkpoint and keep the last verified copy readable.
  Restore database state, referenced objects and guest assets together
  on a different worker with the old writer fenced. Verify event ordering
  and measure downtime and lost work against explicit limits.
- [ ] Rehearse removal while retaining recoverable data. Reassess the
  runtime and each dependency before changing the existing sandbox service.
