---
title: Deploying changes
sidebar_position: 2
---

# Deploying changes

The deploy gate validates every commit on `main` and fast-forwards the `deploy` branch to the commits that pass. Flux reconciles `deploy`, so only those commits reach the cluster. You still commit to `main` the same way. [ADR 0045](../decisions/0045-deploy-only-validated-commits.md) records why.

```mermaid
flowchart TB
  Writers["Pushes, merges, Renovate"]:::processing -->|commit| Main[("main")]:::storage
  Main -->|every commit| Gate["Deploy Gate"]:::control
  Gate -->|passes: fast-forward| Deploy[("deploy")]:::storage
  Main -.->|break glass| Deploy
  Deploy -->|source revision| Flux["Flux"]:::control
```

## How a commit reaches the cluster

1. A commit lands on `main`: a direct push, a merged pull request, or a Renovate automerge.
2. The Deploy Gate workflow runs two checks. **Contracts** runs `mise exec -- task contracts:validate`, including both bootstrap Helmfile stages. **Render** uses Flate to build the Flux Kustomizations and template the HelmReleases. It checks the DNS ports, Envoy Gateways, HTTPRoutes, wildcard certificate and Flux webhook configuration.
3. When both pass, **Promote** fast-forwards `deploy` to that commit. A newer commit that passes first carries older ones with it, and `deploy` never moves backward.
4. GitHub's push webhook makes Flux fetch `deploy` immediately. Without it, Flux polls every minute.
5. When Flux reconciles `network/k8s-gateway`, it checks the HelmRelease, Deployment and Service. The Kustomization waits until the Service exposes both DNS transports on port 53 and has its requested load balancer address. If either transport disappears, Flux reports the health check failure after the reconciliation timeout.

Expect two to three minutes from push to Flux applying the commit. Pull requests run Contracts and Render too, but only `main` promotes.

## Before you push

Install the pre-push hook once per clone. One installation covers every worktree:

```sh
mise exec -- task hooks:install
```

On each push, the hook checks out every pushed commit into a throwaway worktree and runs `mise exec -- task contracts:fast`, the static validators, in a few seconds. Uncommitted files cannot change the result. A failure stops the push before the commit becomes public history. `git push --no-verify` skips the hook; the gate still runs the full suite.

Run the full suite on its own and read its exit status. Piped into `tail` or `head`, it reports the pipe's status instead of the suite's:

```sh
mise exec -- task contracts:validate
```

Run `mise exec -- task flate:test` to test the working tree. Flate starts at
`kubernetes/flux/cluster`, the path configured on the FluxInstance. Flate and
kubeconform both read `kubernetesVersion` from `talos/talenv.yaml`. The pull
request diff uses the proposed version for both sides of the comparison.

Run `mise exec -- python3 scripts/verify-deploy-gate.py render` to check the
committed network configuration at `HEAD` without cluster access. Both DNS
Services must expose UDP and TCP on port 53 with matching container ports.
The LAN load balancers must disable NodePort allocation. The check also
follows the Envoy listener and certificate references, the HTTPS redirect
and the GitHub webhook route. The FluxInstance must enable the notification
controller that serves the webhook.

To check a bootstrap chart change on its own, run `mise exec -- task bootstrap:render`.
Helmfile reads the chart URL, version and values from each Flux HelmRelease.
The fast check compares the resolved plan and startup order offline. The render
fetches the charts and checks for the required CRDs and workloads without
decrypting secrets or contacting the cluster.

## Check whether a commit is live

```sh
mise exec -- task deploy:status
```

It prints the tips of `main` and `deploy`, how far `deploy` is behind, the latest gate run on `main`, and the revision Flux last fetched.

