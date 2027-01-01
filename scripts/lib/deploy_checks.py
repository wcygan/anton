"""Check workloads, Services and ingress against one promoted Git commit."""

import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
from collections import Counter, defaultdict
from functools import cache, lru_cache
from pathlib import Path
from typing import NamedTuple

from cluster_render import SUPPLY, TALENV, flate_command
from cluster_target_contract import TargetPreflightError, anton_kubectl_prefix
from deploy_routing import (
    ENVOY_CONTROLLER, ROUTING_KINDS, certificate_name, check_certificate, check_receiver,
    check_route, gateway_zone, validate_routing,
)
from deploy_status import Drift, Settling, require_conditions

REPO = Path(__file__).resolve().parents[2]
LB_IP = "lbipam.cilium.io/ips"
WORKLOADS = {"Deployment", "DaemonSet"}
LIVE_KINDS = ("services,deployments.apps,daemonsets.apps,replicasets.apps,pods,"
              "endpointslices.discovery.k8s.io,helmreleases.helm.toolkit.fluxcd.io")
ENVOY_KINDS = "gateways.gateway.networking.k8s.io,envoyproxies.gateway.envoyproxy.io"
GATEWAYS = {"envoy-internal", "envoy-external"}
# Envoy Gateway maps these privileged listeners to unprivileged proxy ports.
# They are numeric Service targets, not declared container ports.
LISTENERS = {("http", "HTTP", 80): 10080, ("https", "HTTPS", 443): 10443}


@cache
def kubectl_prefix():
    try:
        return anton_kubectl_prefix(REPO)
    except TargetPreflightError as error:
        raise RuntimeError(str(error)) from None


def kube_get(*args):
    # Bind every read to the verified context. Never include stderr in evidence
    # because kubectl can report the private API endpoint on connection errors.
    try:
        result = subprocess.run(
            [*kubectl_prefix(), "--request-timeout=15s", "get", *args, "-o", "json"],
            capture_output=True, check=True, timeout=30,
        )
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        raise RuntimeError(f"could not read {' '.join(args)} from Anton") from None


@lru_cache(maxsize=1)
def render(sha):
    """Render once per observed revision, independent of the operator's checkout."""
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise RuntimeError("expected a full deploy commit SHA")
    with tempfile.TemporaryDirectory(prefix="anton-deploy-") as directory:
        archive = subprocess.run(
            ["git", "archive", sha, "kubernetes", SUPPLY, TALENV], cwd=REPO,
            check=True, capture_output=True, timeout=30,
        )
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as files:
            files.extractall(directory, filter="data")
        # Flate resolves Flux paths from the Git root of the extracted tree.
        subprocess.run(["git", "init", "-q"], cwd=directory, check=True, capture_output=True, timeout=10)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("FLATE_", "SOPS_", "GIT_")) and k != "KUBECONFIG"}
        result = subprocess.run(
            [*flate_command(Path(directory), "build"),
             "--only-kinds", "Service,Deployment,DaemonSet,Gateway,GatewayClass,EnvoyProxy,ConfigMap,"
                             "HTTPRoute,Certificate,Receiver,FluxInstance",
             "-o", "json"],
            cwd=directory, env=env, capture_output=True, check=True, timeout=120,
        )
        objects = json.loads(result.stdout)
    validate_dns(objects)
    envoy = validate_envoy(objects)
    routing = validate_routing(objects, [o for o in envoy if o["kind"] == "Gateway"])
    return [o for o in objects if o["kind"] in WORKLOADS or o["kind"] == "Service"] + envoy + routing


