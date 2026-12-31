"""Unit tests for Anton's native talosctl config generator (scripts/lib/talos_genconfig.py)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "lib"))

from talos_genconfig import (  # noqa: E402
    GenConfigError,
    build_node_overlay_docs,
    build_talosconfig,
    discover_node_patches,
    disk_selector_cel,
    generate_configs,
    load_env_vars,
    mint_reader_talosconfig,
    resolve_patch_paths,
    substitute_vars,
    transform_base_docs,
    yaml_to_docs,
)


class TalosGenConfigTests(unittest.TestCase):
    def test_substitute_vars_replaces_known_and_fails_closed_on_missing(self) -> None:
        self.assertEqual(
            substitute_vars("v=${talosVersion} k=${kubernetesVersion}", {"talosVersion": "v1.15.0", "kubernetesVersion": "v1.38.0"}, source="talconfig.yaml"),
            "v=v1.15.0 k=v1.38.0",
        )
        with self.assertRaisesRegex(GenConfigError, "undefined template variable.*MISSING_KEY"):
            substitute_vars("TS_AUTHKEY=${MISSING_KEY}", {}, source="tailscale.yaml")

    def test_disk_selector_cel_builds_exact_match(self) -> None:
        self.assertEqual(disk_selector_cel({"serial": "ABC123"}), 'disk.serial == "ABC123"')
        self.assertEqual(
            disk_selector_cel({"serial": "ABC123", "model": "NVMe"}),
            'disk.serial == "ABC123" && disk.model == "NVMe"',
        )
        with self.assertRaises(GenConfigError):
            disk_selector_cel({"unknownField": "x"})

    def test_transform_base_docs_drops_flannel_and_normalizes_etcd_key3(self) -> None:
        base = [
            {"version": "v1alpha1", "machine": {"type": "controlplane"}},
            {"apiVersion": "v1alpha1", "kind": "KubeFlannelCNIConfig", "backendType": "vxlan"},
            {
                "apiVersion": "v1alpha1",
                "kind": "KubeEtcdEncryptionConfig",
                "config": {
                    "resources": [
                        {
                            "providers": [
                                {"secretbox": {"keys": [{"name": "key2", "secret": "fake"}]}},
                            ],
                            "resources": ["secrets"],
                        }
                    ]
                },
            },
        ]
        transformed = transform_base_docs(base, disable_flannel=True, etcd_key_name="key3")
        kinds = [doc.get("kind") for doc in transformed]
        self.assertNotIn("KubeFlannelCNIConfig", kinds)
        enc = next(doc for doc in transformed if doc.get("kind") == "KubeEtcdEncryptionConfig")
        providers = enc["config"]["resources"][0]["providers"]
        self.assertEqual(providers[0]["secretbox"]["keys"][0]["name"], "key3")
        self.assertEqual(providers[1], {"identity": {}})

        # Idempotent if run again
        again = transform_base_docs(transformed, disable_flannel=True, etcd_key_name="key3")
        self.assertEqual(len(again[1]["config"]["resources"][0]["providers"]), 2)

    def test_build_node_overlay_docs_matches_committed_talconfig(self) -> None:
        raw = (REPO / "talos" / "talconfig.yaml").read_text(encoding="utf-8")
        rendered = substitute_vars(raw, {"talosVersion": "v1.15.0", "kubernetesVersion": "v1.38.0"}, source="talconfig.yaml")
        config = yaml_to_docs(rendered)[0]
        k8s1 = next(n for n in config["nodes"] if n["hostname"] == "k8s-1")
        docs = build_node_overlay_docs(config, k8s1)

        by_kind = {}
        for doc in docs:
            by_kind.setdefault(doc.get("kind"), []).append(doc)

        self.assertEqual(by_kind["HostnameConfig"][0]["hostname"], "k8s-1")
        self.assertEqual(by_kind["HostnameConfig"][0]["auto"], "off")
        install = by_kind["UnattendedInstallConfig"][0]
        self.assertTrue(install["installer"]["image"].endswith(":v1.15.0"))
        self.assertEqual(install["provisioning"]["diskSelector"]["match"], 'disk.serial == "24304A343650"')
        self.assertEqual(len(by_kind["LinkAliasConfig"]), 3)
        self.assertEqual([d["name"] for d in by_kind["LinkAliasConfig"]], ["ethSel0", "ethSel1", "ethSel2"])
        self.assertEqual(len(by_kind["LinkConfig"]), 3)
        self.assertEqual(by_kind["LinkConfig"][0]["mtu"], 1500)
        self.assertEqual(by_kind["LinkConfig"][1]["mtu"], 9000)
        self.assertEqual(by_kind["LinkConfig"][2]["mtu"], 9000)
        self.assertEqual(by_kind["Layer2VIPConfig"][0], {"apiVersion": "v1alpha1", "kind": "Layer2VIPConfig", "name": "192.168.1.101", "link": "ethSel0"})
        self.assertEqual(by_kind["KubeNetworkConfig"][0]["podSubnets"], ["10.42.0.0/16"])
        self.assertEqual(by_kind["KubeNetworkConfig"][0]["serviceSubnets"], ["10.43.0.0/16"])

    def test_committed_patch_paths_all_resolve(self) -> None:
        raw = (REPO / "talos" / "talconfig.yaml").read_text(encoding="utf-8")
        rendered = substitute_vars(raw, {"talosVersion": "v1.15.0", "kubernetesVersion": "v1.38.0"}, source="talconfig.yaml")
        config = yaml_to_docs(rendered)[0]
        global_paths = resolve_patch_paths(REPO / "talos", config["patches"])
        cp_paths = resolve_patch_paths(REPO / "talos", config["controlPlane"]["patches"])
        self.assertGreaterEqual(len(global_paths), 7)
        self.assertEqual(len(cp_paths), 1)

    def test_committed_schematic_and_v1alpha1_patches_match_wave4_invariants(self) -> None:
        schematic_docs = yaml_to_docs((REPO / "talos" / "schematic.yaml").read_text(encoding="utf-8"))
        self.assertEqual(len(schematic_docs), 1)
        exts = schematic_docs[0]["customization"]["systemExtensions"]["officialExtensions"]
        self.assertEqual(
            exts,
            [
                "siderolabs/intel-ucode",
                "siderolabs/tailscale",
                "siderolabs/gvisor",
                "siderolabs/kata-containers",
            ],
        )

        sysctls = yaml_to_docs((REPO / "talos" / "patches" / "global" / "machine-sysctls.yaml").read_text(encoding="utf-8"))[0]
        self.assertEqual(sysctls.get("apiVersion"), "v1alpha1")
        self.assertEqual(sysctls.get("kind"), "SysctlConfig")
        self.assertNotIn("kernel.printk_devkmsg", sysctls["params"])
        self.assertEqual(sysctls["params"].get("net.ipv4.tcp_slow_start_after_idle"), "0")

        kernel = yaml_to_docs((REPO / "talos" / "patches" / "global" / "machine-kernel.yaml").read_text(encoding="utf-8"))[0]
        self.assertEqual(kernel.get("apiVersion"), "v1alpha1")
        self.assertEqual(kernel.get("kind"), "KernelModuleConfig")
        self.assertEqual(kernel.get("name"), "nct6775")

        time_sync = yaml_to_docs((REPO / "talos" / "patches" / "global" / "machine-time.yaml").read_text(encoding="utf-8"))[0]
        self.assertEqual(time_sync.get("apiVersion"), "v1alpha1")
        self.assertEqual(time_sync.get("kind"), "TimeSyncConfig")
        self.assertTrue(time_sync.get("enabled"))
        self.assertGreaterEqual(len(time_sync["ntp"]["servers"]), 1)

        cri = yaml_to_docs((REPO / "talos" / "patches" / "global" / "machine-files.yaml").read_text(encoding="utf-8"))[0]
        self.assertEqual(cri.get("apiVersion"), "v1alpha1")
        self.assertEqual(cri.get("kind"), "CRICustomizationConfig")
        self.assertEqual(cri.get("name"), "containerd-devices")
        self.assertNotIn("discard_unpacked_layers", cri["content"])
        self.assertIn("device_ownership_from_security_context = true", cri["content"])

    def test_discover_node_patches_combines_explicit_and_host_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            talos_dir = Path(tmp)
            host_dir = talos_dir / "patches" / "k8s-4"
            host_dir.mkdir(parents=True)
            p1 = host_dir / "01-extra.yaml"
            p2 = host_dir / "02-more.yml"
            ignored = host_dir / "README.md"
            p1.write_text("kind: HostnameConfig\n", encoding="utf-8")
            p2.write_text("kind: LinkConfig\n", encoding="utf-8")
            ignored.write_text("note\n", encoding="utf-8")

            found = discover_node_patches(
                talos_dir,
                {"hostname": "k8s-4", "patches": ["@./patches/k8s-4/01-extra.yaml"]},
            )
            self.assertEqual(found, [p1.resolve(), p2.resolve()])

    def test_build_talosconfig_sets_endpoints_and_nodes(self) -> None:
        sample = json.dumps({
            "context": "kubernetes",
            "contexts": {"kubernetes": {"endpoints": [], "ca": "fake", "crt": "fake", "key": "fake"}},
        })
        out = build_talosconfig(
            sample,
            cluster_name="kubernetes",
            control_plane_ips=["192.168.1.98", "192.168.1.99", "192.168.1.100"],
            all_node_ips=["192.168.1.98", "192.168.1.99", "192.168.1.100"],
        )
        parsed = yaml_to_docs(out)[0]
        self.assertEqual(parsed["contexts"]["kubernetes"]["endpoints"], ["192.168.1.98", "192.168.1.99", "192.168.1.100"])
        self.assertEqual(parsed["contexts"]["kubernetes"]["nodes"], ["192.168.1.98", "192.168.1.99", "192.168.1.100"])

    def test_load_env_vars_offline_uses_encrypted_keys_without_sops(self) -> None:
        env = load_env_vars(REPO / "talos", offline=True)
        self.assertIn("talosVersion", env)
        self.assertIn("kubernetesVersion", env)
        self.assertEqual(env.get("TAILSCALE_AUTHKEY"), "offline-dummy-TAILSCALE_AUTHKEY")
        self.assertNotIn("sops", env)

    @unittest.skipUnless(shutil.which("talosctl") and shutil.which("yq"), "talosctl and yq required")
    def test_offline_check_validates_committed_talos_strictly_and_catches_bad_patch(self) -> None:
        summaries = generate_configs(REPO / "talos", offline=True, only_nodes=["k8s-1"])
        self.assertEqual(len(summaries), 1)
        self.assertIn("validated --strict", summaries[0])

        with tempfile.TemporaryDirectory() as tmp:
            copy_dir = Path(tmp) / "talos"
            shutil.copytree(
                REPO / "talos",
                copy_dir,
                ignore=shutil.ignore_patterns("clusterconfig", "talsecret.sops.yaml"),
            )
            bad_patch = copy_dir / "patches" / "global" / "machine-time.yaml"
            bad_patch.write_text("apiVersion: v1alpha1\nkind: UnknownTalosDoc\nfoo: bar\n", encoding="utf-8")
            with self.assertRaisesRegex(GenConfigError, "talosctl (machineconfig patch|validate)"):
                generate_configs(copy_dir, offline=True, only_nodes=["k8s-1"])

    @unittest.skipUnless(
        shutil.which("talosctl") and shutil.which("openssl") and shutil.which("yq"),
        "talosctl, openssl, and yq required",
    )
    def test_mint_reader_talosconfig_issues_os_reader_subject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            secret_file = tmp_path / "secrets.yaml"
            subprocess.check_call(
                ["talosctl", "gen", "secrets", "-o", str(secret_file)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            tc_yaml = mint_reader_talosconfig(
                secret_file.read_text(encoding="utf-8"),
                cluster_name="kubernetes",
                control_plane_ips=["192.168.1.98"],
                all_node_ips=["192.168.1.98"],
                work_dir=tmp_path,
            )
            parsed = yaml_to_docs(tc_yaml)[0]
            import base64

            pem = base64.b64decode(parsed["contexts"]["kubernetes"]["crt"])
            subj = subprocess.check_output(["openssl", "x509", "-noout", "-subject"], input=pem).decode()
            self.assertIn("os:reader", subj)


if __name__ == "__main__":
    unittest.main()
