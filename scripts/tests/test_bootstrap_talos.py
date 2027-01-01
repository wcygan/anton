"""Exercise the actual Task wrapper in an isolated tree with fake Talos clients."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TALOSCTL = r"""
echo "$*" >> "$CALLS"
case "$*" in
    apply-config*) test "$FAULT" != apply ;;
    *"get machinestatus"*) echo 'spec: {stage: booting}' ;;
    *"get timestatus"*)
        if test "$FAULT" = stalled; then
            echo 'spec: {synced: false}'
        elif test "$FAULT" = clock && ! test -f "$HOME/checked"; then
            touch "$HOME/checked"
            echo 'spec: {synced: false}'
        else
            echo 'spec: {synced: true}'
        fi ;;
    *" bootstrap") test "$FAULT" != bootstrap ;;
    *" kubeconfig "*) exit 0 ;;
    *) exit 99 ;;
esac
"""


class TalosBootstrapTests(unittest.TestCase):
    def bootstrap(self, fault):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copy(REPO / "Taskfile.yaml", root)
            shutil.copytree(REPO / ".taskfiles", root / ".taskfiles")
            if fault == "stalled":
                # Exercise Task's own deadline without waiting ten minutes.
                taskfile = root / ".taskfiles/bootstrap/Taskfile.yaml"
                taskfile.write_text(taskfile.read_text().replace("timeout: 10m", "timeout: 500ms"))
            (root / "talos").mkdir()
            (root / "talos/talconfig.yaml").write_text(
                "clusterName: fixture\nnodes:\n"
                "  - {hostname: one, ipAddress: 192.0.2.1, controlPlane: true}\n"
                "  - {hostname: two, ipAddress: 192.0.2.2, controlPlane: true}\n"
            )
            for name in (".sops.yaml", "age.key", "talos/talsecret.sops.yaml", "talos/talenv.sops.yaml"):
                if name != fault:
                    (root / name).write_text("fixture")
            tools = root / "bin"
            tools.mkdir()
            for name, body in {"uv": "exit 0", "sops": "exit 99", "openssl": "exit 99",
                               "sleep": "exit 0", "talosctl": TALOSCTL}.items():
                path = tools / name
                path.write_text("#!/bin/sh\n" + body)
                path.chmod(0o755)
            (tools / "yq").symlink_to(shutil.which("yq"))
            calls = root / "calls"
            env = dict(PATH=f"{tools}:/usr/bin:/bin", HOME=directory, CALLS=str(calls), FAULT=fault,
                       SOPS_AGE_KEY_FILE=str(root / "age.key"))
            result = subprocess.run([shutil.which("task"), "--silent", "bootstrap:talos"],
                                    env=env, cwd=root, capture_output=True, text=True, timeout=5)
            return result, calls.read_text() if calls.exists() else ""

    def test_missing_identity_stops_before_any_talos_command(self):
        for path in ("talos/talsecret.sops.yaml", "talos/talenv.sops.yaml"):
            with self.subTest(path=path):
                result, calls = self.bootstrap(path)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Restore the encrypted Talos inputs", result.stderr)
                self.assertEqual(calls, "")

    def test_only_readiness_is_retried(self):
        result, calls = self.bootstrap("clock")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls.count("apply-config"), 2)
        self.assertEqual(calls.count("get timestatus"), 2)
        self.assertEqual(calls.count(" bootstrap\n"), 1)
        self.assertIn("--nodes 192.0.2.1 --endpoints 192.0.2.1 bootstrap", calls)
        self.assertIn(" kubeconfig ", calls)

    def test_stalled_clock_times_out_without_bootstrapping(self):
        result, calls = self.bootstrap("stalled")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("timeout exceeded", result.stderr)
        self.assertIn("get timestatus", calls)
        self.assertNotIn(" bootstrap\n", calls)
        self.assertNotIn(" kubeconfig ", calls)

    def test_failed_apply_or_bootstrap_stops_the_task(self):
        for fault in ("apply", "bootstrap"):
            with self.subTest(fault=fault):
                result, calls = self.bootstrap(fault)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls.count("apply-config"), 1 if fault == "apply" else 2)
                self.assertEqual(calls.count(" bootstrap\n"), int(fault == "bootstrap"))
                self.assertNotIn(" kubeconfig ", calls)
