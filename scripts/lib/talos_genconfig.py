"""Generate and validate Talos machine configurations directly via talosctl.

Replaces archived talhelper (v3.1.17) by driving the pinned `talosctl` binary
directly from `talos/talconfig.yaml`, `talos/talenv.yaml`, SOPS-encrypted
`talos/talenv.sops.yaml` and `talos/talsecret.sops.yaml`, and `talos/patches/`.

Uses only the Python standard library plus the repo's pinned `yq`, `sops`, and
`talosctl` CLIs so it runs identically under `uv run --script` and CI's
`python3 -m unittest` with zero third-party Python wheel dependencies.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence


DEFAULT_ETCD_KEY_NAME = "key3"
_ENV_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class GenConfigError(ValueError):
    """Configuration, environment, or tool failure while generating Talos configs."""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[Sequence[str], str | None, Mapping[str, str] | None], CommandResult]


def run_cmd(
    argv: Sequence[str],
    stdin: str | None = None,
    env: Mapping[str, str] | None = None,
) -> CommandResult:
    merged_env = dict(os.environ)
    if env:
        merged_env.update(env)
    io_kwargs: dict[str, Any] = (
        {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    )
    proc = subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        env=merged_env,
        check=False,
        **io_kwargs,
    )
    return CommandResult(proc.returncode, proc.stdout, proc.stderr)


def _require_ok(result: CommandResult, context: str) -> str:
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or f"exit {result.returncode}").strip()
        raise GenConfigError(f"{context} failed: {detail[:500]}")
    return result.stdout


def yaml_to_docs(text: str, *, runner: Runner = run_cmd) -> list[dict[str, Any]]:
    """Parse single- or multi-document YAML into Python dicts via mikefarah yq."""
    out = _require_ok(
        runner(["yq", "eval-all", "-o=json", "[.]", "-"], text, None),
        "yq YAML->JSON parse",
    )
    raw = json.loads(out)
    if not isinstance(raw, list):
        raise GenConfigError("yq returned unexpected non-list JSON")
    return [doc for doc in raw if isinstance(doc, dict)]


def docs_to_yaml(docs: Sequence[Mapping[str, Any]], *, runner: Runner = run_cmd) -> str:
    """Serialize one or more dicts to canonical multi-document YAML via yq."""
    rendered: list[str] = []
    for doc in docs:
        out = _require_ok(
            runner(["yq", "-P", "."], json.dumps(doc), None),
            "yq JSON->YAML render",
        ).strip()
        if out:
            rendered.append(out)
    return "\n---\n".join(rendered) + "\n"


def substitute_vars(text: str, variables: Mapping[str, str], *, source: str) -> str:
    """Expand ${VAR} placeholders strictly; fail closed on undefined variables."""
    missing: list[str] = []

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in variables:
            missing.append(name)
            return match.group(0)
        return str(variables[name])

    result = _ENV_VAR.sub(replace, text)
    if missing:
        names = ", ".join(sorted(set(missing)))
        raise GenConfigError(f"{source}: undefined template variable(s): {names}")
    return result


def load_env_vars(
    talos_dir: Path,
    *,
    offline: bool = False,
    sops_env: Mapping[str, str] | None = None,
    runner: Runner = run_cmd,
) -> dict[str, str]:
    """Load non-secret talenv.yaml and optional SOPS-encrypted talenv.sops.yaml.

    In offline mode (CI validation with no age.key), top-level keys from
    talenv.sops.yaml (excluding the `sops` metadata block) are populated with
    deterministic dummy values so templates expand while still failing closed on
    undefined variables.
    """
    merged: dict[str, str] = {}
    plain = talos_dir / "talenv.yaml"
    if plain.is_file():
        docs = yaml_to_docs(plain.read_text(encoding="utf-8"), runner=runner)
        for doc in docs:
            for key, value in doc.items():
                if value is not None:
                    merged[str(key)] = str(value)
    encrypted = talos_dir / "talenv.sops.yaml"
    if encrypted.is_file():
        if offline:
            for doc in yaml_to_docs(encrypted.read_text(encoding="utf-8"), runner=runner):
                for key in doc:
                    if str(key) != "sops":
                        merged[str(key)] = f"offline-dummy-{key}"
        else:
            decrypted = _require_ok(
                runner(["sops", "-d", str(encrypted)], None, sops_env),
                f"sops decrypt {encrypted.name}",
            )
            for doc in yaml_to_docs(decrypted, runner=runner):
                for key, value in doc.items():
                    if value is not None:
                        merged[str(key)] = str(value)
    return merged


def disk_selector_cel(selector: Mapping[str, Any]) -> str:
    """Translate a talconfig installDiskSelector dict into a Talos CEL match expression."""
    clauses: list[str] = []
    field_map = {
        "serial": "disk.serial",
        "model": "disk.model",
        "wwid": "disk.wwid",
        "busPath": "disk.bus_path",
        "modalias": "disk.modalias",
        "name": "disk.dev_path",
    }
    for key, value in selector.items():
        if key == "match":
            clauses.append(str(value))
            continue
        if key not in field_map:
            raise GenConfigError(f"unsupported installDiskSelector key: {key}")
        escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
        clauses.append(f'{field_map[key]} == "{escaped}"')
    if not clauses:
        raise GenConfigError("installDiskSelector cannot be empty")
    return " && ".join(clauses)


def build_node_overlay_docs(
    config: Mapping[str, Any],
    node: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Build per-node Talos v1.15+ overlay documents from talconfig.yaml."""
    talos_version = str(config["talosVersion"])
    hostname = str(node["hostname"])
    docs: list[dict[str, Any]] = []

    # Machine certSANs (keeps APIServer / Talos API SAN parity)
    cert_sans = list(config.get("additionalMachineCertSans") or [])
    if cert_sans:
        docs.append({"machine": {"certSANs": [str(s) for s in cert_sans]}})

    api_sans = list(config.get("additionalApiServerCertSans") or [])
    if api_sans and bool(node.get("controlPlane", False)):
        docs.append(
            {
                "apiVersion": "v1alpha1",
                "kind": "KubeAPIServerConfig",
                "certExtraSANs": [str(s) for s in api_sans],
            }
        )

    # Install image and disk selector
    install_image = f"{node['talosImageURL']}:{talos_version}"
    provisioning: dict[str, Any] = {"wipe": False}
    if node.get("installDiskSelector"):
        provisioning["diskSelector"] = {"match": disk_selector_cel(node["installDiskSelector"])}
    elif node.get("installDisk"):
        provisioning["diskSelector"] = {"match": disk_selector_cel({"name": node["installDisk"]})}
    docs.append(
        {
            "apiVersion": "v1alpha1",
            "kind": "UnattendedInstallConfig",
            "installer": {"image": install_image},
            "provisioning": provisioning,
        }
    )

    # Static hostname
    docs.append(
        {
            "apiVersion": "v1alpha1",
            "kind": "HostnameConfig",
            "auto": "off",
            "hostname": hostname,
        }
    )

    # Pod and Service CIDRs
    pod_nets = list(config.get("clusterPodNets") or [])
    svc_nets = list(config.get("clusterSvcNets") or [])
    if pod_nets or svc_nets:
        net_doc: dict[str, Any] = {"apiVersion": "v1alpha1", "kind": "KubeNetworkConfig"}
        if pod_nets:
            net_doc["podSubnets"] = [str(n) for n in pod_nets]
        if svc_nets:
            net_doc["serviceSubnets"] = [str(n) for n in svc_nets]
        docs.append(net_doc)

    # Network interfaces: LinkAliasConfig + LinkConfig + optional Layer2VIPConfig
    for idx, iface in enumerate(node.get("networkInterfaces") or []):
        selector = iface.get("deviceSelector") or {}
        hwaddr = selector.get("hardwareAddr")
        if hwaddr:
            link_name = f"ethSel{idx}"
            escaped_mac = str(hwaddr).replace("\\", "\\\\").replace('"', '\\"')
            docs.append(
                {
                    "apiVersion": "v1alpha1",
                    "kind": "LinkAliasConfig",
                    "name": link_name,
                    "selector": {"match": f'glob("{escaped_mac}", mac(link.hardware_addr))'},
                }
            )
        elif iface.get("interface"):
            link_name = str(iface["interface"])
        else:
            raise GenConfigError(f"node {hostname} interface #{idx} lacks deviceSelector.hardwareAddr or interface")

        vip = iface.get("vip") or {}
        if vip.get("ip"):
            docs.append(
                {
                    "apiVersion": "v1alpha1",
                    "kind": "Layer2VIPConfig",
                    "name": str(vip["ip"]),
                    "link": link_name,
                }
            )

        link_doc: dict[str, Any] = {
            "apiVersion": "v1alpha1",
            "kind": "LinkConfig",
            "name": link_name,
        }
        if iface.get("mtu") is not None:
            link_doc["mtu"] = int(iface["mtu"])
        addresses = list(iface.get("addresses") or [])
        if addresses:
            link_doc["addresses"] = [{"address": str(addr)} for addr in addresses]
        routes = []
        for route in iface.get("routes") or []:
            entry: dict[str, Any] = {}
            network = route.get("network")
            if network and str(network) != "0.0.0.0/0":
                entry["destination"] = str(network)
            if route.get("gateway"):
                entry["gateway"] = str(route["gateway"])
            if entry:
                routes.append(entry)
        if routes:
            link_doc["routes"] = routes
        docs.append(link_doc)

    return docs


