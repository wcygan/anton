---
title: Agent sandboxes
---

# Agent sandboxes

Anton runs `kubernetes-sigs/agent-sandbox` (`v1.0.15`) backed by gVisor and Kata Containers so coding agents, builds, and scripts can execute on bare-metal cluster compute with kernel-level isolation and zero persistent volumes ([ADR 0049](../decisions/0049-adopt-agent-sandbox-gvisor-kata.md)).

```mermaid
flowchart TB
  Caller["Operator / agent"]:::processing -->|SandboxClaim| K8sAPI["Kubernetes API"]:::control
  K8sAPI --> Controller["agent-sandbox controller"]:::control
  Caller -->|HTTPS + Bearer token| TSIngress["Tailscale Ingress"]:::flow
  TSIngress --> Router["sandbox-router (TokenReview)"]:::flow
  Router -->|TCP 8888| Sandbox["Sandbox pod (gVisor / Kata)"]:::processing
  Sandbox -->|DNS + public 80/443| Internet["Public internet"]:::flow
```

Control-plane claims go through the Kubernetes API (see [remote access](remote-access.md)). Data-plane HTTP traffic enters privately over Tailscale Ingress at `https://sandbox-router.<tailnet-name>.ts.net` and is proxied to the claimed sandbox pod on TCP `8888`.

## Runtimes and node scheduling

Talos `v1.15.0` carries both `siderolabs/gvisor` (`20261207.1`) and `siderolabs/kata-containers` (`4.4.0`) in `talos/schematic.yaml`, exposing four `RuntimeClass`es managed under `kubernetes/apps/agent-sandbox-system/runtime-classes/`:

| `RuntimeClass` | CRI handler | Fixed VM overhead | Eligible nodes | Warm pool (`sandboxes`) |
| --- | --- | --- | --- | --- |
| `gvisor` | `runsc` | None | All nodes (`k8s-1`, `k8s-2`, `k8s-3`) | `coding-gvisor-pool` (2 replicas, template `coding-gvisor`) |
| `gvisor-kvm` | `runsc-kvm` | None | `anton.wcygan.io/kvm: "true"` (`k8s-2`, `k8s-3`) | On demand |
| `kata` | `kata` (Cloud Hypervisor) | `130Mi` RAM, `250m` CPU | `anton.wcygan.io/kvm: "true"` (`k8s-2`, `k8s-3`) | `coding-kata-pool` (1 replica, template `coding-kata`) |
| `kata-qemu` | `kata-qemu` | `160Mi` RAM, `250m` CPU | `anton.wcygan.io/kvm: "true"` (`k8s-2`, `k8s-3`) | On demand |

Node KVM labels live in per-node `v1alpha1` `KubeNodeConfig` patches under `talos/patches/{k8s-1,k8s-2,k8s-3}/node-labels.yaml`. `k8s-1` currently has Intel VT-x (`vmx`) disabled in BIOS (`/dev/kvm` absent) and is labeled `anton.wcygan.io/kvm: "false"`. After enabling VT-x in `k8s-1`'s BIOS during a maintenance window, flip that patch to `"true"`, regenerate machine configs (`mise exec -- task talos:generate-config`), and apply the updated config to `k8s-1` so KVM and Kata pods can schedule across all three nodes.

## Security boundaries

