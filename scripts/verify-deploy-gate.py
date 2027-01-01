#!/usr/bin/env python3
"""Verify that commits reach the cluster only through the Deploy Gate (ADR 0045).

Run with `mise exec -- python3 scripts/verify-deploy-gate.py <journey>`:

  render      Verify DNS, Envoy Gateways, routes, TLS and the Flux webhook
              at HEAD without cluster access.
  steady      One read of the committed sync ref, the FluxInstance, the
              flux-system source, deploy against main, the gate run for main's
              head, every Kustomization, live workloads and routing.
  follow SHA  After a push to main, wait until the cluster applies SHA (or a
              later main commit) from deploy, compare the first observation
              with Promote and verify the live rollout.
  hook        Exercise the pre-push hook in a throwaway clone against a local
              bare remote. Nothing is pushed to GitHub or to this checkout.

`steady` and `follow` only read Git, GitHub and the cluster. Pass
`--evidence PATH` to keep a JSON record; `.private/` is ignored by Git.
Exit codes: 0 pass, 1 fail, 3 not settled yet.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "lib"))

from deploy_checks import kube_get, kubectl_prefix, render, verify_live  # noqa: E402

DEPLOY_REF = "refs/heads/deploy"
HELMRELEASE = "kubernetes/apps/flux-system/flux-instance/app/helmrelease.yaml"
WORKFLOW = "deploy-gate.yaml"
# A page outside the canonical docs sections, which validate-documentation.py
# (part of contracts:fast) rejects; the hook journey commits it to prove a refusal.
PROBE = "docs/docs/verify-deploy-gate-probe.md"
CLOCK_SKEW = 5  # seconds allowed between this machine's clock and GitHub's
ORIGIN_REVISION_KEY = "org.opencontainers.image.revision"
PASS, WAIT, FAIL = "pass", "wait", "fail"
EXIT = {PASS: 0, FAIL: 1, WAIT: 3}
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def run(cmd, cwd=REPO, env=None, timeout=120):
    return subprocess.run([str(part) for part in cmd], cwd=cwd, env=env, capture_output=True,
                          text=True, timeout=timeout)


def output(cmd, cwd=REPO):
    result = run(cmd, cwd=cwd)
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(map(str, cmd[:3]))} failed: {result.stderr.strip()[:300]}")
    return result.stdout.strip()


def now():
    return datetime.now(timezone.utc)


def stamp(moment):
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z") if moment else None


def parse_time(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")) if text else None


def short(sha):
    return (sha or "")[:12]


def source_ref(spec_ref):
    """Normalize a GitRepository spec.ref to a full ref name."""
    spec_ref = spec_ref or {}
    if spec_ref.get("name"):
        return spec_ref["name"]
    if spec_ref.get("branch"):
        return f"refs/heads/{spec_ref['branch']}"
    return json.dumps(spec_ref, sort_keys=True)


def overall(statuses):
    statuses = list(statuses)
    if FAIL in statuses:
        return FAIL
    return WAIT if WAIT in statuses else PASS


def is_flux_system_git(kind, name, namespace="flux-system"):
    return (
        (kind or "GitRepository") == "GitRepository"
        and name == "flux-system"
        and (namespace or "flux-system") == "flux-system"
    )


def is_flux_system_generator(generator):
    return any(
        is_flux_system_git(src.get("kind"), src.get("name"), src.get("namespace"))
        for src in generator.get("sources", [])
    )


def expected_sources_digest(generator, source):
    """Compute source-watcher's observedSourcesDigest for a single-source flux-system generator."""
    sources = generator.get("sources", [])
    if len(sources) != 1:
        return None
    src = sources[0]
    if not is_flux_system_git(src.get("kind"), src.get("name"), src.get("namespace")):
        return None
    alias = src.get("alias")
    digest, revision, url = source.get("digest"), source.get("revision"), source.get("url")
    if not (alias and digest and revision and url):
        return None
    payload = f"{alias}=[digest={digest},revision={revision},url={url}]".encode("utf-8")
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


