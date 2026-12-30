---
title: Alert delivery
---

# Alert delivery

:::info Retired in December 2026
`kube-prometheus-stack` (Prometheus, Alertmanager, Grafana) and self-hosted `ntfy` were retired in [ADR 0046](../decisions/0046-reset-to-minimal-cluster-baseline.md) ([baseline reset record](../records/minimal-baseline-reset.md)). This page is retained as a retirement tombstone so historical links and redirects remain valid.
:::

Anton previously evaluated alerts in Prometheus, routed them through Alertmanager, and delivered phone notifications through a private self-hosted `ntfy` server over Tailscale ([ADR 0026](../decisions/0026-adopt-self-hosted-ntfy-for-alerts.md)).

No in-cluster alerting stack runs today. Re-adopting alerting or notification delivery requires a new architectural decision through the intake process rather than replaying archived runbooks.