| You see | Meaning |
| --- | --- |
| `deploy` behind `main`, gate in progress | Normal; promotion follows within minutes |
| `deploy` behind `main`, gate failed | Promotion stopped at the last passing commit; fix forward |
| `DIVERGED` | `deploy` has commits that are not on `main`; see [Recover a diverged deploy branch](#recover-a-diverged-deploy-branch) |
| Cluster revision at neither tip | Flux has not fetched yet; follow the [Flux guide](flux.md) if it stays that way |

## Verify the live rollout

Run the following checks from an Anton checkout with cluster access and an authenticated GitHub CLI. The hosted runner has no kubeconfig. After promotion, its job summary includes the command for that commit.

```sh
mise exec -- task deploy:verify
mise exec -- task deploy:verify SHA=<commit>
```

The first command checks the current state. The second follows a commit for up to 15 minutes, including a later promoted commit that contains it. Start it before promotion to observe the transition. A later start only establishes when you first saw the revision.

After Flux applies the revision, both commands render that exact Git commit in a temporary directory with its own Kubernetes version and dummy substitutions. They check the public repository's rendered Services, Deployments and DaemonSets. Each Service port must reach the expected Ready Pods through EndpointSlices. The checks also compare replica counts, rollout generations and placement where the manifest requires hostname spread. A missing TCP port fails even when Helm reports Ready.

Envoy Gateway creates the proxy Services and Deployments after Flux applies the manifests. The verifier checks that each pair belongs to the current Gateway UID, that both listeners are programmed and that the assigned IP, ports and Ready backends match the promoted configuration.

The verifier reads the live DNS zone from the k8s-gateway ConfigMap and checks three parts of the request path.

- **Routes.** Envoy must report `Accepted` and `ResolvedRefs` for the current generation of each HTTPRoute on each intended listener. The HTTP listeners on both Gateways must redirect to HTTPS. The external HTTPS listener must route the GitHub webhook to `flux-system/webhook-receiver` on TCP port 80.
- **TLS.** Both HTTPS listeners must reference the Secret named by the wildcard Certificate. The Certificate must cover the zone and its wildcard, report `Ready` and be within its validity period.
- **Flux webhook.** The Service must point to Ready notification controller Pods. The GitHub Receiver must report `Ready`, have a webhook path and accept push events for both the Flux GitRepository and Kustomization.

These checks read Kubernetes objects without reading Secret data or sending test traffic. They do not establish that a client completed a TLS handshake or GitHub delivered a webhook. Resources from the private auxiliary repository remain outside the check.

An **unexpected NodePort** means a Service still has a port on each node even though the render disables automatic allocation and requests no such port. [Kubernetes retains existing allocations](https://kubernetes.io/docs/concepts/services-networking/service/#disabling-load-balancer-nodeport-allocation). Check direct clients and router forwarding rules before removing a port. Verification only reads the cluster.

For structured evidence, run `mise exec -- python3 scripts/verify-deploy-gate.py steady --evidence .private/deploy-gate/steady.json` or replace `steady` with `follow <commit>`. The Python helper exits 0 on success, 3 while the rollout is settling and 1 on failure. Investigate a mismatch at the named resource before considering a reconcile.

## Test LAN DNS

With operator approval, run `mise exec -- task dns:smoke` from a machine with `dig` and LAN access. It sends one A query over UDP and one over TCP directly to the k8s-gateway load balancer. UDP fallback to TCP is disabled. Each query has a two-second timeout.

The test uses the existing `envoy-internal` Service in `network` and the zone from the k8s-gateway ConfigMap. It checks the live load balancer addresses against the checkout's manifests and requires each answer to contain only the intended internal gateway IP. The hostname stays out of command arguments and output. The Deploy Gate verifier never sends these queries.

## When the gate fails

1. Open the failed run from `mise exec -- task deploy:status` and read the first failing check.
2. Fix it with a new commit on `main`. Once that commit passes, `deploy` moves forward past everything in between.
3. If the failure was a flake, re-run the failed jobs from the run page, or validate the current tip of `main` again:

   ```sh
   mise exec -- gh workflow run deploy-gate.yaml --ref main
   ```

Do not force a Flux reconcile for a commit the gate has not promoted. Flux is not behind; the commit is not deployable yet.

GitHub notifies whoever pushed a failing commit. Renovate's automerged commits notify nobody, so their failures show up only in `mise exec -- task deploy:status` or in the next person's failed run.

## Renovate

Renovate opens pull requests that run Contracts, Render, and Flux Local under the `main-ci-gate` ruleset. Automerged pull requests (GitHub Actions, mise tools, and selected low-risk patch updates after a 7-day release-age cooldown) merge via GitHub platform automerge only after required checks pass, and the gate then validates the merged commit on `main` and promotes it to `deploy`. Other dependency updates wait for manual review and merge.

## Break glass

Use this only when the gate itself is broken, such as during a GitHub Actions outage or when a CI dependency fails for reasons unrelated to the change, and a commit must reach the cluster now.

1. Push the commit to `main` first. `deploy` must always be an ancestor of `main`, or later promotions cannot fast-forward.
2. Fast-forward `deploy` to it:

   ```sh
   ANTON_BREAK_GLASS=1 git push origin <commit>:refs/heads/deploy
   ```

   Without the variable the pre-push hook refuses, and it refuses commits that are not on `origin/main`. Add `--no-verify` only if the local checks themselves are broken.
3. Fix the gate. The next passing run continues from wherever you left `deploy`.

To roll back, revert on `main` and let the gate promote the revert. In an emergency, break-glass the revert commit the same way.

## Recover a diverged deploy branch

Promotion stops when `deploy` contains commits that `main` lacks, for example after a break-glass push of a commit that never reached `main`. Either merge `deploy` into `main` so that `main` contains it again, or, if those commits must not stay deployed, reset `deploy` to the newest good commit on `main`:

```sh
ANTON_BREAK_GLASS=1 git push --force-with-lease=deploy:<current-deploy-commit> origin <main-commit>:refs/heads/deploy
```

Flux then reconciles that commit and prunes whatever only the dropped commits created.

## One-time setup

Do these in the repository settings before the gate's first run on `main`:

1. Create a GitHub App owned by the operator's account with the repository permissions **Contents: Read and write** and **Workflows: Read and write**, and no webhook. Install it on this repository only.
2. Create an environment named `deploy` whose deployment branches allow only `main`. Add the App's client ID as the environment variable `DEPLOY_PROMOTER_CLIENT_ID` and a private key as the environment secret `DEPLOY_PROMOTER_PRIVATE_KEY`.
3. Optionally, add a ruleset on `deploy` that blocks deletion and force pushes, with the App and repository administrators as bypass actors.

Create the environment before the workflow first runs on `main`; GitHub creates a missing environment on first use, without the branch restriction. Until the App is configured, Promote fails and `deploy` does not move. To rotate the key, generate a new one, replace the secret, then delete the old key.

## Change the branch Flux tracks

The `sync.ref` of the FluxInstance in `kubernetes/apps/flux-system/flux-instance/app/helmrelease.yaml` names the branch. A commit that moves it from `main` to `deploy` must reach both branches in a single push. If it reached only `main`, Flux would apply it, start tracking `deploy`, find the old setting there, and switch back until the gate promoted the commit:

```sh
git fetch origin
git merge-base --is-ancestor origin/main <switch-commit>
ANTON_BREAK_GLASS=1 git push --atomic origin <switch-commit>:refs/heads/main <switch-commit>:refs/heads/deploy
```

Moving back to `main` needs no special push: commit the change to `main`, the gate promotes it, and Flux follows. Either way, confirm that the `flux-system` GitRepository reports the intended branch at that commit.
