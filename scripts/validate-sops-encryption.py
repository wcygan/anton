#!/usr/bin/env python3
"""Verify every committed SOPS manifest is encrypted and no plaintext Secret exists.

Runs in `contracts:fast` (pre-push hook and Deploy Gate CI) using only Python
stdlib plus the repo's pinned `yq` binary, with no `age.key` required.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
SCAN_ROOTS = ("bootstrap", "kubernetes", "talos")
YAML_SUFFIXES = (".yaml", ".yml")
ENC_PREFIX = "ENC[AES256_GCM,"


def _parse_yaml_docs(path: Path) -> list[dict[str, Any]]:
    result = subprocess.run(
        ["yq", "eval-all", "-o=json", "[.]", str(path)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise ValueError(f"YAML parse failed: {detail[:200]}")
    raw = json.loads(result.stdout)
    if not isinstance(raw, list):
        return []
    return [doc for doc in raw if isinstance(doc, dict)]


def _iter_scalar_leaves(value: Any, prefix: str = "") -> list[tuple[str, Any]]:
    leaves: list[tuple[str, Any]] = []
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            leaves.extend(_iter_scalar_leaves(child, path))
    elif isinstance(value, list):
        for idx, child in enumerate(value):
            path = f"{prefix}[{idx}]"
            leaves.extend(_iter_scalar_leaves(child, path))
    elif value is not None:
        leaves.append((prefix, value))
    return leaves


def _is_sops_file(rel: Path) -> bool:
    return ".sops." in rel.name


def _candidate_files(root: Path, *, use_git: bool = True) -> list[Path]:
    if use_git and (root / ".git").exists():
        proc = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", *SCAN_ROOTS],
            cwd=root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0:
            files = []
            for line in proc.stdout.splitlines():
                rel = Path(line)
                if rel.suffix in YAML_SUFFIXES and (root / rel).is_file():
                    files.append(rel)
            return sorted(set(files))
    files = []
    for base in SCAN_ROOTS:
        directory = root / base
        if not directory.is_dir():
            continue
        for path in directory.rglob("*"):
            if path.is_file() and path.suffix in YAML_SUFFIXES:
                files.append(path.relative_to(root))
    return sorted(files)


def _check_sops_document(rel: Path, doc: dict[str, Any], errors: list[str]) -> None:
    sops_meta = doc.get("sops")
    if not isinstance(sops_meta, dict):
        errors.append(f"{rel}: missing `sops:` encryption metadata")
        return
    mac = sops_meta.get("mac")
    age = sops_meta.get("age")
    if not isinstance(mac, str) or not mac.startswith(ENC_PREFIX):
        errors.append(f"{rel}: `sops.mac` is missing or not encrypted")
    if not isinstance(age, list) or not age:
        errors.append(f"{rel}: `sops.age` recipients are missing")

    rel_str = rel.as_posix()
    if rel_str.startswith("talos/"):
        payload = {k: v for k, v in doc.items() if k != "sops"}
        if not payload:
            errors.append(f"{rel}: SOPS file contains no encrypted keys")
            return
        for leaf_path, leaf_val in _iter_scalar_leaves(payload):
            if not (isinstance(leaf_val, str) and leaf_val.startswith(ENC_PREFIX)):
                errors.append(f"{rel}: plaintext value at `{leaf_path}` in SOPS file")
    else:
        secret_fields = [field for field in ("data", "stringData") if field in doc and doc[field] is not None]
        if not secret_fields:
            errors.append(f"{rel}: SOPS Secret manifest has neither `data` nor `stringData`")
            return
        for field in secret_fields:
            for leaf_path, leaf_val in _iter_scalar_leaves(doc[field], field):
                if not (isinstance(leaf_val, str) and leaf_val.startswith(ENC_PREFIX)):
                    errors.append(f"{rel}: plaintext value at `{leaf_path}` in SOPS file")


def _check_plaintext_secret(rel: Path, doc: dict[str, Any], errors: list[str]) -> None:
    if doc.get("kind") != "Secret":
        return
    api_version = str(doc.get("apiVersion") or "v1")
    if api_version != "v1":
        return
    for field in ("data", "stringData"):
        value = doc.get(field)
        if isinstance(value, dict) and value:
            errors.append(
                f"{rel}: plaintext `kind: Secret` contains `{field}`; encrypt with SOPS (`*.sops.yaml`) or use `ExternalSecret`"
            )


def validate(root: Path, *, use_git: bool = True) -> tuple[list[str], int]:
    errors: list[str] = []
    sops_count = 0
    for rel in _candidate_files(root, use_git=use_git):
        path = root / rel
        try:
            docs = _parse_yaml_docs(path)
        except ValueError as exc:
            errors.append(f"{rel}: {exc}")
            continue
        if _is_sops_file(rel):
            sops_count += 1
            if not docs:
                errors.append(f"{rel}: empty SOPS file")
                continue
            for doc in docs:
                _check_sops_document(rel, doc, errors)
        else:
            for doc in docs:
                _check_plaintext_secret(rel, doc, errors)
    return errors, sops_count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--no-git", action="store_true")
    args = parser.parse_args(argv)
    errors, sops_count = validate(args.root.resolve(), use_git=not args.no_git)
    if errors:
        print("SOPS encryption contract: FAIL", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print(f"SOPS encryption contract: PASS ({sops_count} encrypted files verified)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
