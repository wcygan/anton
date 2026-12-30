"""Unit tests for the SOPS encryption and plaintext-Secret contract."""

from __future__ import annotations

import importlib.util
import shutil
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "validate_sops_encryption", REPO / "scripts" / "validate-sops-encryption.py"
)
MOD = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MOD)


def _write_sops_config(root: Path, recipient: str = "age1example") -> None:
    (root / ".sops.yaml").write_text(
        "creation_rules:\n"
        "  - path_regex: talos/.*\\.sops\\.ya?ml\n"
        f'    age: "{recipient}"\n'
        "  - path_regex: (bootstrap|kubernetes)/.*\\.sops\\.ya?ml\n"
        f'    age: "{recipient}"\n',
        encoding="utf-8",
    )


@unittest.skipUnless(shutil.which("yq"), "yq is required for SOPS encryption checks")
class SopsEncryptionContractTests(unittest.TestCase):
    def test_committed_repository_passes(self) -> None:
        errors, count = MOD.validate(REPO, use_git=True)
        self.assertEqual(errors, [], "\n".join(errors))
        self.assertGreaterEqual(count, 8)

    def test_rejects_decrypted_sops_file_missing_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_sops_config(root)
            target = root / "talos" / "talenv.sops.yaml"
            target.parent.mkdir(parents=True)
            target.write_text("TAILSCALE_AUTHKEY: tskey-auth-plaintext\n", encoding="utf-8")
            errors, count = MOD.validate(root, use_git=False)
            self.assertEqual(count, 1)
            self.assertTrue(any("missing `sops:`" in e for e in errors), errors)

    def test_rejects_partial_plaintext_leaf_in_sops_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_sops_config(root)
            target = root / "kubernetes" / "apps" / "demo" / "secret.sops.yaml"
            target.parent.mkdir(parents=True)
            target.write_text(
                "apiVersion: v1\n"
                "kind: Secret\n"
                "metadata:\n"
                "  name: demo\n"
                "stringData:\n"
                "  good: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
                "  leaked: raw-plaintext-token\n"
                "sops:\n"
                "  age:\n"
                "    - recipient: age1example\n"
                "  mac: ENC[AES256_GCM,data:xyz,iv:123,tag:456,type:str]\n",
                encoding="utf-8",
            )
            errors, _ = MOD.validate(root, use_git=False)
            self.assertTrue(any("plaintext value at `stringData.leaked`" in e for e in errors), errors)

    def test_rejects_plaintext_secret_outside_sops_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_sops_config(root)
            target = root / "kubernetes" / "apps" / "demo" / "secret.yaml"
            target.parent.mkdir(parents=True)
            target.write_text(
                "apiVersion: v1\n"
                "kind: Secret\n"
                "metadata:\n"
                "  name: accidental\n"
                "stringData:\n"
                "  token: oops\n",
                encoding="utf-8",
            )
            errors, _ = MOD.validate(root, use_git=False)
            self.assertTrue(any("plaintext `kind: Secret`" in e for e in errors), errors)

    def test_allows_properly_encrypted_sops_and_externalsecret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_sops_config(root, "age1example")
            sops_file = root / "talos" / "talenv.sops.yaml"
            sops_file.parent.mkdir(parents=True)
            sops_file.write_text(
                "TAILSCALE_AUTHKEY: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
                "sops:\n"
                "  age:\n"
                "    - recipient: age1example\n"
                "  mac: ENC[AES256_GCM,data:xyz,iv:123,tag:456,type:str]\n",
                encoding="utf-8",
            )
            ext = root / "kubernetes" / "apps" / "demo" / "externalsecret.yaml"
            ext.parent.mkdir(parents=True)
            ext.write_text(
                "apiVersion: external-secrets.io/v1\n"
                "kind: ExternalSecret\n"
                "metadata:\n"
                "  name: demo\n",
                encoding="utf-8",
            )
            errors, count = MOD.validate(root, use_git=False)
            self.assertEqual(errors, [])
            self.assertEqual(count, 1)

    def test_rejects_mismatched_age_recipient(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_sops_config(root, "age1expected")
            sops_file = root / "talos" / "talenv.sops.yaml"
            sops_file.parent.mkdir(parents=True)
            sops_file.write_text(
                "TAILSCALE_AUTHKEY: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
                "sops:\n"
                "  age:\n"
                "    - recipient: age1stale\n"
                "  mac: ENC[AES256_GCM,data:xyz,iv:123,tag:456,type:str]\n",
                encoding="utf-8",
            )
            errors, _ = MOD.validate(root, use_git=False)
            self.assertTrue(
                any("do not match `.sops.yaml`" in e and "age1stale" in e and "age1expected" in e for e in errors),
                errors,
            )

    def test_supports_multiple_comma_separated_recipients(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_sops_config(root, "age1first, age1second")
            sops_file = root / "talos" / "talenv.sops.yaml"
            sops_file.parent.mkdir(parents=True)
            sops_file.write_text(
                "TAILSCALE_AUTHKEY: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
                "sops:\n"
                "  age:\n"
                "    - recipient: age1first\n"
                "    - recipient: age1second\n"
                "  mac: ENC[AES256_GCM,data:xyz,iv:123,tag:456,type:str]\n",
                encoding="utf-8",
            )
            errors, count = MOD.validate(root, use_git=False)
            self.assertEqual(errors, [])
            self.assertEqual(count, 1)

            # Removing one required recipient must fail.
            sops_file.write_text(
                "TAILSCALE_AUTHKEY: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
                "sops:\n"
                "  age:\n"
                "    - recipient: age1first\n"
                "  mac: ENC[AES256_GCM,data:xyz,iv:123,tag:456,type:str]\n",
                encoding="utf-8",
            )
            errors, _ = MOD.validate(root, use_git=False)
            self.assertTrue(any("missing=age1second" in e for e in errors), errors)

    def test_rejects_missing_sops_config_when_sops_files_exist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sops_file = root / "talos" / "talenv.sops.yaml"
            sops_file.parent.mkdir(parents=True)
            sops_file.write_text(
                "TAILSCALE_AUTHKEY: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
                "sops:\n"
                "  age:\n"
                "    - recipient: age1example\n"
                "  mac: ENC[AES256_GCM,data:xyz,iv:123,tag:456,type:str]\n",
                encoding="utf-8",
            )
            errors, _ = MOD.validate(root, use_git=False)
            self.assertTrue(any(".sops.yaml is missing" in e for e in errors), errors)


if __name__ == "__main__":
    unittest.main()
