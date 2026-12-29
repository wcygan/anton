"""Read-only gate for one Anton node during Talos or Kubernetes maintenance.

Run it at three points of a node's maintenance:

- ``pre``: before cordon. Every check must pass before the node is cordoned.
- ``return``: after the reboot, while the node is still cordoned. It must pass
  before uncordon.
- ``post``: after uncordon. It must pass before the next node starts.

The gate only reads. Kubernetes reads always go through ``kubectl get`` and
Talos reads through ``require_read_only``, so it cannot change any state.
"""

from __future__ import annotations

import ipaddress
import json
import math
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence


PHASES = ("pre", "return", "post")

CNI_DIR = "/etc/cni/net.d"
CILIUM_CONFIG = "05-cilium.conflist"
CNI_DAEMONSETS = (("kube-system", "cilium"),)
CONTROL_PLANE = ("kube-apiserver", "kube-controller-manager", "kube-scheduler")
FLUX_KINDS = ",".join(
    (
        "kustomizations.kustomize.toolkit.fluxcd.io",
        "helmreleases.helm.toolkit.fluxcd.io",
        "gitrepositories.source.toolkit.fluxcd.io",
        "ocirepositories.source.toolkit.fluxcd.io",
        "helmrepositories.source.toolkit.fluxcd.io",
    )
)
# A pod this young, or terminating this recently, is settling, not unhealthy.
SETTLE_SECONDS = 120
COMMAND_TIMEOUT = 30.0
MAX_PRINTED_PROBLEMS = 8

KUBECTL_VERBS = frozenset({("get",)})
TALOSCTL_VERBS = frozenset({("get",), ("ls",), ("read",), ("etcd", "members"), ("etcd", "status")})


class NotReadOnly(ValueError):
    """The gate refused a command outside its read-only vocabulary."""


class Unavailable(Exception):
    """A check needed an observation that could not be collected."""


def require_read_only(binary: str, verb: tuple[str, ...]) -> None:
    allowed = {"kubectl": KUBECTL_VERBS, "talosctl": TALOSCTL_VERBS}.get(binary, frozenset())
    if verb not in allowed:
        raise NotReadOnly(f"node-gate refuses to run {binary} {' '.join(verb)}")


# --- Redaction -------------------------------------------------------------

_TAILNET = re.compile(r"(?<![A-Za-z0-9-])[A-Za-z0-9-]+\.ts\.net\b", re.IGNORECASE)
_TAILSCALE_IP = re.compile(r"(?<![\d.])100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}(?!\d)")


def redact(value: Any) -> Any:
    """Hide the tailnet name and Tailscale addresses in every string."""
    if isinstance(value, str):
        return _TAILSCALE_IP.sub("<tailscale-ip>", _TAILNET.sub("<tailnet-name>.ts.net", value))
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, dict):
        return {key: redact(item) for key, item in value.items()}
    return value


# --- Commands --------------------------------------------------------------

@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[Sequence[str], float], CommandResult]


def run_command(argv: Sequence[str], timeout: float) -> CommandResult:
    try:
        result = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return CommandResult(124, "", f"{argv[0]} timed out after {timeout:.0f}s")
    except OSError as error:
        return CommandResult(127, "", f"could not run {argv[0]}: {error}")
    return CommandResult(result.returncode, result.stdout, result.stderr)


@dataclass
class Observation:
    value: Any = None
    ok: bool = False
    # Command error text. A multi-node Talos read can be ok with an error:
    # some nodes answered and the check reports the ones that did not.
    error: str | None = None


def _error_text(result: CommandResult) -> str:
    text = (result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}").splitlines()
    return redact(" ".join(line.strip() for line in text[-3:]))[:400]


class Kube:
    def __init__(self, runner: Runner, context: str):
        self.runner = runner
        self.context = context

    def get(self, *args: str) -> CommandResult:
        argv = ["kubectl", "--context", self.context, f"--request-timeout={COMMAND_TIMEOUT:.0f}s", "get", *args]
        return self.runner(argv, COMMAND_TIMEOUT + 5)

    def _json(self, *args: str) -> Observation:
        result = self.get(*args)
        if result.returncode != 0:
            return Observation(error=_error_text(result))
        try:
            return Observation(json.loads(result.stdout), ok=True)
        except json.JSONDecodeError:
            return Observation(error="kubectl returned invalid JSON")

    def items(self, *args: str) -> Observation:
        observation = self._json(*args, "-o", "json")
        if observation.ok:
            items = observation.value.get("items") if isinstance(observation.value, dict) else None
            if not isinstance(items, list):
                return Observation(error="kubectl returned no items list")
            observation.value = items
        return observation

    def object(self, *args: str) -> Observation:
        return self._json(*args, "-o", "json")


def parse_json_stream(text: str) -> list[Any]:
    decoder = json.JSONDecoder()
    index, documents = 0, []
    while True:
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text):
            return documents
        value, index = decoder.raw_decode(text, index)
        documents.append(value)


_HEADER_CELL = re.compile(r"\S+(?: \S+)*")


