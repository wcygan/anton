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
  Router -->|"TCP 8080/9090 (sandboxd) or 8888"| Sandbox["Sandbox pod (gVisor / Kata)"]:::processing
  Sandbox -->|DNS + public 80/443| Internet["Public internet"]:::flow
```

Control-plane claims go through the Kubernetes API (see [remote access](remote-access.md)). Data-plane traffic enters privately over Tailscale Ingress at `https://sandbox-router.<tailnet-name>.ts.net` and is proxied to the claimed sandbox pod:

- **`dev-gvisor` / `dev-kata` (`sandboxd`):** hybrid REST (`X-Sandbox-Port: 8080`) for filesystem/probes and native HTTP/2 gRPC or binary gRPC-Web (`X-Sandbox-Port: 9090`) for streaming and synchronous process execution.
- **`coding-gvisor` / `coding-kata` (legacy `python-runtime-sandbox`):** HTTP JSON API on the router's default port `8888`.

## Runtimes and node scheduling

Talos `v1.15.0` carries both `siderolabs/gvisor` (`20261207.1`) and `siderolabs/kata-containers` (`4.4.0`) in `talos/schematic.yaml`, exposing four `RuntimeClass`es managed under `kubernetes/apps/agent-sandbox-system/runtime-classes/`:

| `RuntimeClass` | CRI handler | Fixed VM overhead | Eligible nodes | Warm pool (`sandboxes`) |
| --- | --- | --- | --- | --- |
| `gvisor` | `runsc` | None | All nodes (`k8s-1`, `k8s-2`, `k8s-3`) | `dev-gvisor-pool` (2 replicas, template `dev-gvisor`); `coding-gvisor-pool` (0 replicas, cold on-demand) |
| `gvisor-kvm` | `runsc-kvm` | None | `anton.wcygan.io/kvm: "true"` (`k8s-2`, `k8s-3`) | On demand |
| `kata` | `kata` (Cloud Hypervisor) | `130Mi` RAM, `250m` CPU | `anton.wcygan.io/kvm: "true"` (`k8s-2`, `k8s-3`) | `dev-kata-pool` (1 replica, template `dev-kata`); `coding-kata-pool` (0 replicas, cold on-demand) |
| `kata-qemu` | `kata-qemu` | `160Mi` RAM, `250m` CPU | `anton.wcygan.io/kvm: "true"` (`k8s-2`, `k8s-3`) | On demand |

Node KVM labels live in per-node `v1alpha1` `KubeNodeConfig` patches under `talos/patches/{k8s-1,k8s-2,k8s-3}/node-labels.yaml`. `k8s-1` currently has Intel VT-x (`vmx`) disabled in BIOS (`/dev/kvm` absent) and is labeled `anton.wcygan.io/kvm: "false"`. After enabling VT-x in `k8s-1`'s BIOS during a maintenance window, flip that patch to `"true"`, regenerate machine configs (`mise exec -- task talos:generate-config`), and apply the updated config to `k8s-1` so KVM and Kata pods can schedule across all three nodes.

## Developer sandbox image (`dev-gvisor` / `dev-kata`)

`dev-gvisor` and `dev-kata` run `ghcr.io/wcygan/anton/dev-sandbox` (pinned by immutable `@sha256:` digest in `kubernetes/apps/sandboxes/sandbox-pools/app/templates.yaml`), built automatically from `docker/dev-sandbox/Dockerfile` on top of `registry.k8s.io/agent-sandbox/sandboxd:v1.0.15` by `.github/workflows/dev-sandbox-image.yaml`.

