"""Check the Services and workloads rendered from one promoted Git commit."""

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

from cluster_target_contract import TargetPreflightError, anton_kubectl_prefix

REPO = Path(__file__).resolve().parents[2]
LB_IP = "lbipam.cilium.io/ips"
SUPPLY = "scripts/data/flate-cluster-secrets.yaml"
WORKLOADS = {"Deployment", "DaemonSet"}
LIVE_KINDS = ("services,deployments.apps,daemonsets.apps,replicasets.apps,pods,"
              "endpointslices.discovery.k8s.io,helmreleases.helm.toolkit.fluxcd.io")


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
            ["git", "archive", sha, "kubernetes", SUPPLY], cwd=REPO,
            check=True, capture_output=True, timeout=30,
        )
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as files:
            files.extractall(directory, filter="data")
        # flate resolves Flux paths from the repository root. Start at the
        # cluster Kustomization so each child has just one producer.
        subprocess.run(["git", "init", "-q"], cwd=directory, check=True, capture_output=True, timeout=10)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("FLATE_", "SOPS_", "GIT_")) and k != "KUBECONFIG"}
        result = subprocess.run(
            ["flate", "build", "--no-progress", "--strict-substitutions", "-p", "./kubernetes/flux/cluster",
             "--supply", SUPPLY, "--only-kinds", "Service,Deployment,DaemonSet", "-o", "json"],
            cwd=directory, env=env, capture_output=True, check=True, timeout=120,
        )
        objects = json.loads(result.stdout)
    validate_dns(objects)
    return objects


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


class Drift(Exception):
    """A settled object differs from the promoted render."""


class Settling(Exception):
    """A controller is still rolling out the promoted revision."""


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


def check_workload(want, live, objects):
    name = want["metadata"]["name"]
    status = live.get("status", {})
    spec = want["spec"]["template"]["spec"]
    if live["metadata"].get("generation") != status.get("observedGeneration"):
        raise Settling(f"{name} controller has not observed the new generation")
    uid = live["metadata"]["uid"]
    if want["kind"] == "Deployment":
        replicas = want["spec"].get("replicas", 1)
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
    ports = container_ports(spec)
    actual_spec = live["spec"]["template"]["spec"]
    changed = ports ^ container_ports(actual_spec)
    if changed:
        diff = ", ".join(sorted(f"{proto}/{port} ({label})" for _, label, proto, port in changed))
        raise Drift(f"{name} container ports differ from the render: {diff}")
    pods = [p for p in objects if p["kind"] == "Pod" and controller(p) in owners
            and not p["metadata"].get("deletionTimestamp")]
    if len(pods) != replicas or any(ready(p) != "True" or not p["spec"].get("nodeName") for p in pods):
        raise Settling(f"{name} expected {replicas} scheduled, Ready Pods owned by the workload")
    if any(not ports <= container_ports(p["spec"]) for p in pods):
        raise Drift(f"{name} Pods lack rendered container ports")
    rule = hostname_rule(spec)
    if rule:
        applied = hostname_rule(actual_spec)
        if not applied or any(applied.get(k) != v for k, v in rule.items()):
            raise Drift(f"{name} required hostname spread rule differs from the render")
        counts_by_node = Counter(p["spec"]["nodeName"] for p in pods)
        least = min(counts_by_node.values()) if len(counts_by_node) > 1 else 0
        if max(counts_by_node.values()) - least > rule["maxSkew"]:
            raise Drift(f"{name} replicas share a node despite required hostname spread")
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


def compare_namespace(desired, objects):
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
        if key not in live or live[key]["metadata"].get("deletionTimestamp"):
            raise Drift(f"missing or deleting {key[0]} {key[1]}")
        if want["kind"] == "Service":
            check_service(want, live[key])
    backends = []
    for want in desired:
        if want["kind"] in WORKLOADS:
            pods = check_workload(want, live[want["kind"], want["metadata"]["name"]], objects)
            backends.append((want["spec"]["template"]["metadata"]["labels"], pods))
    for want in desired:
        if want["kind"] == "Service":
            name = want["metadata"]["name"]
            selector = want["spec"].get("selector")
            selected = [pods for labels, pods in backends if selector and selector.items() <= labels.items()]
            if len(selected) != 1:
                raise Drift(f"Service {name} must select exactly one rendered Deployment or DaemonSet")
            check_endpoints(want, live["Service", name], selected[0], objects)


def verify_live(sha):
    namespaces = defaultdict(list)
    for obj in render(sha):
        namespaces[obj["metadata"]["namespace"]].append(obj)
    services = workloads = 0
    waiting = []
    for namespace, desired in sorted(namespaces.items()):
        objects = kube_get(LIVE_KINDS, "-n", namespace)["items"]
        try:
            compare_namespace(desired, objects)
        except Drift as error:
            return "fail", f"{namespace}: {error}"
        except Settling as error:
            waiting.append(f"{namespace}: {error}")
        services += sum(o["kind"] == "Service" for o in desired)
        workloads += sum(o["kind"] in WORKLOADS for o in desired)
    if waiting:
        return "wait", ", ".join(waiting)
    return "pass", (f"{services} Services and their ready endpoints, {workloads} workloads and replica "
                    f"placement match {sha[:12]}")