def kustomization_ea_key(kustomization):
    if kustomization.get("source_kind") != "ExternalArtifact":
        return None
    source_ns = kustomization.get("source_namespace") or kustomization["name"].split("/", 1)[0]
    return f"{source_ns}/{kustomization['source']}"


def evaluate_artifacts(state):
    """Check every flux-system-backed ArtifactGenerator and its generated ExternalArtifacts."""
    generators = [g for g in state.get("artifact_generators", []) if is_flux_system_generator(g)]
    if not generators:
        return None
    source = state["source"]
    revision = source["revision"]
    artifacts_by_name = {ea["name"]: ea for ea in state.get("external_artifacts", [])}
    lagging, failed = [], []
    generated = set()
    for generator in generators:
        if generator["ready"] == "Unknown" or generator["reason"] in ("Progressing", "DependencyNotReady"):
            lagging.append(generator["name"])
            continue
        if generator["ready"] != "True":
            failed.append(f"{generator['name']} ({generator['reason']})")
            continue
        expected_digest = expected_sources_digest(generator, source)
        observed_digest = generator.get("observed_sources_digest")
        if expected_digest and observed_digest and observed_digest != expected_digest:
            lagging.append(f"{generator['name']} (stale sources digest)")
            continue
        inventory = generator.get("inventory", [])
        if not inventory:
            lagging.append(f"{generator['name']} (no generated artifacts)")
            continue
        for entry in inventory:
            ea_name = entry["name"]
            generated.add(ea_name)
            ea = artifacts_by_name.get(ea_name)
            if ea is None:
                lagging.append(f"{ea_name} (missing ExternalArtifact)")
            elif ea["ready"] == "Unknown" or ea["reason"] in ("Progressing", "DependencyNotReady"):
                lagging.append(ea_name)
            elif ea["ready"] != "True":
                failed.append(f"{ea_name} ({ea['reason']})")
            elif not ea.get("revision"):
                lagging.append(f"{ea_name} (no artifact revision)")
            elif entry.get("digest") and ea.get("digest") and ea["digest"] != entry["digest"]:
                lagging.append(f"{ea_name} (digest mismatch)")
            elif ea.get("origin_revision") and revision and ea["origin_revision"] != revision:
                lagging.append(f"{ea_name} (stale origin)")
    if failed:
        return FAIL, "not Ready: " + ", ".join(sorted(failed))
    if lagging:
        return WAIT, f"{len(lagging)} artifact(s) still generating: " + ", ".join(sorted(lagging)[:8])
    return PASS, f"{len(generators)} ArtifactGenerator(s) published {len(generated)} ExternalArtifact(s) for {revision}"


def evaluate_apply(state):
    """Check GitRepository/flux-system and ExternalArtifact-backed Kustomizations."""
    revision = state["source"]["revision"]
    artifacts_by_name = {ea["name"]: ea for ea in state.get("external_artifacts", [])}
    lagging, failed = [], []
    git_root, ea_apps = 0, 0
    for kustomization in state["kustomizations"]:
        ea_key = kustomization_ea_key(kustomization)
        on_flux_git = is_flux_system_git(
            kustomization.get("source_kind"),
            kustomization.get("source"),
            kustomization.get("source_namespace"),
        )
        if on_flux_git:
            git_root += 1
        elif ea_key is not None:
            ea_apps += 1
        if kustomization["ready"] == "True":
            if on_flux_git and kustomization["applied"] != revision:
                lagging.append(kustomization["name"])
            elif ea_key is not None:
                ea = artifacts_by_name.get(ea_key)
                if ea is None:
                    lagging.append(f"{kustomization['name']} (missing ExternalArtifact {ea_key})")
                elif ea["ready"] == "Unknown" or ea["reason"] in ("Progressing", "DependencyNotReady"):
                    lagging.append(kustomization["name"])
                elif ea["ready"] != "True":
                    failed.append(f"{kustomization['name']} (ExternalArtifact {ea_key} {ea['reason']})")
                elif not ea.get("revision") or kustomization["applied"] != ea["revision"]:
                    lagging.append(kustomization["name"])
        elif kustomization["ready"] == "Unknown" or kustomization["reason"] in ("Progressing", "DependencyNotReady"):
            lagging.append(kustomization["name"])
        else:
            failed.append(f"{kustomization['name']} ({kustomization['reason']})")
    if failed:
        return FAIL, "not Ready: " + ", ".join(sorted(failed))
    if lagging:
        return WAIT, f"{len(lagging)} Kustomization(s) still applying: " + ", ".join(sorted(lagging)[:8])
    if ea_apps:
        return PASS, f"all {git_root} GitRepository and {ea_apps} ExternalArtifact Kustomizations applied {revision}"
    return PASS, f"all {git_root} Kustomizations on flux-system applied {revision}"