- **Toolchains baked in:** `sandboxd` (`v1.0.15`), `bash`, `git`, `openssh-client`, `curl`, `ripgrep` (`rg`), `fd`, `jq`, `just`, `uv` / `uvx`, `python3` (`python`, `python3-venv`), `bun` / `bunx`, `go`, `build-essential` (`gcc`, `g++`, `make`, `pkg-config`), `sqlite3`, `patch`, `file`, `less`, `tree`, `tar`, `zip`, `unzip`, `xz-utils`, `procps`, `dnsutils`, and `iputils-ping`.
- **Sizing and ephemeral disk storage:** Both templates request `200m` CPU / `256Mi` RAM and cap compute at `4` CPU / `8Gi` RAM (`dev-gvisor`) or `4` CPU / `12Gi` RAM (`dev-kata`). `/workspace` (`10Gi`) and `/tmp` (`2Gi`) use **disk-backed `emptyDir`** (no `medium: Memory`), preserving Anton's zero-PVC stateless posture while preventing tmpfs writes from counting against container memory limits and causing OOM kills. Legacy `coding-gvisor` and `coding-kata` templates also use disk-backed `emptyDir` (`/workspace` `4Gi`, `/tmp` `1Gi`).
- **Writable cache paths under read-only rootfs:** `HOME=/workspace`, `TMPDIR=/tmp`, `XDG_CACHE_HOME=/tmp/.cache`, `UV_CACHE_DIR=/tmp/.cache/uv`, `BUN_INSTALL_CACHE_DIR=/tmp/.cache/bun`, `GOPATH=/tmp/go`, `GOCACHE=/tmp/.cache/go-build`, `GOMODCACHE=/tmp/go/pkg/mod`, and `PYTHONDONTWRITEBYTECODE=1`.

## Security boundaries

- **Pod Security and ephemeral state:** Both `agent-sandbox-system` and `sandboxes` enforce `restricted` Pod Security Admission. All templates run as non-root UID `1000` with `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `seccompProfile.type: RuntimeDefault`, and `automountServiceAccountToken: false`. Zero PVCs are attached; download or push any needed artifacts before deleting a claim.
- **Router authentication:** `sandbox-router` runs with `authz.mode: tokenreview` and `--authz-tokenreview-require-token=true`, validating Bearer tokens against Kubernetes `TokenReview` and rejecting tokenless requests with `401` (HTTP) or gRPC `UNAUTHENTICATED` (`16`). Mint short-lived tokens from `ServiceAccount/sandbox-caller` in `sandboxes`, whose `Role` grants `SandboxClaim` CRUD and read-only access to `Sandbox`, `SandboxTemplate`, and `SandboxWarmPool`.
- **Network containment:** `sandbox-router` accepts ingress on port `8080` only from the `tailscale` namespace. Every `SandboxTemplate` sets `networkPolicyManagement: Unmanaged` so the controller does not synthesize its broader default `NetworkPolicy`. `CiliumNetworkPolicy/sandbox-isolation` in `sandboxes` is the sole policy: ingress is allowed only from `sandbox-router` pods on TCP `8080`, `8888`, and `9090` (denying sandbox-to-sandbox traffic), and egress is limited to CoreDNS (`53`) and public TCP `80`/`443` while excluding RFC 1918 private LAN space, Tailscale CGNAT space, link-local, loopback, reserved ranges, host/node endpoints, and `kube-apiserver`.

## Read-only health check

```sh
mise exec -- flux get ks -n agent-sandbox-system
mise exec -- flux get ks -n sandboxes
mise exec -- kubectl get runtimeclass
mise exec -- kubectl get nodes -L anton.wcygan.io/kvm
mise exec -- kubectl -n agent-sandbox-system get pods,ingress
mise exec -- kubectl -n sandboxes get sandboxtemplates,sandboxwarmpools,sandboxes,sandboxclaims
```

## Claim and use a `sandboxd` dev sandbox

Creating or deleting a `SandboxClaim` mutates the `sandboxes` namespace. Pick `dev-gvisor-pool` (fast userspace kernel across all nodes) or `dev-kata-pool` (Cloud Hypervisor microVM kernel on KVM-enabled nodes):

```sh
cat <<'EOF' | mise exec -- kubectl apply -f -
apiVersion: extensions.agents.x-k8s.io/v1beta1
kind: SandboxClaim
metadata:
  name: dev-session
  namespace: sandboxes
spec:
  warmPoolRef:
    name: dev-gvisor-pool
EOF

mise exec -- kubectl -n sandboxes wait sandboxclaim/dev-session \
  --for=condition=Ready --timeout=60s

SANDBOX_ID="$(mise exec -- kubectl -n sandboxes get sandboxclaim/dev-session \
  -o jsonpath='{.status.sandbox.name}')"
