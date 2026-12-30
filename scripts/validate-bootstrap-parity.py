#!/usr/bin/env python3
"""Verify bootstrap Helmfile releases stay in parity with Flux OCIRepository manifests.

Checks that every release in `bootstrap/helmfile.d/01-apps.yaml`:
1. Matches the chart URL and version tag in `kubernetes/apps/<ns>/<name>/app/ocirepository.yaml`.
2. References existing values template files (e.g. `./templates/values.yaml.gotmpl`).
3. Resolves every `readFile` path inside those values templates to an existing file
   (and for HelmRelease `spec.values` lookups, verifies `spec.values` is present).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
HELMFILE_APPS_RELATIVE = Path("bootstrap") / "helmfile.d" / "01-apps.yaml"
_READFILE_PRINTF_RE = re.compile(
    r'readFile\s*\(\s*printf\s+"([^"]+)"\s+\.Release\.Namespace\s+\.Release\.Name\s*\)'
)
_READFILE_LITERAL_RE = re.compile(r'readFile\s+"([^"]+)"')


def _parse_yaml(path: Path) -> dict[str, Any]:
    proc = subprocess.run(
        ["yq", "-o=json", ".", str(path)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise ValueError(f"YAML parse failed: {detail[:200]}")
    data = json.loads(proc.stdout)
    if not isinstance(data, dict):
        raise ValueError("expected a YAML mapping")
    return data


def _template_readfile_targets(
    template_path: Path,
    *,
    namespace: str,
    name: str,
) -> list[tuple[Path, bool]]:
    """Return resolved (path, expects_spec_values) targets referenced via readFile."""

    text = template_path.read_text(encoding="utf-8")
    expects_spec_values = ".spec.values" in text
    targets: list[tuple[Path, bool]] = []
    for match in _READFILE_PRINTF_RE.finditer(text):
        fmt = match.group(1)
        rel_target = fmt % (namespace, name)
        targets.append(((template_path.parent / rel_target).resolve(), expects_spec_values))
    for match in _READFILE_LITERAL_RE.finditer(text):
        rel_target = match.group(1)
        targets.append(((template_path.parent / rel_target).resolve(), expects_spec_values))
    return targets


def validate(root: Path = ROOT) -> tuple[list[str], int]:
    errors: list[str] = []
    helmfile_path = root / HELMFILE_APPS_RELATIVE
    if not helmfile_path.is_file():
        return [f"missing {HELMFILE_APPS_RELATIVE.as_posix()}"], 0

    try:
        helmfile = _parse_yaml(helmfile_path)
    except ValueError as exc:
        return [f"{HELMFILE_APPS_RELATIVE.as_posix()}: {exc}"], 0

    releases = helmfile.get("releases")
    if not isinstance(releases, list) or not releases:
        return [f"{HELMFILE_APPS_RELATIVE.as_posix()}: `releases` must be a non-empty list"], 0

    checked = 0
    for idx, release in enumerate(releases):
        if not isinstance(release, dict):
            errors.append(f"{HELMFILE_APPS_RELATIVE.as_posix()}: releases[{idx}] must be a mapping")
            continue
        name = release.get("name")
        namespace = release.get("namespace")
        chart = release.get("chart")
        version = release.get("version")
        if not all(isinstance(v, str) and v for v in (name, namespace, chart)):
            errors.append(
                f"{HELMFILE_APPS_RELATIVE.as_posix()}: releases[{idx}] requires string name, namespace, and chart"
            )
            continue
        if version is None or str(version).strip() == "":
            errors.append(f"{HELMFILE_APPS_RELATIVE.as_posix()}: release `{namespace}/{name}` is missing `version`")
            continue
        version_str = str(version).strip()
        checked += 1

        oci_rel = Path("kubernetes") / "apps" / namespace / name / "app" / "ocirepository.yaml"
        oci_path = root / oci_rel
        if not oci_path.is_file():
            errors.append(
                f"release `{namespace}/{name}`: missing Flux OCIRepository `{oci_rel.as_posix()}`"
            )
        else:
            try:
                oci = _parse_yaml(oci_path)
            except ValueError as exc:
                errors.append(f"{oci_rel.as_posix()}: {exc}")
            else:
                spec = oci.get("spec") if isinstance(oci.get("spec"), dict) else {}
                oci_url = spec.get("url")
                ref = spec.get("ref") if isinstance(spec.get("ref"), dict) else {}
                oci_tag = ref.get("tag")
                if oci_url != chart:
                    errors.append(
                        f"release `{namespace}/{name}`: bootstrap chart `{chart}` != "
                        f"`{oci_rel.as_posix()}` spec.url `{oci_url}`"
                    )
                if oci_tag is None or str(oci_tag).strip() != version_str:
                    errors.append(
                        f"release `{namespace}/{name}`: bootstrap version `{version_str}` != "
                        f"`{oci_rel.as_posix()}` spec.ref.tag `{oci_tag}`"
                    )

        values_entries = release.get("values") or []
        if not isinstance(values_entries, list):
            errors.append(f"release `{namespace}/{name}`: `values` must be a list")
            continue
        for entry in values_entries:
            if not isinstance(entry, str):
                continue
            template_path = (helmfile_path.parent / entry).resolve()
            if not template_path.is_file():
                errors.append(
                    f"release `{namespace}/{name}`: missing values template `{entry}`"
                )
                continue
            targets = _template_readfile_targets(
                template_path, namespace=namespace, name=name
            )
            for target_path, expects_spec_values in targets:
                try:
                    display = target_path.relative_to(root.resolve()).as_posix()
                except ValueError:
                    display = str(target_path)
                if not target_path.is_file():
                    errors.append(
                        f"release `{namespace}/{name}`: template `{entry}` references missing file `{display}`"
                    )
                    continue
                if expects_spec_values:
                    try:
                        target_doc = _parse_yaml(target_path)
                    except ValueError as exc:
                        errors.append(f"{display}: {exc}")
                        continue
                    spec = target_doc.get("spec")
                    if not isinstance(spec, dict) or "values" not in spec:
                        errors.append(
                            f"release `{namespace}/{name}`: `{display}` is missing `spec.values` expected by `{entry}`"
                        )

    return errors, checked


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    errors, checked = validate(args.root.resolve())
    if errors:
        print("Bootstrap parity contract: FAIL", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print(f"Bootstrap parity contract: PASS ({checked} bootstrap releases verified)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