def cluster_applied(cluster, revision):
    """True when flux-system Kustomizations, ArtifactGenerators, and ExternalArtifact apps settled on revision."""
    if cluster["source"]["revision"] != revision:
        return False
    artifacts = evaluate_artifacts(cluster)
    if artifacts is not None and artifacts[0] != PASS:
        return False
    artifacts_by_name = {ea["name"]: ea for ea in cluster.get("external_artifacts", [])}
    for kustomization in cluster["kustomizations"]:
        ea_key = kustomization_ea_key(kustomization)
        if is_flux_system_git(
            kustomization.get("source_kind"),
            kustomization.get("source"),
            kustomization.get("source_namespace"),
        ):
            if kustomization["ready"] != "True" or kustomization["applied"] != revision:
                return False
        elif ea_key is not None:
            ea = artifacts_by_name.get(ea_key)
            if (
                kustomization["ready"] != "True"
                or ea is None
                or ea["ready"] != "True"
                or not ea.get("revision")
                or kustomization["applied"] != ea["revision"]
            ):
                return False
    return True


# ---------------------------------------------------------------- evaluation


def evaluate_steady(state):
    """Return checks for one snapshot; see gather_steady for the state's shape."""
    checks = []

    def add(name, status, detail):
        checks.append({"check": name, "status": status, "detail": detail})

    intent = state["intent"]
    add("intent", PASS if intent == DEPLOY_REF else FAIL, f"main's {HELMRELEASE} sets sync.ref {intent}")

    instance = state["instance"]
    if instance["ref"] != DEPLOY_REF:
        add("instance", FAIL, f"FluxInstance sync.ref is {instance['ref']}; commits skip the gate")
    else:
        add("instance", PASS if instance["ready"] else WAIT,
            f"FluxInstance syncs {DEPLOY_REF}" + ("" if instance["ready"] else "; not Ready yet"))

    source = state["source"]
    reads = source_ref(source["ref"])
    add("source", PASS if reads == DEPLOY_REF else FAIL, f"flux-system GitRepository reads {reads}")

    main, deploy, behind = state["main"], state["deploy"], state["behind"]
    run_ = state["run"]
    if not deploy:
        add("promotion", FAIL, "the deploy branch does not exist")
    elif not state["deploy_on_main"]:
        add("promotion", FAIL, "deploy has commits that main lacks; promotion is stopped")
    elif behind == 0:
        add("promotion", PASS, f"deploy is at main {short(main)}")
    elif not run_ or run_["headSha"] != main:
        add("promotion", WAIT, f"deploy is {behind} behind main; no gate run for {short(main)} yet")
    elif run_["status"] != "completed":
        add("promotion", WAIT, f"deploy is {behind} behind main; the gate is {run_['status']} for {short(main)}")
    elif run_["conclusion"] == "success":
        add("promotion", FAIL, f"the gate passed {short(main)} but deploy is still {behind} behind")
    else:
        add("promotion", FAIL, f"held: the gate run for {short(main)} ended {run_['conclusion']}; "
                               f"deploy stays {behind} behind until a fix lands on main ({run_['url']})")

    want = f"{DEPLOY_REF}@sha1:{deploy}"
    revision = source["revision"]
    if reads == DEPLOY_REF and deploy:
        if not source["ready"]:
            add("fetch", FAIL, f"flux-system GitRepository is not Ready at {revision}")
        elif revision == want:
            add("fetch", PASS, f"Flux fetched deploy at {short(deploy)}")
        else:
            add("fetch", WAIT, f"Flux is at {revision}; deploy is {short(deploy)} (the source polls every minute)")

    artifacts = evaluate_artifacts(state)
    if artifacts is not None:
        add("artifacts", *artifacts)

    add("apply", *evaluate_apply(state))
    return checks