def parse_table(text: str) -> list[dict[str, str]]:
    """Parse talosctl's aligned table output by its header column offsets."""
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return []
    columns = [(match.start(), match.group()) for match in _HEADER_CELL.finditer(lines[0])]
    rows = []
    for line in lines[1:]:
        row = {}
        for index, (start, name) in enumerate(columns):
            end = columns[index + 1][0] if index + 1 < len(columns) else None
            row[name] = line[start:end].strip()
        rows.append(row)
    return rows


class Talos:
    def __init__(self, runner: Runner, talosconfig: str, endpoint: str):
        self.runner = runner
        self.talosconfig = talosconfig
        self.endpoint = endpoint

    def run(self, nodes: Sequence[str], verb: tuple[str, ...], *args: str) -> CommandResult:
        require_read_only("talosctl", verb)
        argv = [
            "talosctl", "--talosconfig", self.talosconfig,
            "-e", self.endpoint, "-n", ",".join(nodes), *verb, *args,
        ]
        return self.runner(argv, COMMAND_TIMEOUT)

    def _partial(self, result: CommandResult, value: Any, answered: bool) -> Observation:
        error = _error_text(result) if result.returncode != 0 else None
        return Observation(value, ok=result.returncode == 0 or answered, error=error)

    def resources(self, nodes: Sequence[str], *args: str) -> Observation:
        result = self.run(nodes, ("get",), *args, "-o", "json")
        try:
            documents = parse_json_stream(result.stdout)
        except json.JSONDecodeError:
            return Observation(error="talosctl returned invalid JSON")
        return self._partial(result, documents, bool(documents))

    def table(self, nodes: Sequence[str], verb: tuple[str, ...], *args: str) -> Observation:
        result = self.run(nodes, verb, *args)
        rows = parse_table(result.stdout)
        return self._partial(result, rows, bool(rows))

    def text(self, nodes: Sequence[str], verb: tuple[str, ...], *args: str) -> Observation:
        result = self.run(nodes, verb, *args)
        if result.returncode != 0:
            return Observation(error=_error_text(result))
        return Observation(result.stdout, ok=True)


# --- Inputs ----------------------------------------------------------------

@dataclass(frozen=True)
class Plan:
    node: str
    phase: str
    inventory: tuple[str, ...]
    lan_ips: Mapping[str, str]
    talos_version: str
    kubernetes_version: str
    accepted_alerts: frozenset[str] = frozenset()
    rebooted: frozenset[str] = frozenset()

    @property
    def reboot_expected(self) -> frozenset[str]:
        """Nodes whose by-design reboot alerts the alert check tolerates."""
        return self.rebooted | (frozenset({self.node}) if self.phase != "pre" else frozenset())

    def address(self, node: str | None = None) -> str:
        return self.lan_ips[node or self.node]

    def every_address(self) -> list[str]:
        return [self.lan_ips[name] for name in self.inventory]


def talconfig_addresses(text: str, names: Sequence[str]) -> dict[str, str]:
    """Map each talconfig.yaml node hostname to its management ipAddress."""
    addresses: dict[str, str] = {}
    current = None
    for line in text.splitlines():
        hostname = re.match(r"""^\s*-\s+hostname:\s*["']?([^"'\s#]+)""", line)
        if hostname:
            current = hostname.group(1)
            continue
        address = re.match(r"""^\s+ipAddress:\s*["']?([^"'\s#]+)""", line)
        if address and current and current not in addresses:
            addresses[current] = address.group(1)
    if sorted(addresses) != sorted(names):
        raise ValueError(f"talconfig.yaml nodes {sorted(addresses)} do not match the inventory {list(names)}")
    for name, value in addresses.items():
        if ipaddress.ip_address(value).version != 4:
            raise ValueError(f"talconfig.yaml gives {name} a non-IPv4 address")
    if len(set(addresses.values())) != len(addresses):
        raise ValueError("talconfig.yaml assigns one address to two nodes")
    return {name: addresses[name] for name in names}


def talenv_versions(text: str) -> tuple[str, str]:
    """Return (talosVersion, kubernetesVersion) pinned in talenv.yaml."""
    versions = []
    for key in ("talosVersion", "kubernetesVersion"):
        match = re.search(rf"""(?m)^{key}:\s*["']?(v\d+\.\d+\.\d+[^"'\s#]*)""", text)
        if not match:
            raise ValueError(f"talenv.yaml has no {key}")
        versions.append(match.group(1))
    return versions[0], versions[1]


# --- Snapshot --------------------------------------------------------------

SOURCE_LABELS = {
    "nodes": "Kubernetes nodes",
    "pods": "pods",
    "pdbs": "PodDisruptionBudgets",
    "flux": "Flux objects",
    "talos-nodenames": "Talos node names",
    "talos-version": "the Talos version",
    "talos-etcd-services": "Talos etcd service status",
    "talos-etcd-members": "etcd members",
    "talos-etcd-status": "etcd status",
    "talos-services": "Talos services",
    "talos-machinestatus": "Talos machine status",
    "talos-cni-dir": f"the {CNI_DIR} listing",
    "talos-cilium-conf": f"{CNI_DIR}/{CILIUM_CONFIG}",
}


