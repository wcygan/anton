"""Unit tests for bootstrap Helmfile <-> Flux OCIRepository parity validation."""

from __future__ import annotations

import importlib.util
import shutil
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "validate_bootstrap_parity", REPO / "scripts" / "validate-bootstrap-parity.py"
)
MOD = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MOD)


def _write_fixture(
    root: Path,
    *,
    helmfile_version: str = "1.2.3",
    oci_tag: str = "1.2.3",
    helmfile_chart: str = "oci://ghcr.io/example/charts/demo",
    oci_url: str = "oci://ghcr.io/example/charts/demo",
    include_oci: bool = True,
    inline_oci: bool = False,
    include_template: bool = True,
    include_helmrelease: bool = True,
    include_spec_values: bool = True,
) -> None:
    helmfile = root / "bootstrap" / "helmfile.d" / "01-apps.yaml"
    helmfile.parent.mkdir(parents=True, exist_ok=True)
    helmfile.write_text(
        "releases:\n"
        "  - name: demo\n"
        "    namespace: kube-system\n"
        f"    chart: {helmfile_chart}\n"
        f"    version: {helmfile_version}\n"
        "    values: ['./templates/values.yaml.gotmpl']\n",
        encoding="utf-8",
    )
    if include_template:
        tpl = root / "bootstrap" / "helmfile.d" / "templates" / "values.yaml.gotmpl"
        tpl.parent.mkdir(parents=True, exist_ok=True)
        tpl.write_text(
            '{{ (fromYaml (readFile (printf "../../../kubernetes/apps/%s/%s/app/helmrelease.yaml" .Release.Namespace .Release.Name))).spec.values | toYaml }}\n',
            encoding="utf-8",
        )
    app_dir = root / "kubernetes" / "apps" / "kube-system" / "demo" / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    if include_oci:
        (app_dir / "ocirepository.yaml").write_text(
            "apiVersion: source.toolkit.fluxcd.io/v1\n"
            "kind: OCIRepository\n"
            "metadata:\n"
            "  name: demo\n"
            "spec:\n"
            "  ref:\n"
            f"    tag: {oci_tag}\n"
            f"  url: {oci_url}\n",
            encoding="utf-8",
        )
    if include_helmrelease:
        chart_block = (
            "  chart:\n"
            "    kind: OCIRepository\n"
            "    spec:\n"
            f"      url: {oci_url}\n"
            "      ref:\n"
            f"        tag: {oci_tag}\n"
            if inline_oci
            else ""
        )
        body = (
            "apiVersion: helm.toolkit.fluxcd.io/v2\n"
            "kind: HelmRelease\n"
            "metadata:\n"
            "  name: demo\n"
            "spec:\n"
            + chart_block
            + ("  values:\n    replicaCount: 1\n" if include_spec_values else "  interval: 1h\n")
        )
        (app_dir / "helmrelease.yaml").write_text(body, encoding="utf-8")


@unittest.skipUnless(shutil.which("yq"), "yq is required for bootstrap parity checks")
class BootstrapParityContractTests(unittest.TestCase):
    def test_committed_repository_passes(self) -> None:
        errors, checked = MOD.validate(REPO)
        self.assertEqual(errors, [], "\n".join(errors))
        self.assertEqual(checked, 5)

    def test_matching_fixture_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root)
            errors, checked = MOD.validate(root)
            self.assertEqual(errors, [])
            self.assertEqual(checked, 1)

    def test_inline_oci_matching_fixture_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, include_oci=False, inline_oci=True)
            errors, checked = MOD.validate(root)
            self.assertEqual(errors, [])
            self.assertEqual(checked, 1)

    def test_inline_oci_rejects_version_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(
                root,
                include_oci=False,
                inline_oci=True,
                helmfile_version="1.2.3",
                oci_tag="1.2.4",
            )
            errors, _ = MOD.validate(root)
            self.assertTrue(
                any("bootstrap version `1.2.3`" in e and "1.2.4" in e for e in errors), errors
            )

    def test_inline_oci_rejects_chart_url_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(
                root,
                include_oci=False,
                inline_oci=True,
                oci_url="oci://ghcr.io/other/charts/demo",
            )
            errors, _ = MOD.validate(root)
            self.assertTrue(
                any("bootstrap chart" in e and "spec.chart.spec.url" in e for e in errors), errors
            )

    def test_rejects_version_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, helmfile_version="1.2.3", oci_tag="1.2.4")
            errors, _ = MOD.validate(root)
            self.assertTrue(any("bootstrap version `1.2.3`" in e and "1.2.4" in e for e in errors), errors)

    def test_rejects_chart_url_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, oci_url="oci://ghcr.io/other/charts/demo")
            errors, _ = MOD.validate(root)
            self.assertTrue(any("bootstrap chart" in e and "spec.url" in e for e in errors), errors)

    def test_rejects_missing_ocirepository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, include_oci=False)
            errors, _ = MOD.validate(root)
            self.assertTrue(any("missing Flux OCIRepository" in e for e in errors), errors)

    def test_rejects_missing_values_template(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, include_template=False)
            errors, _ = MOD.validate(root)
            self.assertTrue(any("missing values template" in e for e in errors), errors)

    def test_rejects_missing_referenced_helmrelease(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, include_helmrelease=False)
            errors, _ = MOD.validate(root)
            self.assertTrue(any("references missing file" in e and "helmrelease.yaml" in e for e in errors), errors)

    def test_rejects_helmrelease_missing_spec_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fixture(root, include_spec_values=False)
            errors, _ = MOD.validate(root)
            self.assertTrue(any("missing `spec.values`" in e for e in errors), errors)


if __name__ == "__main__":
    unittest.main()
