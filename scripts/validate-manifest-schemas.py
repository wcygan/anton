#!/usr/bin/env python3
"""Validate Anton's Kustomize-rendered manifests against Kubernetes & CRD JSON schemas.

Runs `kustomize build` across `kubernetes/flux/cluster`, every active app under
`kubernetes/apps/*/*/app`, every namespace-level manifest under
`kubernetes/apps/*/*.yaml` (excluding `kustomization.yaml`, so `namespace.yaml`
and `artifactgenerator.yaml` are both validated), and every `ks.yaml`,
substitutes Flux `postBuild` placeholders with deterministic dummy values (no
secrets required), and pipes the stream into `kubeconform --strict` pinned to
the Kubernetes version in `talos/talenv.yaml`.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TALENV_RELATIVE = Path("talos") / "talenv.yaml"
CRD_CATALOG = (
    "https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/"
    "{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"
)
_POSTBUILD_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?=([^}]*))?\}")
_K8S_VERSION_RE = re.compile(r"(?m)^\s*kubernetesVersion:\s*['\"]?([^'\"\s#]+)['\"]?")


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


def read_kubernetes_version(root: Path = ROOT) -> str:
    """Read kubernetesVersion from talos/talenv.yaml and strip any leading 'v'."""

    talenv = root / TALENV_RELATIVE
    if not talenv.is_file():
        raise RuntimeError(f"missing {talenv}")
    match = _K8S_VERSION_RE.search(talenv.read_text(encoding="utf-8"))
    if not match:
        raise RuntimeError(f"kubernetesVersion not found in {talenv}")
    version = match.group(1).lstrip("v")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise RuntimeError(f"invalid kubernetesVersion {match.group(1)!r} in {talenv}")
    return version


def resolve_cache_dir(cli_cache_dir: Path | None) -> Path | None:
    """Return the CLI cache dir if given, else KUBECONFORM_CACHE_DIR if non-empty."""

    if cli_cache_dir is not None:
        return cli_cache_dir
    env_cache = os.environ.get("KUBECONFORM_CACHE_DIR", "").strip()
    return Path(env_cache) if env_cache else None


def collect_manifests(root: Path) -> str:
    chunks: list[str] = []
    cluster_dir = root / "kubernetes" / "flux" / "cluster"
    if cluster_dir.is_dir():
        chunks.append(_kustomize_build(cluster_dir))
    apps_root = root / "kubernetes" / "apps"
    if apps_root.is_dir():
        for ns_file in sorted(apps_root.glob("*/*.yaml")):
            if ns_file.name == "kustomization.yaml":
                continue
            chunks.append(ns_file.read_text(encoding="utf-8"))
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


def validate_stream(
    yaml_stream: str,
    *,
    kubernetes_version: str | None = None,
    cache_dir: Path | None = None,
) -> tuple[int, str, str]:
    argv = [
        "kubeconform",
        "--strict",
        "--summary",
        "--skip",
        "Secret",
        "-schema-location",
        "default",
        "-schema-location",
        CRD_CATALOG,
    ]
    if kubernetes_version:
        argv.extend(["-kubernetes-version", kubernetes_version])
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
    root = args.root.resolve()
    cache_dir = resolve_cache_dir(args.cache_dir)
    try:
        kubernetes_version = read_kubernetes_version(root)
        stream = collect_manifests(root)
    except RuntimeError as exc:
        print(f"Manifest schema contract: FAIL ({exc})", file=sys.stderr)
        return 1
    rc, stdout, stderr = validate_stream(
        stream,
        kubernetes_version=kubernetes_version,
        cache_dir=cache_dir,
    )
    if rc != 0:
        print("Manifest schema contract: FAIL", file=sys.stderr)
        if stdout.strip():
            print(stdout.strip(), file=sys.stderr)
        if stderr.strip():
            print(stderr.strip(), file=sys.stderr)
        return 1
    summary = stdout.strip().splitlines()[-1] if stdout.strip() else "OK"
    print(f"Manifest schema contract: PASS (k8s {kubernetes_version}; {summary})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
