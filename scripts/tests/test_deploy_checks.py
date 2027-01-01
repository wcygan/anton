"""Reproduce drift hidden by Ready releases, including generated Envoy Services."""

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

    def test_port_order_and_default_tcp_do_not_matter(self):
        self.svc["spec"]["ports"].reverse()
        del self.svc["spec"]["ports"][0]["protocol"]  # TCP is the API default
        self.assertEqual(self.verify()[0], "pass")

    def test_disabled_allocation_cannot_hide_a_retained_nodeport(self):
        self.svc["spec"]["ports"][0]["nodePort"] = 30053
        status, detail = self.verify()
        self.assertEqual(status, "fail")
        self.assertIn("k8s-gateway", detail)
        self.assertIn("UDP/53", detail)
        self.assertIn("NodePort 30053", detail)

    def test_only_expected_allocations_are_allowed_per_protocol(self):
        self.svc["spec"]["ports"][0]["nodePort"] = 30053
        self.svc["spec"]["ports"].reverse()
        self.desired[0]["spec"]["ports"][0]["nodePort"] = 30053
        self.assertEqual(self.verify()[0], "pass")
        self.svc["spec"]["ports"][0]["nodePort"] = self.svc["spec"]["ports"][1].pop("nodePort")
        self.assertEqual(self.verify()[0], "fail")
        for svc in (self.svc, self.desired[0]):
            svc["spec"]["allocateLoadBalancerNodePorts"] = True
        self.assertEqual(self.verify()[0], "fail")  # UDP still requires its explicit port
        del self.desired[0]["spec"]["ports"][0]["nodePort"]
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
        self.desired[0]["spec"]["allocateLoadBalancerNodePorts"] = True
        with self.assertRaisesRegex(RuntimeError, "k8s-gateway.*NodePorts"):
            checks.validate_dns(self.desired + other)
        self.desired[0]["spec"]["allocateLoadBalancerNodePorts"] = False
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


def conditions(*names):
    return [{"type": name, "status": "True", "observedGeneration": 1} for name in names]


def envoy_plane(name, ip):
    listeners = [{"name": "http", "protocol": "HTTP", "port": 80},
                 {"name": "https", "protocol": "HTTPS", "port": 443}]
    gateway = obj("Gateway", name, spec={
        "gatewayClassName": "envoy", "infrastructure": {"annotations": {checks.LB_IP: ip}}, "listeners": listeners,
    }, status={
        "addresses": [{"type": "IPAddress", "value": ip}], "conditions": conditions("Accepted", "Programmed"),
        "listeners": [{"name": item["name"], "conditions": conditions("Accepted", "Programmed", "ResolvedRefs")}
                      for item in listeners],
    })
    selector = {"gateway.envoyproxy.io/owning-gateway-name": name,
                "gateway.envoyproxy.io/owning-gateway-namespace": "network"}
    svc = obj("Service", name, spec={
        "type": "LoadBalancer", "allocateLoadBalancerNodePorts": False, "externalTrafficPolicy": "Cluster",
        "selector": dict(selector), "ports": [{"name": "http-80", "port": 80, "targetPort": 10080},
                                             {"name": "https-443", "port": 443, "targetPort": 10443}],
    }, status={"loadBalancer": {"ingress": [{"ip": ip}]}})
    svc["metadata"]["annotations"] = {checks.LB_IP: ip}
    deployment = obj("Deployment", name, spec={
        "selector": {"matchLabels": selector}, "replicas": 1,
        "template": {"metadata": {"labels": selector}, "spec": {"containers": [{"name": "envoy"}]}},
    }, status={"observedGeneration": 1, "replicas": 1, "updatedReplicas": 1, "readyReplicas": 1,
               "availableReplicas": 1})
    for child in (deployment, svc):
        child["metadata"]["ownerReferences"] = [{"kind": "Gateway", "name": name, "uid": gateway["metadata"]["uid"]}]
    rs = obj("ReplicaSet", name, deployment)
    pod_ip = "198.51.100." + ip.split(".")[-1]
    pod = obj("Pod", name, rs, spec={"nodeName": "node", "containers": [{"name": "envoy"}]},
              status={"conditions": READY, "podIPs": [{"ip": pod_ip}]})
    pod["metadata"]["labels"] = dict(selector)
    endpoints = obj("EndpointSlice", name, svc, ports=[{"name": "http-80", "port": 10080},
                                                      {"name": "https-443", "port": 10443}],
                    endpoints=[{"targetRef": {"kind": "Pod", "uid": pod["metadata"]["uid"]},
                                "addresses": [pod_ip], "conditions": {"ready": True}}])
    endpoints["metadata"]["labels"] = {"kubernetes.io/service-name": name}
    return [gateway, svc, deployment, rs, pod, endpoints]