def validate_dns(objects):
    """Both DNS paths must work even if a chart changes its default ports."""
    for namespace, name in (("network", "k8s-gateway"), ("kube-system", "kube-dns")):
        services = [o for o in objects if o["kind"] == "Service" and o["metadata"]["name"] == name
                    and o["metadata"]["namespace"] == namespace]
        if len(services) != 1 or not {"UDP", "TCP"} <= {
            p.get("protocol", "TCP") for p in services[0]["spec"]["ports"] if p["port"] == 53
        }:
            raise RuntimeError(f"render of {namespace}/{name} must include both UDP/53 and TCP/53")
        spec = services[0]["spec"]
        if name == "k8s-gateway" and (spec.get("type") != "LoadBalancer"
                                      or spec.get("allocateLoadBalancerNodePorts") is not False
                                      or any(p.get("nodePort") for p in spec["ports"])):
            raise RuntimeError("render of network/k8s-gateway requires a LoadBalancer without NodePorts")
        templates = [o["spec"]["template"] for o in objects if o["kind"] in WORKLOADS
                     and o["metadata"]["namespace"] == namespace and spec.get("selector")
                     and spec["selector"].items() <= o["spec"]["template"]["metadata"]["labels"].items()]
        if len(templates) != 1:
            raise RuntimeError(f"render of {namespace}/{name} must select one DNS workload")
        ports = container_ports(templates[0]["spec"])
        for _, protocol, number, target in service_ports(spec):
            if number == 53 and not any(proto == protocol and target in (label, port)
                                        for _, label, proto, port in ports):
                raise RuntimeError(f"render of {namespace}/{name} has no {protocol} container port for {target}")


def ready(obj):
    return next((c["status"] for c in obj.get("status", {}).get("conditions", [])
                 if c["type"] == "Ready"), "Unknown")


def controller(obj):
    return next((r["uid"] for r in obj["metadata"].get("ownerReferences", []) if r.get("controller")), None)


def container_ports(spec):
    return {(c["name"], p.get("name", ""), p.get("protocol", "TCP"), p["containerPort"])
            for c in spec["containers"] for p in c.get("ports") or []}


def hostname_rule(spec):
    return next((c for c in spec.get("topologySpreadConstraints") or []
                 if c["topologyKey"] == "kubernetes.io/hostname" and c["whenUnsatisfiable"] == "DoNotSchedule"), None)


def check_rollout(live, objects, replicas, rule):
    name = live["metadata"]["name"]
    status = live.get("status", {})
    if live["metadata"].get("generation") != status.get("observedGeneration"):
        raise Settling(f"{name} controller has not observed the new generation")
    uid = live["metadata"]["uid"]
    if live["kind"] == "Deployment":
        if live["spec"].get("replicas", 1) != replicas:
            raise Drift(f"{name} expected {replicas} replicas")
        counts = ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas")
        owners = {o["metadata"]["uid"] for o in objects if o["kind"] == "ReplicaSet" and controller(o) == uid}
    else:
        replicas = status.get("desiredNumberScheduled", 0)
        counts = ("currentNumberScheduled", "updatedNumberScheduled", "numberReady", "numberAvailable")
        owners = {uid}
    if not replicas or any(status.get(key, 0) != replicas for key in counts):
        raise Settling(f"{name} rollout has not reached {replicas} updated, ready and available replicas")
    pods = [p for p in objects if p["kind"] == "Pod" and controller(p) in owners
            and not p["metadata"].get("deletionTimestamp")]
    if len(pods) != replicas or any(ready(p) != "True" or not p["spec"].get("nodeName") for p in pods):
        raise Settling(f"{name} expected {replicas} scheduled, Ready Pods owned by the workload")
    if rule:
        applied = hostname_rule(live["spec"]["template"]["spec"])
        if not applied or any(applied.get(k) != v for k, v in rule.items()):
            raise Drift(f"{name} required hostname spread rule differs from the render")
        counts_by_node = Counter(p["spec"]["nodeName"] for p in pods)
        least = min(counts_by_node.values()) if len(counts_by_node) > 1 else 0
        if max(counts_by_node.values()) - least > rule["maxSkew"]:
            raise Drift(f"{name} replicas share a node despite required hostname spread")
    return pods


def check_workload(want, live, objects):
    name = want["metadata"]["name"]
    spec = want["spec"]["template"]["spec"]
    pods = check_rollout(live, objects, want["spec"].get("replicas", 1), hostname_rule(spec))
    ports = container_ports(spec)
    changed = ports ^ container_ports(live["spec"]["template"]["spec"])
    if changed:
        diff = ", ".join(sorted(f"{proto}/{port} ({label})" for _, label, proto, port in changed))
        raise Drift(f"{name} container ports differ from the render: {diff}")
    if any(not ports <= container_ports(p["spec"]) for p in pods):
        raise Drift(f"{name} Pods lack rendered container ports")
    return pods


