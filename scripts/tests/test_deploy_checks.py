"""Reproduce a Ready Helm upgrade that silently lost one of two DNS transports."""

import copy
import io
import json
import subprocess
import sys
import tarfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

import deploy_checks as checks  # noqa: E402

LABELS = {"app": "dns", "helm.toolkit.fluxcd.io/name": "k8s-gateway"}
READY = [{"type": "Ready", "status": "True"}]


def obj(kind, name, owner=None, **fields):
    meta = {"namespace": "network", "generation": 1, "name": name, "uid": f"{kind}-{name}",
            "labels": dict(LABELS)}
    if owner:
        meta["ownerReferences"] = [{"uid": owner["metadata"]["uid"], "controller": True}]
    return {"kind": kind, "metadata": meta, **fields}


class LiveTests(unittest.TestCase):
    def setUp(self):
        ports = [{"name": "dns-udp", "protocol": "UDP"}, {"name": "dns-tcp", "protocol": "TCP"}]
        self.svc = obj("Service", "k8s-gateway", spec={
            "selector": {"app": "dns"}, "type": "LoadBalancer", "allocateLoadBalancerNodePorts": False,
            "ports": [dict(p, port=53, targetPort=p["name"]) for p in ports],
        }, status={"loadBalancer": {"ingress": [{"ip": "192.0.2.2"}]}})
        self.svc["metadata"]["annotations"] = {checks.LB_IP: "192.0.2.2"}
        pod = {"containers": [{"name": "dns", "ports": [dict(p, containerPort=1053) for p in ports]}],
               "topologySpreadConstraints": [{"topologyKey": "kubernetes.io/hostname", "maxSkew": 1,
                                               "whenUnsatisfiable": "DoNotSchedule"}]}
        self.deployment = obj("Deployment", "k8s-gateway", spec={
            "replicas": 2, "template": {"metadata": {"labels": LABELS}, "spec": pod},
        }, status={"observedGeneration": 1, "replicas": 2, "updatedReplicas": 2,
                   "readyReplicas": 2, "availableReplicas": 2})
        self.desired = copy.deepcopy([self.svc, self.deployment])
        self.hr = obj("HelmRelease", "k8s-gateway", status={"conditions": READY, "observedGeneration": 1})
        rs = obj("ReplicaSet", "dns", self.deployment)
        self.pods = [obj("Pod", f"dns-{i}", rs, spec=dict(copy.deepcopy(pod), nodeName=f"node-{i}"),
                         status={"conditions": READY, "podIPs": [{"ip": f"192.0.2.{i + 3}"}]}) for i in range(2)]
        self.slice = obj("EndpointSlice", "dns", self.svc, ports=[dict(p, port=1053) for p in ports],
                         endpoints=[{"targetRef": {"kind": "Pod", "uid": p["metadata"]["uid"]},
                                     "addresses": [p["status"]["podIPs"][0]["ip"]], "conditions": {"ready": True}}
                                    for p in self.pods])
        self.slice["metadata"]["labels"]["kubernetes.io/service-name"] = "k8s-gateway"
        self.live = [self.svc, self.deployment, self.hr, rs, *self.pods, self.slice]

    def verify(self):
        with (patch.object(checks, "render", return_value=self.desired),
              patch.object(checks, "kube_get", return_value={"items": self.live}) as get):
            result = checks.verify_live("a" * 40)
            get.assert_called_once_with(checks.LIVE_KINDS, "-n", "network")
            return result

    def test_port_order_and_allocated_nodeport_do_not_matter(self):
        self.svc["spec"]["ports"][0]["nodePort"] = 30053
        self.svc["spec"]["ports"].reverse()
        del self.svc["spec"]["ports"][0]["protocol"]  # TCP is the API default
        self.assertEqual(self.verify()[0], "pass")

    def test_ready_helm_and_deployment_cannot_hide_a_lost_tcp_port(self):
        self.svc["spec"]["ports"].pop()
        self.deployment["spec"]["template"]["spec"]["containers"][0]["ports"].pop()
        self.slice["ports"].pop()
        status, detail = self.verify()
        self.assertEqual(status, "fail")
        self.assertIn("k8s-gateway", detail)
        self.assertIn("TCP/53", detail)

    def test_container_protocol_drift_is_independent_of_service(self):
        self.deployment["spec"]["template"]["spec"]["containers"][0]["ports"].pop()
        self.assertIn("TCP/1053", self.verify()[1])

    def test_each_transport_needs_all_pods_even_across_slices(self):
        other = copy.deepcopy(self.slice)
        self.live.append(other)
        other["ports"] = [self.slice["ports"].pop()]
        self.assertEqual(self.verify()[0], "pass")
        other["endpoints"][1]["conditions"]["terminating"] = True
        self.assertIn("TCP/53", self.verify()[1])

    def test_stale_wrong_or_unready_endpoints_cannot_pass(self):
        for change in ({"conditions": {"ready": False}}, {"conditions": {"ready": True, "serving": False}},
                       {"addresses": ["192.0.2.99"]}, {"targetRef": {"kind": "Pod", "uid": "stale"}}):
            with self.subTest(change=change):
                original = self.slice["endpoints"][0]
                self.slice["endpoints"][0] = {**original, **change}
                self.assertEqual(self.verify()[0], "fail")
                self.slice["endpoints"][0] = original
        self.slice["ports"][1]["port"] = 5353
        self.assertIn("TCP/53", self.verify()[1])

    def test_wrong_load_balancer_or_selector_fails(self):
        self.svc["spec"]["selector"] = {"app": "another"}
        self.assertIn("selector", self.verify()[1])
        self.svc["spec"]["selector"] = {"app": "dns"}
        self.svc["status"]["loadBalancer"]["ingress"][0]["ip"] = "192.0.2.99"
        self.assertIn("load balancer", self.verify()[1])

    def test_checks_placement_only_where_render_requires_it(self):
        self.pods[1]["spec"]["nodeName"] = "node-0"
        self.assertIn("share a node", self.verify()[1])
        self.desired[1]["spec"]["template"]["spec"]["topologySpreadConstraints"] = []
        self.assertEqual(self.verify()[0], "pass")

    def test_unrelated_pods_do_not_satisfy_replica_count(self):
        self.pods[0]["metadata"]["ownerReferences"][0]["uid"] = "foreign"
        self.assertEqual(self.verify()[0], "wait")

    def test_good_placement_cannot_hide_a_missing_spread_rule(self):
        self.deployment["spec"]["template"]["spec"]["topologySpreadConstraints"].clear()
        self.assertIn("spread rule", self.verify()[1])

    def test_waits_for_observed_generations_and_rollout(self):
        for resource in (self.hr, self.deployment):
            resource["metadata"]["generation"] = 2
            self.assertEqual(self.verify()[0], "wait")
            resource["status"]["observedGeneration"] = 2
        self.deployment["status"]["updatedReplicas"] = 1
        self.assertEqual(self.verify()[0], "wait")

    def test_render_is_pinned_to_the_commit_and_rejects_missing_dns(self):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w"):
            pass
        results = [subprocess.CompletedProcess([], 0, data)
                   for data in (stream.getvalue(), b"", json.dumps(self.desired))]
        sha = "b" * 40
        with patch.object(subprocess, "run", side_effect=results) as run:
            with self.assertRaisesRegex(RuntimeError, "kube-dns"):
                checks.render(sha)
        archive, init, flate = run.call_args_list
        self.assertEqual(archive.args[0][:3], ["git", "archive", sha])
        self.assertNotEqual(flate.kwargs["cwd"], checks.REPO)
        self.assertEqual(flate.kwargs["cwd"], init.kwargs["cwd"])
        self.assertIn(checks.SUPPLY, flate.args[0])
        self.assertTrue(flate.kwargs["check"])
        self.assertNotIn("KUBECONFIG", flate.kwargs["env"])

    def test_ci_rejects_dropped_dns_service_or_container_transport(self):
        other = copy.deepcopy(self.desired)
        for obj_ in other:
            obj_["metadata"].update(name="kube-dns", namespace="kube-system")
        for port in other[0]["spec"]["ports"]:
            port["targetPort"] = 1053
        checks.validate_dns(self.desired + other)
        other[0]["spec"]["ports"].pop()
        with self.assertRaisesRegex(RuntimeError, "kube-dns.*TCP/53"):
            checks.validate_dns(self.desired + other)
        self.desired[1]["spec"]["template"]["spec"]["containers"][0]["ports"].pop()
        with self.assertRaisesRegex(RuntimeError, "k8s-gateway.*TCP container"):
            checks.validate_dns(self.desired + other)

    def test_preflight_failure_does_not_reach_kubectl(self):
        with (patch.object(checks, "kubectl_prefix", side_effect=RuntimeError("wrong context")),
              patch.object(subprocess, "run") as run):
            with self.assertRaisesRegex(RuntimeError, "wrong context"):
                checks.kube_get("pods")
            run.assert_not_called()