@dataclass
class Snapshot:
    observations: dict[str, Observation]
    talos_endpoint: str | None = None

    def get(self, name: str) -> Any:
        observation = self.observations.get(name)
        if observation is None or not observation.ok:
            reason = observation.error if observation and observation.error else "not collected"
            raise Unavailable(f"could not read {SOURCE_LABELS[name]}: {reason}")
        return observation.value

    def missing(self, name: str) -> str:
        """Suffix explaining why some nodes are absent from a partial read."""
        observation = self.observations.get(name)
        return f" ({observation.error})" if observation and observation.error else ""


def _kube_fetchers(kube: Kube) -> dict[str, Callable[[], Observation]]:
    return {
        "nodes": lambda: kube.items("nodes"),
        "pods": lambda: kube.items("pods", "-A"),
        "pdbs": lambda: kube.items("poddisruptionbudgets.policy", "-A"),
        "flux": lambda: kube.items(FLUX_KINDS, "-A"),
    }


def _talos_fetchers(talos: Talos, plan: Plan) -> dict[str, Callable[[], Observation]]:
    target, every = [plan.address()], plan.every_address()
    return {
        "talos-version": lambda: talos.resources(target, "version"),
        "talos-etcd-services": lambda: talos.resources(every, "services", "etcd"),
        "talos-etcd-members": lambda: talos.table(target, ("etcd", "members")),
        "talos-etcd-status": lambda: talos.table(every, ("etcd", "status")),
        "talos-services": lambda: talos.resources(target, "services"),
        "talos-machinestatus": lambda: talos.resources(target, "machinestatus"),
        "talos-cni-dir": lambda: talos.table(target, ("ls",), "-l", CNI_DIR),
        "talos-cilium-conf": lambda: talos.text(target, ("read",), f"{CNI_DIR}/{CILIUM_CONFIG}"),
    }


def collect(
    plan: Plan,
    needed: set[str],
    *,
    runner: Runner,
    context: str,
    talosconfig: str,
    endpoints: Sequence[tuple[str, str]],
) -> Snapshot:
    """Read every needed source once.

    Talos goes through the first endpoint that reaches every node, or else the
    one that reaches the most, so one peer's path problem is not a node failure.
    """
    observations: dict[str, Observation] = {}
    fetchers = _kube_fetchers(Kube(runner, context))
    endpoint_name = None
    if any(name.startswith("talos-") for name in needed):
        errors, talos, answered = [], None, 0
        for name, address in endpoints:
            candidate = Talos(runner, talosconfig, address)
            names = candidate.resources(plan.every_address(), "nodename")
            count = len({document.get("node") for document in names.value}) if names.ok else 0
            if count > answered:
                talos, endpoint_name, answered = candidate, name, count
                observations["talos-nodenames"] = names
            if count == len(plan.inventory):
                break
            errors.append(f"through {name}: {names.error or 'no answer'}")
        if talos is None:
            failure = Observation(error="Talos API unreachable " + "; ".join(errors))
            for name in SOURCE_LABELS:
                if name.startswith("talos-"):
                    observations[name] = failure
        else:
            fetchers.update(_talos_fetchers(talos, plan))
    pending = sorted(name for name in needed if name not in observations)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {name: pool.submit(fetchers[name]) for name in pending}
        for name, future in futures.items():
            observations[name] = future.result()
    return Snapshot(observations, endpoint_name)


# --- Object helpers --------------------------------------------------------

def _meta(item: Mapping[str, Any]) -> Mapping[str, Any]:
    return item.get("metadata") or {}


def _key(item: Mapping[str, Any]) -> str:
    return f"{_meta(item).get('namespace')}/{_meta(item).get('name')}"


def condition(item: Mapping[str, Any], kind: str) -> Mapping[str, Any]:
    for entry in (item.get("status") or {}).get("conditions") or []:
        if entry.get("type") == kind:
            return entry
    return {}


def controller_of(item: Mapping[str, Any]) -> tuple[str | None, str | None] | None:
    for owner in _meta(item).get("ownerReferences") or []:
        if owner.get("controller"):
            return owner.get("kind"), owner.get("name")
    return None


def pod_ready(pod: Mapping[str, Any]) -> bool:
    return (
        (pod.get("status") or {}).get("phase") == "Running"
        and not _meta(pod).get("deletionTimestamp")
        and condition(pod, "Ready").get("status") == "True"
    )


def pod_state(pod: Mapping[str, Any]) -> str:
    status = pod.get("status") or {}
    parts = [status.get("phase") or "Unknown"]
    if _meta(pod).get("deletionTimestamp"):
        parts.append("terminating")
    for container in status.get("containerStatuses") or []:
        waiting = (container.get("state") or {}).get("waiting")
        if waiting:
            parts.append(f"{container.get('name')} {waiting.get('reason') or 'waiting'}")
        elif not container.get("ready"):
            parts.append(f"{container.get('name')} not ready")
        if container.get("restartCount"):
            parts.append(f"{container.get('name')} restarted {container['restartCount']}x")
    return ", ".join(parts)


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _age(value: str | None, now: datetime) -> float:
    moment = parse_time(value)
    return (now - moment).total_seconds() if moment else math.inf