def transform_base_docs(
    docs: Sequence[dict[str, Any]],
    *,
    disable_flannel: bool,
    etcd_key_name: str = DEFAULT_ETCD_KEY_NAME,
) -> list[dict[str, Any]]:
    """Normalize talosctl-generated base multi-doc YAML for Anton conventions."""
    result: list[dict[str, Any]] = []
    for raw in docs:
        doc = json.loads(json.dumps(raw))
        kind = doc.get("kind")
        if disable_flannel and kind == "KubeFlannelCNIConfig":
            continue
        if kind == "KubeEtcdEncryptionConfig":
            for resource in (doc.get("config") or {}).get("resources") or []:
                providers = resource.get("providers") or []
                for provider in providers:
                    if isinstance(provider, dict) and "secretbox" in provider:
                        keys = (provider["secretbox"] or {}).get("keys") or []
                        if keys and isinstance(keys[0], dict):
                            keys[0]["name"] = etcd_key_name
                if not any(isinstance(p, dict) and "identity" in p for p in providers):
                    providers.append({"identity": {}})
                resource["providers"] = providers
        result.append(doc)
    return result


def resolve_patch_paths(talos_dir: Path, raw_patches: Sequence[str] | None) -> list[Path]:
    """Resolve talconfig `@./patches/...` references to on-disk paths."""
    paths: list[Path] = []
    for entry in raw_patches or []:
        text = str(entry).strip()
        if not text.startswith("@"):
            raise GenConfigError(f"inline patch not supported (expected @path): {text[:80]}")
        rel = text[1:]
        resolved = (talos_dir / rel).resolve()
        if not resolved.is_file():
            raise GenConfigError(f"patch file not found: {resolved}")
        paths.append(resolved)
    return paths


