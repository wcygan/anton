# Layer 4 — Flux

Flux is GitOps. If any controller in `flux-system` is down, the reconciliation engine is blind. If the root Kustomization `flux-system/flux-system` is stuck, nothing downstream will update.

## Controllers

Anton runs `flux-operator` plus the four standard Flux controllers (Flux Image Automation controllers were retired under ADR 0046):

```sh
mise exec -- flux check
mise exec -- kubectl -n flux-system get pods
```

Expected pods (all `Running`, `1/1`, zero recent restarts):
- `flux-operator` — manages the `FluxInstance` lifecycle
- `source-controller` — pulls Git/OCI/Helm artifacts
- `kustomize-controller` — applies Kustomizations (this is where SOPS decryption happens)
- `helm-controller` — reconciles HelmReleases
- `notification-controller` — webhook + alerts

**If `flux check` fails**: read the stderr carefully. A CRD version skew surfaces here.

## Root Kustomizations and Deploy Gate

```sh
mise exec -- flux -n flux-system get ks flux-system auxiliary-root
mise exec -- task deploy:status
```

- `flux-system/flux-system` tracks the `deploy` branch (fast-forwarded by the Deploy Gate from passing `main` commits) and defines all public Anton Kustomizations. If it is `Ready=False`, the tree is frozen. If it is `Ready=True` but behind `main`, check `mise exec -- task deploy:status` (see `verify-deploy-gate`).
- `flux-system/auxiliary-root` syncs the companion private repository via `GitRepository/auxiliary` (authenticated by `ExternalSecret/auxiliary-git-auth` with a read-only PAT).

## Sources

```sh
mise exec -- flux get sources git -A
mise exec -- flux get sources oci -A
mise exec -- flux get sources helm -A
```

**Healthy**: all sources `Ready=True`, recent revisions, no error suffix in the status column.

**Common failures**:
- `flux-system` git source `Ready=False` with `authentication required` — deploy key expired or revoked. Hand off to `rotate-credential`.
- `auxiliary` git source `Ready=False` with `authentication required` — read-only PAT in 1Password (`auxiliary-git`) or `ExternalSecret/auxiliary-git-auth` failed; check Layer 5 ESO status.
- `oci` source `Ready=False` with `manifest unknown` — the referenced tag was deleted upstream; the HelmRelease is pinning a missing version
- `helm` source slow but not failing — upstream repository is rate-limiting; usually self-heals

## Finding stuck reconciliations (fast)

```sh
# Everything that is not Ready
mise exec -- flux get ks -A --status-selector ready=false
mise exec -- flux get hr -A --status-selector ready=false
```

For each row returned, walk the dependency chain upward:

```sh
mise exec -- flux -n <namespace> describe ks <name>
mise exec -- flux -n <namespace> describe hr <name>
```

## SOPS decryption errors (the silent killer)

kustomize-controller reports a failed decryption as a Kustomization status condition. It looks like:

```
Status: False
Reason: BuildFailed
Message: failed to decrypt secrets.sops.yaml: ... failed to create sops data key ...
```

**Root causes**:
1. The `age.key` in `flux-system/sops-age` Secret doesn't match the age recipient in `.sops.yaml`
2. The SOPS file was committed unencrypted
3. `age.key` was rotated but not propagated — hand off to `rotate-credential`

**Verify the Flux-side Secret exists**:

```sh
mise exec -- kubectl -n flux-system describe secret sops-age
```

`kubectl describe secret` prints key names and byte counts without exposing the private key. If the Secret exists but decryption still fails, hand off to credential rotation or operator-approved key inspection outside agent.

## postBuild substitution errors

Every app Kustomization in this repo uses `postBuild.substituteFrom: cluster-secrets`. If that Secret is missing or out of sync, the Kustomization fails with:

```
variable substitution failed: cluster-secrets not found
```

```sh
# Verify the Secret exists and has keys without printing values
mise exec -- kubectl -n flux-system describe secret cluster-secrets
```

If `cluster-secrets` is missing entirely, something deleted it. It is defined in `kubernetes/components/sops/cluster-secrets.sops.yaml` and provided to every namespace that includes `components: [../../components/sops]`.

## When to hand off

A Flux-layer fix usually requires force-reconcile in a specific order (source → ks → hr). Stop here and call `debug-flux-reconciliation` — it owns the mutation path.