def internal_ip(node: Mapping[str, Any]) -> str | None:
    for address in (node.get("status") or {}).get("addresses") or []:
        if address.get("type") == "InternalIP":
            return address.get("address")
    return None


def selector_matches(selector: Mapping[str, Any] | None, labels: Mapping[str, str]) -> bool:
    """policy/v1 semantics: a null selector selects nothing, {} selects every pod."""
    if selector is None:
        return False
    for key, value in (selector.get("matchLabels") or {}).items():
        if labels.get(key) != value:
            return False
    for expression in selector.get("matchExpressions") or []:
        key, operator = expression.get("key"), expression.get("operator")
        values = expression.get("values") or []
        if operator == "In" and labels.get(key) not in values:
            return False
        if operator == "NotIn" and key in labels and labels[key] in values:
            return False
        if operator == "Exists" and key not in labels:
            return False
        if operator == "DoesNotExist" and key in labels:
            return False
        if operator not in {"In", "NotIn", "Exists", "DoesNotExist"}:
            return False
    return True


def parse_version(value: str | None) -> tuple[int, int, int] | None:
    match = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", value or "")
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def upgrade_step_problem(current: str, target: str) -> str | None:
    """Reject a downgrade or a skipped minor; patch and next-minor steps pass."""
    have, want = parse_version(current), parse_version(target)
    if have is None or want is None:
        return f"cannot compare {current!r} with {target!r}"
    if want < have:
        return f"{target} is older than the running {current}; that is a rollback, not an upgrade"
    if want[0] != have[0] or want[1] > have[1] + 1:
        return f"{current} -> {target} skips a minor version; upgrade one minor at a time"
    return None


def _nodes(snapshot: Snapshot) -> dict[str, Mapping[str, Any]]:
    return {_meta(node).get("name"): node for node in snapshot.get("nodes")}


def _pods_on(snapshot: Snapshot, node: str) -> list[Mapping[str, Any]]:
    return [pod for pod in snapshot.get("pods") if (pod.get("spec") or {}).get("nodeName") == node]


def _for_node(documents: Sequence[Mapping[str, Any]], address: str) -> list[Mapping[str, Any]]:
    return [document for document in documents if document.get("node") == address]


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


# --- Checks ----------------------------------------------------------------

@dataclass
class Outcome:
    summary: str
    problems: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CheckResult:
    id: str
    title: str
    status: str
    summary: str
    problems: tuple[str, ...]
    details: Mapping[str, Any]


def check_identity(plan: Plan, snapshot: Snapshot, now: datetime) -> Outcome:
    nodes = _nodes(snapshot)
    problems = []
    missing = [name for name in plan.inventory if name not in nodes]
    extra = sorted(set(nodes) - set(plan.inventory))
    if missing:
        problems.append(f"Kubernetes has no node {', '.join(missing)}")
    if extra:
        problems.append(f"Kubernetes has nodes outside the inventory: {', '.join(extra)}")
    for name in plan.inventory:
        if name in nodes and internal_ip(nodes[name]) != plan.address(name):
            problems.append(
                f"{name} has InternalIP {internal_ip(nodes[name])}, but talconfig.yaml assigns {plan.address(name)}"
            )
    reported = {
        document.get("node"): (document.get("spec") or {}).get("nodename")
        for document in snapshot.get("talos-nodenames")
    }
    for name in plan.inventory:
        answer = reported.get(plan.address(name))
        if answer is None:
            problems.append(f"Talos on {name} ({plan.address(name)}) did not answer{snapshot.missing('talos-nodenames')}")
        elif answer != name:
            problems.append(f"Talos at {plan.address(name)} reports nodename {answer}, expected {name}")
    return Outcome(
        f"{', '.join(plan.inventory)} match talconfig.yaml, Kubernetes and Talos; Talos API through {snapshot.talos_endpoint}",
        problems,
        {"addresses": dict(plan.lan_ips), "talos_endpoint": snapshot.talos_endpoint},
    )


def check_nodes(plan: Plan, snapshot: Snapshot, now: datetime) -> Outcome:
    nodes = _nodes(snapshot)
    problems, cordoned = [], []
    for name in plan.inventory:
        node = nodes.get(name)
        if node is None:
            problems.append(f"{name} is missing")
            continue
        ready = condition(node, "Ready")
        if ready.get("status") != "True":
            problems.append(f"{name} is not Ready ({ready.get('reason') or ready.get('status') or 'no Ready condition'})")
        is_cordoned = (node.get("spec") or {}).get("unschedulable") is True
        should_be = plan.phase == "return" and name == plan.node
        if is_cordoned:
            cordoned.append(name)
        if is_cordoned == should_be:
            continue
        if should_be:
            problems.append(f"{name} is schedulable; keep it cordoned until the return gate passes")
        elif name != plan.node:
            problems.append(f"{name} is cordoned; maintain one node at a time")
        elif plan.phase == "pre":
            problems.append(f"{name} is already cordoned; the pre gate must pass before cordon")
        else:
            problems.append(f"{name} is still cordoned; uncordon it once the return gate passes")
    return Outcome(
        f"{len(plan.inventory)}/{len(plan.inventory)} Ready; cordoned: {', '.join(cordoned) or 'none'}",
        problems,
        {"cordoned": cordoned},
    )


