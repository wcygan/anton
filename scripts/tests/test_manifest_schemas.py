"""Unit tests for kubeconform manifest schema validation."""

from __future__ import annotations

import importlib.util
import shutil
import unittest
from pathlib import Path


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
        rc, stdout, stderr = MOD.validate_stream(bad)
        self.assertNotEqual(rc, 0, stdout + stderr)
        self.assertIn("bogusFieldThatDoesNotExist", stdout + stderr)


if __name__ == "__main__":
    unittest.main()