def discover_node_patches(talos_dir: Path, node: Mapping[str, Any]) -> list[Path]:
    """Collect explicit node.patches plus optional talos/patches/<hostname>/*.yaml files."""
    hostname = str(node["hostname"])
    paths = resolve_patch_paths(talos_dir, node.get("patches"))
    seen = set(paths)
    node_dir = talos_dir / "patches" / hostname
    if node_dir.is_dir():
        for candidate in sorted(node_dir.iterdir()):
            if candidate.is_file() and candidate.suffix in {".yaml", ".yml"}:
                resolved = candidate.resolve()
                if resolved not in seen:
                    paths.append(resolved)
                    seen.add(resolved)
    return paths


def _write_secure(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, 0o600)


def build_talosconfig(
    raw_talosconfig: str,
    *,
    cluster_name: str,
    control_plane_ips: Sequence[str],
    all_node_ips: Sequence[str],
    runner: Runner = run_cmd,
) -> str:
    """Populate endpoints and nodes in talosctl's generated talosconfig."""
    docs = yaml_to_docs(raw_talosconfig, runner=runner)
    if not docs:
        raise GenConfigError("generated talosconfig was empty")
    tc = docs[0]
    ctx = (tc.get("contexts") or {}).get(cluster_name)
    if not isinstance(ctx, dict):
        raise GenConfigError(f"talosconfig missing context {cluster_name!r}")
    ctx["endpoints"] = list(control_plane_ips)
    ctx["nodes"] = list(all_node_ips)
    return docs_to_yaml([tc], runner=runner)


