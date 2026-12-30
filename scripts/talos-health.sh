#!/usr/bin/env bash
set -Eeuo pipefail

source "$(dirname "${0}")/lib/common.sh"

readonly SCRIPT_DIR="$(cd "$(dirname "${0}")" && pwd)"
readonly TARGET_RESOLVER="${SCRIPT_DIR}/cluster-targets.py"

check_env TALOSCONFIG KUBECONFIG
check_cli mise kubectl python3 yq

if ! TAILSCALE_NODE_SPEC="$(python3 "${TARGET_RESOLVER}" resolve --format mapping --show-addresses)"; then
    log error "Failed to resolve the Anton Talos target set" "resolver=${TARGET_RESOLVER}"
fi
readonly TAILSCALE_NODE_SPEC

declare -a node_specs=()
declare -a reachable_nodes=()
declare -a failed_nodes=()

IFS=',' read -r -a node_specs <<<"${TAILSCALE_NODE_SPEC}"

if [[ "${#node_specs[@]}" -ne 3 ]]; then
    log error "Expected exactly three Tailscale node mappings" "value=${TAILSCALE_NODE_SPEC}"
fi

function talos() {
    mise exec -- talosctl --talosconfig "${TALOSCONFIG}" "$@"
}

function node_name() {
    printf '%s' "${1%%=*}"
}

function node_ip() {
    printf '%s' "${1#*=}"
}

function validate_node_specs() {
    local spec
    local name
    local ip
    local k8s1_count=0
    local k8s2_count=0
    local k8s3_count=0

    for spec in "${node_specs[@]}"; do
        name="$(node_name "${spec}")"
        ip="$(node_ip "${spec}")"
        if [[ -z "${name}" || -z "${ip}" || "${name}" == "${ip}" ]]; then
            log error "Invalid Tailscale node mapping" "mapping=${spec}"
        fi

        case "${name}" in
            k8s-1) k8s1_count=$((k8s1_count + 1)) ;;
            k8s-2) k8s2_count=$((k8s2_count + 1)) ;;
            k8s-3) k8s3_count=$((k8s3_count + 1)) ;;
            *) log error "Unexpected Talos node label" "node=${name}" ;;
        esac
    done

    if [[ "${k8s1_count}" -ne 1 || "${k8s2_count}" -ne 1 || "${k8s3_count}" -ne 1 ]]; then
        log error "Tailscale mapping must contain k8s-1, k8s-2, and k8s-3 exactly once" "value=${TAILSCALE_NODE_SPEC}"
    fi
}

function check_tailscale_endpoint() {
    local spec="$1"
    local name
    local ip
    local version_output

    name="$(node_name "${spec}")"
    ip="$(node_ip "${spec}")"

    if [[ -z "${name}" || -z "${ip}" || "${name}" == "${ip}" ]]; then
        log warn "Invalid Tailscale node mapping" "mapping=${spec}"
        failed_nodes+=("${spec}")
        return 0
    fi

    if version_output="$(talos version --endpoints "${ip}" --nodes "${ip}" 2>&1)"; then
        reachable_nodes+=("${spec}")
        log info "Talos endpoint reachable over Tailscale" "node=${name}" "endpoint=${ip}"
        printf '%s\n' "${version_output}" | awk '/^Server:/{getline; print}' | sed 's/^[[:space:]]*/  /'
    else
        failed_nodes+=("${spec}")
        log warn "Talos endpoint failed over Tailscale" "node=${name}" "endpoint=${ip}"
        printf '%s\n' "${version_output}" >&2
    fi
}

validate_node_specs

# Membership discovery includes point-to-point storage addresses. The first
# address of a peer need not be reachable from every other node (ADR 0009).
# Health RPCs must use the shared management network, as etcd and kubelet do.
if ! CONTROL_PLANE_NODES="$(yq -o=json '.nodes' "${SCRIPT_DIR}/../talos/talconfig.yaml" | python3 -c '
import ipaddress, json, sys
nodes = json.load(sys.stdin)
expected = {"k8s-1", "k8s-2", "k8s-3"}
if len(nodes) != 3 or {n["hostname"] for n in nodes} != expected:
    raise SystemExit("Expected exactly the three Anton nodes")
addresses = []
for node in sorted(nodes, key=lambda n: n["hostname"]):
    address = ipaddress.ip_address(node["ipAddress"])
    if node.get("controlPlane") is not True or address not in ipaddress.ip_network("192.168.1.0/24"):
        raise SystemExit("Expected control plane nodes on the management subnet")
    addresses.append(str(address))
if len(set(addresses)) != 3:
    raise SystemExit("Duplicate management addresses")
print(",".join(addresses))
')"; then
    log error "Failed to resolve Talos health management addresses"
fi
readonly CONTROL_PLANE_NODES

for spec in "${node_specs[@]}"; do
    check_tailscale_endpoint "${spec}"
done

if [[ "${#reachable_nodes[@]}" -eq 0 ]]; then
    log error "No Talos nodes are reachable over Tailscale"
fi

health_ok=1
for spec in "${reachable_nodes[@]}"; do
    ip="$(node_ip "${spec}")"
    log info "Running read-only Talos cluster checks (os:reader)" "endpoint=${ip}"
    if talos get machinestatus --endpoints "${ip}" --nodes "${CONTROL_PLANE_NODES}" \
        && talos etcd members --endpoints "${ip}" --nodes "${ip}" \
        && talos etcd status --endpoints "${ip}" --nodes "${CONTROL_PLANE_NODES}" \
        && talos service --endpoints "${ip}" --nodes "${CONTROL_PLANE_NODES}"; then
        health_ok=0
        break
    fi
    log warn "Talos cluster checks did not complete" "endpoint=${ip}"
done

if [[ "${health_ok}" -ne 0 ]]; then
    log error "Talos health check failed through every reachable Tailscale endpoint"
fi

log info "Checking Kubernetes node readiness through the Tailscale operator proxy"
kubectl get nodes -o wide

if [[ "${#failed_nodes[@]}" -gt 0 ]]; then
    log error "One or more Talos Tailscale endpoints failed" "nodes=${failed_nodes[*]}"
fi

log info "Talos and Kubernetes health checks completed"