def check_versions(plan: Plan, snapshot: Snapshot, now: datetime) -> Outcome:
    node = _nodes(snapshot).get(plan.node)
    if node is None:
        return Outcome("", [f"{plan.node} is missing from Kubernetes"])
    info = (node.get("status") or {}).get("nodeInfo") or {}
    kubelet, os_image = info.get("kubeletVersion"), info.get("osImage") or ""
    documents = _for_node(snapshot.get("talos-version"), plan.address())
    talos = (documents[0].get("spec") or {}).get("version") if documents else None
    problems, pending = [], []
    if talos is None:
        problems.append(f"Talos on {plan.node} did not report its version{snapshot.missing('talos-version')}")
    elif os_image != f"Talos ({talos})":
        problems.append(f"kubelet reports {os_image!r} but Talos reports {talos}")
    if plan.phase == "pre":
        for label, current, target in (
            ("Talos", talos, plan.talos_version),
            ("Kubernetes", kubelet, plan.kubernetes_version),
        ):
            if current is None or current == target:
                continue
            problem = upgrade_step_problem(current, target)
            if problem:
                problems.append(f"{label} {problem}")
            else:
                pending.append(f"{label} {current} -> {target}")
        if len(pending) == 2:
            problems.append("Talos and Kubernetes upgrades are both pending; bump and roll one pin at a time")
        summary = f"Talos {talos}, kubelet {kubelet}; " + (f"pending: {', '.join(pending)}" if pending else "no upgrade pending")
    else:
        if talos is not None and talos != plan.talos_version:
            problems.append(f"Talos is {talos}, expected {plan.talos_version}")
        if kubelet != plan.kubernetes_version:
            problems.append(f"kubelet is {kubelet}, expected {plan.kubernetes_version}")
        summary = f"Talos {talos} and kubelet {kubelet} as expected"
    return Outcome(
        summary,
        problems,
        {
            "talos": talos,
            "kubelet": kubelet,
            "expected_talos": plan.talos_version,
            "expected_kubernetes": plan.kubernetes_version,
            "pending": pending,
        },
    )


def check_etcd(plan: Plan, snapshot: Snapshot, now: datetime) -> Outcome:
    problems = []
    services = {
        document.get("node"): document.get("spec") or {}
        for document in snapshot.get("talos-etcd-services")
    }
    for name in plan.inventory:
        spec = services.get(plan.address(name))
        if spec is None:
            problems.append(f"no etcd service status from {name}{snapshot.missing('talos-etcd-services')}")
        elif not (spec.get("running") and spec.get("healthy")):
            problems.append(f"etcd on {name} is running={spec.get('running')} healthy={spec.get('healthy')}")
    members = snapshot.get("talos-etcd-members")
    hostnames = sorted(row.get("HOSTNAME", "") for row in members)
    if hostnames != sorted(plan.inventory):
        problems.append(f"etcd members are [{', '.join(hostnames)}]; expected exactly {', '.join(plan.inventory)}")
    learners = [row.get("HOSTNAME") for row in members if row.get("LEARNER", "false") != "false"]
    if learners:
        problems.append(f"etcd learner members: {', '.join(learners)}")
    member_hosts = {row.get("ID"): row.get("HOSTNAME") for row in members}
    rows = {row.get("NODE"): row for row in snapshot.get("talos-etcd-status")}
    leaders = set()
    for name in plan.inventory:
        row = rows.get(plan.address(name))
        if row is None:
            problems.append(f"no etcd status from {name}{snapshot.missing('talos-etcd-status')}")
            continue
        if row.get("ERRORS"):
            problems.append(f"etcd on {name} reports errors: {row['ERRORS']}")
        if member_hosts.get(row.get("MEMBER")) != name:
            problems.append(f"etcd on {name} answers as member {row.get('MEMBER')}, which is not {name}'s member")
        leaders.add(row.get("LEADER"))
    leader = member_hosts.get(next(iter(leaders))) if len(leaders) == 1 else None
    if rows and leader is None:
        problems.append(f"etcd members do not agree on one listed leader: {sorted(str(item) for item in leaders)}")
    return Outcome(
        f"{len(members)} members, all healthy voters; leader {leader}",
        problems,
        {"members": member_hosts, "leader": leader},
    )


