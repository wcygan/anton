"""Inputs shared by Anton's Flate runs and manifest schema validation."""

import re
from pathlib import Path

TALENV = "talos/talenv.yaml"
SUPPLY = "scripts/data/flate-cluster-secrets.yaml"
CLUSTER_PATH = "kubernetes/flux/cluster"


def read_kubernetes_version(root: Path) -> str:
    """Read the single top-level release pin from the tree being rendered."""
    path = root / TALENV
    if not path.is_file():
        raise RuntimeError(f"missing {path}")
    values = re.findall(r"(?m)^kubernetesVersion[ \t]*:(.*)$", path.read_text(encoding="utf-8"))
    if len(values) != 1:
        raise RuntimeError(f"expected one kubernetesVersion in {path}")
    match = re.fullmatch(r"""(['"]?)v?([0-9]+\.[0-9]+\.[0-9]+)\1(?:[ \t]+#.*)?""", values[0].strip())
    if not match:
        raise RuntimeError(f"invalid kubernetesVersion in {path}")
    return match[2]


def flate_command(root: Path, operation: str) -> list[str]:
    # Start where the FluxInstance starts. Entering at kubernetes/apps gives
    # each child two producers, the entry path and the cluster-apps Kustomization.
    args = ["flate", operation, "--no-progress", "-p", f"./{CLUSTER_PATH}",
            "--supply", SUPPLY, "--kube-version", read_kubernetes_version(root)]
    if operation != "diff":
        args.append("--strict-substitutions")
    return args