def service_ports(spec):
    # Do not key on the port number alone. DNS shares 53 across two protocols.
    return {(p.get("name", ""), p.get("protocol", "TCP"), p["port"], p.get("targetPort", p["port"]))
            for p in spec["ports"]}


def check_service(want, live):
    name, spec, actual = want["metadata"]["name"], want["spec"], live["spec"]
    if (spec.get("type", "ClusterIP") != actual.get("type", "ClusterIP")
            or spec.get("selector") != actual.get("selector")):
        raise Drift(f"Service {name} type or selector differs from the render")
    for key in ("clusterIP", "allocateLoadBalancerNodePorts", "externalTrafficPolicy"):
        if key in spec and actual.get(key) != spec[key]:
            raise Drift(f"Service {name} {key} differs from the render")
    address = (want["metadata"].get("annotations") or {}).get(LB_IP)
    if address:
        ingress = live.get("status", {}).get("loadBalancer", {}).get("ingress", [])
        if (live["metadata"].get("annotations") or {}).get(LB_IP) != address:
            raise Drift(f"Service {name} requested load balancer IP differs from the render")
        if [entry.get("ip") for entry in ingress] != [address]:
            raise Drift(f"Service {name} load balancer IP differs from the render")
    ports = service_ports(spec)
    actual_ports = service_ports(actual)
    if ports != actual_ports:
        diff = ", ".join(sorted(f"{proto}/{port} ({label} -> {target})"
                                for label, proto, port, target in ports ^ actual_ports))
        raise Drift(f"Service {name} ports differ from the render: {diff}")
    # Disabling automatic allocation does not release existing NodePorts.
    # Match explicit assignments by transport, even when UDP and TCP share 53.
    expected = {(p.get("protocol", "TCP"), p["port"]): p.get("nodePort") for p in spec["ports"]}
    mismatches = []
    for p in actual["ports"]:
        protocol, port = p.get("protocol", "TCP"), p["port"]
        assigned, requested = p.get("nodePort"), expected[protocol, port]
        if requested and assigned != requested:
            mismatches.append(f"{protocol}/{port} expected NodePort {requested}, got {assigned or 'none'}")
        elif assigned and not requested and spec.get("allocateLoadBalancerNodePorts") is False:
            mismatches.append(f"{protocol}/{port} has unexpected NodePort {assigned}")
    if mismatches:
        raise Drift(f"Service {name} " + ", ".join(mismatches))


def check_endpoints(want, live, pods, objects):
    name = want["metadata"]["name"]
    pod_ips = {pod["metadata"]["uid"]: {ip["ip"] for ip in pod["status"].get("podIPs", [])} for pod in pods}
    endpoints = defaultdict(set)
    for item in objects:
        if item["kind"] != "EndpointSlice" or controller(item) != live["metadata"]["uid"]:
            continue
        if item["metadata"].get("labels", {}).get("kubernetes.io/service-name") != name:
            continue
        for endpoint in item.get("endpoints") or []:
            conditions = endpoint.get("conditions", {})
            ref = endpoint.get("targetRef", {})
            if (conditions.get("ready") is not True or conditions.get("terminating")
                    or conditions.get("serving") is False or ref.get("kind") != "Pod"):
                continue
            uid = ref.get("uid")
            if not endpoint.get("addresses") or not set(endpoint["addresses"]) <= pod_ips.get(uid, set()):
                raise Drift(f"Service {name} has an endpoint outside its Ready Pods")
            for p in item.get("ports") or []:
                endpoints[p.get("name", ""), p.get("protocol", "TCP"), p.get("port")].add(uid)
    for label, protocol, number, target in sorted(service_ports(want["spec"])):
        if isinstance(target, str):
            resolved = {port for pod in pods for _, n, proto, port in container_ports(pod["spec"])
                        if (n, proto) == (target, protocol)}
            if len(resolved) != 1:
                raise Drift(f"Service {name} cannot resolve {protocol}/{target} on its Pods")
            target = resolved.pop()
        if endpoints[label, protocol, target] != pod_ips.keys():
            raise Drift(f"Service {name} {protocol}/{number} -> {target} lacks the exact Ready Pod endpoints")


def gateway_ip(gateway):
    return gateway["spec"].get("infrastructure", {}).get("annotations", {}).get(LB_IP)