def mint_reader_talosconfig(
    secret_yaml: str,
    *,
    cluster_name: str,
    control_plane_ips: Sequence[str],
    all_node_ips: Sequence[str],
    work_dir: Path,
    runner: Runner = run_cmd,
) -> str:
    """Mint an offline least-privilege os:reader talosconfig signed by certs.os."""
    docs = yaml_to_docs(secret_yaml, runner=runner)
    if not docs:
        raise GenConfigError("secrets bundle was empty")
    os_ca = ((docs[0].get("certs") or {}).get("os")) or {}
    crt_b64 = os_ca.get("crt")
    key_b64 = os_ca.get("key")
    if not isinstance(crt_b64, str) or not isinstance(key_b64, str):
        raise GenConfigError("secrets bundle missing certs.os.{crt,key}")

    ca_crt = base64.b64decode(crt_b64)
    ca_key = base64.b64decode(key_b64)
    ca_crt_path = work_dir / "os-ca.crt"
    ca_key_path = work_dir / "os-ca.key"
    client_key_path = work_dir / "reader.key"
    client_csr_path = work_dir / "reader.csr"
    client_crt_path = work_dir / "reader.crt"
    ext_path = work_dir / "reader-ext.cnf"

    ca_crt_path.write_bytes(ca_crt)
    os.chmod(ca_crt_path, 0o600)
    ca_key_path.write_bytes(ca_key)
    os.chmod(ca_key_path, 0o600)
    ext_path.write_text(
        "basicConstraints=CA:FALSE\n"
        "keyUsage=critical,digitalSignature\n"
        "extendedKeyUsage=clientAuth\n",
        encoding="utf-8",
    )

    _require_ok(
        runner(["openssl", "ecparam", "-name", "secp384r1", "-genkey", "-noout", "-out", str(client_key_path)], None, None),
        "openssl ecparam (os:reader key)",
    )
    os.chmod(client_key_path, 0o600)
    _require_ok(
        runner(["openssl", "req", "-new", "-key", str(client_key_path), "-subj", "/O=os:reader", "-out", str(client_csr_path)], None, None),
        "openssl req (os:reader CSR)",
    )
    _require_ok(
        runner(
            [
                "openssl",
                "x509",
                "-req",
                "-in",
                str(client_csr_path),
                "-CA",
                str(ca_crt_path),
                "-CAkey",
                str(ca_key_path),
                "-CAcreateserial",
                "-out",
                str(client_crt_path),
                "-days",
                "365",
                "-extfile",
                str(ext_path),
            ],
            None,
            None,
        ),
        "openssl x509 (sign os:reader cert)",
    )

    tc = {
        "context": cluster_name,
        "contexts": {
            cluster_name: {
                "endpoints": list(control_plane_ips),
                "nodes": list(all_node_ips),
                "ca": base64.b64encode(ca_crt).decode("ascii"),
                "crt": base64.b64encode(client_crt_path.read_bytes()).decode("ascii"),
                "key": base64.b64encode(client_key_path.read_bytes()).decode("ascii"),
            }
        },
    }
    return docs_to_yaml([tc], runner=runner)