def check_talos_services(plan: Plan, snapshot: Snapshot, now: datetime) -> Outcome:
    problems = []
    machines = _for_node(snapshot.get("talos-machinestatus"), plan.address())
    if not machines:
        problems.append(f"Talos on {plan.node} reported no machine status{snapshot.missing('talos-machinestatus')}")
    else:
        spec = machines[0].get("spec") or {}
        status = spec.get("status") or {}
        if spec.get("stage") != "running":
            problems.append(f"machine stage is {spec.get('stage')}, not running")
        if status.get("ready") is not True:
            unmet = "; ".join(
                f"{item.get('name')}: {item.get('reason')}" for item in status.get("unmetConditions") or []
            )
            problems.append("machine is not ready" + (f" ({unmet})" if unmet else ""))
    services = _for_node(snapshot.get("talos-services"), plan.address())
    if not services:
        problems.append(f"Talos on {plan.node} reported no services{snapshot.missing('talos-services')}")
    for service in services:
        name, spec = _meta(service).get("id"), service.get("spec") or {}
        if not spec.get("running"):
            problems.append(f"service {name} is not running")
        elif not spec.get("unknown") and not spec.get("healthy"):
            problems.append(f"service {name} is unhealthy")
    return Outcome(f"machine running and ready; {_plural(len(services), 'service')} running", problems)


def check_control_plane(plan: Plan, snapshot: Snapshot, now: datetime) -> Outcome:
    pods = {_key(pod): pod for pod in _pods_on(snapshot, plan.node)}
    problems, images = [], {}
    for component in CONTROL_PLANE:
        pod = pods.get(f"kube-system/{component}-{plan.node}")
        if pod is None:
            problems.append(f"{component} has no pod on {plan.node}")
            continue
        containers = (pod.get("spec") or {}).get("containers") or [{}]
        images[component] = containers[0].get("image")
        if not pod_ready(pod):
            problems.append(f"{component} on {plan.node} is not Ready ({pod_state(pod)})")
        if plan.phase != "pre" and not str(images[component]).endswith(f":{plan.kubernetes_version}"):
            problems.append(f"{component} runs {images[component]}, expected {plan.kubernetes_version}")
    return Outcome(f"{', '.join(CONTROL_PLANE)} Ready on {plan.node}", problems, {"images": images})


def check_cni_config(plan: Plan, snapshot: Snapshot, now: datetime) -> Outcome:
    entries = {
        row.get("NAME"): row.get("MODE", "")
        for row in snapshot.get("talos-cni-dir")
        if row.get("NAME") not in {".", "..", ""}
    }
    problems = []
    details: dict[str, Any] = {"entries": sorted(entries)}
    mode = entries.pop(CILIUM_CONFIG, None)
    if mode is None:
        problems.append(f"{CNI_DIR}/{CILIUM_CONFIG} is missing; containerd has no Cilium CNI config")
    elif not mode.startswith("-"):
        problems.append(f"{CNI_DIR}/{CILIUM_CONFIG} is not a regular file (mode {mode})")
    for name, entry_mode in sorted(entries.items()):
        if name == "whereabouts.d" and entry_mode.startswith("d"):
            continue
        problems.append(
            f"unexpected {CNI_DIR}/{name}; only {CILIUM_CONFIG} belongs in {CNI_DIR} under exclusive Cilium CNI"
        )
    if mode is not None and mode.startswith("-"):
        config = json.loads(snapshot.get("talos-cilium-conf"))
        cni_name = config.get("name") if isinstance(config, dict) else None
        plugins = config.get("plugins") if isinstance(config, dict) else None
        first_type = plugins[0].get("type") if isinstance(plugins, list) and plugins and isinstance(plugins[0], dict) else None
        details.update(cni_name=cni_name, plugin_type=first_type)
        if cni_name != "cilium":
            problems.append(f"{CILIUM_CONFIG} has name {cni_name!r}, expected 'cilium'")
        if first_type != "cilium-cni":
            problems.append(f"{CILIUM_CONFIG} has primary plugin type {first_type!r}, expected 'cilium-cni'")
    return Outcome(f"{CNI_DIR} holds {CILIUM_CONFIG} (cilium-cni)", problems, details)


def check_cni_daemons(plan: Plan, snapshot: Snapshot, now: datetime) -> Outcome:
    pods = _pods_on(snapshot, plan.node)
    problems = []
    for namespace, daemonset in CNI_DAEMONSETS:
        owned = [
            pod for pod in pods
            if _meta(pod).get("namespace") == namespace
            and controller_of(pod) == ("DaemonSet", daemonset)
            and not _meta(pod).get("deletionTimestamp")
        ]
        if not owned:
            problems.append(f"no {namespace}/{daemonset} pod on {plan.node}")
        for pod in owned:
            if not pod_ready(pod):
                problems.append(f"{_key(pod)} on {plan.node} is not Ready ({pod_state(pod)})")
    names = ", ".join(name for _, name in CNI_DAEMONSETS)
    return Outcome(f"{names} Ready on {plan.node}", problems)