TOKEN="$(mise exec -- kubectl -n sandboxes create token sandbox-caller --duration=15m)"
ROUTER_HOST="sandbox-router.<tailnet-name>.ts.net"
```

### REST filesystem and health API (`X-Sandbox-Port: 8080`)

`sandboxd` serves `/v1/health`, `/v1/metadata`, `/v1/files/{path}` (`GET`, `HEAD`, `PUT`, `DELETE`, including `PUT ?extract=tar` for tar / tar.gz archives and `PUT ?type=directory`), `/v1/files/{path}:move`, and `/v1/files/{path}:copy` on port `8080`:

```sh
# Health and metadata
curl -fsS "https://${ROUTER_HOST}/v1/health" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "X-Sandbox-ID: ${SANDBOX_ID}" \
  -H "X-Sandbox-Namespace: sandboxes" \
  -H "X-Sandbox-Port: 8080"

# Upload a file (or pass ?extract=tar with a tar.gz body to unpack a repo)
curl -fsS -X PUT "https://${ROUTER_HOST}/v1/files/hello.txt" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "X-Sandbox-ID: ${SANDBOX_ID}" \
  -H "X-Sandbox-Namespace: sandboxes" \
  -H "X-Sandbox-Port: 8080" \
  --data-binary 'hello from anton'

# Read it back
curl -fsS "https://${ROUTER_HOST}/v1/files/hello.txt" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "X-Sandbox-ID: ${SANDBOX_ID}" \
  -H "X-Sandbox-Namespace: sandboxes" \
  -H "X-Sandbox-Port: 8080"
```

### Command execution over gRPC (`x-sandbox-port: 9090`)

`sandboxd` serves `process.v1.ProcessService` (`Execute`, `ExecuteWithLimits`, `Start`, `WriteStdin`, `SendSignal`, `ResizeTTY`), `watcher.v1.FileWatcherService` (`WatchDir`), and gRPC server reflection on port `9090`. Tailscale Ingress negotiates HTTP/2 end to end with `sandbox-router`, so native gRPC clients (`grpcurl` and the Go, Python, and TypeScript `agent-sandbox` SDKs) and binary gRPC-Web clients (`Content-Type: application/grpc-web+proto`) work directly over HTTPS on port `443`:

```sh
grpcurl \
  -H "authorization: Bearer ${TOKEN}" \
  -H "x-sandbox-id: ${SANDBOX_ID}" \
  -H "x-sandbox-namespace: sandboxes" \
  -H "x-sandbox-port: 9090" \
  -d '{"config":{"command":["bash","-lc","uname -a && id && df -h /workspace && git --version && uv --version && bun --version && go version"]}}' \
  "${ROUTER_HOST}:443" \
  process.v1.ProcessService/Execute
```

(`stdout` and `stderr` in `ExecuteResponse` are base64-encoded bytes in JSON output; pipe through `jq -r '.stdout | @base64d'`.)

### Cleanup

When finished, delete the claim so the backing sandbox is torn down and the warm pool replenishes:

```sh
mise exec -- kubectl -n sandboxes delete sandboxclaim/dev-session
```

Legacy `coding-gvisor-pool` and `coding-kata-pool` cold pools (`replicas: 0`, port `8888`, `POST /execute`) remain available on demand when a workflow specifically requires `python-runtime-sandbox`.

## Teardown

To retire the sandbox stack cleanly with operator approval:

1. Remove `kubernetes/apps/sandboxes/` and `kubernetes/apps/agent-sandbox-system/` from Git and let the [deploy gate](deploys.md) promote the removal, or suspend reconciliation first (`flux suspend ks -n sandboxes sandbox-pools && flux suspend ks -n agent-sandbox-system sandbox-router agent-sandbox runtime-classes`).
2. Delete any remaining namespaces, `RuntimeClass`es, and `agents.x-k8s.io` CRDs (`sandboxes`, `agent-sandbox-system`, `gvisor`, `gvisor-kvm`, `kata`, `kata-qemu`, `sandboxes.agents.x-k8s.io`, `sandboxclaims.extensions.agents.x-k8s.io`, `sandboxtemplates.extensions.agents.x-k8s.io`, `sandboxwarmpools.extensions.agents.x-k8s.io`).
3. Optionally remove `docker/dev-sandbox/` and `.github/workflows/dev-sandbox-image.yaml`, and drop `siderolabs/gvisor` and `siderolabs/kata-containers` from `talos/schematic.yaml` on the next [Talos maintenance roll](talos.md).
