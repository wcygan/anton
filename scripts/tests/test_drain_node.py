"""Behavioral contract for the two-phase, proxy-aware node drain command."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "drain-node.py"
CONTEXT = "tailscale-operator.example.invalid.ts.net"
CLUSTER_UID = "cluster-uid"
NODE_UID = "node-uid"
OPERATOR_UID = "operator-uid"
OLD_POD_UID = "old-pod-uid"
NEW_POD_UID = "new-pod-uid"

_SPEC = importlib.util.spec_from_file_location("drain_node", SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
drain_node = importlib.util.module_from_spec(_SPEC)
sys.modules["drain_node"] = drain_node
_SPEC.loader.exec_module(drain_node)


# Overall drain deadline for tests that expect the drain to finish.
# Tests of deadline expiry pass their own short timeout.
DEFAULT_TIMEOUT = 30


def _owner(kind: str, name: str, uid: str) -> dict:
    return {"apiVersion": "apps/v1", "kind": kind, "name": name, "uid": uid, "controller": True}


def _pod(state: dict, name: str, uid: str, node: str, rs_name: str, rs_uid: str) -> dict:
    metadata: dict = {
        "name": name,
        "uid": uid,
        "labels": {"app": "operator"},
        "ownerReferences": [_owner("ReplicaSet", rs_name, rs_uid)],
    }
    if state.get("deleting_pod") and uid == OLD_POD_UID:
        metadata["deletionTimestamp"] = "2026-10-19T00:00:00Z"
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": metadata,
        "spec": {"nodeName": node},
        "status": {"conditions": [{"type": "Ready", "status": "True"}]},
    }


def _deployment(state: dict, uid: str) -> dict:
    state["deployment_reads"] = state.get("deployment_reads", 0) + 1
    if state.get("evicted"):
        state["recovery_deployment_reads"] = state.get("recovery_deployment_reads", 0) + 1
    ready_replicas = (
        0
        if (
            state.get("evicted")
            and state["recovery_deployment_reads"] <= state.get("not_ready_recovery_reads", 0)
        )
        else 1
    )
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "operator", "uid": uid, "generation": 2},
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": {"app": "operator"}},
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "operator",
                            "env": [
                                {"name": "APISERVER_PROXY", "value": state.get("api_proxy", "true")}
                            ],
                        }
                    ]
                }
            },
        },
        "status": {"observedGeneration": 2, "readyReplicas": ready_replicas},
    }


class DrainNodeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.state_path = self.root / "state.json"
        self.log_path = self.root / "commands.jsonl"
        self.state_path.write_text("{}", encoding="utf-8")

    def _run_fake_kubectl(
        self,
        command: list[str],
        *,
        clock: list[float],
        timeout: float | None = None,
        input: str | None = None,
        stdin: int | None = None,
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        self.assertEqual(command[0], "kubectl")
        self.assertTrue(capture_output)
        self.assertTrue(text)
        self.assertFalse(check)
        if input is None:
            self.assertEqual(stdin, subprocess.DEVNULL)

        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        args = list(command[1:])
        try:
            context_index = args.index("--context")
            actual_context = args[context_index + 1]
            del args[context_index : context_index + 2]
        except (ValueError, IndexError):
            actual_context = ""
        args = [arg for arg in args if not arg.startswith("--request-timeout=")]
        stdin_text = input or ""
        with self.log_path.open("a", encoding="utf-8") as log:
            log.write(json.dumps({"args": args, "context": actual_context, "stdin": stdin_text}) + "\n")

        stdout = ""
        stderr = ""
        returncode = 0

        if args == ["config", "current-context"]:
            stdout = state.get("context", CONTEXT) + "\n"
        elif args[:3] == ["get", "namespace", "kube-system"]:
            stdout = json.dumps({"metadata": {"name": "kube-system", "uid": state.get("cluster_uid", CLUSTER_UID)}}) + "\n"
        elif args[:2] == ["get", "node"]:
            state["node_reads"] = state.get("node_reads", 0) + 1
            node_uid = state.get("node_uid", NODE_UID)
            if state.get("node_uid_after_first_read") and state["node_reads"] > 1:
                node_uid = state["node_uid_after_first_read"]
            stdout = json.dumps({
                "metadata": {"name": "k8s-2", "uid": node_uid},
                "spec": {"unschedulable": state.get("cordoned", True)},
                "status": {"conditions": [{"type": "Ready", "status": "True"}]},
            }) + "\n"
        elif args[:2] == ["get", "deployment"]:
            stdout = json.dumps(_deployment(state, state.get("operator_uid", OPERATOR_UID))) + "\n"
        elif args[:2] == ["get", "pods"]:
            if state.get("pod_get_failures", 0) > 0 and state.get("evicted"):
                state["pod_get_failures"] -= 1
                self.state_path.write_text(json.dumps(state), encoding="utf-8")
                stderr = f"Unable to connect to {state.get('leak_host', 'the server')}: connection reset by peer\n"
                return subprocess.CompletedProcess(command, 1, "", stderr)
            if state.get("evicted") and state.get("replace", True):
                items = [_pod(state, "operator-new", NEW_POD_UID, state.get("replacement_node", "k8s-3"), "operator-new-rs", "new-rs-uid")]
            elif state.get("proxy_off_node"):
                items = [_pod(state, "operator-old", OLD_POD_UID, "k8s-3", "operator-old-rs", "old-rs-uid")]
            else:
                items = [_pod(state, "operator-old", OLD_POD_UID, "k8s-2", "operator-old-rs", "old-rs-uid")]
            stdout = json.dumps({"apiVersion": "v1", "kind": "PodList", "items": items}) + "\n"
        elif args[:2] == ["get", "replicaset"]:
            name = args[2]
            rs_uid = "new-rs-uid" if name == "operator-new-rs" else "old-rs-uid"
            owner_uid = (
                state.get("rs_owner_uid_after_eviction", state.get("rs_owner_uid", state.get("operator_uid", OPERATOR_UID)))
                if state.get("evicted")
                else state.get("rs_owner_uid", state.get("operator_uid", OPERATOR_UID))
            )
            stdout = json.dumps({
                "apiVersion": "apps/v1",
                "kind": "ReplicaSet",
                "metadata": {
                    "name": name,
                    "uid": rs_uid,
                    "ownerReferences": [_owner("Deployment", "operator", owner_uid)],
                },
            }) + "\n"
        elif args[:2] == ["create", "--raw"]:
            state["eviction_count"] = state.get("eviction_count", 0) + 1
            state["eviction_body"] = json.loads(stdin_text)
            if state.get("pdb_refusal"):
                self.state_path.write_text(json.dumps(state), encoding="utf-8")
                stderr = "Error from server (TooManyRequests): cannot evict pod as it would violate its disruption budget\n"
                return subprocess.CompletedProcess(command, 1, "", stderr)
            if state.get("replace", True):
                state["evicted"] = True
            self.state_path.write_text(json.dumps(state), encoding="utf-8")
            if state.get("lost_response"):
                stderr = "Unable to connect to the server: connection reset by peer\n"
                return subprocess.CompletedProcess(command, 1, "", stderr)
            stdout = json.dumps({"kind": "Eviction", "apiVersion": "policy/v1"}) + "\n"
        elif args and args[0] == "drain":
            state["drain_count"] = state.get("drain_count", 0) + 1
            state["drain_args"] = args
            self.state_path.write_text(json.dumps(state), encoding="utf-8")
            if state.get("drain_hang"):
                hang_duration = 10.0
                if timeout is not None and timeout < hang_duration:
                    clock[0] += timeout
                    raise subprocess.TimeoutExpired(command, timeout)
                clock[0] += hang_duration
            if state.get("drain_failure"):
                return subprocess.CompletedProcess(command, 1, "", "node drain failed\n")
            stdout = "node drained\n"
        else:
            return subprocess.CompletedProcess(command, 2, "", "unsupported fake kubectl command: " + " ".join(args) + "\n")

        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        return subprocess.CompletedProcess(command, returncode, stdout, stderr)

    def invoke(self, *extra: str, state: dict | None = None, timeout: float = DEFAULT_TIMEOUT) -> subprocess.CompletedProcess[str]:
        if state is not None:
            self.state_path.write_text(json.dumps(state), encoding="utf-8")
        argv = [
            "--node", "k8s-2",
            "--expected-context", CONTEXT,
            "--expected-cluster-uid", CLUSTER_UID,
            "--expected-node-uid", NODE_UID,
            "--expected-operator-uid", OPERATOR_UID,
            "--timeout", str(timeout),
            *extra,
        ]
        clock = [1000.0]

        def fake_monotonic() -> float:
            return clock[0]

        def fake_sleep(seconds: float) -> None:
            clock[0] += max(0.0, seconds)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(
                drain_node.subprocess,
                "run",
                side_effect=lambda cmd, **kw: self._run_fake_kubectl(cmd, clock=clock, **kw),
            ),
            mock.patch.object(drain_node.time, "monotonic", side_effect=fake_monotonic),
            mock.patch.object(drain_node.time, "sleep", side_effect=fake_sleep),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            try:
                returncode = drain_node.main(argv)
            except SystemExit as exc:
                returncode = exc.code if isinstance(exc.code, int) else 1
        return subprocess.CompletedProcess([str(SCRIPT), *argv], returncode, stdout.getvalue(), stderr.getvalue())

    def state(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def commands(self) -> list[dict]:
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]

    def test_lost_eviction_response_observes_replacement_then_drains_once(self) -> None:
        result = self.invoke(state={"lost_response": True})

        self.assertEqual(result.returncode, 0, result.stderr)
        state = self.state()
        self.assertEqual(state["eviction_count"], 1)
        self.assertEqual(state["eviction_body"]["deleteOptions"]["preconditions"]["uid"], OLD_POD_UID)
        self.assertEqual(state["drain_count"], 1)
        self.assertIn("node drained", result.stdout)
        self.assertIn("--ignore-daemonsets", state["drain_args"])
        self.assertFalse(any(arg == "--delete-emptydir-data" for arg in state["drain_args"]))
        timeout_arg = next(arg for arg in state["drain_args"] if arg.startswith("--timeout="))
        self.assertGreater(float(timeout_arg.split("=", 1)[1][:-1]), 0)
        self.assertLessEqual(float(timeout_arg.split("=", 1)[1][:-1]), DEFAULT_TIMEOUT)
        self.assertLess(
            next(i for i, call in enumerate(self.commands()) if call["args"][:2] == ["create", "--raw"]),
            next(i for i, call in enumerate(self.commands()) if call["args"][0] == "drain"),
        )
        calls = self.commands()
        self.assertEqual(calls[0]["args"], ["config", "current-context"])
        self.assertEqual(calls[0]["context"], "")
        self.assertTrue(
            all(
                call["context"] == ("" if call["args"] == ["config", "current-context"] else CONTEXT)
                for call in calls
            )
        )

    def test_pdb_refusal_stops_without_retry_or_bulk_drain(self) -> None:
        result = self.invoke(state={"pdb_refusal": True})

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refused by a PodDisruptionBudget", result.stderr)
        self.assertEqual(self.state()["eviction_count"], 1)
        self.assertNotIn("drain_count", self.state())

    def test_unobserved_eviction_times_out_without_reposting_or_bulk_drain(self) -> None:
        result = self.invoke(
            state={
                "lost_response": True,
                "replace": False,
                "pod_get_failures": 100,
                "leak_host": CONTEXT,
            },
            timeout=1,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("timed out waiting for recovered API proxy", result.stderr)
        self.assertEqual(self.state()["eviction_count"], 1)
        self.assertNotIn("drain_count", self.state())
        self.assertNotIn(CONTEXT, result.stderr)

    def test_replacement_on_target_stops_without_bulk_drain(self) -> None:
        result = self.invoke(state={"lost_response": True, "replacement_node": "k8s-2"})

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("replacement Tailscale operator pod is still on the target node", result.stderr)
        self.assertEqual(self.state()["eviction_count"], 1)
        self.assertNotIn("drain_count", self.state())

    def test_transient_readiness_and_get_failure_recover_without_reposting(self) -> None:
        result = self.invoke(
            state={
                "lost_response": True,
                "not_ready_recovery_reads": 1,
                "pod_get_failures": 1,
            }
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        state = self.state()
        self.assertEqual(state["eviction_count"], 1)
        self.assertEqual(state["drain_count"], 1)

    def test_wrong_replacement_owner_stops_without_bulk_drain(self) -> None:
        result = self.invoke(
            state={"lost_response": True, "rs_owner_uid_after_eviction": "stale-deployment"}
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("owner chain does not match", result.stderr)
        self.assertEqual(self.state()["eviction_count"], 1)
        self.assertNotIn("drain_count", self.state())

    def test_missing_api_proxy_mode_stops_before_eviction(self) -> None:
        result = self.invoke(state={"api_proxy": "false"})

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("APISERVER_PROXY=true", result.stderr)
        self.assertNotIn("eviction_count", self.state())
        self.assertNotIn("drain_count", self.state())

    def test_hung_bulk_drain_is_bounded_by_overall_deadline(self) -> None:
        result = self.invoke(state={"proxy_off_node": True, "drain_hang": True}, timeout=2)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("remaining overall timeout", result.stderr)
        self.assertEqual(self.state()["drain_count"], 1)

    def test_failed_bulk_drain_is_not_retried(self) -> None:
        result = self.invoke(state={"proxy_off_node": True, "drain_failure": True})

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("node drain failed", result.stderr)
        self.assertEqual(self.state()["drain_count"], 1)

    def test_revalidates_target_uid_after_proxy_recovery(self) -> None:
        result = self.invoke(state={"node_uid_after_first_read": "reused-node-name"})

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("node k8s-2 UID changed", result.stderr)
        self.assertEqual(self.state()["eviction_count"], 1)
        self.assertNotIn("drain_count", self.state())

    def test_wrong_target_uid_stops_before_eviction(self) -> None:
        result = self.invoke(state={"node_uid": "reused-node-name"})

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("node k8s-2 UID changed", result.stderr)
        self.assertNotIn("eviction_count", self.state())
        self.assertNotIn("drain_count", self.state())

    def test_wrong_context_and_uncordoned_target_stop_before_eviction(self) -> None:
        for field, value, expected in (
            ("context", "admin@anton", "active context must exactly match"),
            ("cordoned", False, "must remain cordoned"),
        ):
            with self.subTest(field=field):
                self.log_path.unlink(missing_ok=True)
                result = self.invoke(state={field: value})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertNotIn("eviction_count", self.state())
                self.assertNotIn("drain_count", self.state())

    def test_wrong_deployment_owner_chain_stops_before_eviction(self) -> None:
        result = self.invoke(state={"rs_owner_uid": "replaced-deployment"})

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("owner chain does not match", result.stderr)
        self.assertNotIn("eviction_count", self.state())
        self.assertNotIn("drain_count", self.state())

    def test_wrong_cluster_or_operator_uid_stops_before_eviction(self) -> None:
        for field, value, expected in (
            ("cluster_uid", "other-cluster", "kube-system namespace UID"),
            ("operator_uid", "other-operator", "Tailscale operator Deployment UID"),
        ):
            with self.subTest(field=field):
                self.log_path.unlink(missing_ok=True)
                result = self.invoke(state={field: value})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertNotIn("eviction_count", self.state())
                self.assertNotIn("drain_count", self.state())

    def test_proxy_already_off_target_skips_eviction(self) -> None:
        result = self.invoke(state={"proxy_off_node": True})

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("eviction_count", self.state())
        self.assertEqual(self.state()["drain_count"], 1)

    def test_delete_emptydir_is_explicit(self) -> None:
        result = self.invoke("--delete-emptydir-data", state={"proxy_off_node": True})

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--delete-emptydir-data", self.state()["drain_args"])

    def test_nonfinite_timeout_is_rejected(self) -> None:
        # Exercise the real CLI entrypoint once to keep script execution covered.
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--node", "k8s-2",
                "--expected-context", CONTEXT,
                "--expected-cluster-uid", CLUSTER_UID,
                "--expected-node-uid", NODE_UID,
                "--expected-operator-uid", OPERATOR_UID,
                "--timeout", str(float("nan")),
            ],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("--timeout must be greater than zero and at most 3600 seconds", result.stderr)


if __name__ == "__main__":
    unittest.main()
