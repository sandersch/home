#!/usr/bin/env python3
"""Unit tests for the repository-wide SOPS Secret encryption audit."""
import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location(
    "check_sops_secrets", Path(__file__).with_name("check-sops-secrets.py")
)
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)


class SopsSecretAuditTests(unittest.TestCase):
    def test_accepts_encrypted_secret_and_non_secret_yaml(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "secret.sops.yaml").write_text(
                "apiVersion: v1\n"
                "kind: Secret\n"
                "metadata:\n"
                "  name: demo\n"
                "stringData:\n"
                "  TOKEN: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
                "sops:\n"
                "  age:\n"
                "    - recipient: age1example\n"
                "  mac: ENC[AES256_GCM,data:xyz,iv:123,tag:456,type:str]\n"
            )
            (root / "config.yml").write_text("apiVersion: v1\nkind: ConfigMap\ndata:\n  key: plain\n")
            (root / "ha.yaml").write_text("automation: !include automations.yaml\n")
            count, errors = checker.check_repo(root, use_git=False)
            self.assertEqual(count, 1)
            self.assertEqual(errors, [])

    def test_rejects_plaintext_secret_and_missing_sops_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "plain.yaml").write_text(
                "apiVersion: v1\n"
                "kind: Secret\n"
                "metadata:\n"
                "  name: leak\n"
                "stringData:\n"
                "  TOKEN: super-secret-plaintext\n"
            )
            count, errors = checker.check_repo(root, use_git=False)
            self.assertEqual(count, 1)
            self.assertTrue(any("missing SOPS" in e for e in errors), errors)
            self.assertTrue(any("plaintext or unencrypted" in e for e in errors), errors)

    def test_rejects_partial_plaintext_key_inside_sops_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "partial.sops.yml").write_text(
                "apiVersion: v1\n"
                "kind: Secret\n"
                "metadata:\n"
                "  name: partial\n"
                "data:\n"
                "  GOOD: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
                "  BAD: cGxhaW50ZXh0\n"
                "sops:\n"
                "  age:\n"
                "    - recipient: age1example\n"
                "  mac: ENC[AES256_GCM,data:xyz,iv:123,tag:456,type:str]\n"
            )
            _, errors = checker.check_repo(root, use_git=False)
            self.assertTrue(any("data.BAD" in e for e in errors), errors)

    def test_rejects_tracked_age_key_file_or_token(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "age.key").write_text("placeholder\n")
            fake_token = "AGE-SECRET-" + "KEY-1EXAMPLEKEYDATA123456"
            (root / "notes.md").write_text(f"do not commit {fake_token}\n")
            _, errors = checker.check_repo(root, use_git=False)
            self.assertTrue(any("age.key" in e for e in errors), errors)
            self.assertTrue(any("notes.md" in e for e in errors), errors)


if __name__ == "__main__":
    unittest.main()