- **Pod Security and ephemeral state:** Both `agent-sandbox-system` and `sandboxes` enforce `restricted` Pod Security Admission. Templates run `registry.k8s.io/agent-sandbox/python-runtime-sandbox:v1.0.15` as non-root UID `1000` with `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `automountServiceAccountToken: false`, and RAM `emptyDir` volumes at `/workspace` (`4Gi`, `SANDBOX_BASE_DIR=/workspace`) and `/tmp` (`512Mi`). Zero PVCs are attached; save any needed artifacts before deleting a claim.
- **Router authentication:** `sandbox-router` runs with `authz.mode: tokenreview` and `--authz-tokenreview-require-token=true`, validating Bearer tokens against Kubernetes `TokenReview` and rejecting tokenless requests with `401`. Mint short-lived tokens from `ServiceAccount/sandbox-caller` in `sandboxes`, whose `Role` grants `SandboxClaim` CRUD and read-only access to `Sandbox`, `SandboxTemplate`, and `SandboxWarmPool`.
- **Network containment:** `sandbox-router` accepts ingress on port `8080` only from the `tailscale` namespace. Both `SandboxTemplate`s set `networkPolicyManagement: Unmanaged` so the controller does not synthesize its broader default `NetworkPolicy`. `CiliumNetworkPolicy/sandbox-isolation` in `sandboxes` is the sole policy: ingress is allowed only from `sandbox-router` pods on TCP `8888` (denying sandbox-to-sandbox traffic), and egress is limited to CoreDNS (`53`) and public TCP `80`/`443` while excluding RFC 1918 private LAN space, Tailscale CGNAT space, link-local, loopback, reserved ranges, host/node endpoints, and `kube-apiserver`.

## Read-only health check

```sh
mise exec -- flux get ks -n agent-sandbox-system
mise exec -- flux get ks -n sandboxes
mise exec -- kubectl get runtimeclass
mise exec -- kubectl get nodes -L anton.wcygan.io/kvm
mise exec -- kubectl -n agent-sandbox-system get pods,ingress
mise exec -- kubectl -n sandboxes get sandboxtemplates,sandboxwarmpools,sandboxes,sandboxclaims
```

## Claim and use a sandbox

Creating or deleting a `SandboxClaim` mutates the `sandboxes` namespace. Pick `coding-gvisor-pool` (fast userspace kernel across all nodes) or `coding-kata-pool` (microVM kernel on KVM-enabled nodes):

```sh
cat <<'EOF' | mise exec -- kubectl apply -f -
apiVersion: extensions.agents.x-k8s.io/v1beta1
kind: SandboxClaim
metadata:
  name: dev-gvisor
  namespace: sandboxes
spec:
  warmPoolRef:
    name: coding-gvisor-pool
EOF

mise exec -- kubectl -n sandboxes wait sandboxclaim/dev-gvisor \
  --for=condition=Ready --timeout=60s

SANDBOX_ID="$(mise exec -- kubectl -n sandboxes get sandboxclaim/dev-gvisor \
  -o jsonpath='{.status.sandbox.name}')"
TOKEN="$(mise exec -- kubectl -n sandboxes create token sandbox-caller --duration=15m)"

curl -sS -X POST "https://sandbox-router.<tailnet-name>.ts.net/execute" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "X-Sandbox-ID: ${SANDBOX_ID}" \
  -H "X-Sandbox-Namespace: sandboxes" \
  -H "Content-Type: application/json" \
  -d '{"command":"uname -a && id && df -h /workspace"}'
```

The runtime listens on port `8888` (`X-Sandbox-Port` defaults to `8888`) and exposes `GET /`, `POST /execute`, `POST /upload`, `GET /download/{path}`, `GET /list/{path}`, and `GET /exists/{path}`.

When finished, delete the claim so the backing sandbox is torn down and the warm pool replenishes:

```sh
mise exec -- kubectl -n sandboxes delete sandboxclaim/dev-gvisor
```

## Teardown

To retire the sandbox stack cleanly with operator approval:

1. Remove `kubernetes/apps/sandboxes/` and `kubernetes/apps/agent-sandbox-system/` from Git and let the [deploy gate](deploys.md) promote the removal, or suspend reconciliation first (`flux suspend ks -n sandboxes sandbox-pools && flux suspend ks -n agent-sandbox-system sandbox-router agent-sandbox runtime-classes`).
2. Delete any remaining namespaces, `RuntimeClass`es, and `agents.x-k8s.io` CRDs (`sandboxes`, `agent-sandbox-system`, `gvisor`, `gvisor-kvm`, `kata`, `kata-qemu`, `sandboxes.agents.x-k8s.io`, `sandboxclaims.extensions.agents.x-k8s.io`, `sandboxtemplates.extensions.agents.x-k8s.io`, `sandboxwarmpools.extensions.agents.x-k8s.io`).
3. Optionally drop `siderolabs/gvisor` and `siderolabs/kata-containers` from `talos/schematic.yaml` on the next [Talos maintenance roll](talos.md).