def listeners(gateway):
    return {(item["name"], item["protocol"], item["port"]) for item in gateway["spec"].get("listeners", [])}


class ProxySettings(NamedTuple):
    service: dict
    replicas: int
    spread: dict | None


def proxy_settings(proxy):
    provider = proxy["spec"].get("provider", {}).get("kubernetes", {})
    service = provider.get("envoyService", {})
    deployment = provider.get("envoyDeployment", {})
    return ProxySettings(
        service={"type": service.get("type", "LoadBalancer"),
                 "externalTrafficPolicy": service.get("externalTrafficPolicy", "Cluster"),
                 "allocateLoadBalancerNodePorts": service.get("allocateLoadBalancerNodePorts", True)},
        replicas=deployment.get("replicas", 1),
        spread=hostname_rule(deployment.get("pod", {})),
    )


def validate_envoy(objects):
    """Select Anton's two Gateways and their controller inputs from the promoted render."""
    network = {(o["kind"], o["metadata"]["name"]): o for o in objects
               if o["kind"] == "GatewayClass" or o["metadata"].get("namespace") == "network"}
    klass = network.get(("GatewayClass", "envoy"), {}).get("spec", {})
    ref = {"group": "gateway.envoyproxy.io", "kind": "EnvoyProxy", "name": "envoy", "namespace": "network"}
    if (klass.get("controllerName") != ENVOY_CONTROLLER
            or klass.get("parametersRef") != ref):
        raise RuntimeError("render of GatewayClass envoy must reference network/EnvoyProxy envoy")
    proxy = network.get(("EnvoyProxy", "envoy"))
    service = proxy_settings(proxy).service if proxy else {}
    if service.get("type") != "LoadBalancer" or service.get("allocateLoadBalancerNodePorts") is not False:
        raise RuntimeError("render of network/EnvoyProxy envoy requires a LoadBalancer without NodePort allocation")
    inputs = [network["GatewayClass", "envoy"], proxy]
    for name in sorted(GATEWAYS):
        gateway = network.get(("Gateway", name))
        if (not gateway or gateway["spec"].get("gatewayClassName") != "envoy"
                or not gateway_ip(gateway) or listeners(gateway) != LISTENERS.keys()):
            raise RuntimeError(f"render of network/{name} requires class envoy, a load balancer IP "
                               "and HTTP/HTTPS listeners")
        inputs.append(gateway)
    return inputs


def check_conditions(obj, *required, listener=None):
    label = f"{obj['kind']} {obj['metadata']['name']}"
    status = obj.get("status", {})
    if listener:
        label += f" listener {listener}"
        status = next((s for s in status.get("listeners", []) if s["name"] == listener), {})
    require_conditions(status, obj["metadata"]["generation"], label, *required)


def check_gateway(want, settings, live, objects):
    """Bind both generated resources to this Gateway incarnation in GatewayNamespace mode."""
    name = want["metadata"]["name"]
    gateway = live["Gateway", name]
    check_conditions(gateway, "Accepted", "Programmed")
    address = gateway_ip(want)
    if (gateway["spec"]["gatewayClassName"] != want["spec"]["gatewayClassName"]
            or listeners(gateway) != listeners(want) or gateway_ip(gateway) != address):
        raise Drift(f"Gateway {name} class, listeners or requested IP differ from the render")
    for label, _, _ in sorted(listeners(want)):
        check_conditions(gateway, "Accepted", "Programmed", "ResolvedRefs", listener=label)
    if gateway["status"].get("addresses") != [{"type": "IPAddress", "value": address}]:
        raise Drift(f"Gateway {name} load balancer IP differs from the render")
    for kind in ("Service", "Deployment"):
        child = live.get((kind, name))
        if not child or child["metadata"].get("deletionTimestamp"):
            raise Drift(f"missing or deleting generated {kind} {name}")
        # Envoy sets ownerReferences without the controller flag.
        if not any(ref["kind"] == "Gateway" and ref["name"] == name and ref["uid"] == gateway["metadata"]["uid"]
                   for ref in child["metadata"].get("ownerReferences", [])):
            raise Drift(f"{kind} {name} is not owned by the current Gateway")
    deployment = live["Deployment", name]
    pods = check_rollout(deployment, objects, settings.replicas, settings.spread)
    selector = deployment["spec"]["selector"].get("matchLabels", {})
    owner = {"gateway.envoyproxy.io/owning-gateway-name": name,
             "gateway.envoyproxy.io/owning-gateway-namespace": want["metadata"]["namespace"]}
    if not owner.items() <= selector.items() or any(
            not selector.items() <= p["metadata"].get("labels", {}).items()
            for p in [deployment["spec"]["template"], *pods]):
        raise Drift(f"Deployment {name} selector does not identify this Gateway's Pods")
    ports = [{"name": f"{protocol.lower()}-{port}", "port": port, "targetPort": LISTENERS[label, protocol, port]}
             for label, protocol, port in listeners(want)]
    return {"metadata": {"name": name, "annotations": {LB_IP: address}},
            "spec": {**settings.service, "selector": selector, "ports": ports}}, pods


