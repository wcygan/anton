# Cluster rebuildability tabletop

This runbook checks whether Anton's committed sources describe a dependency-ordered rebuild of the minimal baseline and highlights external inputs Git cannot prove. It is a source review, not a restoration test. A clean walkthrough cannot establish that a fresh Talos node, public OCI registry, age identity, 1Password account, Cloudflare account, or Tailscale tailnet will work at rebuild time.

The scope follows [ADR 0001](../../../../docs/docs/decisions/0001-cluster-reset-and-structured-rebuild.md) and [ADR 0046](../../../../docs/docs/decisions/0046-reset-to-minimal-cluster-baseline.md): rebuild deliberately from the minimal stateless platform baseline (3 Talos control-plane nodes, 0 PVCs, Cilium exclusive CNI, no persistent CSI storage, no private Harbor registry, and no in-cluster observability stack).

## Minimal baseline dependency order

Every stage must name its source owner, independent origin, required artifact, and read-only readiness proof:

1. **Talos bootstrap (`talos/`)** — `talos/talconfig.yaml`, `talos/talenv.yaml`, `talos/talsecret.sops.yaml`, and `talos/patches/` rendered via `mise exec -- task talos:generate-config` (`scripts/talos-genconfig.py`). External prerequisites: operator-held `age.key`, hardware/network access, and Tailscale auth for off-LAN access.
2. **Bootstrap CNI and core services (`bootstrap/helmfile.d/`)** — Cilium (exclusive CNI, `/etc/cni/net.d/05-cilium.conflist`), CoreDNS, Spegel, `bootstrap/sops-age.sops.yaml`, and Flux Operator / FluxInstance. External prerequisites: public OCI registries and GitHub deploy key.
3. **Flux GitOps and secrets (`flux-system`, `external-secrets`)** — `flux-system` synced from the `deploy` branch (Deploy Gate), SOPS decryption via `sops-age`, `cluster-secrets` postBuild substitution, External Secrets Operator, and `ClusterSecretStore` `onepassword-connect` (1Password SDK, vault `anton`). External prerequisites: valid 1Password service-account token and daily API quota.
4. **Platform networking and remote access (`cert-manager`, `network`, `tailscale`, `observability`)** — `cert-manager` ClusterIssuers and `${SECRET_DOMAIN}` wildcard cert, `prometheus-operator-crds`, `envoy-gateway` (`envoy-internal` and `envoy-external` scoped to `${SECRET_DOMAIN}`), `cloudflare-dns` (DNSEndpoint CRD-only), `cloudflare-tunnel` (HTTP/2 over TCP/7844, SOPS token), `k8s-gateway`, and Tailscale Operator (`kube-system/tailnet-rbac` + API proxy). External prerequisites: Cloudflare API/tunnel tokens, Let's Encrypt issuance, and Tailscale OAuth credentials.
5. **Companion private repository (`flux-system/auxiliary`)** — `ExternalSecret/auxiliary-git-auth` (read-only PAT from 1Password `auxiliary-git`), `GitRepository/auxiliary`, and `Kustomization/auxiliary-root`.

Because ADR 0046 retired Harbor, Longhorn, SeaweedFS, Multus, and `storage-vxlan`, there is no private-registry cold-start cycle and no persistent volume data to restore. All images pull from public registries (cached peer-to-peer by Spegel once running).

## Two-hour tabletop

Budget two hours with one operator and one note-taker. Keep the exercise in Git and a blank worksheet; do not reset hardware, alter cluster state, or copy credentials into output.

1. **0–15 minutes — agree on outcome.** Start from empty Kubernetes state and zero persistent volumes. Acceptance means the operator can name the independent owner, origin, and deterministic order for every stage above, or mark an external dependency unknown with a concrete verification plan.
2. **15–35 minutes — verify local sources offline.** Run `mise exec -- task talos:check-config` and `mise exec -- task contracts:fast` to confirm Talos generation, Flux contracts, ExternalSecret contracts, and SOPS files are valid in Git. Confirm no cluster mutation or Secret-value read occurred.
3. **35–75 minutes — walk stages 1–5.** For each stage, state the source owner, external origin, required artifact, and read-only check that proves readiness. Unknown external inputs stay explicitly unknown.
4. **75–105 minutes — challenge failure points.** Assume public OCI is rate-limited, `age.key` must be recovered from 1Password backup (`anton-homelab oct 26 2025`), 1Password quota is exhausted, or Cloudflare tunnel egress is blocked. Identify the first blocked stage and recovery path.
5. **105–120 minutes — close evidence gaps.** Assign owners for verifying external inputs (age backup, 1Password service-account token, GitHub deploy key, Cloudflare tokens, Tailscale OAuth) and note any prerequisites for a future isolated drill.

## Evidence and later drill

Retain the sanitized CLI output, repository revision, tabletop decisions, unresolved inputs, and owners. Never copy age keys, tokens, Secret values, or literal tailnet names (`<tailnet-name>.ts.net` only) into the record.

A real rebuild drill requires separate operator approval and a disposable target. Specify exact target, recovery sources, timeout, stop condition, cleanup, and rollback beforehand. Acceptance covers completed Talos bootstrap; exclusive Cilium CNI and CoreDNS readiness; Flux `deploy`-branch reconciliation; ESO delivery conditions without reading Secret values; Gateway `Programmed=True`, `cloudflare-tunnel` registration, and Tailscale API proxy readiness; and `flux-system/auxiliary` readiness.
