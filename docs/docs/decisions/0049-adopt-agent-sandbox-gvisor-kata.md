---
status: Accepted
date: 2026-12-31
deciders: ['@wcygan']
affects: compute
intent: concrete-need
supersedes: []
superseded-by: null
retrospective: false
slug: /decisions/0049-adopt-agent-sandbox-gvisor-kata
---

# 0049 — Adopt agent-sandbox with gVisor and Kata Containers

> Offload isolated, ephemeral coding-agent and script execution onto Anton's bare-metal nodes using Kubernetes SIGs `agent-sandbox`, gVisor, and Kata Containers with zero persistent storage.

## Status

`Accepted`

## Context

After resetting Anton to a minimal, stateless baseline ([ADR 0046](0046-reset-to-minimal-cluster-baseline.md)), the three Minisforum MS-01 control-plane nodes (`i9-13900H`) sit mostly idle with 60 logical threads and ~258 GiB of free RAM. Meanwhile, running untrusted coding-agent shells, builds, and scripts locally on an operator workstation burns laptop CPU/thermals without kernel-level isolation. Offloading ephemeral execution onto Anton solves a concrete present-day workflow need while providing hands-on experience with gVisor, Kata Containers (Cloud Hypervisor), and the Kubernetes SIGs `agent-sandbox` API. Under `cluster-intake`, combined concrete-need and learning intent is evaluated strictly against the concrete-need rubric (`intent: concrete-need`); the learning angle is a bonus, not a softener.

Live hardware and platform inspection confirmed Anton is already aligned for sandboxed runtimes with zero Tier-0 rework:

- **Hardware virtualization:** `k8s-2` and `k8s-3` have Intel VT-x (`vmx`) enabled and `/dev/kvm` present. `k8s-1` currently has VT-x disabled in BIOS (`/dev/kvm` absent), so it runs gVisor (`runsc` systrap) immediately and joins KVM/Kata scheduling once VT-x is enabled in BIOS and its node label flips.
- **Platform prerequisites:** Cilium (`1.20.6`) already sets `socketLB.hostNamespaceOnly: true`, `talos/patches/global/machine-sysctls.yaml` already sets `user.max_user_namespaces: "11255"`, and `datreeio/CRDs-catalog` already covers all four `v1beta1` CRDs (`Sandbox`, `SandboxTemplate`, `SandboxWarmPool`, `SandboxClaim`).
- **Removal history:** Zero conflict with prior retirements in ADRs `0001`–`0048`, and zero PVCs preserves [ADR 0046](0046-reset-to-minimal-cluster-baseline.md)'s stateless storage posture.

### Intake summary

Evaluated `kubernetes-sigs/agent-sandbox` (`v1.0.15`, `Apache-2.0`, >5,000 GitHub stars, weekly/bi-weekly `v1.0.x` releases) plus Talos official `gvisor` and `kata-containers` extensions through `cluster-intake`:

| Gate / Criterion | Result | Evidence |
| --- | --- | --- |
| 1. License & exit cost | Pass | `Apache-2.0`; stateless (0 PVCs); uninstall is `flux suspend` + namespace, `RuntimeClass`, and CRD deletion. |
| 2. Blast radius | Pass | Confined to `agent-sandbox-system` and `sandboxes`; zero cluster-wide mutating webhooks or Tier-0 changes. |
| 3. Reversibility | Pass | Removable in under 30 minutes with no data migration; unused Talos extensions remain dormant until the next schematic roll. |
| 4. Integration fit | Pass | Reuses Tailscale Ingress ([ADR 0012](0012-tailscale-for-internal-remote-workload-access.md)), Cilium network policies, Kubernetes `TokenReview`, and Prometheus `/metrics`. |
| 5. Secrets model | Pass | No hardcoded credentials or parallel secret store; callers authenticate with short-lived Kubernetes ServiceAccount tokens. |
| 6. Tested restore runbook | N/A (Pass) | Stateless controller, router, and RAM `emptyDir` workspaces (0 PVCs). |
| 7. Honest intent | Pass | Addresses a concrete present-day workstation offload and kernel-isolation need; learning is a bonus. |
| Soft score / Tiebreaker | **24 / 34** (+8) | Liveness 6/6, Maintenance 6/6, Footprint 2/4, Docs 2/4, Storage 4/4, Community 2/2, Observability 2/2; Do-nothing 16/34 (delta +8 ≥ 4). |
| Known-bad patterns | None | Zero backing database, zero Tier-0 duplication, and zero speculative multi-tenancy stack. |

## Decision

We adopt `kubernetes-sigs/agent-sandbox` (`v1.0.15`) backed by both gVisor and Kata Containers on Talos `v1.15.0`, handed off to `add-flux-app` for GitOps scaffolding and documented in the [agent sandboxes guide](../guides/agent-sandbox.md):

