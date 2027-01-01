"""Deploy Gate verification: steady-state and follow verdicts from recorded snapshots.

The snapshots mirror what scripts/verify-deploy-gate.py reads from Git, GitHub
and the cluster. Nothing here reaches GitHub, the cluster or a remote.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gate = load("verify_deploy_gate", ROOT / "scripts/verify-deploy-gate.py")
docs = load("validate_documentation", ROOT / "scripts/validate-documentation.py")

MAIN, OLD, AUX = "a" * 40, "b" * 40, "c" * 40
AT_MAIN = f"refs/heads/deploy@sha1:{MAIN}"
AT_OLD = f"refs/heads/deploy@sha1:{OLD}"
REPO_URL_MAIN = f"http://source-controller.flux-system.svc.cluster.local./gitrepository/flux-system/flux-system/{MAIN}.tar.gz"
REPO_URL_OLD = f"http://source-controller.flux-system.svc.cluster.local./gitrepository/flux-system/flux-system/{OLD}.tar.gz"
REPO_DIGEST_MAIN = "sha256:" + "1" * 64
REPO_DIGEST_OLD = "sha256:" + "0" * 64
EA_DIGEST_UNCHANGED = "sha256:" + "2" * 64
EA_DIGEST_NEW = "sha256:" + "3" * 64
EA_REV_UNCHANGED = f"latest@{EA_DIGEST_UNCHANGED}"
EA_REV_NEW = f"latest@{EA_DIGEST_NEW}"
RUN_URL = "https://github.com/wcygan/anton/actions/runs/1"


def kustomization(
    name,
    applied=AT_MAIN,
    ready="True",
    reason="ReconciliationSucceeded",
    source="flux-system",
    source_kind="GitRepository",
    source_namespace=None,
):
    if source_namespace is None:
        source_namespace = "flux-system" if source_kind == "GitRepository" else name.split("/", 1)[0]
    return {
        "name": name,
        "source": source,
        "source_kind": source_kind,
        "source_namespace": source_namespace,
        "applied": applied,
        "ready": ready,
        "reason": reason,
    }


def external_artifact(
    name,
    revision=EA_REV_UNCHANGED,
    digest=EA_DIGEST_UNCHANGED,
    origin_revision=AT_MAIN,
    ready="True",
    reason="Succeeded",
    source="flux-system/apps",
):
    return {
        "name": name,
        "ready": ready,
        "reason": reason,
        "revision": revision,
        "digest": digest,
        "origin_revision": origin_revision,
        "source_kind": "ArtifactGenerator",
        "source": source,
    }


def artifact_generator(
    name="flux-system/apps",
    inventory=None,
    source=None,
    observed_sources_digest=None,
    ready="True",
    reason="Succeeded",
):
    sources = [{"alias": "repo", "kind": "GitRepository", "name": "flux-system", "namespace": "flux-system"}]
    gen = {
        "name": name,
        "ready": ready,
        "reason": reason,
        "observed_sources_digest": "",
        "sources": sources,
        "inventory": inventory if inventory is not None else [
            {"kind": "ExternalArtifact", "name": "kube-system/reloader", "digest": EA_DIGEST_UNCHANGED},
            {"kind": "ExternalArtifact", "name": "network/envoy-gateway", "digest": EA_DIGEST_NEW},
        ],
    }
    if observed_sources_digest is not None:
        gen["observed_sources_digest"] = observed_sources_digest
    elif source is not None:
        gen["observed_sources_digest"] = gate.expected_sources_digest(gen, source) or ""
    return gen


def artifact_state(**changes):
    src = {
        "ref": {"name": "refs/heads/deploy"},
        "revision": AT_MAIN,
        "digest": REPO_DIGEST_MAIN,
        "url": REPO_URL_MAIN,
        "ready": True,
    }
    snapshot = state(
        source=src,
        artifact_generators=[artifact_generator(source=src)],
        external_artifacts=[
            external_artifact("kube-system/reloader", revision=EA_REV_UNCHANGED, digest=EA_DIGEST_UNCHANGED),
            external_artifact("network/envoy-gateway", revision=EA_REV_NEW, digest=EA_DIGEST_NEW),
        ],
        kustomizations=[
            kustomization("flux-system/flux-system"),
            kustomization("flux-system/cluster-apps"),
            kustomization("flux-system/auxiliary-root", applied=f"refs/heads/main@sha1:{AUX}", source="auxiliary"),
            kustomization(
                "kube-system/reloader",
                applied=EA_REV_UNCHANGED,
                source="reloader",
                source_kind="ExternalArtifact",
            ),
            kustomization(
                "network/envoy-gateway",
                applied=EA_REV_NEW,
                source="envoy-gateway",
                source_kind="ExternalArtifact",
            ),
        ],
    )
    snapshot.update(changes)
    return snapshot


def state(**changes):
    snapshot = {
        "main": MAIN, "deploy": MAIN, "deploy_on_main": True, "behind": 0,
        "intent": "refs/heads/deploy",
        "run": {"headSha": MAIN, "status": "completed", "conclusion": "success", "url": RUN_URL},
        "source": {"ref": {"name": "refs/heads/deploy"}, "revision": AT_MAIN, "ready": True},
        "instance": {"ref": "refs/heads/deploy", "ready": True},
        "kustomizations": [
            kustomization("flux-system/cluster-apps"),
            kustomization("flux-system/auxiliary-root", applied=f"refs/heads/main@sha1:{AUX}", source="auxiliary"),
        ],
    }
    snapshot.update(changes)
    return snapshot


def statuses(snapshot):
    return {check["check"]: (check["status"], check["detail"]) for check in gate.evaluate_steady(snapshot)}


def behind_main(run_status="in_progress", conclusion=None):
    """deploy one commit behind main, with Flux settled on the older deploy commit."""
    return state(deploy=OLD, behind=1,
                 run={"headSha": MAIN, "status": run_status, "conclusion": conclusion, "url": RUN_URL},
                 source={"ref": {"name": "refs/heads/deploy"}, "revision": AT_OLD, "ready": True},
                 kustomizations=[kustomization("flux-system/cluster-apps", applied=AT_OLD)])


class SteadyTests(unittest.TestCase):
    def test_checks_the_deployed_sha_only_after_flux_applies_it(self):
        drift = {"check": "live", "status": "fail", "detail": "missing TCP/53"}
        with (
            contextlib.redirect_stdout(io.StringIO()),
            patch.object(gate, "gather_steady", side_effect=[behind_main(), state()]),
            patch.object(gate, "live_check", return_value=drift) as live,
        ):
            self.assertEqual(gate.steady(None)[0], "wait")
            live.assert_not_called()
            verdict, record = gate.steady(None)
            live.assert_called_once_with(MAIN)
            self.assertEqual(verdict, "fail")
            self.assertEqual(record["checks"][-1], drift)

    def test_superseded_live_snapshot_cannot_pass_or_report_spurious_drift(self):
        source = {"spec": {"ref": {"branch": "deploy"}}, "status": {
            "artifact": {"revision": AT_MAIN}, "conditions": [{"type": "Ready", "status": "True"}],
        }}
        with (patch.object(gate, "verify_live", return_value=("fail", "older snapshot")),
              patch.object(gate, "kube_get", return_value=source)):
            self.assertEqual(gate.live_check(OLD)["status"], "wait")
            self.assertEqual(gate.live_check(MAIN)["status"], "fail")

    def test_ci_render_needs_no_cluster_access(self):
        with (contextlib.redirect_stdout(io.StringIO()), patch.object(gate, "render") as render,
              patch.object(gate, "ref_sha", return_value=MAIN), patch.object(gate, "kubectl_prefix") as preflight,
              patch.object(gate, "kube_get") as read):
            self.assertEqual(gate.main(["render"]), 0)
            render.assert_called_once_with(MAIN)
            preflight.assert_not_called()
            read.assert_not_called()

    def test_a_settled_gate_passes_every_check(self):
        result = statuses(state())
        self.assertEqual({name: status for name, (status, _) in result.items()},
                         dict.fromkeys(["intent", "instance", "source", "promotion", "fetch", "apply"], "pass"))
        self.assertEqual(gate.overall(s for s, _ in result.values()), "pass")

    def test_flux_reading_main_fails_because_commits_skip_the_gate(self):
        result = statuses(state(source={"ref": {"name": "refs/heads/main"}, "revision": f"refs/heads/main@sha1:{MAIN}",
                                        "ready": True}))
        self.assertEqual(result["source"], ("fail", "flux-system GitRepository reads refs/heads/main"))
        self.assertNotIn("fetch", result)

    def test_main_committing_the_old_ref_fails_before_flux_follows_it(self):
        result = statuses(state(intent="refs/heads/main"))
        self.assertEqual(result["intent"][0], "fail")

    def test_a_running_gate_is_not_settled_yet(self):
        result = statuses(behind_main())
        self.assertEqual(result["promotion"],
                         ("wait", f"deploy is 1 behind main; the gate is in_progress for {MAIN[:12]}"))
        self.assertEqual(result["fetch"][0], "pass")
        self.assertEqual(gate.overall(s for s, _ in result.values()), "wait")

    def test_a_failed_gate_holds_deploy_back(self):
        status, detail = statuses(behind_main("completed", "failure"))["promotion"]
        self.assertEqual(status, "fail")
        self.assertTrue(detail.startswith(f"held: the gate run for {MAIN[:12]} ended failure"), detail)

    def test_deploy_with_commits_main_lacks_stops_promotion(self):
        result = statuses(state(deploy=OLD, deploy_on_main=False, behind=None))
        self.assertEqual(result["promotion"], ("fail", "deploy has commits that main lacks; promotion is stopped"))

    def test_flux_still_on_the_previous_deploy_commit_waits(self):
        result = statuses(state(source={"ref": {"name": "refs/heads/deploy"}, "revision": AT_OLD, "ready": True},
                                kustomizations=[kustomization("flux-system/cluster-apps", applied=AT_OLD)]))
        self.assertEqual(result["fetch"][0], "wait")
        self.assertEqual(result["apply"][0], "pass")

    def test_kustomizations_still_applying_wait_and_failed_ones_fail(self):
        applying = statuses(state(kustomizations=[
            kustomization("flux-system/cluster-apps", applied=AT_OLD, ready="Unknown", reason="Progressing")]))
        self.assertEqual(applying["apply"][0], "wait")
        failed = statuses(state(kustomizations=[
            kustomization("network/envoy-gateway", ready="False", reason="HealthCheckFailed")]))
        self.assertEqual(failed["apply"], ("fail", "not Ready: network/envoy-gateway (HealthCheckFailed)"))

    def test_kustomizations_on_other_sources_keep_their_own_revision(self):
        self.assertEqual(statuses(state())["apply"][0], "pass")

    def test_branch_and_name_refs_normalize_to_the_same_ref(self):
        self.assertEqual(gate.source_ref({"branch": "deploy"}), "refs/heads/deploy")
        self.assertEqual(gate.source_ref({"name": "refs/heads/deploy"}), "refs/heads/deploy")


PROMOTED = datetime(2026, 10, 24, 15, 59, 37, tzinfo=timezone.utc)


def jobs(contracts="success", render="success", promote="success"):
    return [{"name": "Contracts", "conclusion": contracts, "completedAt": "2026-10-24T15:59:26Z"},
            {"name": "Render", "conclusion": render, "completedAt": "2026-10-24T15:58:46Z"},
            {"name": "Promote", "conclusion": promote, "completedAt": "2026-10-24T15:59:37Z"}]


def observed(seen_after=2, applied_after=29, seen_sha=MAIN, reads="refs/heads/deploy"):
    seen = None if seen_after is None else PROMOTED + timedelta(seconds=seen_after)
    applied = None if applied_after is None else PROMOTED + timedelta(seconds=applied_after)
    return {"reads": reads, "seen_sha": seen_sha if seen else None, "seen_at": seen, "applied_at": applied}


RUN = {"databaseId": 1, "headSha": MAIN, "status": "completed", "conclusion": "success", "url": RUN_URL}


class FollowTests(unittest.TestCase):
    def test_follow_rechecks_progressing_rollout_and_reports_stable_drift(self):
        args = type("Args", (), {"sha": OLD, "timeout": 60, "interval": 0})()
        wait = {"check": "live", "status": "wait", "detail": "rolling"}
        drift = {"check": "live", "status": "fail", "detail": "missing TCP/53"}
        with (
            contextlib.redirect_stdout(io.StringIO()),
            patch.object(gate, "fetch"), patch.object(gate, "ref_sha", return_value=OLD),
            patch.object(gate, "is_ancestor", return_value=True),
            patch.object(gate, "contains", return_value=True),
            patch.object(gate, "read_cluster", side_effect=[behind_main(), state(), state()]),
            patch.object(gate, "live_check", side_effect=[wait, wait, drift]) as live,
            patch.object(gate, "gate_runs", return_value=[RUN]),
            patch.object(gate, "run_jobs", return_value=jobs()),
            patch.object(gate, "now", return_value=PROMOTED + timedelta(seconds=5)),
            patch.object(gate.time, "sleep"),
        ):
            verdict, record = gate.follow(args)
        self.assertEqual([c.args[0] for c in live.call_args_list], [OLD, MAIN, MAIN])
        self.assertEqual(record["observed"]["seen_sha"], MAIN)
        self.assertEqual(record["live"], drift)
        self.assertIn("missing TCP/53", record["detail"])
        self.assertEqual(verdict, "fail")

    def test_a_commit_fetched_after_promote_passes(self):
        verdict, detail = gate.evaluate_follow(MAIN, observed(), RUN, jobs())
        self.assertEqual(verdict, "pass")
        self.assertIn("2s after Promote finished", detail)

    def test_a_commit_fetched_before_promote_fails_as_a_bypass(self):
        verdict, detail = gate.evaluate_follow(MAIN, observed(seen_after=-60), RUN, jobs())
        self.assertEqual((verdict, detail), ("fail", f"the cluster fetched {MAIN[:12]} 60s before Promote finished"))

    def test_clock_skew_within_tolerance_still_passes(self):
        self.assertEqual(gate.evaluate_follow(MAIN, observed(seen_after=-3), RUN, jobs())[0], "pass")

    def test_an_applied_commit_whose_contracts_failed_fails(self):
        verdict, detail = gate.evaluate_follow(MAIN, observed(), RUN, jobs(contracts="failure"))
        self.assertEqual(verdict, "fail")
        self.assertIn("Contracts job ended failure", detail)

    def test_a_failed_gate_run_holds_the_commit_back(self):
        failed = {**RUN, "conclusion": "failure"}
        verdict, detail = gate.evaluate_follow(MAIN, observed(seen_after=None, applied_after=None), failed,
                                               jobs(contracts="failure", promote="skipped"))
        self.assertEqual(verdict, "fail")
        self.assertTrue(detail.startswith("held:"), detail)

    def test_a_commit_not_fetched_yet_waits(self):
        running = {**RUN, "status": "in_progress", "conclusion": None}
        verdict, _ = gate.evaluate_follow(MAIN, observed(seen_after=None, applied_after=None), running, [])
        self.assertEqual(verdict, "wait")

    def test_flux_reading_main_fails_without_waiting(self):
        verdict, _ = gate.evaluate_follow(MAIN, observed(seen_after=None, applied_after=None,
                                                         reads="refs/heads/main"), None, [])
        self.assertEqual(verdict, "fail")

    def test_a_later_main_commit_can_carry_the_followed_one(self):
        verdict, detail = gate.evaluate_follow(OLD, observed(seen_sha=MAIN), RUN, jobs())
        self.assertEqual(verdict, "pass")
        self.assertIn(f"via later main commit {MAIN[:12]}", detail)

    def test_fetched_but_not_applied_in_time_waits(self):
        self.assertEqual(gate.evaluate_follow(MAIN, observed(applied_after=None), RUN, jobs())[0], "wait")


class HookProbeTests(unittest.TestCase):
    def test_the_probe_page_fails_the_documentation_contract(self):
        with tempfile.TemporaryDirectory() as root:
            probe = Path(root) / gate.PROBE
            probe.parent.mkdir(parents=True)
            probe.write_text("probe\n")
            errors = docs.validate(Path(root))
        name = Path(gate.PROBE).name
        self.assertIn(f"{name}: outside canonical sections", errors)


class ArtifactGeneratorSteadyTests(unittest.TestCase):
    def test_settled_artifact_generator_and_external_artifacts_pass(self):
        result = statuses(artifact_state())
        self.assertEqual(
            {name: status for name, (status, _) in result.items()},
            dict.fromkeys(["intent", "instance", "source", "promotion", "fetch", "artifacts", "apply"], "pass"),
        )
        self.assertIn("2 ExternalArtifact(s)", result["artifacts"][1])
        self.assertIn("2 GitRepository and 2 ExternalArtifact Kustomizations", result["apply"][1])

    def test_progressing_artifact_generator_waits(self):
        snap = artifact_state()
        snap["artifact_generators"][0]["ready"] = "Unknown"
        snap["artifact_generators"][0]["reason"] = "Progressing"
        result = statuses(snap)
        self.assertEqual(result["artifacts"][0], "wait")

    def test_failed_artifact_generator_fails(self):
        snap = artifact_state()
        snap["artifact_generators"][0]["ready"] = "False"
        snap["artifact_generators"][0]["reason"] = "BuildFailed"
        result = statuses(snap)
        self.assertEqual(result["artifacts"], ("fail", "not Ready: flux-system/apps (BuildFailed)"))

    def test_stale_observed_sources_digest_waits(self):
        snap = artifact_state()
        old_src = {"revision": AT_OLD, "digest": REPO_DIGEST_OLD, "url": REPO_URL_OLD}
        snap["artifact_generators"][0]["observed_sources_digest"] = gate.expected_sources_digest(
            snap["artifact_generators"][0], old_src
        )
        result = statuses(snap)
        self.assertEqual(result["artifacts"][0], "wait")
        self.assertIn("stale sources digest", result["artifacts"][1])

    def test_stale_external_artifact_origin_revision_waits(self):
        snap = artifact_state()
        snap["source"]["digest"] = ""
        snap["external_artifacts"][0]["origin_revision"] = AT_OLD
        result = statuses(snap)
        self.assertEqual(result["artifacts"][0], "wait")
        self.assertIn("stale origin", result["artifacts"][1])

    def test_missing_external_artifact_waits_in_artifacts_and_apply(self):
        snap = artifact_state()
        snap["external_artifacts"] = [snap["external_artifacts"][0]]
        result = statuses(snap)
        self.assertEqual(result["artifacts"][0], "wait")
        self.assertIn("network/envoy-gateway", result["artifacts"][1])
        self.assertEqual(result["apply"][0], "wait")
        self.assertIn("missing ExternalArtifact network/envoy-gateway", result["apply"][1])

    def test_failed_external_artifact_fails_both_artifacts_and_apply(self):
        snap = artifact_state()
        snap["external_artifacts"][1]["ready"] = "False"
        snap["external_artifacts"][1]["reason"] = "ArtifactFailed"
        result = statuses(snap)
        self.assertEqual(result["artifacts"][0], "fail")
        self.assertEqual(result["apply"][0], "fail")

    def test_lagging_external_artifact_kustomization_waits(self):
        snap = artifact_state()
        snap["kustomizations"][-1]["applied"] = EA_REV_UNCHANGED
        result = statuses(snap)
        self.assertEqual(result["artifacts"][0], "pass")
        self.assertEqual(result["apply"][0], "wait")
        self.assertIn("network/envoy-gateway", result["apply"][1])


class ArtifactGeneratorFollowTests(unittest.TestCase):
    def test_cluster_applied_waits_for_generator_and_changed_app(self):
        # 1. Source fetched AT_MAIN and cluster-apps applied AT_MAIN, but generator is still on AT_OLD.
        stale_gen = artifact_state()
        old_src = {"revision": AT_OLD, "digest": REPO_DIGEST_OLD, "url": REPO_URL_OLD}
        stale_gen["artifact_generators"][0]["observed_sources_digest"] = gate.expected_sources_digest(
            stale_gen["artifact_generators"][0], old_src
        )
        stale_gen["external_artifacts"][1]["origin_revision"] = AT_OLD
        stale_gen["external_artifacts"][1]["revision"] = EA_REV_UNCHANGED
        stale_gen["external_artifacts"][1]["digest"] = EA_DIGEST_UNCHANGED
        stale_gen["kustomizations"][-1]["applied"] = EA_REV_UNCHANGED
        self.assertFalse(gate.cluster_applied(stale_gen, AT_MAIN))

        # 2. Generator published AT_MAIN and EA_REV_NEW for envoy-gateway, but envoy-gateway Kustomization lags.
        lagging_ks = artifact_state()
        lagging_ks["kustomizations"][-1]["applied"] = EA_REV_UNCHANGED
        self.assertFalse(gate.cluster_applied(lagging_ks, AT_MAIN))

        # 3. Unchanged reloader keeps EA_REV_UNCHANGED and changed envoy-gateway applied EA_REV_NEW.
        settled = artifact_state()
        self.assertTrue(gate.cluster_applied(settled, AT_MAIN))

    def test_follow_polls_until_artifact_generator_and_external_artifact_ks_settle(self):
        old_src = {
            "ref": {"name": "refs/heads/deploy"},
            "revision": AT_OLD,
            "digest": REPO_DIGEST_OLD,
            "url": REPO_URL_OLD,
            "ready": True,
        }
        poll_old = artifact_state(
            source=old_src,
            artifact_generators=[artifact_generator(source=old_src)],
            external_artifacts=[
                external_artifact("kube-system/reloader", origin_revision=AT_OLD),
                external_artifact("network/envoy-gateway", revision=EA_REV_UNCHANGED, digest=EA_DIGEST_UNCHANGED,
                                  origin_revision=AT_OLD),
            ],
            kustomizations=[
                kustomization("flux-system/flux-system", applied=AT_OLD),
                kustomization("flux-system/cluster-apps", applied=AT_OLD),
                kustomization("kube-system/reloader", applied=EA_REV_UNCHANGED, source="reloader",
                              source_kind="ExternalArtifact"),
                kustomization("network/envoy-gateway", applied=EA_REV_UNCHANGED, source="envoy-gateway",
                              source_kind="ExternalArtifact"),
            ],
        )
        poll_ag_stale = artifact_state(
            artifact_generators=[artifact_generator(source=old_src)],
            external_artifacts=[
                external_artifact("kube-system/reloader", origin_revision=AT_OLD),
                external_artifact("network/envoy-gateway", revision=EA_REV_UNCHANGED, digest=EA_DIGEST_UNCHANGED,
                                  origin_revision=AT_OLD),
            ],
            kustomizations=[
                kustomization("flux-system/flux-system", applied=AT_MAIN),
                kustomization("flux-system/cluster-apps", applied=AT_MAIN),
                kustomization("kube-system/reloader", applied=EA_REV_UNCHANGED, source="reloader",
                              source_kind="ExternalArtifact"),
                kustomization("network/envoy-gateway", applied=EA_REV_UNCHANGED, source="envoy-gateway",
                              source_kind="ExternalArtifact"),
            ],
        )
        poll_ks_lagging = artifact_state()
        poll_ks_lagging["kustomizations"][-1]["applied"] = EA_REV_UNCHANGED
        poll_settled = artifact_state()

        snapshots = iter([poll_old, poll_ag_stale, poll_ks_lagging, poll_settled])
        times = iter([
            PROMOTED,
            PROMOTED + timedelta(seconds=5),
            PROMOTED + timedelta(seconds=18),
        ])
        args = type("Args", (), {"sha": MAIN, "timeout": 60, "interval": 0})()
        with (
            contextlib.redirect_stdout(io.StringIO()),
            patch.object(gate, "fetch"),
            patch.object(gate, "ref_sha", return_value=MAIN),
            patch.object(gate, "is_ancestor", return_value=True),
            patch.object(gate, "contains", side_effect=lambda newer, older: newer == older),
            patch.object(gate, "read_cluster", side_effect=lambda: next(snapshots)),
            patch.object(gate, "live_check", return_value={
                "check": "live", "status": "pass", "detail": "all endpoints ready",
            }) as live_check,
            patch.object(gate, "now", side_effect=lambda: next(times)),
            patch.object(gate, "gate_runs", return_value=[RUN]),
            patch.object(gate, "run_jobs", return_value=jobs()),
            patch.object(gate.time, "sleep"),
        ):
            verdict, record = gate.follow(args)
        self.assertEqual(verdict, "pass", record)
        live_check.assert_called_once_with(MAIN)
        self.assertEqual(record["observed"]["seen_sha"], MAIN)
        self.assertEqual(record["observed"]["seen_at"], gate.stamp(PROMOTED + timedelta(seconds=5)))
        self.assertEqual(record["observed"]["applied_at"], gate.stamp(PROMOTED + timedelta(seconds=18)))


class ParseClusterTests(unittest.TestCase):
    def test_parse_cluster_extracts_crd_status_fields(self):
        repo = {
            "spec": {"ref": {"name": "refs/heads/deploy"}},
            "status": {
                "conditions": [{"type": "Ready", "status": "True", "reason": "Succeeded"}],
                "artifact": {"revision": AT_MAIN, "digest": REPO_DIGEST_MAIN, "url": REPO_URL_MAIN},
            },
        }
        instance = {
            "spec": {"sync": {"ref": "refs/heads/deploy"}},
            "status": {"conditions": [{"type": "Ready", "status": "True", "reason": "ReconciliationSucceeded"}]},
        }
        kustomizations = [
            {
                "metadata": {"name": "cluster-apps", "namespace": "flux-system"},
                "spec": {"sourceRef": {"kind": "GitRepository", "name": "flux-system", "namespace": "flux-system"}},
                "status": {
                    "lastAppliedRevision": AT_MAIN,
                    "conditions": [{"type": "Ready", "status": "True", "reason": "ReconciliationSucceeded"}],
                },
            },
            {
                "metadata": {"name": "envoy-gateway", "namespace": "network"},
                "spec": {"sourceRef": {"kind": "ExternalArtifact", "name": "envoy-gateway"}},
                "status": {
                    "lastAppliedRevision": EA_REV_NEW,
                    "conditions": [{"type": "Ready", "status": "True", "reason": "ReconciliationSucceeded"}],
                },
            },
        ]
        ag_digest = gate.expected_sources_digest(
            {"sources": [{"alias": "repo", "kind": "GitRepository", "name": "flux-system", "namespace": "flux-system"}]},
            {"revision": AT_MAIN, "digest": REPO_DIGEST_MAIN, "url": REPO_URL_MAIN},
        )
        generators = [
            {
                "metadata": {"name": "apps", "namespace": "flux-system"},
                "spec": {"sources": [{"alias": "repo", "kind": "GitRepository", "name": "flux-system"}]},
                "status": {
                    "conditions": [{"type": "Ready", "status": "True", "reason": "Succeeded"}],
                    "observedSourcesDigest": ag_digest,
                    "inventory": [
                        {"kind": "Namespace", "name": "network", "digest": "sha256:ignored"},
                        {"kind": "ExternalArtifact", "name": "envoy-gateway", "namespace": "network",
                         "digest": EA_DIGEST_NEW},
                    ],
                },
            }
        ]
        external_artifacts = [
            {
                "metadata": {"name": "envoy-gateway", "namespace": "network"},
                "spec": {"sourceRef": {"kind": "ArtifactGenerator", "name": "apps", "namespace": "flux-system"}},
                "status": {
                    "conditions": [{"type": "Ready", "status": "True", "reason": "Succeeded"}],
                    "artifact": {
                        "revision": EA_REV_NEW,
                        "digest": EA_DIGEST_NEW,
                        "metadata": {gate.ORIGIN_REVISION_KEY: AT_MAIN},
                    },
                },
            }
        ]
        parsed = gate.parse_cluster(repo, instance, kustomizations, generators, external_artifacts)
        self.assertEqual(parsed["source"]["digest"], REPO_DIGEST_MAIN)
        self.assertEqual(parsed["kustomizations"][1]["source_kind"], "ExternalArtifact")
        self.assertEqual(parsed["kustomizations"][1]["source_namespace"], "network")
        self.assertEqual(parsed["artifact_generators"][0]["inventory"], [
            {"kind": "ExternalArtifact", "name": "network/envoy-gateway", "digest": EA_DIGEST_NEW}
        ])
        self.assertEqual(parsed["external_artifacts"][0]["origin_revision"], AT_MAIN)
        self.assertTrue(gate.cluster_applied(parsed, AT_MAIN))


if __name__ == "__main__":
    unittest.main()