def check_gateways(desired, live, objects):
    gateways = [o for o in desired if o["kind"] == "Gateway"]
    if not gateways:
        return []
    inputs = {(o["kind"], o["metadata"]["name"]): o for o in desired}
    klass = "GatewayClass", "envoy"
    proxy = "EnvoyProxy", "envoy"
    check_conditions(live[klass], "Accepted")
    if any(inputs[klass]["spec"][k] != live[klass]["spec"].get(k) for k in ("controllerName", "parametersRef")):
        raise Drift("GatewayClass envoy controller or parameters differ from the render")
    settings = proxy_settings(inputs[proxy])
    if settings != proxy_settings(live[proxy]):
        raise Drift("EnvoyProxy envoy Service or rollout settings differ from the render")
    return [check_gateway(want, settings, live, objects) for want in gateways]


def check_webhook_backend(live, objects):
    """Flux Operator generates this backend outside Flate's workload render."""
    service = live.get(("Service", "webhook-receiver"))
    deployment = live.get(("Deployment", "notification-controller"))
    owner = {"app.kubernetes.io/managed-by": "flux-operator", "fluxcd.controlplane.io/name": "flux",
             "fluxcd.controlplane.io/namespace": "flux-system"}
    for resource, label in ((service, "Service webhook-receiver"), (deployment, "Deployment notification-controller")):
        if not resource or resource["metadata"].get("deletionTimestamp"):
            raise Drift(f"missing or deleting {label}")
        if not owner.items() <= resource["metadata"].get("labels", {}).items():
            raise Drift(f"{label} lacks the Flux instance labels")
    spec = deployment["spec"]
    selector = service["spec"].get("selector", {})
    if (service["spec"].get("type", "ClusterIP") != "ClusterIP"
            or selector.get("app") != "notification-controller"
            or selector != spec["selector"].get("matchLabels")):
        raise Drift("Service webhook-receiver must select the notification controller as a ClusterIP")
    ports = [p for p in service["spec"]["ports"] if p["port"] == 80 and p.get("protocol", "TCP") == "TCP"]
    if len(ports) != 1 or ports[0].get("targetPort") != "http-webhook":
        raise Drift("Service webhook-receiver must map TCP/80 to http-webhook")
    pods = check_rollout(deployment, objects, spec.get("replicas", 1), None)
    named_ports = {p for p in container_ports(spec["template"]["spec"]) if p[1:3] == ("http-webhook", "TCP")}
    if len(named_ports) != 1 or any(not named_ports <= container_ports(p["spec"]) for p in pods):
        raise Drift("Deployment notification-controller and its Pods must expose the same TCP/http-webhook port")
    if any(not selector.items() <= p["metadata"].get("labels", {}).items() for p in [spec["template"], *pods]):
        raise Drift("Service webhook-receiver does not select the notification controller Pods")
    # Only the HTTP port is a backend of the public route.
    check_endpoints({"metadata": {"name": "webhook-receiver"}, "spec": {"ports": ports}}, service, pods, objects)


