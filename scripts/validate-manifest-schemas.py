#!/usr/bin/env python3
"""Validate Anton's Kustomize-rendered manifests against Kubernetes & CRD JSON schemas.

Runs `kustomize build` across `kubernetes/flux/cluster`, every active app under
`kubernetes/apps/*/*/app`, and every `ks.yaml`, substitutes Flux `postBuild`
placeholders with deterministic dummy values (no secrets required), and pipes
the stream into `kubeconform --strict`.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CRD_CATALOG = (
    "https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/"
    "{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"
)
_POSTBUILD_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?=([^}]*))?\}")


def substitute_dummy_postbuild(text: str) -> str:
    """Replace Flux postBuild ${VAR} placeholders with schema-valid dummy values."""

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        default = match.group(2)
        if default:
            return default
        if "URL" in name:
            return "https://example.invalid/repo.git"
        if "DOMAIN" in name:
            return "example.invalid"
        if "IP" in name or "ADDR" in name:
            return "192.0.2.1"
        return "dummy-value"

    return _POSTBUILD_VAR.sub(replace, text)


def collect_manifests(root: Path) -> str:
    chunks: list[str] = []
    cluster_dir = root / "kubernetes" / "flux" / "cluster"
    if cluster_dir.is_dir():
        chunks.append(_kustomize_build(cluster_dir))
    apps_root = root / "kubernetes" / "apps"
    if apps_root.is_dir():
        for kfile in sorted(apps_root.glob("*/*/app/kustomization.yaml")):
            chunks.append(_kustomize_build(kfile.parent))
        for ks_file in sorted(apps_root.glob("*/*/ks.yaml")):
            chunks.append(ks_file.read_text(encoding="utf-8"))
    return substitute_dummy_postbuild("\n---\n".join(chunks) + "\n")


def _kustomize_build(directory: Path) -> str:
    proc = subprocess.run(
        ["kustomize", "build", str(directory)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"kustomize build {directory} failed: {proc.stderr.strip()[:300]}")
    return proc.stdout


def validate_stream(yaml_stream: str, *, cache_dir: Path | None = None) -> tuple[int, str, str]:
    argv = [
        "kubeconform",
        "--strict",
        "--summary",
        "--ignore-missing-schemas",
        "--skip",
        "Secret",
        "-schema-location",
        "default",
        "-schema-location",
        CRD_CATALOG,
    ]
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        argv.extend(["-cache", str(cache_dir)])
    proc = subprocess.run(
        argv,
        input=yaml_stream,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--cache-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        stream = collect_manifests(args.root.resolve())
    except RuntimeError as exc:
        print(f"Manifest schema contract: FAIL ({exc})", file=sys.stderr)
        return 1
    rc, stdout, stderr = validate_stream(stream, cache_dir=args.cache_dir)
    if rc != 0:
        print("Manifest schema contract: FAIL", file=sys.stderr)
        if stdout.strip():
            print(stdout.strip(), file=sys.stderr)
        if stderr.strip():
            print(stderr.strip(), file=sys.stderr)
        return 1
    summary = stdout.strip().splitlines()[-1] if stdout.strip() else "OK"
    print(f"Manifest schema contract: PASS ({summary})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
