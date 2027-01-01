#!/usr/bin/env python3
"""Run Anton's local render tests or produce the GitHub pull request diff."""

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

from cluster_render import flate_command  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("test")
    commands.add_parser("diff").add_argument("--base", required=True)
    args = parser.parse_args()
    try:
        command = flate_command(ROOT, args.command)
        if args.command == "diff":
            command.extend(["--base", args.base, "-o", "github"])
        return subprocess.run(command, cwd=ROOT).returncode
    except (OSError, RuntimeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    sys.exit(main())
