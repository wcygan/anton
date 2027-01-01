"""Exercise Helmfile's real template evaluation without fetching any charts."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
VALIDATOR = REPO / "scripts/validate-bootstrap-parity.py"


class BootstrapParityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.stages = self.root / "bootstrap/helmfile.d"
        shutil.copytree(REPO / "bootstrap/helmfile.d", self.stages)
        # No SOPS payloads or kubeconfig in the fixture.
        for hr in REPO.glob("kubernetes/apps/*/*/app/helmrelease.yaml"):
            dest = self.root / hr.relative_to(REPO)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(hr, dest)
        self.dns = self.root / "kubernetes/apps/network/cloudflare-dns/app/helmrelease.yaml"

    def validate(self, failure=None):
        result = subprocess.run([sys.executable, str(VALIDATOR), "--root", str(self.root)],
                                text=True, capture_output=True, timeout=30)
        if failure is None:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("7 releases", result.stdout)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(failure, result.stderr)

    def test_follows_flux_chart_and_values_changes_offline(self):
        subprocess.run(["yq", "-i", '.spec.chart.spec.url = "oci://example.invalid/chart" | '
                        '.spec.chart.spec.ref.tag = "9.8.7" | .spec.values.policy = "create-only"',
                        str(self.dns)], check=True)
        self.validate()

    def test_crd_stage_cannot_override_flux_version(self):
        subprocess.run(["yq", "-i", '.releases[0].version = "9.8.7"',
                        str(self.stages / "00-crds.yaml")], check=True)
        self.validate("bootstrap version mismatch with Flux")

    def test_crd_stage_cannot_drop_values(self):
        subprocess.run(["yq", "-i", 'del(.templates.flux.values)',
                        str(self.stages / "templates/flux.yaml")], check=True)
        self.validate("bootstrap values mismatch with Flux")

    def test_missing_chart_tag_fails_closed(self):
        subprocess.run(["yq", "-i", 'del(.spec.chart.spec.ref.tag)', str(self.dns)], check=True)
        self.validate("tag")

    def test_missing_helmrelease_cannot_fall_back_to_another_source(self):
        self.dns.unlink()
        self.validate("helmrelease.yaml")

    def test_dependency_order_is_required(self):
        subprocess.run(["yq", "-i", 'del(.releases[2].needs)',
                        str(self.stages / "01-apps.yaml")], check=True)
        self.validate("cert-manager/cert-manager: expected needs")

    def test_neither_stage_can_silently_lose_a_release(self):
        for name in ("00-crds.yaml", "01-apps.yaml"):
            with self.subTest(stage=name):
                stage = self.stages / name
                subprocess.run(["yq", "-i", 'del(.releases[-1])', str(stage)], check=True)
                self.validate(f"{name}: unexpected bootstrap releases")
                shutil.copyfile(REPO / "bootstrap/helmfile.d" / name, stage)
