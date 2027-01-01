"""Run the app bootstrap with fake cluster clients and real YAML filtering."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

# BASH_ENV lets the clock and commands run in the same shell as bootstrap.
STUBS = r"""
function sleep() { SECONDS=10000; }
function helm() { exit 90; }
function helmfile() {
    echo "helmfile $*" >> "$CALLS"
    case "$*" in
        *00-crds.yaml*template*)
            echo "kind: Secret"
            for name in dnsendpoints.externaldns.k8s.io gateways.gateway.networking.k8s.io \
                    gatewayclasses.gateway.networking.k8s.io httproutes.gateway.networking.k8s.io \
                    envoyproxies.gateway.envoyproxy.io backendtrafficpolicies.gateway.envoyproxy.io \
                    clienttrafficpolicies.gateway.envoyproxy.io; do
                if [[ "$FAULT" == missing-crd && "$name" == dnsendpoints.* ]]; then continue; fi
                printf -- '---\nkind: CustomResourceDefinition\nmetadata: {name: %s}\n' "$name"
            done
            [[ "$FAULT" != partial-render ]] ;;
        *01-apps.yaml*template*)
            for obj in DaemonSet/cilium Deployment/coredns Deployment/cert-manager \
                    Deployment/cert-manager-webhook Deployment/flux-operator FluxInstance/flux; do
                if [[ "$FAULT" == missing-app && "$obj" == FluxInstance/* ]]; then continue; fi
                printf -- '---\nkind: %s\nmetadata: {name: %s}\n' "${obj%/*}" "${obj#*/}"
            done
            [[ "$FAULT" != apps-render ]] ;;
        *01-apps.yaml*sync*) [[ "$FAULT" != sync ]] ;;
        *) return 90 ;;
    esac
}
function sops() {
    echo "sops $1" >> "$CALLS"
    case "$1" in
        filestatus)
            if [[ "$FAULT" == plaintext ]]; then echo '{"encrypted":false}'; else echo '{"encrypted":true}'; fi ;;
        exec-file) [[ "$FAULT" != sops ]] ;;
        *) return 90 ;;
    esac
}
function kubectl() {
    echo "kubectl $*" >> "$CALLS"
    case "$*" in
        "get nodes --output=name --request-timeout=10s")
            if [[ "$FAULT" == empty ]]; then return 0; fi
            if [[ "$FAULT" == offline ]]; then return 1; fi
            printf 'node/a\nnode/b\n' ;;
        "get namespace "*) [[ "$FAULT" != namespace ]] && echo namespace/flux-system ;;
        "diff --server-side --filename -")
            if [[ "$FAULT" == diff ]]; then return 2; fi
            [[ "$FAULT" == unchanged ]] ;;
        apply*) if grep -q 'kind: Secret'; then return 91; fi; [[ "$FAULT" != apply ]] ;;
        *) return 90 ;;
    esac
}
"""


class BootstrapAppsTests(unittest.TestCase):
    def run_bootstrap(self, *args, fault="", omit=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("scripts/bootstrap-apps.sh", "scripts/lib/common.sh"):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(REPO / name, root / name)
            for name in ("bootstrap/sops-age.sops.yaml", "kubernetes/components/sops/cluster-secrets.sops.yaml",
                         "bootstrap/helmfile.d/00-crds.yaml", "bootstrap/helmfile.d/01-apps.yaml"):
                if name != omit:
                    (root / name).parent.mkdir(parents=True, exist_ok=True)
                    (root / name).write_text("fixture")
            (root / "kubernetes/apps/flux-system").mkdir(parents=True)
            (root / "stubs").write_text(STUBS)
            calls = root / "calls"
            env = dict(PATH=os.environ["PATH"], HOME=directory, BASH_ENV=str(root / "stubs"),
                       CALLS=str(calls), FAULT=fault, KUBECONFIG=os.devnull, TALOSCONFIG=os.devnull)
            result = subprocess.run(["bash", "scripts/bootstrap-apps.sh", *args], cwd=root,
                                    env=env, capture_output=True, text=True, timeout=5)
            return result, calls.read_text() if calls.exists() else ""

    def test_render_only_never_uses_cluster_or_secrets(self):
        result, calls = self.run_bootstrap("--render-only", omit="bootstrap/sops-age.sops.yaml")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls.count(" template "), 2)
        self.assertNotRegex(calls, "kubectl|sops| sync ")

    def test_render_only_rejects_partial_or_missing_output(self):
        for fault in ("missing-crd", "partial-render", "missing-app", "apps-render"):
            with self.subTest(fault=fault):
                result, calls = self.run_bootstrap("--render-only", fault=fault)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotRegex(calls, "kubectl|sops| sync ")

    def test_invalid_input_or_incomplete_crds_stop_before_cluster_access(self):
        for opts in (dict(omit="bootstrap/sops-age.sops.yaml"),
                     dict(omit="kubernetes/components/sops/cluster-secrets.sops.yaml"),
                     dict(fault="plaintext"), dict(fault="partial-render"), dict(fault="missing-crd")):
            with self.subTest(options=opts):
                result, calls = self.run_bootstrap(**opts)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotRegex(calls, "kubectl|sops exec-file| sync ")

    def test_node_wait_times_out_on_empty_list_or_api_error(self):
        for fault in ("empty", "offline"):
            with self.subTest(fault=fault):
                result, calls = self.run_bootstrap(fault=fault)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Timed out", result.stderr)
                self.assertNotRegex(calls, "sops exec-file|apply| sync ")

    def test_failure_does_not_reach_the_next_stage(self):
        for fault, forbidden in (("namespace", "sops exec-file"), ("sops", "kubectl diff"),
                                 ("diff", "kubectl apply"), ("apply", " sync ")):
            with self.subTest(fault=fault):
                result, calls = self.run_bootstrap(fault=fault)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(forbidden, calls)
                self.assertNotIn("CRDs applied successfully", result.stdout)

    def test_unchanged_crds_skip_apply_and_continue_to_sync(self):
        result, calls = self.run_bootstrap(fault="unchanged")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("kubectl diff --server-side", calls)
        self.assertNotIn("kubectl apply", calls)
        self.assertIn(" sync ", calls)

    def test_helm_sync_error_cannot_report_success(self):
        result, calls = self.run_bootstrap(fault="sync")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls.count(" sync "), 1)
        self.assertIn("Failed to sync Helm releases", result.stderr)
        self.assertNotIn("synced successfully", result.stdout)

    def test_registered_nodes_allow_bootstrap_without_readiness_wait(self):
        result, calls = self.run_bootstrap()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("kubectl get nodes", calls)
        self.assertEqual(calls.count("sops exec-file"), 2)
        self.assertLess(calls.index("kubectl apply"), calls.index(" sync "))
