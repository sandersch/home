#!/usr/bin/env python3
"""Verify every tracked Kubernetes Secret is SOPS-encrypted and no age private key is committed."""
import argparse
from pathlib import Path
import re
import subprocess
import sys

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ENC_PREFIX = "ENC[AES256_GCM,"
AGE_KEY_MARKER = "AGE-SECRET-KEY-1"
AGE_KEY_RE = re.compile(r"AGE-SECRET-KEY-1[A-Z0-9]{10,}")
EXCLUDED_PREFIXES = ("runbooks/version-management/fixtures/",)


class TolerantSafeLoader(yaml.SafeLoader):
    """SafeLoader that accepts application-specific YAML tags such as Home Assistant !include."""


def _construct_unknown_tag(loader: yaml.SafeLoader, tag_suffix: str, node: yaml.Node) -> object:
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    return None


TolerantSafeLoader.add_multi_constructor("!", _construct_unknown_tag)


def tracked_files(root: Path, use_git: bool) -> list[Path]:
    if use_git:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            check=True,
            capture_output=True,
        )
        paths = [root / p.decode("utf-8", errors="surrogateescape") for p in result.stdout.split(b"\0") if p]
        return [p for p in paths if p.is_file()]
    return sorted(p for p in root.rglob("*") if p.is_file() and ".git" not in p.parts)


def check_encrypted_mapping(mapping: object, location: str, errors: list[str]) -> None:
    if mapping is None:
        return
    if not isinstance(mapping, dict):
        errors.append(f"{location}: expected mapping, got {type(mapping).__name__}")
        return
    for key, value in mapping.items():
        if isinstance(value, dict):
            check_encrypted_mapping(value, f"{location}.{key}", errors)
        elif not isinstance(value, str) or not value.startswith(ENC_PREFIX):
            errors.append(f"{location}.{key}: plaintext or unencrypted secret value")


def check_repo(root: Path, use_git: bool = True) -> tuple[int, list[str]]:
    errors: list[str] = []
    secret_count = 0

    for path in tracked_files(root, use_git):
        relative = path.relative_to(root).as_posix()
        if relative.startswith(EXCLUDED_PREFIXES):
            continue

        if path.name == "age.key" or path.name.endswith(".age.key"):
            errors.append(f"{relative}: private age key file must never be tracked in git")
            continue

        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue

        if AGE_KEY_MARKER in text and AGE_KEY_RE.search(text):
            errors.append(f"{relative}: contains a plaintext age private key token")

        if path.suffix.lower() not in {".yaml", ".yml"}:
            continue

        try:
            docs = list(yaml.load_all(text, Loader=TolerantSafeLoader))
        except yaml.YAMLError as exc:
            errors.append(f"{relative}: invalid YAML: {exc}")
            continue

        for index, doc in enumerate(docs):
            if not isinstance(doc, dict) or doc.get("kind") != "Secret":
                continue
            secret_count += 1
            loc = f"{relative}[{index}]"
            sops_meta = doc.get("sops")
            if not isinstance(sops_meta, dict) or not sops_meta.get("age") or not sops_meta.get("mac"):
                errors.append(f"{loc}: Kubernetes Secret is missing SOPS age/mac encryption metadata")
            for field in ("data", "stringData"):
                if field in doc:
                    check_encrypted_mapping(doc[field], f"{loc}.{field}", errors)

    return secret_count, errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    parser.add_argument("--no-git", action="store_true", help="Scan filesystem instead of git ls-files")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    count, errors = check_repo(args.root.resolve(), use_git=not args.no_git)
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    if not args.quiet:
        print(f"SOPS secret audit passed ({count} encrypted Secret manifests, 0 plaintext leaks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
