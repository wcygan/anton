---
name: upgrade-talos-or-k8s
description: Rolling upgrade for Anton's Talos OS or Kubernetes. Use to upgrade talos, bump kubernetes version, edit talenv, run a rolling upgrade across nodes, or change the talos version. High-stakes — one node at a time, etcd quorum gated.
---

# Upgrade Talos or Kubernetes

High-stakes checklist task skill. Two version pins drive everything: `talosVersion` and `kubernetesVersion` in `talos/talenv.yaml`. Bump the pin first, then run the corresponding rolling upgrade. Never parallelize. Never skip the [node gate](#node-gate): it must pass before cordon, before uncordon, and after uncordon.

> **DESTRUCTIVE if mishandled.** Losing etcd quorum during a control-plane rolling upgrade can wedge the cluster. Stop and ask the user before deviating from the workflow below.

## Pre-flight (run BEFORE bumping any pin)

1. **Confirm the cluster is healthy with the pre gate** for the first node. It must exit 0. It runs all 11 checks: target identity, node readiness, Talos/Kubernetes versions, etcd quorum (a 3-node cluster tolerates exactly one missing member), Talos services, control plane, exclusive Cilium CNI config and daemon, pods, Flux, and PodDisruptionBudgets:
   ```sh
   mise exec -- task -x talos:node-gate NODE=k8s-1 PHASE=pre
   ```
   If it fails, fix that first or abort the upgrade.
2. **Take and verify an etcd snapshot at the approved recovery location.**
   `talosctl etcd snapshot` writes on the machine running the client: invoking it
   on the Mac transfers the database to the Mac. Follow the recovery-location rule
   below before selecting that execution host or destination. A cluster-only
   checkpoint needs an explicitly approved in-cluster client and target;
   missing that capability does not authorize a Mac export. Record the cluster
   identity, capture time, revision, nonzero size, and checksum. Preserve an existing
   verified pre-upgrade snapshot when continuing the same rollout; state its age
   and any unmet freshness requirement instead of silently taking another export.
3. **Read the upstream release notes** for the new Talos and Kubernetes versions. Breaking changes (CRD removals, feature gates, kubelet flags) MUST be triaged before the bump.
4. **Confirm kubeconfig + talosconfig point at the right cluster.** The gate pins the Tailscale operator context and checks that `talconfig.yaml`, Kubernetes, and Talos agree on every node. The mutating commands below have no such guard, so confirm the context before each one.

## Recovery location and transfer authority

Keep maintenance recovery checkpoints and verification near the data by default.
Do not initiate backups or large exports to the operator's Mac or another external
destination as an automatic upgrade preflight. A transfer requires a separate,
explicit user request naming the destination and scope; an upgrade request alone
does not authorize it. Preserve existing backups and partial files unless their
removal is separately requested.

In-cluster checkpoints share the cluster's failure domain. Do not describe them
as independent disaster-recovery backups or claim that they satisfy an
independent-backup freshness contract. If the operator explicitly selects
cluster-only recovery for a maintenance window, record that choice and the
remaining disaster-recovery gap. Keep identity, quorum, and node-gate checks
active; a location preference does not authorize skipping gates.

## Node gate

`mise exec -- task -x talos:node-gate NODE=<node> PHASE=<phase>` runs `scripts/node-gate.py`,
a read-only 11-check gate for one node. It runs only `kubectl get`, `talosctl get/ls/read`,
and `talosctl etcd members/status`, and prints PASS or FAIL per check. Exit 0
means every check passed. Exit 1 means a check failed. Exit 2 means the gate could
not start (arguments, context, talosconfig, or Tailscale targets) or could not
write its report. `-x` passes these codes through; without it `task` reports any
failure as 201. Any non-zero exit stops the window. Read the exit status itself:
piping the gate through `tail` hides it.

| Phase | Run when | Must pass before | Checks |
| --- | --- | --- | --- |
| `pre` | the node is schedulable and untouched | cordon | 8 node + 3 cluster (11 total) |
| `return` | the node is back from its reboot, still cordoned | uncordon | 8 node |
| `post` | the node is uncordoned | the next node | 8 node + 3 cluster (11 total) |

Node checks (8):
- `identity`: the `talconfig.yaml` address, Kubernetes InternalIP, and Talos
  nodename agree, with Talos reached through a peer's Tailscale endpoint.
- `nodes`: all three are Ready. Only `return` allows a cordon, and only on the
  target.
- `versions`: before cordon, at most one pin is pending, by one patch or minor
  step. After the reboot, Talos and the kubelet match `talenv.yaml`.
- `etcd`: exactly three voting members, each healthy, with one agreed leader
  and no errors.
- `talos-services`: Talos machine services and machine status are healthy.
- `control-plane`: static control-plane pods on the node are Ready at the
  expected Kubernetes version.
- `cni-config`: `/etc/cni/net.d` holds `05-cilium.conflist` (`cilium-cni`) with
  no stray CNI configs under exclusive Cilium CNI.
- `cni-daemons`: `kube-system/cilium` is Ready on the node.

Cluster checks (3):
- `pods`: every pod is Ready or Succeeded. Pods under two minutes old are left
  to settle, and Failed tombstones are reported without blocking.
- `flux`: every object is Ready at its current generation and none is
  suspended.
- `disruption-budgets`: no budget may be below its healthy minimum. Before
  cordon, every budget covering a pod on the node must allow a disruption.

`WAIT=<seconds>` reruns failing checks every 20 seconds until one full pass, or
until the time runs out. Each run writes a JSON report under `.private/node-gate/`.
Reports can name private workloads, so keep them out of public PRs and docs; quote
the PASS/FAIL lines instead.

## Workflow A — Talos OS rolling upgrade

For bumping `talosVersion` (the OS image baked into each node).

1. **Bump the pin** in `talos/talenv.yaml`:
   ```yaml
   talosVersion: v1.X.Y    # new version
   ```
2. **Re-render and validate machine configs** (`scripts/talos-genconfig.py`) so the new version threads through `talos/talconfig.yaml`:
   ```sh
   mise exec -- task talos:generate-config
   mise exec -- task talos:check-config
   ```
3. **Roll one node at a time**, control planes first. The rule is **strictly serial** for control planes — you CANNOT lose quorum. For each node, every step needs the previous one to succeed:
   ```sh
   # a. Pre gate (11 checks).
   mise exec -- task -x talos:node-gate NODE=<node> PHASE=pre

   # b. Capture identity UIDs, cordon, then drain through the Kubernetes API proxy.
   NODE='<node>'
   CONTEXT="$(mise exec -- kubectl config current-context)"
   case "$CONTEXT" in
     tailscale-operator.*.ts.net) ;;
     *) printf 'Expected the active Tailscale operator proxy context\n' >&2; exit 1 ;;
   esac
   CLUSTER_UID="$(mise exec -- kubectl --context "$CONTEXT" get namespace kube-system -o jsonpath='{.metadata.uid}')"
   NODE_UID="$(mise exec -- kubectl --context "$CONTEXT" get node "$NODE" -o jsonpath='{.metadata.uid}')"
   OPERATOR_UID="$(mise exec -- kubectl --context "$CONTEXT" get deployment operator -n tailscale -o jsonpath='{.metadata.uid}')"
   mise exec -- kubectl --context "$CONTEXT" cordon "$NODE"
   mise exec -- task drain:node NODE="$NODE" CONTEXT="$CONTEXT" \
     CLUSTER_UID="$CLUSTER_UID" NODE_UID="$NODE_UID" OPERATOR_UID="$OPERATOR_UID" TIMEOUT=600

   # c. Upgrade that node only. The drain is done, so skip the client's own.
   mise exec -- talosctl --talosconfig ./talos/clusterconfig/talosconfig \
     -e <peer Tailscale IP> -n <node LAN IP> \
     upgrade --image <node talosImageURL>:<talosVersion> --drain=false --timeout 15m

   # d. Return gate (8 node checks). The node is back and still cordoned.
   mise exec -- task -x talos:node-gate NODE="$NODE" PHASE=return WAIT=900

   # e. Uncordon, then run the post gate (11 checks). Only then start the next node.
   mise exec -- kubectl --context "$CONTEXT" uncordon "$NODE"
   mise exec -- task -x talos:node-gate NODE="$NODE" PHASE=post WAIT=1200
   ```
   `mise exec -- task drain:node` moves the in-cluster Tailscale API proxy off the target node with a UID-preconditioned Eviction (if it is running there), waits for a Ready replacement elsewhere, and then drains the node while honoring PodDisruptionBudgets. The upgrade client's own drain uses the node's admin kubeconfig and LAN API endpoint, which off-LAN cannot reach. On-LAN, `mise exec -- task talos:upgrade-node IP=<ip>` also works for step c. Do not repeat an installer write to diagnose a failed drain.

   Keep the node cordoned until the `return` gate passes. Under exclusive Cilium CNI (`cni.exclusive: true`), `cni-config` confirms `/etc/cni/net.d` holds only `05-cilium.conflist` (`cilium-cni`) and `cni-daemons` confirms `kube-system/cilium` is Ready on the rebooted node before scheduling resumes.
4. **Workers** (if any) come last, also one at a time, through the same three gates.
5. **Commit** the `talos/talenv.yaml` bump (and any `talos/talconfig.yaml` updates) AFTER all nodes are upgraded and healthy. One commit per upgrade pair (`feat(talos): upgrade vA.B.C -> vX.Y.Z`).

If a gate fails, follow [Stop and roll back](#stop-and-roll-back). Do not move to the next node.

## Workflow B — Kubernetes version bump

For bumping `kubernetesVersion`. `mise exec -- task talos:upgrade-k8s` invokes `talosctl`
directly to perform the rolling upgrade across all nodes.

1. **Bump the pin** in `talos/talenv.yaml`:
   ```yaml
   kubernetesVersion: v1.X.Y
   ```
2. **Re-render and validate** so the new version reaches generated configs:
   ```sh
   mise exec -- task talos:generate-config
   mise exec -- task talos:check-config
   ```
   Then run the pre gate for every node. Each must exit 0 and report the Kubernetes step as pending:
   ```sh
   mise exec -- task -x talos:node-gate NODE=<node> PHASE=pre
   ```
3. **Run the rolling Kubernetes upgrade:**
   ```sh
   mise exec -- task talos:upgrade-k8s
   ```
   Under the hood: `talosctl --talosconfig <path> --nodes <first-cp> upgrade-k8s --to '<version>' --with-docs=false --with-examples=false`.
   `talosctl` checks compatibility and removed flags/APIs, then updates each
   control-plane component serially, waiting for its pod to recover before the
   next node. Kubelets follow, control planes before workers. A failed recovery
   gate stops the command; investigate the exact component before resuming.

   Off-LAN, this client fetches an admin kubeconfig from Talos rather than using
   the local Kubernetes proxy context. If its LAN endpoint is unreachable, use
   `--endpoint` with an approved reachable API path that preserves the cluster CA
   and certificate names. Never disable TLS verification. Run
   `upgrade-k8s --dry-run --pre-pull-images=false` with that path first.
4. **Verify after the run** with the post gate for every node. It runs all 11 checks, requiring the new kubelet and control-plane versions, healthy etcd quorum, exclusive Cilium CNI, Ready pods, green Flux, and healthy PDBs:
   ```sh
   mise exec -- task -x talos:node-gate NODE=<node> PHASE=post WAIT=900
   ```
5. **Commit** the `talos/talenv.yaml` bump.

**Skip a major Kubernetes version at your peril.** Talos and upstream Kubernetes only support N-1/N-2 skews. If you need to jump multiple versions, do them sequentially (`v1.X → v1.X+1 → v1.X+2`), running a full Workflow B between each.

## Stop and roll back

A failed gate stops the window. The failing check names what to fix; the node's
state decides what is safe. Fix one cause at a time and rerun the same gate.

| Gate | Failing check | Node state | Do |
| --- | --- | --- | --- |
| any | exit 2 | unchanged | Restore access (context, talosconfig, Tailscale targets). Never proceed without a gate result. |
| any | `etcd` | any | Stop all node work, and take no other node down. Restoring the snapshot is the last resort, with the user. |
| `pre` | any | schedulable, untouched | Do not cordon. Fix the cause or end the window; nothing to roll back. |
| `return` | `versions`, `talos-services`, `control-plane`, `nodes` after `WAIT` | cordoned, rebooted | Leave it cordoned. If the upgrade caused it, roll back this node only (below) and rerun the return gate. |
| `return` | `cni-config`, `cni-daemons` | cordoned | Do not uncordon. Confirm Cilium keeps `cni.exclusive: true`, `/etc/cni/net.d` holds only `05-cilium.conflist` (`cilium-cni`), and inspect `kube-system/cilium` logs on the node. |
| `post` | `pods`, `flux`, `disruption-budgets` after `WAIT` | uncordoned | Do not start the next node. Triage stuck Flux reconciliations with `debug-flux-reconciliation` and failing pods or PDBs with `anton-cluster-health`. |

Talos OS rollback (reverts the system disk to the previous image):
```sh
mise exec -- talosctl --talosconfig ./talos/clusterconfig/talosconfig -e <peer Tailscale IP> -n <node LAN IP> rollback
mise exec -- talosctl --talosconfig ./talos/clusterconfig/talosconfig -e <peer Tailscale IP> -n <node LAN IP> version    # confirm previous version
```
Run this on the affected node only, then rerun the return gate against the version it rolled back to:
```sh
mise exec -- task -x talos:node-gate NODE=<node> PHASE=return TALOS_VERSION=<previous version> WAIT=900
```
Then stop. Roll no other node until the user decides whether to retry the upgrade or revert the pin.

Kubernetes downgrade is **not** supported. If a Kubernetes upgrade fails halfway through, finish the roll forward (`mise exec -- task talos:upgrade-k8s` is idempotent), then triage the failing component. Restoring etcd from the snapshot is the last-resort recovery — coordinate with the user before doing it.

## Hard rules

- Never parallelize. One node at a time, always.
- Control planes BEFORE workers, always.
- Pre, return, and post node gates for every node, no exceptions. A non-zero exit is a stop.
- Never skip the verified pre-upgrade etcd recovery point. Follow the recovery-location rule; retaining an existing snapshot does not authorize another external export.
- Never bump both `talosVersion` and `kubernetesVersion` in the same change. Bump one, run that workflow to completion, commit, THEN do the other.
- Never run `mise exec -- task talos:reset` as part of an upgrade. If you need it, you have a different problem.

## Related skills

- Reaching nodes from off-LAN before/during the upgrade → `anton-remote-access`
- Replacing a node that fails to come back → `add-or-replace-node`
- Triaging Flux after the upgrade looks complete but apps are unhealthy → `debug-flux-reconciliation`
- Checking Kubernetes-layer health after uncordon → `anton-cluster-health`
