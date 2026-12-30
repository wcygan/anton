#!/usr/bin/env python3
"""Run Anton's static contract checks in parallel with clear failure reporting."""

from __future__ import annotations

import concurrent.futures
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path


CHECKS: tuple[tuple[str, list[str]], ...] = (
    ("sops-encryption", [sys.executable, "scripts/validate-sops-encryption.py"]),
    ("public-privacy", [sys.executable, "scripts/validate-public-privacy.py"]),
    ("documentation", [sys.executable, "scripts/validate-documentation.py"]),
    ("flux-contract", [sys.executable, "scripts/validate-flux-contract.py"]),
    ("flux-postbuild", [sys.executable, "scripts/validate-flux-postbuild-contract.py"]),
    ("external-secret", [sys.executable, "scripts/validate-external-secret-contract.py"]),
    ("target-contract", [sys.executable, "scripts/validate-target-contract.py"]),
    ("bootstrap-parity", [sys.executable, "scripts/validate-bootstrap-parity.py"]),
    ("talos-genconfig", [sys.executable, "scripts/talos-genconfig.py", "--check-offline"]),
    ("actionlint", ["actionlint"]),
    ("zizmor", ["zizmor", "--offline", ".github/workflows/"]),
)


@dataclass(frozen=True)
class CheckResult:
    name: str
    command: list[str]
    returncode: int
    stdout: str
    stderr: str
    elapsed: float


def run_check(name: str, command: list[str], cwd: Path) -> CheckResult:
    started = time.perf_counter()
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        returncode = completed.returncode
        stdout = completed.stdout
        stderr = completed.stderr
    except OSError as exc:
        returncode = 127
        stdout = ""
        stderr = f"failed to execute {command[0]}: {exc}\n"
    elapsed = time.perf_counter() - started
    return CheckResult(name, command, returncode, stdout, stderr, elapsed)


def main() -> int:
    cwd = Path.cwd()
    started = time.perf_counter()
    max_workers = min(len(CHECKS), max(4, os.cpu_count() or 4))
    results: dict[str, CheckResult] = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_to_name = {
            pool.submit(run_check, name, command, cwd): name for name, command in CHECKS
        }
        for future in concurrent.futures.as_completed(future_to_name):
            result = future.result()
            results[result.name] = result

    ordered = [results[name] for name, _ in CHECKS]
    failures = [result for result in ordered if result.returncode != 0]
    total_elapsed = time.perf_counter() - started

    if failures:
        for result in failures:
            print(
                f"FAIL {result.name} (exit {result.returncode}, {result.elapsed:.2f}s): "
                f"{' '.join(result.command)}",
                file=sys.stderr,
            )
            if result.stdout.strip():
                print(result.stdout.rstrip(), file=sys.stderr)
            if result.stderr.strip():
                print(result.stderr.rstrip(), file=sys.stderr)
        print(
            f"contracts:fast failed: {len(failures)}/{len(ordered)} check(s) failed "
            f"in {total_elapsed:.2f}s",
            file=sys.stderr,
        )
        return 1

    slowest = max(ordered, key=lambda item: item.elapsed)
    print(
        f"contracts:fast passed: {len(ordered)}/{len(ordered)} checks in {total_elapsed:.2f}s "
        f"(slowest: {slowest.name} {slowest.elapsed:.2f}s)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
