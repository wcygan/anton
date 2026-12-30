#!/usr/bin/env python3
"""Run Anton's unittest modules in parallel using ProcessPoolExecutor."""

from __future__ import annotations

import concurrent.futures
import io
import os
import sys
import time
import unittest
from dataclasses import dataclass
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
TESTS_DIR = REPO / "scripts" / "tests"

# Subprocess-heavy test modules whose individual test methods are fully isolated
# and benefit from per-test parallel execution across worker processes.
SHARD_BY_TEST = frozenset({"test_pre_push_hook", "test_talos_genconfig"})


@dataclass(frozen=True)
class TargetResult:
    target: str
    module: str
    tests_run: int
    failures: int
    errors: int
    skipped: int
    elapsed: float
    ok: bool
    output: str


def _ensure_paths() -> None:
    for entry in (str(REPO), str(TESTS_DIR)):
        if entry not in sys.path:
            sys.path.insert(0, entry)


def _iter_test_ids(suite: unittest.TestSuite) -> list[str]:
    ids: list[str] = []
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            ids.extend(_iter_test_ids(item))
        else:
            ids.append(item.id())
    return ids


def run_target(target: str) -> TargetResult:
    _ensure_paths()
    module = target.split(".", 1)[0]
    started = time.perf_counter()
    stream = io.StringIO()
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromName(target)
    runner = unittest.TextTestRunner(stream=stream, verbosity=1)
    result = runner.run(suite)
    elapsed = time.perf_counter() - started
    return TargetResult(
        target=target,
        module=module,
        tests_run=result.testsRun,
        failures=len(result.failures),
        errors=len(result.errors),
        skipped=len(result.skipped),
        elapsed=elapsed,
        ok=result.wasSuccessful(),
        output=stream.getvalue(),
    )


def discover_modules(argv: list[str]) -> list[str]:
    if argv:
        modules: list[str] = []
        for raw in argv:
            path = Path(raw)
            name = path.stem if path.suffix == ".py" else raw
            modules.append(name)
        return modules
    return sorted(path.stem for path in TESTS_DIR.glob("test_*.py"))


def expand_targets(modules: list[str]) -> list[str]:
    _ensure_paths()
    loader = unittest.TestLoader()
    targets: list[str] = []
    for module in modules:
        if module in SHARD_BY_TEST:
            suite = loader.loadTestsFromName(module)
            test_ids = _iter_test_ids(suite)
            targets.extend(test_ids or [module])
        else:
            targets.append(module)
    return targets


def main(argv: list[str] | None = None) -> int:
    modules = discover_modules(sys.argv[1:] if argv is None else argv)
    if not modules:
        print("run-tests.py: no test modules found under scripts/tests/", file=sys.stderr)
        return 1

    started = time.perf_counter()
    targets = expand_targets(modules)
    max_workers = min(len(targets), max(1, os.cpu_count() or 1))
    results: list[TargetResult] = []

    with concurrent.futures.ProcessPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(run_target, target): target for target in targets}
        for future in concurrent.futures.as_completed(futures):
            results.append(future.result())

    results.sort(key=lambda item: item.target)
    total_tests = sum(item.tests_run for item in results)
    total_failures = sum(item.failures for item in results)
    total_errors = sum(item.errors for item in results)
    total_skipped = sum(item.skipped for item in results)
    failed = [item for item in results if not item.ok]
    total_elapsed = time.perf_counter() - started

    for item in failed:
        print(f"=== FAIL {item.target} ({item.elapsed:.2f}s) ===", file=sys.stderr)
        print(item.output.rstrip(), file=sys.stderr)

    if failed or total_tests == 0:
        print(
            f"FAILED ({total_tests} tests across {len(modules)} modules in {total_elapsed:.2f}s: "
            f"failures={total_failures}, errors={total_errors}, skipped={total_skipped})",
            file=sys.stderr,
        )
        return 1

    slowest = max(results, key=lambda item: item.elapsed)
    skipped_note = f", skipped={total_skipped}" if total_skipped else ""
    print(
        f"OK: ran {total_tests} tests across {len(modules)} modules in {total_elapsed:.2f}s"
        f"{skipped_note} (slowest: {slowest.target} {slowest.elapsed:.2f}s)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
