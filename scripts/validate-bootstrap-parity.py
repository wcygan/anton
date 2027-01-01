#!/usr/bin/env python3
"""Check the resolved Helmfile plan against Flux without fetching charts."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGES = {
    "00-crds.yaml": ["network/cloudflare-dns", "network/envoy-gateway"],
    "01-apps.yaml": [
        "kube-system/cilium", "kube-system/coredns", "cert-manager/cert-manager",
        "flux-system/flux-operator", "flux-system/flux-instance",
    ],
}


def read_yaml(data: bytes):
    return json.loads(subprocess.check_output(["yq", "-o=json", ".", "-"], input=data, timeout=15))


def validate(root: Path) -> None:
    for stage, expected in STAGES.items():
        path = root / "bootstrap" / "helmfile.d" / stage
        plan = subprocess.check_output(
            ["helmfile", "--file", str(path), "build", "--skip-charts", "--embed-values"],
            cwd=root, env={**os.environ, "KUBECONFIG": os.devnull}, timeout=30,
        )
        releases = read_yaml(plan)["releases"]
        if [f"{r['namespace']}/{r['name']}" for r in releases] != expected:
            raise ValueError(f"{stage}: unexpected bootstrap releases or ordering")
        for index, (name, release) in enumerate(zip(expected, releases)):
            needs = [expected[index - 1]] if stage == "01-apps.yaml" and index else []
            if release.get("needs", []) != needs:
                raise ValueError(f"{name}: expected needs {needs}")
            source = root / "kubernetes" / "apps" / name / "app" / "helmrelease.yaml"
            hr = read_yaml(source.read_bytes())
            chart = hr["spec"]["chart"]
            if hr["kind"] != "HelmRelease" or hr["metadata"]["name"] != release["name"]:
                raise ValueError(f"{name}: expected the matching HelmRelease")
            if chart["kind"] != "OCIRepository" or not chart["spec"]["url"].startswith("oci://"):
                raise ValueError(f"{name}: expected an inline OCIRepository")
            fields = {
                "chart": chart["spec"]["url"],
                "version": chart["spec"]["ref"]["tag"],
                "values": [hr["spec"]["values"]],
            }
            for field, value in fields.items():
                if release.get(field) != value:
                    raise ValueError(f"{name}: bootstrap {field} mismatch with Flux")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    try:
        validate(parser.parse_args().root.resolve())
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f"Bootstrap parity contract: FAIL ({exc})")
    print(f"Bootstrap parity contract: PASS ({sum(map(len, STAGES.values()))} releases)")