def check_pods(plan: Plan, snapshot: Snapshot, now: datetime) -> Outcome:
    problems, settling, tombstones, total = [], [], [], 0
    for pod in snapshot.get("pods"):
        total += 1
        status = pod.get("status") or {}
        if status.get("phase") == "Succeeded" or pod_ready(pod):
            continue
        where = f"{_key(pod)} on {(pod.get('spec') or {}).get('nodeName') or 'no node'}"
        if status.get("phase") == "Failed":
            tombstones.append(where)
            continue
        deleting = _meta(pod).get("deletionTimestamp")
        young = _age(_meta(pod).get("creationTimestamp"), now) < SETTLE_SECONDS
        if (deleting and _age(deleting, now) < SETTLE_SECONDS) or (
            not deleting and young and status.get("phase") in {"Pending", "Running"}
        ):
            settling.append(where)
            continue
        problems.append(f"{where} is {pod_state(pod)}")
    notes = [f"{len(settling)} settling"] if settling else []
    notes += [f"{len(tombstones)} Failed tombstones"] if tombstones else []
    return Outcome(
        f"{total - len(settling) - len(tombstones)} pods Running and Ready or Succeeded"
        + (f"; {', '.join(notes)}" if notes else ""),
        problems,
        {"settling": settling, "failed_tombstones": tombstones},
    )


def check_flux(plan: Plan, snapshot: Snapshot, now: datetime) -> Outcome:
    items = snapshot.get("flux")
    problems, ready = [], 0
    for item in items:
        label = f"{item.get('kind')} {_key(item)}"
        generation, observed = _meta(item).get("generation"), (item.get("status") or {}).get("observedGeneration")
        state = condition(item, "Ready")
        if (item.get("spec") or {}).get("suspend"):
            problems.append(f"{label} is suspended")
        elif observed != generation:
            problems.append(f"{label} has not reconciled generation {generation} (observed {observed})")
        elif state.get("status") != "True":
            message = " ".join(str(state.get("message") or "").split())[:200]
            problems.append(f"{label} is not Ready: {state.get('reason')}: {message}")
        else:
            ready += 1
    if not items:
        problems.append("no Flux objects found")
    return Outcome(f"{ready} Flux objects Ready at their current generation", problems)


def check_disruption_budgets(plan: Plan, snapshot: Snapshot, now: datetime) -> Outcome:
    budgets, pods = snapshot.get("pdbs"), snapshot.get("pods")
    problems, gating = [], []
    for budget in budgets:
        key, spec, status = _key(budget), budget.get("spec") or {}, budget.get("status") or {}
        if (status.get("observedGeneration") or 0) < (_meta(budget).get("generation") or 0):
            problems.append(f"{key} status has not observed its current generation")
            continue
        healthy, desired = status.get("currentHealthy", 0), status.get("desiredHealthy", 0)
        if healthy < desired:
            problems.append(f"{key} has {healthy} healthy pods, below its minimum of {desired}")
            continue
        if plan.phase != "pre":
            continue
        covered = sorted(
            _meta(pod).get("name") for pod in pods
            if _meta(pod).get("namespace") == _meta(budget).get("namespace")
            and (pod.get("spec") or {}).get("nodeName") == plan.node
            and (pod.get("status") or {}).get("phase") not in {"Succeeded", "Failed"}
            and selector_matches(spec.get("selector"), _meta(pod).get("labels") or {})
        )
        if not covered:
            continue
        allowed = status.get("disruptionsAllowed", 0)
        if allowed >= 1:
            gating.append(f"{key} allows {allowed} for {', '.join(covered)}")
        else:
            problems.append(f"{key} allows 0 disruptions and covers {', '.join(covered)} on {plan.node}; the drain would block")
    if plan.phase == "pre":
        summary = f"{_plural(len(gating), 'budget')} on {plan.node} allow the drain"
    else:
        summary = f"{_plural(len(budgets), 'budget')} at or above their healthy minimum"
    return Outcome(summary, problems, {"allows_drain": gating})


@dataclass(frozen=True)
class CheckSpec:
    id: str
    title: str
    sources: tuple[str, ...]
    evaluate: Callable[[Plan, Snapshot, datetime], Outcome]


CHECKS = (
    CheckSpec("identity", "Target identity", ("nodes", "talos-nodenames"), check_identity),
    CheckSpec("nodes", "Kubernetes nodes", ("nodes",), check_nodes),
    CheckSpec("versions", "Talos and Kubernetes versions", ("nodes", "talos-version"), check_versions),
    CheckSpec(
        "etcd", "etcd quorum", ("talos-etcd-services", "talos-etcd-members", "talos-etcd-status"), check_etcd
    ),
    CheckSpec("talos-services", "Talos services", ("talos-services", "talos-machinestatus"), check_talos_services),
    CheckSpec("control-plane", "Control-plane pods", ("pods",), check_control_plane),
    CheckSpec("cni-config", "CNI config", ("talos-cni-dir", "talos-cilium-conf"), check_cni_config),
    CheckSpec("cni-daemons", "CNI daemons", ("pods",), check_cni_daemons),
    CheckSpec("pods", "Pod health", ("pods",), check_pods),
    CheckSpec("flux", "Flux", ("flux",), check_flux),
    CheckSpec("disruption-budgets", "Disruption budgets", ("pdbs", "pods"), check_disruption_budgets),
)

