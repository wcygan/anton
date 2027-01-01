#!/usr/bin/env bash
set -Eeuo pipefail

source "$(dirname "${0}")/lib/common.sh"

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
HELMFILES="${ROOT_DIR}/bootstrap/helmfile.d"
SECRETS=(
    "${ROOT_DIR}/bootstrap/sops-age.sops.yaml"
    "${ROOT_DIR}/kubernetes/components/sops/cluster-secrets.sops.yaml"
)

# Before Cilium is installed nodes cannot become Ready. On a retry they
# can be in any combination of states, so only wait for registration.
function wait_for_nodes() {
    local -r deadline=$((SECONDS + 600))
    local nodes
    until nodes=$(kubectl get nodes --output=name --request-timeout=10s 2>/dev/null) && [[ -n "$nodes" ]]; do
        if (( SECONDS >= deadline )); then
            log error "Timed out waiting for a node to register"
        fi
        log info "Waiting for node registration"
        sleep 5
    done
}

# Namespaces to be applied before the SOPS secrets are installed
function apply_namespaces() {
    log debug "Applying namespaces"

    local -r apps_dir="${ROOT_DIR}/kubernetes/apps"

    if [[ ! -d "${apps_dir}" ]]; then
        log error "Directory does not exist" "directory=${apps_dir}"
    fi

    local app namespace existing
    for app in "${apps_dir}"/*/; do
        namespace=$(basename "${app}")

        if ! existing=$(kubectl get namespace "${namespace}" --ignore-not-found --output=name); then
            log error "Failed to check namespace" "resource=${namespace}"
        fi
        if [[ -n "$existing" ]]; then
            log info "Namespace resource is up-to-date" "resource=${namespace}"
            continue
        fi

        # Apply the namespace resources
        if kubectl create namespace "${namespace}" --dry-run=client --output=yaml \
            | kubectl apply --server-side --filename - &>/dev/null;
        then
            log info "Namespace resource applied" "resource=${namespace}"
        else
            log error "Failed to apply namespace resource" "resource=${namespace}"
        fi
    done
}

# SOPS secrets to be applied before the helmfile charts are installed
function apply_sops_secrets() {
    log debug "Applying secrets"

    local secret
    for secret in "${SECRETS[@]}"; do
        # Server-side apply is idempotent. Never print decrypted input or diffs.
        if sops exec-file "${secret}" "kubectl --namespace flux-system apply --server-side --filename {}" &>/dev/null; then
            log info "Secret resource applied successfully" "resource=$(basename "${secret}" ".sops.yaml")"
        else
            log error "Failed to apply secret resource" "resource=$(basename "${secret}" ".sops.yaml")"
        fi
    done
}

function require_resources() {
    local inventory="$1" required
    shift
    for required in "$@"; do
        if ! grep -Fxq "$required" <<< "$inventory"; then
            log error "Missing bootstrap resource" "resource=$required"
        fi
    done
}

# Buffer the complete stream before applying anything. A later release
# can fail after Helmfile has already emitted manifests for an earlier one.
function render_crds() {
    local crds inventory
    if ! crds=$(helmfile --file "${HELMFILES}/00-crds.yaml" template --quiet \
        | yq eval-all --exit-status 'select(.kind == "CustomResourceDefinition")'); then
        log error "Failed to render bootstrap CRDs"
    fi
    inventory=$(yq -N '.metadata.name' <<< "$crds")
    require_resources "$inventory" \
        dnsendpoints.externaldns.k8s.io \
        gateways.gateway.networking.k8s.io gatewayclasses.gateway.networking.k8s.io \
        httproutes.gateway.networking.k8s.io envoyproxies.gateway.envoyproxy.io \
        backendtrafficpolicies.gateway.envoyproxy.io clienttrafficpolicies.gateway.envoyproxy.io
    printf '%s\n' "$crds"
}

function check_render() {
    local inventory
    export KUBECONFIG=/dev/null
    render_crds >/dev/null
    if ! inventory=$(helmfile --file "${HELMFILES}/01-apps.yaml" template --quiet \
        | yq -N '.kind + "/" + .metadata.name'); then
        log error "Failed to render bootstrap applications"
    fi
    require_resources "$inventory" DaemonSet/cilium Deployment/coredns Deployment/cert-manager \
        Deployment/cert-manager-webhook Deployment/flux-operator FluxInstance/flux
    log info "Bootstrap CRDs and applications rendered successfully"
}

function apply_crds() {
    # Several Gateway API CRDs exceed the client-side apply annotation limit.
    if kubectl diff --server-side --filename - <<< "$1" &>/dev/null; then
        log info "CRDs are up-to-date"
        return
    elif [[ $? -ne 1 ]]; then
        log error "Failed to compare bootstrap CRDs"
    fi

    if ! kubectl apply --server-side --filename - <<< "$1" &>/dev/null; then
        log error "Failed to apply bootstrap CRDs"
    fi

    log info "CRDs applied successfully"
}

# Sync Helm releases
function sync_helm_releases() {
    log debug "Syncing Helm releases"

    if ! helmfile --file "${HELMFILES}/01-apps.yaml" sync --hide-notes; then
        log error "Failed to sync Helm releases"
    fi

    log info "Bootstrap Helm releases synced successfully"
}

function main() {
    check_cli helm helmfile yq
    if [[ $# -eq 1 && "$1" == --render-only ]]; then
        check_render
        return
    elif (( $# )); then
        log error "Usage: bootstrap-apps.sh [--render-only]"
    fi
    check_env KUBECONFIG TALOSCONFIG
    check_cli kubectl sops
    local file crds
    for file in "${SECRETS[@]}" "${HELMFILES}/00-crds.yaml" "${HELMFILES}/01-apps.yaml"; do
        [[ -s "$file" ]] || log error "Missing required bootstrap input" "file=$file"
    done
    for file in "${SECRETS[@]}"; do
        if ! sops filestatus "$file" | yq -e '.encrypted == true' >/dev/null; then
            log error "Expected a SOPS-encrypted bootstrap secret" "file=$file"
        fi
    done

    crds=$(render_crds)
    wait_for_nodes
    apply_namespaces
    apply_sops_secrets
    apply_crds "$crds"
    sync_helm_releases
}

main "$@"
