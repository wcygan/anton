"""Unit tests for kubeconform manifest schema validation."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "validate_manifest_schemas", REPO / "scripts" / "validate-manifest-schemas.py"
)
MOD = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MOD)


class ManifestSchemaTests(unittest.TestCase):
    def test_dummy_postbuild_substitution_produces_valid_urls_and_domains(self) -> None:
        raw = (
            "url: ${SECRET_AUXILIARY_GIT_URL:=https://unconfigured.invalid/disabled.git}\n"
            "host: flux-webhook.${SECRET_DOMAIN}\n"
        )
        rendered = MOD.substitute_dummy_postbuild(raw)
        self.assertIn("https://unconfigured.invalid/disabled.git", rendered)
        self.assertIn("flux-webhook.example.invalid", rendered)

    def test_read_kubernetes_version_strips_leading_v(self) -> None:
        version = MOD.read_kubernetes_version(REPO)
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")
        self.assertFalse(version.startswith("v"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            talenv = root / "talos" / "talenv.yaml"
            talenv.parent.mkdir(parents=True)
            talenv.write_text("kubernetesVersion: v1.39.2\n", encoding="utf-8")
            self.assertEqual(MOD.read_kubernetes_version(root), "1.39.2")

    def test_read_kubernetes_version_fails_closed_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "missing"):
                MOD.read_kubernetes_version(Path(tmp))

    def test_version_requires_one_complete_release_pin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            talenv = root / "talos/talenv.yaml"
            talenv.parent.mkdir()
            for value in ("1.41.3", "'v1.41.3'", '"1.41.3" # pin'):
                talenv.write_text(f"kubernetesVersion: {value}\n")
                self.assertEqual(MOD.read_kubernetes_version(root), "1.41.3")
            for content in ("# kubernetesVersion: v1.41.3", "kubernetesVersion: v1.41",
                            "kubernetesVersion: v1.41.3 garbage", "kubernetesVersion: 'v1.41.3",
                            "kubernetesVersion: v1.41.3\nkubernetesVersion: v1.42.0"):
                with self.subTest(content=content), self.assertRaisesRegex(RuntimeError, "kubernetesVersion"):
                    talenv.write_text(content)
                    MOD.read_kubernetes_version(root)

    def test_collect_manifests_includes_namespace_and_artifactgenerator_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ns_dir = root / "kubernetes" / "apps" / "demo"
            ns_dir.mkdir(parents=True)
            (ns_dir / "namespace.yaml").write_text(
                "apiVersion: v1\nkind: Namespace\nmetadata:\n  name: demo\n",
                encoding="utf-8",
            )
            (ns_dir / "artifactgenerator.yaml").write_text(
                "apiVersion: source.extensions.fluxcd.io/v1beta1\nkind: ArtifactGenerator\nmetadata:\n  name: apps\n",
                encoding="utf-8",
            )
            (ns_dir / "kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\nresources:\n  - ./namespace.yaml\n",
                encoding="utf-8",
            )
            stream = MOD.collect_manifests(root)
            self.assertIn("kind: Namespace", stream)
            self.assertIn("kind: ArtifactGenerator", stream)
            self.assertNotIn("kustomize.config.k8s.io/v1beta1", stream)

    def test_resolve_cache_dir_uses_env_and_cli_override(self) -> None:
        with patch.dict(os.environ, {"KUBECONFORM_CACHE_DIR": "/tmp/env-cache"}, clear=True):
            self.assertEqual(MOD.resolve_cache_dir(None), Path("/tmp/env-cache"))
            self.assertEqual(MOD.resolve_cache_dir(Path("/tmp/cli-cache")), Path("/tmp/cli-cache"))
        with patch.dict(os.environ, {"KUBECONFORM_CACHE_DIR": "   "}, clear=True):
            self.assertIsNone(MOD.resolve_cache_dir(None))

    def test_validate_stream_passes_k8s_version_cache_and_strict_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "nested" / "cache"
            fake = subprocess.CompletedProcess(["kubeconform"], 0, "Summary: 1 valid\n", "")
            with patch.object(MOD.subprocess, "run", return_value=fake) as run:
                rc, _, _ = MOD.validate_stream(
                    "apiVersion: v1\nkind: Namespace\n",
                    kubernetes_version="1.38.0",
                    cache_dir=cache_dir,
                )
            self.assertEqual(rc, 0)
            self.assertTrue(cache_dir.is_dir())
            argv = run.call_args.args[0]
            self.assertNotIn("--ignore-missing-schemas", argv)
            self.assertIn("-kubernetes-version", argv)
            self.assertEqual(argv[argv.index("-kubernetes-version") + 1], "1.38.0")
            self.assertIn("-cache", argv)
            self.assertEqual(argv[argv.index("-cache") + 1], str(cache_dir))

    @unittest.skipUnless(shutil.which("kubeconform"), "kubeconform required")
    def test_strict_schema_rejects_unknown_field_in_deployment(self) -> None:
        bad = (
            "apiVersion: apps/v1\n"
            "kind: Deployment\n"
            "metadata:\n"
            "  name: broken\n"
            "spec:\n"
            "  bogusFieldThatDoesNotExist: true\n"
        )
        rc, stdout, stderr = MOD.validate_stream(
            bad, kubernetes_version=MOD.read_kubernetes_version(REPO)
        )
        self.assertNotEqual(rc, 0, stdout + stderr)
        self.assertIn("bogusFieldThatDoesNotExist", stdout + stderr)

    @unittest.skipUnless(shutil.which("kubeconform"), "kubeconform required")
    def test_missing_crd_schema_fails_without_ignore_missing_schemas(self) -> None:
        unknown = (
            "apiVersion: nonexistent.example.invalid/v1\n"
            "kind: MysteryResource\n"
            "metadata:\n"
            "  name: unknown\n"
        )
        rc, stdout, stderr = MOD.validate_stream(
            unknown, kubernetes_version=MOD.read_kubernetes_version(REPO)
        )
        self.assertNotEqual(rc, 0, stdout + stderr)


if __name__ == "__main__":
    unittest.main()
