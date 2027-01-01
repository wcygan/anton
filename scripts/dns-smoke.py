#!/usr/bin/env python3
"""Query the internal Envoy Service through Anton's LAN DNS server over UDP and TCP."""

import ipaddress
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

from deploy_checks import LB_IP, REPO, kube_get  # noqa: E402

NETWORK = REPO / "kubernetes/apps/network"
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


def intended_ip(path, expression):
    result = subprocess.run(
        ["yq", "-er", f'{expression}."{LB_IP}"', NETWORK / path],
        capture_output=True, text=True, timeout=5, check=True,
    )
    return str(ipaddress.IPv4Address(result.stdout.strip()))


def service_name(corefile):
    # k8s_gateway synthesizes <service>.<namespace>.<zone> for LoadBalancers.
    # Reject unexpected input before passing a single absolute name to dig.
    zones = re.findall(r"(?m)^\s*k8s_gateway\s+([^\s{}]+)\s*\{", corefile)
    if len(zones) != 1 or not re.fullmatch(rf"{LABEL}(?:\.{LABEL})+\.?", zones[0]):
        raise ValueError("expected a single DNS zone")
    name = f"envoy-internal.network.{zones[0].rstrip('.')}."
    if len(name) > 254:
        raise ValueError("DNS name too long")
    return name


def targets():
    server = intended_ip("k8s-gateway/app/helmrelease.yaml", ".spec.values.service.annotations")
    expected = intended_ip(
        "envoy-gateway/app/envoy.yaml",
        'select(.kind == "Gateway" and .metadata.name == "envoy-internal") | .spec.infrastructure.annotations',
    )
    for name, address in (("k8s-gateway", server), ("envoy-internal", expected)):
        service = kube_get("service", name, "-n", "network")
        ingress = service.get("status", {}).get("loadBalancer", {}).get("ingress", [])
        if service["spec"]["type"] != "LoadBalancer" or [item.get("ip") for item in ingress] != [address]:
            raise RuntimeError(f"network/{name} does not have the intended load balancer IP")
    config = kube_get("configmap", "k8s-gateway", "-n", "network")
    return server, service_name(config["data"]["Corefile"]), expected


def check_answer(output, name, expected):
    if not re.search(r"\bstatus: NOERROR,", output):
        return "no successful DNS response"
    flags = re.search(r";; flags: ([^;]+);", output)
    if not flags or "qr" not in flags[1].split() or "tc" in flags[1].split():
        return "missing or truncated DNS response"
    answers = [line.split() for line in output.splitlines() if line and not line.startswith(";")]
    if (len(answers) != 1 or len(answers[0]) != 5 or answers[0][0].lower() != name
            or answers[0][2:] != ["IN", "A", expected]):
        return "expected exactly one A record for the internal gateway IP"
    return None


def query(server, name, expected, protocol):
    # +ignore prevents a truncated UDP response from succeeding via TCP.
    # Batch input keeps the private hostname out of argv and diagnostic output.
    transport = ["+notcp", "+ignore"] if protocol == "UDP" else ["+tcp"]
    command = ["dig", "-4", f"@{server}", "-p", "53", *transport, "+nosearch", "+noedns",
               "+time=2", "+tries=1", "+noall", "+comments", "+answer", "-f", "-"]
    try:
        with tempfile.TemporaryDirectory() as home:  # ignore the operator's .digrc
            result = subprocess.run(
                command, input=f"{name} A\n", env={**os.environ, "HOME": home},
                text=True, capture_output=True, timeout=3, check=True,
            )
    except (OSError, subprocess.SubprocessError):
        return "DNS query failed or timed out"
    return check_answer(result.stdout, name, expected)


def main():
    try:
        server, name, expected = targets()
    except RuntimeError as error:
        print(f"FAIL  {error}")
        return 1
    except (KeyError, ValueError, OSError, subprocess.SubprocessError):
        print("FAIL  cannot determine the LAN addresses or k8s-gateway DNS zone")
        return 1
    failed = False
    for protocol in ("UDP", "TCP"):
        reason = query(server, name, expected, protocol)
        failed |= bool(reason)
        print(f"{'FAIL' if reason else 'PASS'}  {protocol}/53  {reason or 'envoy-internal matches ' + expected}")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
