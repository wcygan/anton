"""Parity tests for Claude and Codex safety-policy adapters."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


REPO = Path(__file__).resolve().parents[2]
CLAUDE = REPO / ".claude" / "hooks"
CODEX = REPO / ".codex" / "hooks" / "anton_policy.py"
_HOOK_MODULES: dict[Path, types.ModuleType] = {}


def _load_hook_module(path: Path) -> types.ModuleType:
    resolved = path.resolve()
    module = _HOOK_MODULES.get(resolved)
    if module is None:
        name = f"_anton_hook_{resolved.parent.parent.name}_{resolved.stem}"
        spec = importlib.util.spec_from_file_location(name, resolved)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _HOOK_MODULES[resolved] = module
    return module


def run_hook(
    path: Path,
    payload: dict,
    *args: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    module = _load_hook_module(path)
    stdin = io.StringIO(json.dumps(payload))
    stdout = io.StringIO()
    stderr = io.StringIO()
    argv = [str(path), *args]
    with contextlib.ExitStack() as stack:
        if env:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=False))
        stack.enter_context(mock.patch.object(sys, "stdin", stdin))
        stack.enter_context(mock.patch.object(sys, "argv", argv))
        stack.enter_context(contextlib.redirect_stdout(stdout))
        stack.enter_context(contextlib.redirect_stderr(stderr))
        try:
            returncode = module.main()
        except SystemExit as exc:
            returncode = exc.code if isinstance(exc.code, int) else 1
    return subprocess.CompletedProcess(
        [sys.executable, str(path), *args],
        returncode,
        stdout.getvalue(),
        stderr.getvalue(),
    )


class AgentPolicyAdapterTests(unittest.TestCase):
    def assert_command_blocked_by_both(self, command: str) -> None:
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(REPO)}
        claude = run_hook(CLAUDE / "guard_destructive.py", payload)
        codex = run_hook(CODEX, payload, "pre")
        self.assertEqual(claude.returncode, 2, claude.stderr)
        self.assertEqual(codex.returncode, 2, codex.stderr)

    def assert_command_allowed_by_both(self, command: str) -> None:
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(REPO)}
        claude = run_hook(CLAUDE / "guard_destructive.py", payload)
        codex = run_hook(CODEX, payload, "pre")
        self.assertEqual(claude.returncode, 0, claude.stderr)
        self.assertEqual(codex.returncode, 0, codex.stderr)

    def test_context_switch_and_mutation_rejected_by_both_adapters(self) -> None:
        for command in (
            "kubectl config use-context other && kubectl apply -f app.yaml",
            "talosctl config context other; talosctl reboot",
        ):
            with self.subTest(command=command):
                payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(REPO)}
                for path, args in ((CLAUDE / "guard_k8s_context.py", ()), (CODEX, ("pre",))):
                    result = run_hook(path, payload, *args)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("separate commands", result.stderr)

    def test_talos_apply_requires_approval_for_both_adapters(self) -> None:
        self.assert_command_blocked_by_both("talosctl apply-config --mode=auto -f machine.yaml")

    def test_cli_entrypoints_execute_as_subprocesses(self) -> None:
        payload = json.dumps(
            {
                "tool_name": "Bash",
                "tool_input": {"command": "talosctl apply-config --mode=auto -f machine.yaml"},
                "cwd": str(REPO),
            }
        )
        for path, args in ((CLAUDE / "guard_destructive.py", ()), (CODEX, ("pre",))):
            with self.subTest(hook=path.name):
                result = subprocess.run(
                    [sys.executable, str(path), *args],
                    input=payload,
                    text=True,
                    capture_output=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 2, result.stderr)

    def test_direct_wrapper_does_not_bypass_approval(self) -> None:
        for command in (
            "env FOO=bar talosctl apply-config --mode=auto -f machine.yaml",
            "env -i talosctl apply-config --mode=auto -f machine.yaml",
            "command talosctl apply-config --mode=auto -f machine.yaml",
            "mise exec -- talosctl apply-config --mode=auto -f machine.yaml",
        ):
            with self.subTest(command=command):
                self.assert_command_blocked_by_both(command)

    def test_indirect_shell_does_not_bypass_approval(self) -> None:
        self.assert_command_blocked_by_both(
            "bash -lc 'talosctl apply-config --mode=auto -f machine.yaml'"
        )

    def test_absolute_binary_path_does_not_bypass_approval(self) -> None:
        self.assert_command_blocked_by_both(
            "/usr/local/bin/talosctl apply-config --mode=auto -f machine.yaml"
        )

    def test_global_flags_do_not_hide_protected_cluster_verbs(self) -> None:
        for command in (
            "kubectl --as admin delete namespace demo",
            "kubectl --token token delete namespace demo",
            "kubectl --request-timeout 5s delete namespace demo",
            "flux --timeout 5s suspend ks demo",
            "talosctl --timeout 5s reset",
        ):
            with self.subTest(command=command):
                self.assert_command_blocked_by_both(command)

    def test_protected_words_as_read_operands_remain_allowed(self) -> None:
        for command in (
            "flux get ks suspend",
            "flux get source git uninstall",
            "kubectl get pod delete namespace",
            "talosctl get reset",
            "rm -rf /tmp/demo",
            "rm -rf ${HOMEDIR}",
            "timeout -sKILL 10 rm -rf /tmp/demo",
        ):
            with self.subTest(command=command):
                self.assert_command_allowed_by_both(command)

    def test_wrappers_do_not_hide_non_cluster_destructive_commands(self) -> None:
        for command in (
            "bash -lc 'task talos:reset'",
            "sudo task talos:reset",
            "/usr/bin/env task talos:reset",
            "bash -lc 'helmfile destroy'",
            "sudo helmfile destroy",
            "/usr/bin/env helmfile destroy",
            "bash -lc 'rm -rf /'",
            "sudo rm -rf /",
            "rm -rf -- /",
            "`task talos:reset`",
            "eval 'helmfile destroy'",
            "exec rm -rf /",
            "nohup rm -rf /",
            "timeout 10 rm -rf /",
            "nice rm -rf /",
            "time rm -rf /",
            "env -S'rm -rf /'",
            "env -vS'rm -rf /'",
            "timeout -sKILL 10 rm -rf /",
            "timeout -k1 10 rm -rf /",
            "timeout -v 10 rm -rf /",
            "timeout -f 10 rm -rf /",
            "timeout -p 10 rm -rf /",
            "{ rm -rf /; }",
            "if true; then rm -rf /; fi",
            "for item in one; do rm -rf /; done",
            "case one in one) rm -rf /;; esac",
            "rm -rf ${HOME}",
            "rm -rf ${HOME}/",
            "rm -rf //",
            "rm -rf /.",
            "rm -rf /tmp/..",
            "rm -rf /Users/../Users/example",
        ):
            with self.subTest(command=command):
                self.assert_command_blocked_by_both(command)

    def test_scoped_flux_suspend_requires_approval_for_both_adapters(self) -> None:
        self.assert_command_blocked_by_both("flux suspend ks demo -nfoo")

    def test_secret_output_is_blocked_by_both_adapters(self) -> None:
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": "kubectl get secret demo -o yaml"},
            "cwd": str(REPO),
        }
        claude = run_hook(CLAUDE / "guard_secret_leak.py", payload)
        codex = run_hook(CODEX, payload, "pre")
        self.assertEqual(claude.returncode, 2, claude.stderr)
        self.assertEqual(codex.returncode, 2, codex.stderr)

    def test_absolute_kubectl_secret_output_is_blocked_by_both_adapters(self) -> None:
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": "/usr/local/bin/kubectl get secret demo -o yaml"},
            "cwd": str(REPO),
        }
        claude = run_hook(CLAUDE / "guard_secret_leak.py", payload)
        codex = run_hook(CODEX, payload, "pre")
        self.assertEqual(claude.returncode, 2, claude.stderr)
        self.assertEqual(codex.returncode, 2, codex.stderr)

    def test_secret_structured_output_forms_are_blocked_by_both_adapters(self) -> None:
        for command in (
            "kubectl get secret demo -o=jsonpath='{.data}'",
            "kubectl get secrets.v1/demo --output json",
            "kubectl get secrets,configmaps -oyaml",
            "`kubectl get secret demo -o yaml`",
        ):
            with self.subTest(command=command):
                payload = {
                    "tool_name": "Bash",
                    "tool_input": {"command": command},
                    "cwd": str(REPO),
                }
                claude = run_hook(CLAUDE / "guard_secret_leak.py", payload)
                codex = run_hook(CODEX, payload, "pre")
                self.assertEqual(claude.returncode, 2, claude.stderr)
                self.assertEqual(codex.returncode, 2, codex.stderr)

    def test_global_flags_do_not_hide_secret_output(self) -> None:
        command = "kubectl --as admin --request-timeout 5s get secret demo -o yaml"
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "cwd": str(REPO),
        }
        claude = run_hook(CLAUDE / "guard_secret_leak.py", payload)
        codex = run_hook(CODEX, payload, "pre")
        self.assertEqual(claude.returncode, 2, claude.stderr)
        self.assertEqual(codex.returncode, 2, codex.stderr)

    def test_talos_and_sops_secret_output_blocked_by_both_adapters(self) -> None:
        for command in (
            "talosctl get machineconfig v1alpha1 -o yaml",
            "talosctl g mc -o json",
            "talosctl rotate-ca --dry-run=true",
            "talosctl apply-config --dry-run --file talos/clusterconfig/kubernetes-k8s-1.yaml",
            "talosctl apply --dry-run -f machine.yaml",
            "talosctl gen secrets -o -",
            "talosctl kubeconfig -",
            "sops -d talos/talsecret.sops.yaml",
            "mise exec -- sops --decrypt talos/talenv.sops.yaml",
        ):
            with self.subTest(command=command):
                payload = {
                    "tool_name": "Bash",
                    "tool_input": {"command": command},
                    "cwd": str(REPO),
                }
                claude = run_hook(CLAUDE / "guard_secret_leak.py", payload)
                codex = run_hook(CODEX, payload, "pre")
                self.assertEqual(claude.returncode, 2, claude.stderr)
                self.assertEqual(codex.returncode, 2, codex.stderr)

    def test_safe_talos_and_sops_commands_remain_allowed(self) -> None:
        for command in (
            "talosctl get machineconfig",
            "talosctl --talosconfig /nonexistent/talosconfig etcd status",
            "sops filestatus talos/talsecret.sops.yaml",
            "sops updatekeys --yes talos/talenv.sops.yaml",
        ):
            with self.subTest(command=command):
                payload = {
                    "tool_name": "Bash",
                    "tool_input": {"command": command},
                    "cwd": str(REPO),
                }
                claude = run_hook(CLAUDE / "guard_secret_leak.py", payload)
                codex = run_hook(CODEX, payload, "pre")
                self.assertEqual(claude.returncode, 0, claude.stderr)
                self.assertEqual(codex.returncode, 0, codex.stderr)

    def test_talos_apply_alias_and_rotate_ca_require_destructive_approval(self) -> None:
        for command in (
            "talosctl apply --mode=auto -f machine.yaml",
            "talosctl rotate-ca --dry-run=false",
            "talosctl patch mc -p @patch.yaml",
        ):
            with self.subTest(command=command):
                self.assert_command_blocked_by_both(command)

    def test_protected_credential_set_is_shared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "github-push-token.txt"
            claude_payload = {"tool_name": "Edit", "tool_input": {"file_path": str(path)}}
            codex_patch = (
                "*** Begin Patch\n"
                "*** Update File: github-push-token.txt\n"
                "@@\n-old\n+new\n"
                "*** End Patch\n"
            )
            codex_payload = {
                "tool_name": "apply_patch",
                "tool_input": {"command": codex_patch},
                "cwd": str(root),
            }
            claude = run_hook(CLAUDE / "guard_sops.py", claude_payload)
            codex = run_hook(CODEX, codex_payload, "pre")
            self.assertEqual(claude.returncode, 2, claude.stderr)
            self.assertEqual(codex.returncode, 2, codex.stderr)

    def test_encrypted_sops_edit_is_blocked_by_both_adapters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "secret.sops.yaml"
            path.write_text("value: ENC[AES256_GCM,data:test]\nsops:\n", encoding="utf-8")
            claude_payload = {"tool_name": "Edit", "tool_input": {"file_path": str(path)}}
            codex_patch = (
                "*** Begin Patch\n"
                "*** Update File: secret.sops.yaml\n"
                "@@\n-old\n+new\n"
                "*** End Patch\n"
            )
            codex_payload = {
                "tool_name": "apply_patch",
                "tool_input": {"command": codex_patch},
                "cwd": str(root),
            }
            claude = run_hook(CLAUDE / "guard_sops.py", claude_payload)
            codex = run_hook(CODEX, codex_payload, "pre")
            self.assertEqual(claude.returncode, 2, claude.stderr)
            self.assertEqual(codex.returncode, 2, codex.stderr)

    def test_tailnet_literal_is_blocked_by_both_adapters(self) -> None:
        host = "real-tailnet" + ".ts.net"
        env = {"ANTON_TAILNET_NAME": "real-tailnet"}
        claude_payload = {"tool_name": "Edit", "tool_input": {"new_string": host}}
        codex_patch = f"*** Begin Patch\n*** Add File: docs/example.md\n+{host}\n*** End Patch\n"
        codex_payload = {
            "tool_name": "apply_patch",
            "tool_input": {"command": codex_patch},
            "cwd": str(REPO),
        }
        claude = run_hook(CLAUDE / "guard_tailnet.py", claude_payload, env=env)
        codex = run_hook(CODEX, codex_payload, "pre", env=env)
        self.assertEqual(claude.returncode, 2, claude.stderr)
        self.assertEqual(codex.returncode, 2, codex.stderr)

    @unittest.skipUnless(shutil.which("yq"), "yq is required for YAML adapter parity")
    def test_invalid_yaml_is_blocked_by_both_adapters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "kubernetes" / "apps" / "broken.yaml"
            path.parent.mkdir(parents=True)
            path.write_text("key: [\n", encoding="utf-8")
            claude_payload = {
                "tool_name": "Edit",
                "tool_input": {"file_path": str(path)},
                "cwd": str(root),
            }
            codex_patch = (
                "*** Begin Patch\n"
                "*** Update File: kubernetes/apps/broken.yaml\n"
                "@@\n-key: []\n+key: [\n"
                "*** End Patch\n"
            )
            codex_payload = {
                "tool_name": "apply_patch",
                "tool_input": {"command": codex_patch},
                "cwd": str(root),
            }
            claude = run_hook(CLAUDE / "validate_yaml.py", claude_payload)
            codex = run_hook(CODEX, codex_payload, "post")
            self.assertEqual(claude.returncode, 2, claude.stderr)
            self.assertEqual(codex.returncode, 2, codex.stderr)

    def test_invalid_plan_status_is_blocked_by_both_adapters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "docs" / "operations" / "platform-work" / "plans" / "0001-example.md"
            path.parent.mkdir(parents=True)
            path.write_text("---\nstatus: mystery\n---\n", encoding="utf-8")
            claude_payload = {
                "tool_name": "Edit",
                "tool_input": {"file_path": str(path)},
                "cwd": str(root),
            }
            codex_patch = (
                "*** Begin Patch\n"
                "*** Update File: docs/operations/platform-work/plans/0001-example.md\n"
                "@@\n-status: draft\n+status: mystery\n"
                "*** End Patch\n"
            )
            codex_payload = {
                "tool_name": "apply_patch",
                "tool_input": {"command": codex_patch},
                "cwd": str(root),
            }
            claude = run_hook(CLAUDE / "validate_plan_status.py", claude_payload)
            codex = run_hook(CODEX, codex_payload, "post")
            self.assertEqual(claude.returncode, 2, claude.stderr)
            self.assertEqual(codex.returncode, 2, codex.stderr)

    def test_allows_read_only_secret_listing_for_both_adapters(self) -> None:
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": "kubectl get secret app-secret -n default"},
            "cwd": str(REPO),
        }
        claude = run_hook(CLAUDE / "guard_secret_leak.py", payload)
        codex = run_hook(CODEX, payload, "pre")
        self.assertEqual(claude.returncode, 0, claude.stderr)
        self.assertEqual(codex.returncode, 0, codex.stderr)

    def test_cluster_mutation_fails_closed_without_expected_context(self) -> None:
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": "kubectl -n network port-forward svc/envoy-internal 8443:443"},
            "cwd": str(REPO),
        }
        env = {"ANTON_KUBE_CONTEXT": "definitely-not-the-current-context"}
        for path, args in ((CLAUDE / "guard_k8s_context.py", ()), (CODEX, ("pre",))):
            result = run_hook(path, payload, *args, env=env)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("context", result.stderr)

    def test_cluster_preflight_resolves_repo_root_from_subdirectory(self) -> None:
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": "kubectl apply -f app.yaml"},
            "cwd": str(REPO / "scripts"),
        }
        env = {"ANTON_KUBE_CONTEXT": "definitely-not-the-current-context"}
        result = run_hook(CODEX, payload, "pre", env=env)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("context", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_destructive_approval_does_not_bypass_context_preflight(self) -> None:
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": "ANTON_DESTRUCTIVE_OK=1 talosctl reset"},
            "cwd": str(REPO),
        }
        env = {"ANTON_TALOS_CONTEXT": "definitely-not-the-current-context"}
        result = run_hook(CODEX, payload, "pre", env=env)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("context", result.stderr)

    def test_codex_subdirectory_patch_resolves_against_event_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".codex").mkdir()
            scripts = root / "scripts"
            scripts.mkdir()
            scripts.joinpath("cluster-targets.json").write_text("{}\n", encoding="utf-8")
            secret = root / "kubernetes" / "apps" / "x" / "secret.sops.yaml"
            secret.parent.mkdir(parents=True)
            secret.write_text("data:\n  password: ENC[AES256,data]\nsops: {}\n", encoding="utf-8")
            patch = (
                "*** Begin Patch\n"
                "*** Update File: ../kubernetes/apps/x/secret.sops.yaml\n"
                "@@\n-data: {}\n+data: {}\n"
                "*** End Patch\n"
            )
            payload = {"tool_name": "apply_patch", "tool_input": {"command": patch}, "cwd": str(scripts)}
            result = run_hook(CODEX, payload, "pre")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("SOPS-encrypted", result.stderr)

    def test_codex_subdirectory_post_validation_uses_repo_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".codex").mkdir()
            scripts = root / "scripts"
            scripts.mkdir()
            scripts.joinpath("cluster-targets.json").write_text("{}\n", encoding="utf-8")
            plan = root / "docs" / "operations" / "platform-work" / "plans" / "0001-test.md"
            plan.parent.mkdir(parents=True)
            plan.write_text("---\nstatus: mystery\n---\n", encoding="utf-8")
            patch = (
                "*** Begin Patch\n"
                "*** Update File: ../docs/operations/platform-work/plans/0001-test.md\n"
                "@@\n-status: draft\n+status: mystery\n"
                "*** End Patch\n"
            )
            payload = {"tool_name": "apply_patch", "tool_input": {"command": patch}, "cwd": str(scripts)}
            result = run_hook(CODEX, payload, "post")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("invalid status", result.stderr)

    def test_codex_blocks_incomplete_flux_app_and_allows_namespace_kustomization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / "kubernetes" / "apps" / "default" / "demo" / "app"
            app.mkdir(parents=True)
            (app / "helmrelease.yaml").write_text(
                "apiVersion: helm.toolkit.fluxcd.io/v2\nkind: HelmRelease\n",
                encoding="utf-8",
            )
            patch = (
                "*** Begin Patch\n"
                "*** Update File: kubernetes/apps/default/demo/app/helmrelease.yaml\n"
                "@@\n-kind: HelmRelease\n+kind: HelmRelease\n"
                "*** End Patch\n"
            )
            payload = {"tool_name": "apply_patch", "tool_input": {"command": patch}, "cwd": str(root)}
            result = run_hook(CODEX, payload, "post")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("required Flux application file is missing", result.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            namespace = root / "kubernetes" / "apps" / "default"
            namespace.mkdir(parents=True)
            (namespace / "kustomization.yaml").write_text(
                "---\nresources:\n  - ./namespace.yaml\n",
                encoding="utf-8",
            )
            patch = (
                "*** Begin Patch\n"
                "*** Update File: kubernetes/apps/default/kustomization.yaml\n"
                "@@\n resources:\n   - ./namespace.yaml\n+  - ./demo/ks.yaml\n"
                "*** End Patch\n"
            )
            payload = {"tool_name": "apply_patch", "tool_input": {"command": patch}, "cwd": str(root)}
            result = run_hook(CODEX, payload, "post")
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
