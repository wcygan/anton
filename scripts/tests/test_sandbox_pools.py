"""Contract tests for sandboxes templates, warm pools, and Cilium isolation."""

from __future__ import annotations

import ipaddress
import json
import subprocess
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[2]
APP_DIR = REPO / "kubernetes" / "apps" / "sandboxes" / "sandbox-pools" / "app"


def load_yaml_docs(path: Path) -> list[dict]:
    raw = subprocess.check_output(
        ["yq", "eval-all", "-o=json", "[.]", str(path)],
        text=True,
    )
    return json.loads(raw)


class SandboxPoolsContractTests(unittest.TestCase):
    def test_cilium_policy_ingress_and_egress_boundaries(self) -> None:
        docs = load_yaml_docs(APP_DIR / "ciliumnetworkpolicy.yaml")
        self.assertEqual(len(docs), 1)
        policy = docs[0]
        self.assertEqual(policy["kind"], "CiliumNetworkPolicy")
        self.assertEqual(policy["spec"]["endpointSelector"], {})

        ingress = policy["spec"]["ingress"]
        self.assertEqual(len(ingress), 1)
        self.assertEqual(
            ingress[0]["fromEndpoints"],
            [
                {
                    "matchLabels": {
                        "k8s:io.kubernetes.pod.namespace": "agent-sandbox-system",
                        "k8s:app.kubernetes.io/name": "sandbox-router",
                        "k8s:app.kubernetes.io/component": "sandbox-router",
                    }
                }
            ],
        )
        ingress_ports = {
            (p["port"], p["protocol"])
            for rule in ingress[0]["toPorts"]
            for p in rule["ports"]
        }
        self.assertEqual(
            ingress_ports,
            {("8080", "TCP"), ("8888", "TCP"), ("9090", "TCP")},
        )

        egress = policy["spec"]["egress"]
        self.assertEqual(len(egress), 2)
        dns_rule, internet_rule = egress
        self.assertEqual(
            dns_rule["toEndpoints"],
            [
                {
                    "matchLabels": {
                        "k8s:io.kubernetes.pod.namespace": "kube-system",
                        "k8s:k8s-app": "kube-dns",
                    }
                }
            ],
        )
        cidr_entry = internet_rule["toCIDRSet"][0]
        self.assertEqual(cidr_entry["cidr"], "0.0.0.0/0")
        exceptions = [ipaddress.ip_network(net) for net in cidr_entry["except"]]
        for blocked in (
            "10.42.0.1",
            "10.43.0.1",
            "100.64.0.1",
            "127.0.0.1",
            "169.254.169.254",
            "172.16.0.1",
            "192.168.1.1",
        ):
            ip = ipaddress.ip_address(blocked)
            self.assertTrue(
                any(ip in net for net in exceptions),
                f"{blocked} must remain excluded from sandbox internet egress",
            )
        egress_ports = {
            (p["port"], p["protocol"])
            for rule in internet_rule["toPorts"]
            for p in rule["ports"]
        }
        self.assertEqual(egress_ports, {("80", "TCP"), ("443", "TCP")})

    def test_templates_are_hardened_and_avoid_ram_emptydir_oom_trap(self) -> None:
        templates = {doc["metadata"]["name"]: doc for doc in load_yaml_docs(APP_DIR / "templates.yaml")}
        self.assertEqual(
            set(templates),
            {"dev-gvisor", "dev-kata", "coding-gvisor", "coding-kata"},
        )

        for name, tpl in templates.items():
            spec = tpl["spec"]
            self.assertEqual(
                spec.get("networkPolicyManagement"),
                "Unmanaged",
                f"{name} must keep networkPolicyManagement: Unmanaged",
            )
            pod_spec = spec["podTemplate"]["spec"]
            self.assertIs(pod_spec.get("automountServiceAccountToken"), False, name)
            self.assertTrue(pod_spec["securityContext"]["runAsNonRoot"], name)
            self.assertEqual(pod_spec["securityContext"]["seccompProfile"]["type"], "RuntimeDefault", name)

            for vol in pod_spec["volumes"]:
                empty_dir = vol.get("emptyDir", {})
                self.assertNotEqual(
                    empty_dir.get("medium"),
                    "Memory",
                    f"{name} volume {vol['name']} must be disk-backed to avoid container RAM OOM traps",
                )
                self.assertIn("sizeLimit", empty_dir, f"{name} volume {vol['name']} needs sizeLimit")

            container = pod_spec["containers"][0]
            sc = container["securityContext"]
            self.assertIs(sc["allowPrivilegeEscalation"], False, name)
            self.assertIs(sc["readOnlyRootFilesystem"], True, name)
            self.assertIs(sc["runAsNonRoot"], True, name)
            self.assertEqual(sc["runAsUser"], 1000, name)
            self.assertEqual(sc["capabilities"]["drop"], ["ALL"], name)
            self.assertEqual(sc["seccompProfile"]["type"], "RuntimeDefault", name)

            if name.startswith("dev-"):
                self.assertIn("@sha256:", container["image"], f"{name} image must be digest-pinned")
                ports = {p["containerPort"] for p in container["ports"]}
                self.assertEqual(ports, {8080, 9090}, name)
                env_map = {e["name"]: e["value"] for e in container["env"]}
                for key in ("HOME", "TMPDIR", "XDG_CACHE_HOME", "UV_CACHE_DIR", "BUN_INSTALL_CACHE_DIR", "GOPATH", "GOCACHE"):
                    self.assertIn(key, env_map, f"{name} missing env {key}")
                    self.assertTrue(
                        env_map[key].startswith(("/tmp", "/workspace")),
                        f"{name} env {key} must target /tmp or /workspace",
                    )

    def test_warm_pools_stay_lean_and_reference_valid_templates(self) -> None:
        templates = {doc["metadata"]["name"] for doc in load_yaml_docs(APP_DIR / "templates.yaml")}
        pools = {doc["metadata"]["name"]: doc for doc in load_yaml_docs(APP_DIR / "warmpools.yaml")}

        self.assertEqual(pools["dev-gvisor-pool"]["spec"]["replicas"], 2)
        self.assertEqual(pools["dev-kata-pool"]["spec"]["replicas"], 1)
        total_replicas = sum(pool["spec"]["replicas"] for pool in pools.values())
        self.assertLessEqual(total_replicas, 3)

        for pool_name, pool in pools.items():
            ref = pool["spec"]["sandboxTemplateRef"]["name"]
            self.assertIn(ref, templates, f"{pool_name} references unknown template {ref}")


if __name__ == "__main__":
    unittest.main()
