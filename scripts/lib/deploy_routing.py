"""Verify Anton's HTTPS redirect, wildcard certificate and GitHub webhook.

The render uses a dummy zone. Resolve the live zone from the LAN DNS ConfigMap
and keep domain names, Secret references and the receiver path out of reports.
"""

import re
from datetime import datetime, timezone

from cluster_render import CLUSTER_PATH
from deploy_status import Drift, Settling, require_conditions

ENVOY_CONTROLLER = "gateway.envoyproxy.io/gatewayclass-controller"
GATEWAY_GROUP = "gateway.networking.k8s.io"
ROUTING_KINDS = {
    "HTTPRoute": "httproutes.gateway.networking.k8s.io",
    "Certificate": "certificates.cert-manager.io",
    "Receiver": "receivers.notification.toolkit.fluxcd.io",
}
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


def gateway_zone(corefile):
    if not isinstance(corefile, str):
        raise ValueError("expected a single DNS zone")
    zones = re.findall(r"(?m)^\s*k8s_gateway\s+([^\s{}]+)\s*\{", corefile)
    if len(zones) != 1 or not re.fullmatch(rf"{LABEL}(?:\.{LABEL})+\.?", zones[0]):
        raise ValueError("expected a single DNS zone")
    return zones[0].rstrip(".")


def parent_key(ref, namespace):
    return (ref.get("group", GATEWAY_GROUP), ref.get("kind", "Gateway"),
            ref.get("namespace", namespace), ref.get("name"), ref.get("sectionName"), ref.get("port"))


def check_route(route, zone, *, live):
    meta, spec = route["metadata"], route["spec"]
    name, namespace = meta["name"], meta["namespace"]
    redirect = name == "https-redirect"
    section = "http" if redirect else "https"
    gateways = ["envoy-external", "envoy-internal"] if redirect else ["envoy-external"]
    expected = {(GATEWAY_GROUP, "Gateway", "network", g, section, None) for g in gateways}
    parents = [parent_key(ref, namespace) for ref in spec.get("parentRefs", [])]
    if set(parents) != expected or len(parents) != len(expected):
        raise Drift(f"HTTPRoute {name} must attach to its intended Gateway listeners")
    if spec.get("hostnames", []) != ([] if redirect else [f"flux-webhook.{zone}"]):
        raise Drift(f"HTTPRoute {name} has unexpected hostnames")
    rules = spec.get("rules", [])
    if len(rules) != 1:
        raise Drift(f"HTTPRoute {name} must have one rule")
    rule = rules[0]
    match = [{"path": {"type": "PathPrefix", "value": "/" if redirect else "/hook/"}}]
    # The Gateway API defaults an omitted match to PathPrefix /.
    if rule.get("matches", match if redirect else []) != match:
        raise Drift(f"HTTPRoute {name} has an unexpected path match")
    backends = rule.get("backendRefs", [])
    if redirect:
        filters = [{"type": "RequestRedirect", "requestRedirect": {"scheme": "https", "statusCode": 301}}]
        if backends or rule.get("filters") != filters:
            raise Drift("HTTPRoute https-redirect must redirect HTTP to HTTPS with 301")
    else:
        backend = backends[0] if len(backends) == 1 else {}
        if (backend.get("group", "") != "" or backend.get("kind", "Service") != "Service"
                or backend.get("namespace", namespace) != "flux-system" or backend.get("name") != "webhook-receiver"
                or backend.get("port") != 80 or backend.get("weight", 1) <= 0
                or backend.get("filters") or rule.get("filters")):
            raise Drift("HTTPRoute github-webhook must route to Service flux-system/webhook-receiver on TCP/80")
    if live:
        statuses = route.get("status", {}).get("parents", [])
        for parent in parents:
            label = f"HTTPRoute {name} on {parent[3]}/{section}"
            matches = [p for p in statuses if p.get("controllerName") == ENVOY_CONTROLLER
                       and parent_key(p.get("parentRef", {}), namespace) == parent]
            if not matches:
                raise Settling(f"{label} has no status from Envoy Gateway")
            if len(matches) != 1:
                raise Drift(f"{label} has ambiguous parent status")
            require_conditions(matches[0], meta["generation"], label, "Accepted", "ResolvedRefs")


def certificate_name(zone):
    return zone.replace(".", "-") + "-production"


