# kubernetes/apps/

Goal: Maintain Flux-managed applications using Anton's 3-file pattern.

Success means:
- Each app has a namespace entry, a Flux `ks.yaml`, and an `app/kustomization.yaml`.
- `ks.yaml` points at `./kubernetes/apps/<namespace>/<app>/app` via `sourceRef: {kind: ExternalArtifact, name: <app>}` (generated per app by `kubernetes/apps/flux-system/artifactgenerator.yaml`) and uses `postBuild.substituteFrom` with `cluster-secrets` when substitutions are needed.
- Helm apps use `helmrelease.yaml` with inline `chart.kind: OCIRepository` when upstream publishes OCI charts, or `helmrelease.yaml` plus `helmrepository.yaml` when OCI is unavailable.
- Raw upstream manifests use an explicit `GitRepository` or vendored raw file pattern that matches existing siblings.

Stop when: the app shape matches an existing sibling, validation passes, and live reconciliation is left to Flux or explicit operator action.

## Read Order

For an unfamiliar app, read:

1. `<namespace>/<app>/ks.yaml`
2. `<namespace>/<app>/app/kustomization.yaml`
3. `<namespace>/<app>/app/helmrelease.yaml` or raw manifests
4. The namespace-specific `AGENTS.md` when present

Use `kubernetes/apps/kube-system/reloader/` as the simple Helm exemplar. Use existing apps in the same namespace before inventing a new shape.

## Secret Policy

Use External Secrets Operator for new application secrets. It reads vault `anton` through the 1Password SDK provider.

The `onepassword-connect` store name is legacy. Anton does not deploy a 1Password Connect server.

Set the required refresh class and policy. Use `stable` with `24h`, or `development` with `OnChange`.

Register each approved item, field, target key, and class in `scripts/data/external-secret-contract.json`.

Run `mise exec -- task contracts:validate` after each ExternalSecret change.

Use SOPS for bootstrap or infrastructure secrets that must exist before ESO is ready. Verify every `*.sops.*` file with `sops filestatus <file>` before commit.

## Exposure Policy

Attach HTTPRoutes to `envoy-internal` for LAN/internal access and `envoy-external` only for Cloudflare-fronted public access. Every public hostname requires an explicit tunnel-CNAME `DNSEndpoint`; the Cloudflare DNS controller uses only its CRD source. HTTPRoute status addresses are private gateway IPs and must not be published as proxied A records.

## Validation

Prefer local structural checks before cluster actions:

```sh
mise exec -- task contracts:validate
mise exec -- find . -name '*.sops.*' -not -name '.sops.yaml' -not -path './.private/*' -exec sops filestatus {} \;
mise exec -- yq . kubernetes/apps/<namespace>/<app>/ks.yaml
mise exec -- flux get ks -A
mise exec -- flux get hr -A
```

The contract gate enforces the 3-file shape, namespace registration, and ADR
0027 consumer/provider dependency rules across the current tree.