def evaluate_follow(sha, observed, run_, jobs):
    """Judge one follow journey.

    observed: {"reads", "seen_sha", "seen_at", "applied_at"} from watching the cluster.
    run_ and jobs: the gate run for the commit the cluster applied (or for SHA) and its jobs.
    """
    if observed["reads"] != DEPLOY_REF:
        return FAIL, f"flux-system reads {observed['reads']}; the gate cannot hold commits back"
    job = {j["name"]: j for j in jobs}
    if observed["seen_at"] is None:
        if run_ and run_["status"] == "completed" and run_["conclusion"] != "success":
            return FAIL, (f"held: the gate run for {short(sha)} ended {run_['conclusion']}; "
                          "the cluster kept the last passing commit")
        return WAIT, f"the cluster has not fetched {short(sha)} from deploy yet"
    seen = observed["seen_sha"]
    if not run_:
        return FAIL, f"the cluster applied {short(seen)} but no gate run exists for it"
    for name in ("Contracts", "Render", "Promote"):
        if job.get(name, {}).get("conclusion") != "success":
            return FAIL, (f"the cluster applied {short(seen)} although the gate's {name} job "
                          f"ended {job.get(name, {}).get('conclusion')}")
    promoted = parse_time(job["Promote"]["completedAt"])
    lead = (promoted - observed["seen_at"]).total_seconds()
    if lead > CLOCK_SKEW:
        return FAIL, f"the cluster fetched {short(seen)} {lead:.0f}s before Promote finished"
    if observed["applied_at"] is None:
        return WAIT, f"Flux fetched {short(seen)} but not every Kustomization applied it in time"
    via = "" if seen == sha else f" via later main commit {short(seen)}"
    return PASS, (f"first observed {short(sha)}{via} {-lead:.0f}s after Promote finished; "
                  f"all Kustomizations applied it by {stamp(observed['applied_at'])}")


# ------------------------------------------------------------------- reading


def fetch():
    output(["git", "fetch", "--quiet", "origin", "main", "deploy"])


