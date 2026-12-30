---
title: Kubernetes logs
---

# Kubernetes logs

:::info Retired in December 2026
The OpenTelemetry Collector and Loki logging stack were retired in [ADR 0046](../decisions/0046-reset-to-minimal-cluster-baseline.md) ([baseline reset record](../records/minimal-baseline-reset.md)). Inspect live pod logs directly with `kubectl logs`. This page is retained as a retirement tombstone so historical links and redirects remain valid.
:::

Anton previously collected node container logs with the OpenTelemetry Collector, stored chunks in Loki backed by SeaweedFS, and verified delivery with a canary DaemonSet ([ADR 0042](../decisions/0042-bound-numbered-log-confirmation-deadlines.md), [observability and logging record](../records/observability-and-logging.md)).

To inspect logs on the minimal baseline, read pod logs directly:

```sh
mise exec -- kubectl -n <namespace> get pods
mise exec -- kubectl -n <namespace> logs <pod> --since=20m
```

Re-adopting centralized log aggregation requires a new architectural decision through the intake process rather than replaying archived runbooks.