def compare_namespace(desired, objects, zone=None):
    live = {(o["kind"], o["metadata"]["name"]): o for o in objects}
    releases = {o["metadata"].get("labels", {}).get("helm.toolkit.fluxcd.io/name") for o in desired}
    for name in sorted(releases - {None}):
        release = live.get(("HelmRelease", name))
        if not release:
            raise Drift(f"missing HelmRelease {name}")
        if (release["metadata"]["generation"] != release.get("status", {}).get("observedGeneration")
                or ready(release) == "Unknown"):
            raise Settling(f"HelmRelease {name} has not reconciled its current generation")
        if ready(release) != "True":
            raise Drift(f"HelmRelease {name} is not Ready")
    for want in desired:
        key = want["kind"], want["metadata"]["name"]
        if key[0] == "Certificate":
            continue
        if key not in live or live[key]["metadata"].get("deletionTimestamp"):
            raise Drift(f"missing or deleting {key[0]} {key[1]}")
        if want["kind"] == "HTTPRoute":
            check_route(live[key], zone, live=True)
        elif want["kind"] == "Receiver":
            check_receiver(live[key], expected=want)
            check_webhook_backend(live, objects)
    generated = check_gateways(desired, live, objects)
    if any(o["kind"] == "Certificate" for o in desired):
        cert = live.get(("Certificate", certificate_name(zone)))
        if not cert or cert["metadata"].get("deletionTimestamp"):
            raise Drift("missing or deleting network wildcard Certificate")
        gateways = [live["Gateway", name] for name in sorted(GATEWAYS)]
        check_certificate(cert, zone, gateways, live=True)
    services = [o for o in desired if o["kind"] == "Service"]
    errors = []
    for want in services + [service for service, _ in generated]:
        try:
            check_service(want, live["Service", want["metadata"]["name"]])
        except Drift as error:
            errors.append(str(error))
    if errors:
        raise Drift(" | ".join(errors))
    backends = []
    for want in desired:
        if want["kind"] in WORKLOADS:
            pods = check_workload(want, live[want["kind"], want["metadata"]["name"]], objects)
            backends.append((want["spec"]["template"]["metadata"]["labels"], pods))
    for want in services:
        name = want["metadata"]["name"]
        selector = want["spec"].get("selector")
        selected = [pods for labels, pods in backends if selector and selector.items() <= labels.items()]
        if len(selected) != 1:
            raise Drift(f"Service {name} must select exactly one rendered Deployment or DaemonSet")
        check_endpoints(want, live["Service", name], selected[0], objects)
    for want, pods in generated:
        check_endpoints(want, live["Service", want["metadata"]["name"]], pods, objects)


def verify_live(sha):
    namespaces = defaultdict(list)
    rendered = render(sha)
    routes = sum(o["kind"] == "HTTPRoute" for o in rendered)
    zone = None
    if routes:
        config = kube_get("configmap", "k8s-gateway", "-n", "network")
        try:
            zone = gateway_zone(config.get("data", {}).get("Corefile", ""))
        except ValueError:
            return "fail", "network: cannot identify the k8s-gateway DNS zone"
    for obj in rendered:
        # GatewayClass is cluster-scoped even when flate adds the Kustomization namespace.
        namespace = "network" if obj["kind"] == "GatewayClass" else obj["metadata"]["namespace"]
        namespaces[namespace].append(obj)
    services = workloads = 0
    waiting = []
    for namespace, desired in sorted(namespaces.items()):
        counts = Counter(o["kind"] for o in desired)
        gateways = counts["Gateway"]
        kinds = f"{LIVE_KINDS},{ENVOY_KINDS}" if gateways else LIVE_KINDS
        kinds += "".join(f",{api}" for kind, api in ROUTING_KINDS.items() if counts[kind])
        objects = kube_get(kinds, "-n", namespace)["items"]
        if gateways:
            objects.append(kube_get("gatewayclasses.gateway.networking.k8s.io", "envoy"))
        try:
            compare_namespace(desired, objects, zone)
        except Drift as error:
            return "fail", f"{namespace}: {error}"
        except Settling as error:
            waiting.append(f"{namespace}: {error}")
        generated = gateways + counts["Receiver"]
        services += generated + counts["Service"]
        workloads += generated + sum(counts[k] for k in WORKLOADS)
    if waiting:
        return "wait", ", ".join(waiting)
    routing = f", {routes} HTTPRoutes, wildcard Certificate and Flux Receiver" if routes else ""
    return "pass", (f"{services} Services and their ready endpoints, {workloads} workloads and replica "
                    f"placement{routing} match {sha[:12]}")