- **Talos OS layer:** Add `siderolabs/gvisor` (`20261207.1`, `[core]`) and `siderolabs/kata-containers` (`4.4.0`, `[extra]`) alongside `siderolabs/intel-ucode` and `siderolabs/tailscale` in `talos/schematic.yaml` (Image Factory schematic `c8a4fdf783916e68f3e106690471be40bb9e16bbc49fbf065ac46569020c710f`). Declare `anton.wcygan.io/kvm` node labels via per-node `v1alpha1` `KubeNodeConfig` patches under `talos/patches/{k8s-1,k8s-2,k8s-3}/node-labels.yaml` (`"true"` on `k8s-2` and `k8s-3`; `"false"` on `k8s-1` until BIOS VT-x is enabled).
- **Control plane (`agent-sandbox-system`):** Deploy the `agent-sandbox` controller (`v1.0.15`, `--extensions`, chart-managed cluster-scoped RBAC to avoid upgrade RBAC drift), `sandbox-router` (`v1.0.15`, 2 replicas with PDB/topology spread, `TokenReview` authentication with `--authz-tokenreview-require-token=true` — never `allow-all` — chart `NetworkPolicy` tightened to the `tailscale` namespace, and private Tailscale Ingress at `sandbox-router.<tailnet-name>.ts.net`), and four `RuntimeClass`es (`gvisor`, `gvisor-kvm`, `kata`, `kata-qemu`), pinning KVM/Kata classes to `anton.wcygan.io/kvm: "true"`.
- **Isolated workloads (`sandboxes`):** Enforce `restricted` Pod Security Admission on both namespaces and a strict `CiliumNetworkPolicy` (`sandbox-isolation`: ingress only from `sandbox-router` on TCP `8888`, blocking sandbox-to-sandbox lateral movement; egress restricted to CoreDNS and public HTTP/HTTPS while blocking private RFC 1918 LAN ranges, Tailscale CGNAT space, link-local, loopback, host/node endpoints, and `kube-apiserver`). Provision a least-privilege `sandbox-caller` `ServiceAccount`, and declare zero-PVC RAM `emptyDir` (`/workspace` `4Gi`, `/tmp` `512Mi`) `SandboxTemplate`s (`coding-gvisor`, `coding-kata`) running `registry.k8s.io/agent-sandbox/python-runtime-sandbox:v1.0.15` with `networkPolicyManagement: Unmanaged` (so the controller's default additive `NetworkPolicy` does not widen egress) alongside starter `SandboxWarmPool`s (`coding-gvisor-pool` ×2, `coding-kata-pool` ×1), ordered behind controller and `RuntimeClass` readiness per [ADR 0027](0027-platform-dependson-rule.md).

## Alternatives considered

- **Do nothing (run locally on workstation):** Zero cluster overhead, but leaves 60 threads and ~258 GiB RAM idle while running untrusted agent/build code directly on the operator's Mac without kernel-level containment.
- **Plain `runc` Kubernetes Pods or Jobs:** Avoids Talos system extensions, but shares the host kernel with control-plane nodes holding etcd and cluster credentials.
- **Single sandbox runtime only (gVisor only or Kata only):** gVisor-only sacrifices full Linux kernel/VM fidelity for native toolchains; Kata-only cannot schedule on `k8s-1` before BIOS VT-x is enabled and adds higher fixed VM memory overhead per pod. Including both extensions in one Talos schematic lets each template pick the right isolation tier.
- **Hosted sandbox SaaS or standalone Firecracker VMs outside Kubernetes:** Adds recurring third-party cost/egress or a parallel non-GitOps orchestration plane beside Anton.

## Consequences

### Accepted costs

- **Renovate-PR tax:** Adds upstream `kubernetes-sigs/agent-sandbox` version bumps (controller, router, and sandbox runtime image) plus two extra Talos system extensions (`siderolabs/gvisor`, `siderolabs/kata-containers`) to carry through Talos upgrades.
- **Warm-pool resource reservation:** Idle warm pools hold baseline RAM and CPU (`coding-gvisor-pool` ×2, `coding-kata-pool` ×1, plus Kata VM fixed overhead on `k8s-2` and `k8s-3`), comfortably bounded by Anton's ~258 GiB free RAM.
- **Asymmetric KVM scheduling:** Until `k8s-1` has Intel VT-x enabled in BIOS, `kata`, `kata-qemu`, and `gvisor-kvm` schedule only on `k8s-2` and `k8s-3`; `gvisor` (`runsc`) schedules across all three nodes.
- **Ephemeral workspaces:** `/workspace` is backed by RAM `emptyDir` with zero PVCs; artifacts worth keeping must be pushed or downloaded before the `SandboxClaim` is deleted.
- **Exit path:** Removal takes under 30 minutes with zero data migration — suspend the Flux Kustomizations, remove `kubernetes/apps/{sandboxes,agent-sandbox-system}/` in Git, delete any remaining namespaces/CRDs/`RuntimeClass`es (`flux suspend ks -n sandboxes sandbox-pools && flux suspend ks -n agent-sandbox-system sandbox-router agent-sandbox runtime-classes && kubectl delete ns sandboxes agent-sandbox-system && kubectl delete runtimeclass gvisor gvisor-kvm kata kata-qemu && kubectl delete crd sandboxes.agents.x-k8s.io sandboxclaims.extensions.agents.x-k8s.io sandboxtemplates.extensions.agents.x-k8s.io sandboxwarmpools.extensions.agents.x-k8s.io`), and drop the extensions from `talos/schematic.yaml` on the next Talos maintenance roll.

## Follow-ups

- [ ] Verify end-to-end `gvisor` and `kata` `SandboxClaim` execution, `TokenReview` auth rejection on missing tokens, and Cilium egress blocks after Deploy Gate promotion.
- [ ] Enable Intel VT-x (`vmx`) in `k8s-1` BIOS during a physical maintenance window, flip `anton.wcygan.io/kvm` to `"true"` in `talos/patches/k8s-1/node-labels.yaml`, and re-apply `k8s-1` Talos machine config.
- [ ] Re-evaluate `sandbox-router`'s `scoped-token` per-sandbox authorization mode once client workflows require per-claim token scoping beyond `TokenReview`.