def generate_configs(
    talos_dir: Path,
    *,
    out_dir: Path | None = None,
    only_nodes: Sequence[str] | None = None,
    validate: bool = True,
    check_only: bool = False,
    offline: bool = False,
    talos_mode: str = "metal",
    sops_env: Mapping[str, str] | None = None,
    runner: Runner = run_cmd,
) -> list[str]:
    """Generate (and optionally validate + write) per-node Talos configs and talosconfig."""
    if offline:
        check_only = True
    talos_dir = talos_dir.resolve()
    target_dir = (out_dir or (talos_dir / "clusterconfig")).resolve()
    talconfig_path = talos_dir / "talconfig.yaml"
    talsecret_path = talos_dir / "talsecret.sops.yaml"
    if not talconfig_path.is_file():
        raise GenConfigError(f"missing {talconfig_path}")
    if not offline and not talsecret_path.is_file():
        raise GenConfigError(f"missing {talsecret_path}")

    env_vars = load_env_vars(talos_dir, offline=offline, sops_env=sops_env, runner=runner)
    rendered_talconfig = substitute_vars(
        talconfig_path.read_text(encoding="utf-8"),
        env_vars,
        source=str(talconfig_path.name),
    )
    config_docs = yaml_to_docs(rendered_talconfig, runner=runner)
    if not config_docs:
        raise GenConfigError("talconfig.yaml parsed empty")
    config = config_docs[0]

    cluster_name = str(config["clusterName"])
    endpoint = str(config["endpoint"])
    talos_version = str(config["talosVersion"])
    k8s_version = str(config["kubernetesVersion"])
    cni_name = str(((config.get("cniConfig") or {}).get("name")) or "")
    disable_flannel = cni_name == "none"
    etcd_key_name = str(config.get("etcdEncryptionKeyName") or DEFAULT_ETCD_KEY_NAME)

    nodes = list(config.get("nodes") or [])
    if not nodes:
        raise GenConfigError("talconfig.yaml defines no nodes")
    selected_set = set(only_nodes) if only_nodes else None
    if selected_set:
        known = {str(n["hostname"]) for n in nodes}
        unknown = sorted(selected_set - known)
        if unknown:
            raise GenConfigError(f"unknown node(s): {', '.join(unknown)}")

    global_patches = resolve_patch_paths(talos_dir, config.get("patches"))
    cp_patches = resolve_patch_paths(talos_dir, (config.get("controlPlane") or {}).get("patches"))
    worker_patches = resolve_patch_paths(talos_dir, (config.get("worker") or {}).get("patches"))

    has_cp = any(bool(n.get("controlPlane", False)) for n in nodes)
    has_worker = any(not bool(n.get("controlPlane", False)) for n in nodes)
    output_types = ["talosconfig"]
    if has_cp:
        output_types.append("controlplane")
    if has_worker:
        output_types.append("worker")

    summaries: list[str] = []
    with tempfile.TemporaryDirectory(prefix="anton-talos-gen-") as tmp:
        tmp_path = Path(tmp)
        os.chmod(tmp_path, 0o700)

        # Obtain secrets bundle (ephemeral dummy bundle in offline CI mode; decrypted talsecret otherwise)
        secret_file = tmp_path / "secrets.yaml"
        if offline:
            _require_ok(
                runner(["talosctl", "gen", "secrets", "-o", str(secret_file)], None, None),
                "talosctl gen secrets (offline check)",
            )
            os.chmod(secret_file, 0o600)
            secret_yaml = secret_file.read_text(encoding="utf-8")
        else:
            secret_yaml = _require_ok(
                runner(["sops", "-d", str(talsecret_path)], None, sops_env),
                f"sops decrypt {talsecret_path.name}",
            )
            _write_secure(secret_file, secret_yaml)

        base_dir = tmp_path / "base"
        base_dir.mkdir(mode=0o700)
        _require_ok(
            runner(
                [
                    "talosctl",
                    "gen",
                    "config",
                    cluster_name,
                    endpoint,
                    "--with-secrets",
                    str(secret_file),
                    "--talos-version",
                    talos_version,
                    "--kubernetes-version",
                    k8s_version,
                    "--with-docs=false",
                    "--with-examples=false",
                    "--output-types",
                    ",".join(output_types),
                    "--output",
                    str(base_dir),
                ],
                None,
                None,
            ),
            "talosctl gen config",
        )

        # Prepare substituted global + role patches in ephemeral 0600 directory
        patch_dir = tmp_path / "patches"
        patch_dir.mkdir(mode=0o700)

        def materialize_patches(paths: Sequence[Path], prefix: str) -> list[Path]:
            out: list[Path] = []
            for idx, src in enumerate(paths):
                rendered = substitute_vars(src.read_text(encoding="utf-8"), env_vars, source=src.name)
                dest = patch_dir / f"{prefix}-{idx:02d}-{src.name}"
                _write_secure(dest, rendered)
                out.append(dest)
            return out

        mat_global = materialize_patches(global_patches, "global")
        mat_cp = materialize_patches(cp_patches, "cp")
        mat_worker = materialize_patches(worker_patches, "worker")

        # Normalize base controlplane / worker YAML once
        base_rendered: dict[str, Path] = {}
        for role in ("controlplane", "worker"):
            raw_path = base_dir / f"{role}.yaml"
            if raw_path.is_file():
                base_docs = yaml_to_docs(raw_path.read_text(encoding="utf-8"), runner=runner)
                transformed = transform_base_docs(
                    base_docs,
                    disable_flannel=disable_flannel,
                    etcd_key_name=etcd_key_name,
                )
                norm_path = tmp_path / f"base-{role}.yaml"
                _write_secure(norm_path, docs_to_yaml(transformed, runner=runner))
                base_rendered[role] = norm_path

        rendered_nodes: list[tuple[str, str]] = []
        for node in nodes:
            hostname = str(node["hostname"])
            if selected_set and hostname not in selected_set:
                continue
            is_cp = bool(node.get("controlPlane", False))
            role = "controlplane" if is_cp else "worker"
            role_patches = mat_cp if is_cp else mat_worker
            node_patches = materialize_patches(discover_node_patches(talos_dir, node), f"node-{hostname}")

            overlay_docs = build_node_overlay_docs(config, node)
            overlay_path = tmp_path / f"overlay-{hostname}.yaml"
            _write_secure(overlay_path, docs_to_yaml(overlay_docs, runner=runner))

            out_tmp = tmp_path / f"{cluster_name}-{hostname}.yaml"
            patch_argv = ["talosctl", "machineconfig", "patch", str(base_rendered[role])]
            for patch_file in [overlay_path, *mat_global, *role_patches, *node_patches]:
                patch_argv.extend(["-p", f"@{patch_file}"])
            patch_argv.extend(["-o", str(out_tmp)])
            _require_ok(runner(patch_argv, None, None), f"talosctl machineconfig patch ({hostname})")

            if validate:
                val = runner(["talosctl", "validate", "--config", str(out_tmp), "--mode", talos_mode, "--strict"], None, None)
                _require_ok(val, f"talosctl validate ({hostname})")

            rendered_nodes.append((hostname, out_tmp.read_text(encoding="utf-8")))
            summaries.append(f"{hostname}: generated ({role}, Talos {talos_version}, K8s {k8s_version}" + (", validated --strict)" if validate else ")"))

        cp_ips = [str(n["ipAddress"]) for n in nodes if bool(n.get("controlPlane", False))]
        all_ips = [str(n["ipAddress"]) for n in nodes]
        admin_talosconfig_text = build_talosconfig(
            (base_dir / "talosconfig").read_text(encoding="utf-8"),
            cluster_name=cluster_name,
            control_plane_ips=cp_ips,
            all_node_ips=all_ips,
            runner=runner,
        )

        if not check_only:
            reader_talosconfig_text = mint_reader_talosconfig(
                secret_yaml,
                cluster_name=cluster_name,
                control_plane_ips=cp_ips,
                all_node_ips=all_ips,
                work_dir=tmp_path,
                runner=runner,
            )
            target_dir.mkdir(parents=True, exist_ok=True)
            for hostname, content in rendered_nodes:
                _write_secure(target_dir / f"{cluster_name}-{hostname}.yaml", content)
            _write_secure(target_dir / "talosconfig", reader_talosconfig_text)
            _write_secure(target_dir / "talosconfig.admin", admin_talosconfig_text)
            gitignore_entries = [f"{cluster_name}-{n['hostname']}.yaml" for n in nodes] + [
                "talosconfig",
                "talosconfig.admin",
            ]
            (target_dir / ".gitignore").write_text("\n".join(gitignore_entries) + "\n", encoding="utf-8")

    return summaries