class EnvoyTests(unittest.TestCase):
    def setUp(self):
        self.klass = obj("GatewayClass", "envoy", spec={
            "controllerName": "gateway.envoyproxy.io/gatewayclass-controller",
            "parametersRef": {"group": "gateway.envoyproxy.io", "kind": "EnvoyProxy",
                              "name": "envoy", "namespace": "network"},
        }, status={"conditions": conditions("Accepted")})
        del self.klass["metadata"]["namespace"]
        self.proxy = obj("EnvoyProxy", "envoy", spec={"provider": {"kubernetes": {
            "envoyService": {"allocateLoadBalancerNodePorts": False, "externalTrafficPolicy": "Cluster"},
            "envoyDeployment": {"replicas": 1},
        }}})
        self.live = [self.proxy, *envoy_plane("envoy-internal", "192.0.2.3"),
                     *envoy_plane("envoy-external", "192.0.2.4")]
        self.desired = copy.deepcopy([self.klass, self.proxy, *[o for o in self.live if o["kind"] == "Gateway"]])
        for resource in self.desired:
            resource["metadata"].pop("labels")
            resource.pop("status", None)
        self.proxy["spec"]["provider"]["kubernetes"]["envoyService"]["type"] = "LoadBalancer"  # API default

    def resource(self, kind, name="envoy-internal"):
        return next(o for o in self.live if o["kind"] == kind and o["metadata"]["name"] == name)

    def verify(self):
        with (patch.object(checks, "render", return_value=checks.validate_envoy(self.desired)),
              patch.object(checks, "kube_get", side_effect=[{"items": self.live}, self.klass]) as get):
            result = checks.verify_live("a" * 40)
            self.assertIn("gateways.gateway.networking.k8s.io", get.call_args_list[0].args[0])
            get.assert_called_with("gatewayclasses.gateway.networking.k8s.io", "envoy")
            return result

    def test_both_generated_services_and_workloads_are_counted(self):
        status, detail = self.verify()
        self.assertEqual(status, "pass", detail)
        self.assertIn("2 Services", detail)
        self.assertIn("2 workloads", detail)

    def test_render_requires_both_gateways_controller_and_policy(self):
        for resource in self.desired:
            with self.subTest(missing=resource["metadata"]["name"]), self.assertRaises(RuntimeError):
                checks.validate_envoy([o for o in self.desired if o is not resource])
        self.desired[-1]["spec"]["listeners"].pop()
        with self.assertRaisesRegex(RuntimeError, "envoy-external"):
            checks.validate_envoy(self.desired)
        self.desired[1]["spec"]["provider"]["kubernetes"]["envoyService"].clear()
        with self.assertRaisesRegex(RuntimeError, "NodePort"):
            checks.validate_envoy(self.desired)

    def test_reports_every_retained_port_on_both_gateways(self):
        for i, name in enumerate(("envoy-internal", "envoy-external")):
            for j, port in enumerate(self.resource("Service", name)["spec"]["ports"]):
                port["nodePort"] = 30000 + 2 * i + j
        status, detail = self.verify()
        self.assertEqual(status, "fail")
        for n in range(30000, 30004):
            self.assertIn(f"NodePort {n}", detail)

    def test_service_and_slice_cannot_agree_on_a_wrong_listener_target(self):
        self.resource("Service")["spec"]["ports"][1]["targetPort"] = 8443
        self.resource("EndpointSlice")["ports"][1]["port"] = 8443
        status, detail = self.verify()
        self.assertEqual(status, "fail")
        self.assertIn("TCP/443", detail)
        self.assertIn("10443", detail)

    def test_matching_selectors_cannot_steal_another_gateways_pods(self):
        other = self.resource("Service", "envoy-external")["spec"]["selector"]
        self.resource("Service")["spec"]["selector"] = other
        deployment = self.resource("Deployment")["spec"]
        deployment["selector"]["matchLabels"] = other
        deployment["template"]["metadata"]["labels"] = other
        self.resource("Pod")["metadata"]["labels"] = other
        self.assertIn("does not identify this Gateway", self.verify()[1])

    def test_drift_in_controller_inputs_or_generated_resources(self):
        svc = self.resource("Service")
        gw = self.resource("Gateway")
        for target, key, value, pattern in (
            (self.klass["spec"]["parametersRef"], "name", "other", "GatewayClass"),
            (self.proxy["spec"]["provider"]["kubernetes"]["envoyService"], "allocateLoadBalancerNodePorts", True,
             "EnvoyProxy"),
            (gw["status"]["addresses"][0], "value", "192.0.2.9", "load balancer IP"),
            (gw["status"]["listeners"][1]["conditions"][2], "status", "False", "https.*ResolvedRefs"),
            (gw["spec"]["listeners"][0], "port", 8080, "listeners"),
            (svc["metadata"]["ownerReferences"][0], "uid", "previous", "owned"),
            (self.resource("Deployment")["metadata"]["ownerReferences"][0], "uid", "previous", "owned"),
            (svc["spec"], "selector", {}, "selector"),
            (svc["spec"], "allocateLoadBalancerNodePorts", True, "allocateLoadBalancerNodePorts"),
            (svc["spec"]["ports"][0], "targetPort", 80, "TCP/80"),
            (self.resource("EndpointSlice")["ports"][1], "port", 443, "TCP/443"),
        ):
            with self.subTest(key=key, reason=pattern), patch.dict(target, {key: value}):
                status, detail = self.verify()
                self.assertEqual(status, "fail")
                self.assertRegex(detail, pattern)

    def test_stale_status_and_incomplete_rollouts_wait(self):
        for target, key, value in (
            (self.klass["metadata"], "generation", 2),
            (self.resource("Gateway")["metadata"], "generation", 2),
            (self.resource("Deployment")["status"], "readyReplicas", 0),
        ):
            with self.subTest(key=key), patch.dict(target, {key: value}):
                self.assertEqual(self.verify()[0], "wait")

    def test_missing_external_service_fails_closed(self):
        self.live.remove(self.resource("Service", "envoy-external"))
        self.assertIn("missing or deleting generated Service envoy-external", self.verify()[1])
