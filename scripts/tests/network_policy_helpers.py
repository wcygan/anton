"""Shared NetworkPolicy matching helpers for source-level egress unit tests."""

from __future__ import annotations

import ipaddress


def labels_match(selector, labels):
    if set(selector) != {"matchLabels"} or not selector["matchLabels"]:
        raise AssertionError("review any new or broad selector semantics")
    return all(labels.get(k) == v for k, v in selector["matchLabels"].items())


def allows(policy, namespace, labels, port, protocol="TCP", address=None):
    for rule in policy["spec"]["egress"]:
        if not any(
            p["port"] == port and p.get("protocol", "TCP") == protocol
            for p in rule["ports"]
        ):
            continue
        for peer in rule["to"]:
            if "ipBlock" in peer:
                if set(peer) != {"ipBlock"} or set(peer["ipBlock"]) - {"cidr", "except"}:
                    raise AssertionError("review changed IP block semantics")
                if (
                    address
                    and ipaddress.ip_address(address) in ipaddress.ip_network(peer["ipBlock"]["cidr"])
                    and not any(
                        ipaddress.ip_address(address) in ipaddress.ip_network(block)
                        for block in peer["ipBlock"].get("except", [])
                    )
                ):
                    return True
                continue
            if "podSelector" not in peer or set(peer) - {"podSelector", "namespaceSelector"}:
                raise AssertionError("pod identity is required")
            correct_ns = (
                labels_match(peer["namespaceSelector"], {"kubernetes.io/metadata.name": namespace})
                if "namespaceSelector" in peer
                else namespace == policy["metadata"]["namespace"]
            )
            if correct_ns and labels_match(peer["podSelector"], labels):
                return True
    return False