NODE_CHECKS = (
    "identity", "nodes", "versions", "etcd", "talos-services", "control-plane",
    "cni-config", "cni-daemons",
)
CLUSTER_CHECKS = ("pods", "flux", "disruption-budgets")
PHASE_CHECKS = {
    "pre": NODE_CHECKS + CLUSTER_CHECKS,
    "return": NODE_CHECKS,
    "post": NODE_CHECKS + CLUSTER_CHECKS,
}


def checks_for(phase: str) -> tuple[CheckSpec, ...]:
    wanted = PHASE_CHECKS[phase]
    by_id = {spec.id: spec for spec in CHECKS}
    return tuple(by_id[check_id] for check_id in wanted)


def evaluate(plan: Plan, snapshot: Snapshot, now: datetime) -> list[CheckResult]:
    results = []
    for spec in checks_for(plan.phase):
        try:
            outcome = spec.evaluate(plan, snapshot, now)
        except Unavailable as missing:
            outcome = Outcome(str(missing), [str(missing)])
        except (KeyError, TypeError, ValueError, AttributeError, IndexError) as error:
            outcome = Outcome("", [f"unexpected data shape ({type(error).__name__}: {error})"])
        problems = tuple(redact(problem) for problem in outcome.problems)
        if problems:
            summary = problems[0] if len(problems) == 1 else f"{len(problems)} problems"
        else:
            summary = outcome.summary
        results.append(
            CheckResult(spec.id, spec.title, "FAIL" if problems else "PASS", redact(summary), problems, redact(outcome.details))
        )
    return results


# --- Run -------------------------------------------------------------------

@dataclass(frozen=True)
class GateRun:
    plan: Plan
    results: tuple[CheckResult, ...]
    attempts: int
    started: datetime
    finished: datetime
    talos_endpoint: str | None

    @property
    def passed(self) -> bool:
        return all(result.status == "PASS" for result in self.results)


def gate(
    plan: Plan,
    *,
    runner: Runner,
    context: str,
    talosconfig: str,
    endpoints: Sequence[tuple[str, str]],
    wait: float = 0.0,
    interval: float = 20.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    progress: Callable[[str], None] | None = None,
) -> GateRun:
    """Collect and evaluate until every check passes or ``wait`` seconds pass."""
    needed = {source for spec in checks_for(plan.phase) for source in spec.sources}
    started, deadline, attempts = now(), clock() + wait, 0
    while True:
        attempts += 1
        snapshot = collect(
            plan, needed, runner=runner, context=context, talosconfig=talosconfig, endpoints=endpoints
        )
        results = evaluate(plan, snapshot, now())
        failed = [result.id for result in results if result.status != "PASS"]
        remaining = deadline - clock()
        if not failed or remaining <= 0:
            return GateRun(plan, tuple(results), attempts, started, now(), snapshot.talos_endpoint)
        if progress:
            progress(f"attempt {attempts}: FAIL {', '.join(failed)}; retrying for up to {remaining:.0f}s")
        sleep(min(interval, remaining))


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def report(run: GateRun, *, context: str, target_source: str | None = None) -> dict[str, Any]:
    plan = run.plan
    return redact({
        "schema": 1,
        "tool": "node-gate",
        "node": plan.node,
        "phase": plan.phase,
        "verdict": "PASS" if run.passed else "FAIL",
        "started_at": _iso(run.started),
        "finished_at": _iso(run.finished),
        "attempts": run.attempts,
        "expected": {"talos": plan.talos_version, "kubernetes": plan.kubernetes_version},
        "kube_context": context,
        "talos_endpoint": run.talos_endpoint,
        "talos_target_source": target_source,
        "rebooted_nodes": sorted(plan.reboot_expected),
        "accepted_alerts": sorted(plan.accepted_alerts),
        "checks": [
            {
                "id": result.id,
                "title": result.title,
                "status": result.status,
                "summary": result.summary,
                "problems": list(result.problems),
                "details": dict(result.details),
            }
            for result in run.results
        ],
    })


def render(run: GateRun) -> str:
    plan = run.plan
    width = max(len(result.id) for result in run.results)
    lines = [
        f"node-gate {plan.phase} {plan.node}: expect Talos {plan.talos_version}, "
        f"Kubernetes {plan.kubernetes_version}"
    ]
    for result in run.results:
        lines.append(f"{result.status}  {result.id:<{width}}  {result.summary}")
        if len(result.problems) > 1:
            lines.extend(f"      - {problem}" for problem in result.problems[:MAX_PRINTED_PROBLEMS])
            if len(result.problems) > MAX_PRINTED_PROBLEMS:
                lines.append(f"      - and {len(result.problems) - MAX_PRINTED_PROBLEMS} more in the JSON report")
    failed = [result.id for result in run.results if result.status != "PASS"]
    passed = len(run.results) - len(failed)
    attempts = _plural(run.attempts, "attempt")
    if failed:
        lines.append(
            f"NODE GATE FAIL {plan.node} phase={plan.phase}: {', '.join(failed)} "
            f"({passed}/{len(run.results)} checks passed, {attempts})"
        )
    else:
        lines.append(f"NODE GATE PASS {plan.node} phase={plan.phase} ({passed}/{len(run.results)} checks, {attempts})")
    return redact("\n".join(lines))


def write_report(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