def check_certificate(cert, zone, gateways, *, live):
    spec = cert["spec"]
    secret = certificate_name(zone) + "-tls"
    issuer = spec.get("issuerRef", {})
    if (spec.get("secretName") != secret or spec.get("commonName") != zone
            or set(spec.get("dnsNames", [])) != {zone, f"*.{zone}"}
            or issuer.get("group", "cert-manager.io") != "cert-manager.io"
            or issuer.get("kind") != "ClusterIssuer" or issuer.get("name") != "letsencrypt-production"):
        raise Drift("network wildcard Certificate has the wrong DNS names, Secret or issuer")
    for gateway in gateways:
        tls = next((l.get("tls", {}) for l in gateway["spec"]["listeners"] if l["name"] == "https"), {})
        refs = tls.get("certificateRefs", [])
        ref = refs[0] if len(refs) == 1 else {}
        if (tls.get("mode", "Terminate") != "Terminate" or ref.get("group", "") != ""
                or ref.get("kind", "Secret") != "Secret" or ref.get("namespace", "network") != "network"
                or ref.get("name") != secret):
            raise Drift(f"Gateway {gateway['metadata']['name']} must use the network wildcard Certificate")
    if live:
        status = cert.get("status", {})
        require_conditions(status, cert["metadata"]["generation"], "network wildcard Certificate", "Ready")
        try:
            start = datetime.fromisoformat(status["notBefore"])
            end = datetime.fromisoformat(status["notAfter"])
            valid = start <= datetime.now(timezone.utc) < end
        except (KeyError, TypeError, ValueError):
            raise Drift("network wildcard Certificate lacks a valid time range") from None
        if not valid:
            raise Drift("network wildcard Certificate is expired or not yet valid")


def check_receiver(receiver, *, expected=None):
    spec = receiver["spec"]
    resources = {(r.get("apiVersion"), r.get("kind"), r.get("namespace", "flux-system"), r.get("name"))
                 for r in spec.get("resources") or []}
    events = set(spec.get("events") or [])
    # The notification controller's Role grants access to this one Secret.
    if (spec.get("type") != "github" or spec.get("suspend") or "push" not in events
            or spec.get("secretRef", {}).get("name") != "github-webhook-token-secret"
            or resources != {("source.toolkit.fluxcd.io/v1", "GitRepository", "flux-system", "flux-system"),
                             ("kustomize.toolkit.fluxcd.io/v1", "Kustomization", "flux-system", "flux-system")}):
        raise Drift("Receiver github-webhook must accept GitHub pushes and reconcile both Flux roots")
    if expected is not None:
        if events != set(expected["spec"]["events"]):
            raise Drift("Receiver github-webhook events differ from the render")
        status = receiver.get("status", {})
        generation = receiver["metadata"]["generation"]
        if status.get("observedGeneration") != generation:
            raise Settling("Receiver github-webhook has not reconciled its current generation")
        require_conditions(status, generation, "Receiver github-webhook", "Ready")
        if not re.fullmatch(r"/hook/[^/\s]+", status.get("webhookPath") or ""):
            raise Drift("Receiver github-webhook has no usable webhook path")


def validate_routing(objects, gateways):
    """Fail the offline render if an entire route, certificate or receiver disappears."""
    resources = {(o["kind"], o["metadata"].get("namespace"), o["metadata"]["name"]): o for o in objects}
    try:
        config = resources["ConfigMap", "network", "k8s-gateway"]
        zone = gateway_zone(config.get("data", {}).get("Corefile", ""))
        instance = resources["FluxInstance", "flux-system", "flux"]["spec"]
        if instance.get("sync", {}).get("path") != CLUSTER_PATH:
            raise Drift("FluxInstance sync path differs from the Flate cluster root")
        if "notification-controller" not in (instance.get("components") or []):
            raise Drift("FluxInstance must enable the notification controller for the webhook")
        cert = resources["Certificate", "network", certificate_name(zone)]
        redirect = resources["HTTPRoute", "network", "https-redirect"]
        webhook = resources["HTTPRoute", "flux-system", "github-webhook"]
        receiver = resources["Receiver", "flux-system", "github-webhook"]
        check_route(redirect, zone, live=False)
        check_route(webhook, zone, live=False)
        check_certificate(cert, zone, gateways, live=False)
        check_receiver(receiver)
    except KeyError as error:
        raise RuntimeError(f"render is missing routing input {error}") from None
    except (ValueError, Drift) as error:
        raise RuntimeError(f"invalid routing render: {error}") from None
    return [redirect, webhook, receiver, cert]
