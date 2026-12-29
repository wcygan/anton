---
name: anton-cluster-health
description: Kubernetes-layer health triage for Anton. Use when assessing whether the cluster is OK, Flux is healthy, platform controllers are ready, CNI or DNS is failing, cert-manager or ESO is stuck, gateways are broken, cloudflared is disconnected, or apps are unhealthy.
---

# Anton Cluster Health

Goal: Triage Anton from Kubernetes upward and stop at the first failing layer.

Success means:
- Node/Talos symptoms route to `talos-inspect` first.
- CNI/DNS, Flux, platform, and app checks run in order.
- The output is a ranked punch list with command evidence and safe next steps.

Stop when: the first red layer is explained or every layer is green enough for the user's question.

## Layer Order

1. Talos and nodes: use `talos-inspect` for node, disk, etcd, or network symptoms.
2. CNI and DNS: read `references/layer-3-cni-dns.md`.
3. Flux: read `references/layer-4-flux.md`.
4. Platform: read `references/layer-5-platform.md`.
5. Apps: read `references/layer-6-apps.md`.
6. Silent killers: read `references/silent-killers.md` when symptoms look clean but behavior is wrong.
   Supporting procedure: `references/cluster-rebuildability.md` (offline rebuild dependency order and tabletop).

## Baseline Shape

Under ADR 0046, Anton runs a minimal 3-node Talos control-plane baseline (11 namespaces, 0 PVCs): Cilium exclusive CNI, CoreDNS, Spegel, Reloader, metrics-server, idle-mitigations, Flux (`deploy` branch plus `flux-system/auxiliary`), cert-manager, External Secrets Operator (`onepassword-connect` 1Password SDK), Envoy Gateway (`envoy-internal` and `envoy-external`, scoped to `${SECRET_DOMAIN}`), Cloudflare Tunnel + ExternalDNS (DNSEndpoint CRD-only), `k8s-gateway`, Tailscale Operator, and `observability/prometheus-operator-crds`.

## Read-Only Checks

```sh
mise exec -- kubectl get nodes -o wide
mise exec -- kubectl get pods -A
mise exec -- flux get sources git -A
mise exec -- flux get ks -A
mise exec -- flux get hr -A
mise exec -- kubectl -n cert-manager get pods
mise exec -- kubectl -n external-secrets get pods
mise exec -- kubectl -n network get pods,httproute,gateway
mise exec -- kubectl -n tailscale get pods
```

## Output Shape

Return:

- Overall status: green, yellow, red, or blocked.
- First failing layer.
- Evidence: commands and key lines.
- Next action: matching skill, file, or operator-approved command.

Keep the triage read-only. Hand off fixes to the relevant manifest, Flux, Talos, or credential workflow.
