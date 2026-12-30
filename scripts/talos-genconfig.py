#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Generate and validate Anton's Talos machine configs directly via talosctl.

Replaces archived talhelper (v3.1.17) using only Python stdlib + the repo's
pinned talosctl, sops, and yq binaries. Secrets are decrypted only into
ephemeral 0600 temp files and never written to logs or stdout.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "lib"))

from talos_genconfig import GenConfigError, generate_configs  # noqa: E402


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--talos-dir",
        type=Path,
        default=REPO / "talos",
        help="Talos source directory (default: talos/)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        help="Output directory (default: <talos-dir>/clusterconfig)",
    )
    parser.add_argument(
        "--node",
        action="append",
        dest="nodes",
        help="Generate only the named node(s); may be repeated",
    )
    parser.add_argument(
        "--mode",
        default="metal",
        help="Talos validation mode passed to `talosctl validate --mode` (default: metal)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Generate and validate in a temp directory without writing clusterconfig/",
    )
    parser.add_argument(
        "--check-offline",
        action="store_true",
        help="Validate Talos config and patches in CI with ephemeral dummy secrets (no age.key required)",
    )
    parser.add_argument(
        "--no-validate",
        action="store_true",
        help="Skip `talosctl validate` on generated machine configurations",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    sops_env: dict[str, str] = {}
    if "SOPS_AGE_KEY_FILE" not in os.environ and (REPO / "age.key").is_file():
        sops_env["SOPS_AGE_KEY_FILE"] = str(REPO / "age.key")
    try:
        summaries = generate_configs(
            args.talos_dir,
            out_dir=args.out_dir,
            only_nodes=args.nodes,
            validate=not args.no_validate,
            check_only=args.check or args.check_offline,
            offline=args.check_offline,
            talos_mode=args.mode,
            sops_env=sops_env or None,
        )
    except GenConfigError as error:
        print(f"talos-genconfig error: {error}", file=sys.stderr)
        return 1
    for line in summaries:
        print(line)
    if args.check_offline:
        print("offline check mode: validated with ephemeral dummy secrets (no files written)")
    elif args.check:
        print("check mode: no files written")
    else:
        dest = (args.out_dir or (args.talos_dir / "clusterconfig")).resolve()
        print(f"wrote machine configs, os:reader talosconfig, and talosconfig.admin to {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
