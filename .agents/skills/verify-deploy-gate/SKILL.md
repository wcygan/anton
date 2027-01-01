---
name: verify-deploy-gate
description: >-
  Verify Anton's Deploy Gate end to end: a main commit passes Contracts and
  Render, Promote fast-forwards `deploy`, and Flux applies only what `deploy`
  holds. Use for "did my push deploy?", "is the gate working?", after changing
  the gate workflow, `promote-deploy.py`, the pre-push hook, or the
  FluxInstance sync ref, and when `flux-system` is Ready but behind main.
---

# Verify the Deploy Gate

The outcome is a verdict for each journey you run (pass, wait, or fail) and a
JSON evidence record that shows why. The gate itself is described in
[the deploy guide](../../../docs/docs/guides/deploys.md) and
[ADR 0045](../../../docs/docs/decisions/0045-deploy-only-validated-commits.md).

## Before you start

Run everything from the repository root through `mise exec --`. You need:

- `gh` signed in with read access to `wcygan/anton`;
- the Anton kube context (see `anton-remote-access`) for `steady` and `follow`,
- the pinned flate binary and access to public chart registries, and
- the `origin` remote pointing at GitHub.

The helper `scripts/verify-deploy-gate.py` only reads Git, GitHub, and the
cluster, except that `hook` pushes to a throwaway local bare repository. It
never pushes `deploy`, reconciles Flux, or changes the cluster. Pushing a
commit to `main` for the `follow` journey is an ordinary repository change and
needs the usual authority. Break-glass pushes belong to the operator.

## Run the journeys

| Journey | Command | Proves |
|---|---|---|
| Network render | `render` | HEAD has both DNS transports, LAN load balancers with NodePort allocation disabled, both Envoy Gateways, the HTTPRoutes, wildcard Certificate and Flux webhook configuration. No cluster access is needed. |
| Settled state | `steady` | The gate, `deploy`, Flux and the live rollout agree on the revision at main. |
| Commit to cluster | `follow <sha>` | Compare the first observation with Promote, then verify the Kustomizations and live rollout for the observed revision. |
| Pre-push hook | `hook` | the hook passes a good commit, refuses one that fails `contracts:fast`, refuses `deploy` without break-glass, and accepts break-glass for a main commit |

```sh
mise exec -- python3 scripts/verify-deploy-gate.py steady --evidence .private/deploy-gate/$(date -u +%Y%m%dT%H%M%SZ)-steady.json
```

Use `mise exec -- task deploy:verify` for a snapshot or append `SHA=<commit>`
to follow a promotion without writing evidence. Start before promotion to
observe the transition. Both paths compare the public render at the applied
SHA with live Service ports, EndpointSlices, workload readiness and replica
placement. Flate uses the cluster root and the Kubernetes version pinned
in that commit. For both Envoy Gateways the checks match the generated
Service and Deployment to the current Gateway UID and verify the listeners,
HTTPRoute parent conditions and wildcard Certificate. They also verify the
GitHub Receiver and follow its Service to Ready notification controller Pods.
Neither journey sends synthetic traffic. The separate `task dns:smoke`
requires explicit approval for the two LAN queries described in the deploy guide.

Use the same evidence form for `follow <sha>` and `hook`. `follow` polls the cluster
every 5 s for up to 15 min; expect two to three minutes from push to verdict.
`hook` runs `contracts:fast` three times in a throwaway clone and takes a few
minutes. [references/journeys.md](references/journeys.md) lists every journey,
including the ones no command exercises, with the last recorded run.

## Read the verdict

The helper exits 0 for pass, 3 for wait (not settled yet), and 1 for fail. Each
line names the failing check:

| Check | Fail or wait means | Next step |
|---|---|---|
| `intent` | main's `flux-instance` HelmRelease names another ref | Restore `ref: "refs/heads/deploy"` with a commit on main |
| `instance`, `source` | Flux reads another branch, so commits skip the gate | Compare the FluxInstance with main's HelmRelease; use `debug-flux-reconciliation` |
| `promotion` held | the gate failed for main's head; `deploy` keeps the last passing commit | Fix forward on main; see "When the gate fails" in the deploy guide |
| `promotion` diverged | `deploy` has commits main lacks | Operator only: "Recover a diverged deploy branch" in the deploy guide |
| `fetch` wait | Flux has not fetched the newest `deploy` commit yet | Re-run after a minute; it is not a failure |
| `apply` | A Kustomization is still applying (wait) or failed (fail) | Use `debug-flux-reconciliation` for the named object. For `network/k8s-gateway`, check the live Service for TCP and UDP on 53 and the requested load balancer address. |
| `live` | A release or workload is settling, the revision changed during reads, or a live object differs from the render | Check the named release generation, Service port, Pod owner, EndpointSlice and node placement before suggesting a change |
| `follow` bypass | the cluster fetched the commit before Promote finished | Treat as an incident: Flux is not gated |

If `live` reports unexpected NodePorts, check for direct clients or router
forwarding rules before proposing removal. Disabling allocation leaves old
ports in place. A live patch requires explicit operator approval.

For a route failure, match Envoy's parent status to the named Gateway and
listener. Check `Accepted` and `ResolvedRefs` at the route's generation.
For TLS, compare the HTTPS listeners' Secret references with the Certificate
and check its Ready condition and validity dates. For the webhook, check the
Receiver generation, events, targets and the Service's Ready endpoints.
Keep the DNS zone and webhook path out of reports. A pass does not prove
external TLS or webhook delivery.

Never reconcile Flux to "fix" a commit that `deploy` does not hold yet; a
reconcile cannot fetch it. Read `mise exec -- task deploy:status` first.

## Keep evidence and clean up

Write evidence under `.private/deploy-gate/`, which Git ignores. A record holds
the verdict, every check or case, the gate run and job times for `follow`, the
checkout commit, and only the first label of the kube context. `steady` and
`follow` create nothing else. `hook` deletes its throwaway clone even when a
case fails; with `--keep` it prints the clone's path, and you delete it after
debugging.