def ref_sha(ref):
    result = run(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"])
    return result.stdout.strip() or None


def is_ancestor(older, newer):
    return run(["git", "merge-base", "--is-ancestor", older, newer]).returncode == 0


def contains(newer, older):
    """True when commit `newer` is `older` or descends from it, fetching once if unknown."""
    if newer == older:
        return True
    if run(["git", "cat-file", "-e", f"{newer}^{{commit}}"]).returncode != 0:
        fetch()
    return is_ancestor(older, newer)


def ready(obj):
    for condition in obj.get("status", {}).get("conditions", []):
        if condition["type"] == "Ready":
            return condition["status"], condition.get("reason", "")
    return "Unknown", "NoReadyCondition"


def parse_cluster(repo, instance, kustomizations, artifact_generators=(), external_artifacts=()):
    repo_artifact = repo.get("status", {}).get("artifact") or {}
    parsed_kustomizations = []
    for k in kustomizations:
        source_ref_obj = k["spec"].get("sourceRef") or {}
        ks_ns = k["metadata"]["namespace"]
        parsed_kustomizations.append({
            "name": f"{ks_ns}/{k['metadata']['name']}",
            "source": source_ref_obj.get("name"),
            "source_kind": source_ref_obj.get("kind"),
            "source_namespace": source_ref_obj.get("namespace") or ks_ns,
            "applied": k.get("status", {}).get("lastAppliedRevision"),
            "ready": ready(k)[0],
            "reason": ready(k)[1],
        })
    parsed_generators = []
    for g in artifact_generators:
        g_ns = g["metadata"]["namespace"]
        parsed_generators.append({
            "name": f"{g_ns}/{g['metadata']['name']}",
            "ready": ready(g)[0],
            "reason": ready(g)[1],
            "observed_sources_digest": g.get("status", {}).get("observedSourcesDigest", ""),
            "sources": [
                {
                    "alias": src.get("alias", ""),
                    "kind": src.get("kind", ""),
                    "name": src.get("name", ""),
                    "namespace": src.get("namespace") or g_ns,
                }
                for src in g.get("spec", {}).get("sources", [])
            ],
            "inventory": [
                {
                    "kind": entry.get("kind") or "ExternalArtifact",
                    "name": f"{entry.get('namespace') or g_ns}/{entry['name']}",
                    "digest": entry.get("digest", ""),
                }
                for entry in g.get("status", {}).get("inventory", [])
                if (entry.get("kind") or "ExternalArtifact") == "ExternalArtifact"
            ],
        })
    parsed_artifacts = []
    for ea in external_artifacts:
        ea_ns = ea["metadata"]["namespace"]
        ea_artifact = ea.get("status", {}).get("artifact") or {}
        ea_metadata = ea_artifact.get("metadata") or {}
        ea_source = ea.get("spec", {}).get("sourceRef") or {}
        parsed_artifacts.append({
            "name": f"{ea_ns}/{ea['metadata']['name']}",
            "ready": ready(ea)[0],
            "reason": ready(ea)[1],
            "revision": ea_artifact.get("revision", ""),
            "digest": ea_artifact.get("digest", ""),
            "origin_revision": ea_metadata.get(ORIGIN_REVISION_KEY, ""),
            "source_kind": ea_source.get("kind", ""),
            "source": (
                f"{ea_source.get('namespace') or ea_ns}/{ea_source['name']}"
                if ea_source.get("name") else ""
            ),
        })
    return {
        "source": {
            "ref": repo["spec"].get("ref"),
            "revision": repo_artifact.get("revision", ""),
            "digest": repo_artifact.get("digest", ""),
            "url": repo_artifact.get("url", ""),
            "ready": ready(repo)[0] == "True",
        },
        "instance": {"ref": instance["spec"].get("sync", {}).get("ref"), "ready": ready(instance)[0] == "True"},
        "kustomizations": parsed_kustomizations,
        "artifact_generators": parsed_generators,
        "external_artifacts": parsed_artifacts,
    }


def read_cluster():
    repo = kube_get("gitrepository", "flux-system", "-n", "flux-system")
    instance = kube_get("fluxinstance", "flux", "-n", "flux-system")
    items = kube_get("kustomizations.kustomize.toolkit.fluxcd.io", "-A")["items"]
    generators = kube_get("artifactgenerators.source.extensions.fluxcd.io", "-A")["items"]
    artifacts = kube_get("externalartifacts.source.toolkit.fluxcd.io", "-A")["items"]
    return parse_cluster(repo, instance, items, generators, artifacts)


def live_check(sha):
    status, detail = verify_live(sha)
    # Rendering and reading several namespaces can span a second promotion.
    # Discard the comparison if it no longer describes Flux's current source.
    source = kube_get("gitrepository", "flux-system", "-n", "flux-system")
    revision = source.get("status", {}).get("artifact", {}).get("revision")
    if source_ref(source["spec"].get("ref")) != DEPLOY_REF:
        status, detail = FAIL, "flux-system stopped tracking deploy during verification"
    elif revision != f"{DEPLOY_REF}@sha1:{sha}" or ready(source)[0] != "True":
        status, detail = WAIT, "Flux source changed or lost readiness during verification"
    return {"check": "live", "status": status, "detail": detail}


def gate_runs():
    raw = output(["gh", "run", "list", "--workflow", WORKFLOW, "--branch", "main", "--event", "push",
                  "--limit", "20", "--json", "databaseId,headSha,status,conclusion,url,createdAt"])
    return json.loads(raw or "[]")


def run_for(sha, runs):
    matching = [r for r in runs if r["headSha"] == sha]
    return matching[0] if matching else None


def run_jobs(run_id):
    raw = output(["gh", "run", "view", str(run_id), "--json", "jobs"])
    return [{"name": j["name"], "conclusion": j.get("conclusion"), "startedAt": j.get("startedAt"),
             "completedAt": j.get("completedAt")} for j in json.loads(raw)["jobs"]]


def committed_sync_ref():
    text = output(["git", "show", f"refs/remotes/origin/main:{HELMRELEASE}"])
    result = subprocess.run(["yq", "-o=json", ".spec.values.instance.sync.ref", "-"], input=text,
                            capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


def gather_steady():
    # Read the gate run before fetching: a run that completed earlier must
    # already show in the refs fetched afterwards.
    runs = gate_runs()
    fetch()
    main, deploy = ref_sha("refs/remotes/origin/main"), ref_sha("refs/remotes/origin/deploy")
    on_main = bool(deploy) and is_ancestor(deploy, main)
    behind = int(output(["git", "rev-list", "--count", f"{deploy}..{main}"])) if on_main else None
    return {"main": main, "deploy": deploy, "deploy_on_main": on_main, "behind": behind,
            "intent": committed_sync_ref(), "run": run_for(main, runs) or (runs[0] if runs else None),
            **read_cluster()}


def kube_context():
    result = run(["kubectl", "config", "current-context"])
    return result.stdout.strip().split(".")[0] or "unknown"


# ------------------------------------------------------------------ journeys


def check_render(_args):
    sha = ref_sha("HEAD")
    render(sha)
    print(f"PASS  render     DNS, Envoy Gateways, routes, TLS and Flux webhook verified in {short(sha)}")
    return PASS, {"sha": sha}


def steady(_args):
    state = gather_steady()
    checks = evaluate_steady(state)
    if overall(c["status"] for c in checks) == PASS:
        checks.append(live_check(state["deploy"]))
    for check in checks:
        print(f"{check['status'].upper():4}  {check['check']:9}  {check['detail']}")
    verdict = overall(c["status"] for c in checks)
    return verdict, {"state": state, "checks": checks}


def follow(args):
    fetch()
    sha = ref_sha(args.sha)
    if not sha or not is_ancestor(sha, "refs/remotes/origin/main"):
        return FAIL, {"detail": f"{args.sha} is not on origin/main; push it to main first"}
    started = now()
    observed = {"reads": None, "seen_sha": None, "seen_at": None, "applied_at": None}
    live = None
    deadline = time.monotonic() + args.timeout
    print(f"following {short(sha)}; the cluster is polled every {args.interval}s for up to {args.timeout:.0f}s",
          flush=True)
    while time.monotonic() < deadline:
        try:
            cluster = read_cluster()
        except (RuntimeError, json.JSONDecodeError) as error:
            print(f"cluster read failed, retrying: {error}", flush=True)
            time.sleep(args.interval)
            continue
        observed["reads"] = source_ref(cluster["source"]["ref"])
        if observed["reads"] != DEPLOY_REF:
            break
        revision = cluster["source"]["revision"]
        current = revision.rsplit(":", 1)[-1]
        if current != observed["seen_sha"]:
            observed.update(seen_sha=None, seen_at=None, applied_at=None)
            live = None
        if (observed["seen_at"] is None and revision == f"{DEPLOY_REF}@sha1:{current}"
                and re.fullmatch("[0-9a-f]{40}", current) and contains(current, sha)):
            observed.update(seen_sha=current, seen_at=now())
            print(f"{stamp(observed['seen_at'])}  observed Flux at {revision}", flush=True)
        if observed["seen_at"] is not None and cluster["source"]["ready"] and cluster_applied(cluster, revision):
            if observed["applied_at"] is None:
                observed["applied_at"] = now()
                git_root = sum(
                    1 for k in cluster["kustomizations"]
                    if is_flux_system_git(k.get("source_kind"), k.get("source"), k.get("source_namespace"))
                )
                ea_apps = sum(1 for k in cluster["kustomizations"] if kustomization_ea_key(k) is not None)
                if ea_apps:
                    print(f"{stamp(observed['applied_at'])}  all {git_root} GitRepository and {ea_apps} "
                          "ExternalArtifact Kustomizations applied it", flush=True)
                else:
                    print(f"{stamp(observed['applied_at'])}  all {git_root} Kustomizations on flux-system applied it",
                          flush=True)
            check = live_check(current)
            if check != live:
                print(f"{check['status'].upper():4}  live       {check['detail']}", flush=True)
            live = check
            if live["status"] != WAIT:
                break
        time.sleep(args.interval)
    target = observed["seen_sha"] or sha
    run_ = run_for(target, gate_runs())
    jobs = run_jobs(run_["databaseId"]) if run_ else []
    verdict, detail = evaluate_follow(sha, observed, run_, jobs)
    if live:
        if verdict == PASS and live["status"] != PASS:
            detail = f"{short(target)} was applied but live verification did not pass: {live['detail']}"
        verdict = overall([verdict, live["status"]])
    print(f"{verdict.upper():4}  follow     {detail}")
    return verdict, {"sha": sha, "started_at": stamp(started), "detail": detail, "run": run_, "jobs": jobs,
                     "live": live,
                     "observed": {**observed, "seen_at": stamp(observed["seen_at"]),
                                  "applied_at": stamp(observed["applied_at"])}}


def push(clone, refspec, break_glass=False):
    """Push to the throwaway remote; return the exit code and the lines that explain it."""
    env = {k: v for k, v in os.environ.items() if k != "ANTON_BREAK_GLASS"}
    if break_glass:
        env["ANTON_BREAK_GLASS"] = "1"
    result = run(["git", "push", "verify", refspec], cwd=clone, env=env, timeout=900)
    lines = ANSI.sub("", result.stdout + result.stderr).strip().splitlines()
    reasons = [line for line in lines if Path(PROBE).name in line]
    return result.returncode, reasons + lines[-6:]


def remote_ref(remote, branch):
    result = run(["git", "--git-dir", remote, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"])
    return result.stdout.strip() or None


def hook(args):
    scratch = Path(tempfile.mkdtemp(prefix="anton-verify-hook-"))
    clone, remote = scratch / "clone", scratch / "remote.git"
    cases = []

    def case(name, expect_ok, pushed, ref, want):
        code, tail = pushed
        ok = (code == 0) == expect_ok and ref == want
        cases.append({"case": name, "status": PASS if ok else FAIL, "push_exit": code,
                      "remote_ref": ref, "expected_ref": want, "output_tail": tail})
        print(f"{(PASS if ok else FAIL).upper():4}  hook       {name}: push exit {code}, remote ref {short(ref) or 'absent'}",
              flush=True)

    head = None
    try:
        output(["git", "clone", "--quiet", REPO, clone], cwd=scratch)
        output(["git", "remote", "remove", "origin"], cwd=clone)  # nothing can reach GitHub or this checkout
        output(["git", "init", "--quiet", "--bare", remote], cwd=scratch)
        output(["git", "remote", "add", "verify", remote], cwd=clone)
        # A global core.hooksPath would otherwise send the shim to a shared hooks directory.
        output(["git", "config", "core.hooksPath", clone / ".git" / "hooks"], cwd=clone)
        output(["bash", "scripts/install-git-hooks.sh"], cwd=clone)
        head = output(["git", "rev-parse", "HEAD"], cwd=clone)
        print(f"throwaway clone at {short(head)}; each push runs contracts:fast, which takes a while", flush=True)

        case("a passing commit reaches main", True, push(clone, f"{head}:refs/heads/main"),
             remote_ref(remote, "main"), head)

        (clone / PROBE).write_text("This page sits outside the documentation sections on purpose.\n")
        output(["git", "add", PROBE], cwd=clone)
        output(["git", "-c", "user.name=verify-deploy-gate", "-c", "user.email=verify@localhost",
                "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "probe: fails contracts:fast"], cwd=clone)
        bad = output(["git", "rev-parse", "HEAD"], cwd=clone)
        case("a commit failing contracts:fast is refused", False, push(clone, f"{bad}:refs/heads/main"),
             remote_ref(remote, "main"), head)

        case("deploy without break-glass is refused", False, push(clone, f"{head}:refs/heads/deploy"),
             remote_ref(remote, "deploy"), None)

        case("break-glass deploy of a main commit is accepted", True,
             push(clone, f"{head}:refs/heads/deploy", break_glass=True), remote_ref(remote, "deploy"), head)
    except (RuntimeError, subprocess.SubprocessError, OSError) as error:
        cases.append({"case": "setup", "status": FAIL, "error": str(error)})
        print(f"FAIL  hook       setup: {error}", flush=True)
    finally:
        if args.keep:
            print(f"kept {scratch}")
        else:
            shutil.rmtree(scratch, ignore_errors=True)
    verdict = overall(c["status"] for c in cases) if len(cases) == 4 else FAIL
    return verdict, {"clone_head": head, "cases": cases, "kept": str(scratch) if args.keep else None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="journey", required=True)
    sub.add_parser("render", help="verify committed DNS, Envoy, routes, TLS and Flux webhook without cluster access")
    sub.add_parser("steady", help="check the gate, deploy, Flux, live workloads and routing right now")
    follow_parser = sub.add_parser("follow", help="follow a main commit through promotion and live verification")
    follow_parser.add_argument("sha")
    follow_parser.add_argument("--timeout", type=float, default=900)
    follow_parser.add_argument("--interval", type=float, default=5)
    hook_parser = sub.add_parser("hook", help="exercise the pre-push hook against a local bare remote")
    hook_parser.add_argument("--keep", action="store_true", help="keep the throwaway clone for debugging")
    for journey in sub.choices.values():
        journey.add_argument("--evidence", type=Path, help="write a JSON record of the run here")
    args = parser.parse_args(argv)

    started = now()
    try:
        if args.journey in ("steady", "follow"):
            kubectl_prefix()
        verdict, record = {"render": check_render, "steady": steady, "follow": follow, "hook": hook}[args.journey](args)
    except (RuntimeError, subprocess.SubprocessError, OSError, json.JSONDecodeError) as error:
        verdict, record = FAIL, {"error": str(error)}
        print(f"FAIL  {args.journey}: {error}")
    print(f"verdict: {verdict}")
    if args.evidence:
        args.evidence.parent.mkdir(parents=True, exist_ok=True)
        args.evidence.write_text(json.dumps({
            "journey": args.journey, "verdict": verdict, "started_at": stamp(started), "finished_at": stamp(now()),
            "checkout": output(["git", "rev-parse", "HEAD"]),
            "kube_context": kube_context() if args.journey in ("steady", "follow") else None, **record,
        }, indent=2, default=str) + "\n")
        print(f"evidence: {args.evidence}")
    return EXIT[verdict]


if __name__ == "__main__":
    sys.exit(main())
