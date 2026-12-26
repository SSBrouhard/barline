"""The completion gate and its typed holds, each with the structured steps that clear it."""
from __future__ import annotations

import shlex
from typing import TYPE_CHECKING

from barline.contracts import contract_faults, failures_on, proof_complete
from barline.fingerprint import file_sha256, matches_saved_fingerprint, snapshot, unpushed

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from barline.shapes import (
        CheckEvidence,
        CheckStatus,
        CliStep,
        DoStep,
        GateResult,
        Hold,
        HoldKind,
        Placeholder,
        Snapshot,
        Step,
        Task,
    )


def ph(name: str) -> Placeholder:
    """A placeholder argument the agent fills in, such as PATH or RESULT."""
    return {"ph": name}


def cli(*parts: object) -> CliStep:
    """A Barline command as literal arguments plus marked placeholders, so no value is re-parsed."""
    argv = [p["ph"] if isinstance(p, dict) else str(p) for p in parts]
    fill = [i for i, p in enumerate(parts) if isinstance(p, dict)]
    return {"cli": " ".join(a if i in fill else shlex.quote(a) for i, a in enumerate(argv)),
            "argv": argv, "fill": fill}


def do(action: str, text: str) -> DoStep:
    """An action outside Barline, named by a stable key so hosts and tests can recognize it."""
    return {"do": action, "text": text}


def render(steps: Iterable[Sequence[Step]]) -> str:
    """Prose for the structured steps: alternatives joined by "or", each an ordered sequence."""
    def sequence(seq: Sequence[Step]) -> str:
        out = ""
        for i, step in enumerate(seq):
            if i:
                out += "; then " if "clear" in seq[i - 1] else ", then "
            fields: Mapping[str, object] = step
            out += str(fields.get("cli") or fields.get("text") or f"First clear {fields['clear']}")
        return out
    return ", or ".join(sequence(seq) for seq in steps)


def archive_verified(t: Task) -> bool:
    cp = t.get("checkpoint", {})
    try:
        return bool(cp.get("sha256")) and file_sha256(cp["path"]) == cp["sha256"]
    except (OSError, KeyError, TypeError):
        return False


def holds_for(t: Task, task_id: str, now: Snapshot, latest: dict[str, CheckEvidence],
              missing: Iterable[str], external: Iterable[str], invalid: Sequence[str] = (),
              push: str | None = None) -> list[Hold]:
    """Typed view of every blocker. Fixed holds clear only when the fact changes; soft holds
    clear only through the existing owner paths (start --follows, checkpoint plus diagnose).
    Each hold's steps are alternatives, each an ordered list; next is their prose."""
    def hold(code: str, kind: HoldKind, message: str, *steps: Sequence[Step]) -> Hold:
        return {"code": code, "kind": kind, "message": message, "steps": [list(seq) for seq in steps]}
    def run(name: str) -> CliStep:
        return cli("run", "--task", task_id, "--check", name)
    reread = do("reread-gate", "Read the gate again and follow its new steps")
    def reopen(fingerprint: str | None) -> list[Step]:
        # The docs require the archive and latest ledger saved before durable, and the finalized ledger after.
        return [do("preserve-archive", "Save the checkpoint archive and the latest session ledger "
                   "to authorized durable storage"),
                cli("durable", "--task", task_id, "--location", ph("RECEIPT")),
                cli("resume", "--task", task_id, "--expect", fingerprint),
                do("persist-ledger", "Save the finalized session ledger to the same storage")]
    checkpoint = cli("checkpoint", "--task", task_id, "--output", ph("PATH"), "--next", ph("NOTE"))
    diagnose = cli("diagnose", "--task", task_id, "--new-evidence", ph("NEW"))
    # Diagnosis needs a paused task, so recovery from an active task ends by resuming the tree it checkpointed.
    recover: list[Step] = [checkpoint, diagnose, *reopen(now["fingerprint"])]
    spin_first: dict[int, list[Step]] = {}
    def spin(name: str, first: Sequence[Step] = ()) -> Hold:
        change: list[Step] = [*first, do("change-tree", "Change the tree"), run(name)]
        h = hold("spin", "soft", f"Check {name} failed twice on this exact tree", change, [*first, *recover])
        spin_first[id(h)] = list(first)
        return h
    def receipt(kind: str, head: str | Placeholder) -> CliStep:
        return cli("receipt", "--task", task_id, "--kind", kind, "--reference", ph("URL"), "--head", head,
                   "--result", ph("RESULT"), "--verified-by", ph("SOURCE"))
    def successor(why: str) -> list[Step]:
        return [do("owner-authorization", f"Write NEW.json {why}, citing the owner's authorization in owner_request"),
                cli("start", "--task", ph("NEW"), "--follows", task_id, "--repo", ph("REPO"),
                    "--contract", ph("NEW.json"))]
    cleanup: dict[str, Step] = {"BLOCKED": do("clean-up-process", "Verify and clean up its owned process"),
               "INCONCLUSIVE": do("inspect-changes", "Inspect the changes")}
    # A check missing here may still be refused by run when this tree already failed it twice.
    holds = [spin(name) if failures_on(t, name, now["fingerprint"]) >= 2 else
             hold("check-missing", "fixed", f"Check {name} has no attempt on this tree", [run(name)])
             for name in missing]
    for name, e in latest.items():
        # run refuses a third attempt on a twice-failed tree, whatever the latest attempt was.
        spun = failures_on(t, name, now["fingerprint"]) >= 2
        if e["status"] == "FAIL":
            holds.append(spin(name) if spun else
                         hold("check-failed", "fixed", f"Check {name} failed on this tree",
                              [do("fix-cause", "Fix the cause"), run(name)]))
        elif spun and e["status"] != "PASS":
            holds.append(spin(name, [cleanup[e["status"]]] if e["status"] in cleanup else []))
        elif e["status"] == "BLOCKED":
            holds.append(hold("check-blocked", "fixed", f"Check {name} did not complete",
                              [cleanup["BLOCKED"], run(name)]))
        elif e["status"] == "INCONCLUSIVE":
            holds.append(hold("check-inconclusive", "fixed", f"Check {name} changed the source while running",
                              [cleanup["INCONCLUSIVE"], run(name)]))
    latest_ext = {r["kind"]: r for r in t["external"]}
    for kind in external:
        r = latest_ext.get(kind)
        receipt_now = r if (r and r["head"] == now["head"] and r.get("fingerprint") == now["fingerprint"]) else None
        # Hosted CI sees only committed work, so a dirty tree is committed or cleaned before CI is consulted.
        ci_needs_clean = kind == "repo-ci" and now["dirty"]
        new_ci: list[Step] = [do("commit-or-clean", "Commit or clean the tree"),
                  do("consult-source", "Run CI on the new HEAD and read its result"), receipt(kind, ph("HEAD"))]
        if (ci_needs_clean and receipt_now and receipt_now["result"] == "PASS" and receipt_now.get("verified_by")):
            unseen = now.get("hidden", [])
            holds.append(hold("dirty-for-ci", "fixed", "Repository CI evidence needs a clean tree" +
                              (f"; git status does not show changes to: {', '.join(unseen)}" if unseen else ""), new_ci))
        elif receipt_now and receipt_now["result"] == "FAIL":
            holds.append(hold("external-failed", "fixed", f"External requirement {kind} failed on this head",
                              [do("fix-cause", "Fix the cause"),
                               do("consult-source", f"Get a new {kind} result for the resulting HEAD and read it"),
                               receipt(kind, ph("HEAD"))]))
        else:
            holds.append(hold("external-missing", "fixed",
                              f"External requirement {kind} has no verified PASS on this exact tree",
                              new_ci if ci_needs_clean else
                              [do("consult-source", f"Actually consult the {kind} source for this tree"),
                               receipt(kind, now["head"])]))
    if push:
        holds.append(hold("unpushed", "fixed", push,
                          [do("push-head", "Push HEAD to its upstream branch (git push, or git push -u "
                              "REMOTE BRANCH to set one)")]))
    unpassed_checks = [name for name in t["contract"]["checks"]
                       if name not in latest or latest[name]["status"] != "PASS"]
    if t["scope_outcome"] != "met" or t["scope_fingerprint"] != now["fingerprint"]:
        scope_msg = "Lead must assess the frozen acceptance bar on this exact tree"
        if unpassed_checks:
            scope_msg += f" (waiting on checks: {', '.join(unpassed_checks)})"
        holds.append(hold("scope-unassessed", "fixed", scope_msg,
                          [cli("assess", "--task", task_id, "--outcome", "met", "--evidence", ph("EVIDENCE"))]))
    if t.get("contract_conflicts"):
        holds.append(hold("contract-conflict", "soft", "Declared contract conflict",
                          successor("reconciling the conflict")))
    if invalid:
        holds.append(hold("contract-invalid", "soft", "Stored contract is invalid for this version: " +
                          "; ".join(invalid), successor("as a contract valid for this version")))
    if t.get("superseded_by"):
        holds.append(hold("superseded", "soft", "Contract superseded by task " + t["superseded_by"],
                          [do("continue-in", "Continue in task " + t["superseded_by"])]))
    tree_changes = False
    if t["work_state"] == "PAUSED":
        saved = t.get("checkpoint_snapshot", {}).get("fingerprint")
        restore = []
        if not matches_saved_fingerprint(t["repo"], saved, now=now, readonly=True):
            # resume refuses a tree that differs from the checkpoint.
            restore = [do("restore-checkpoint-tree", f"Restore the checkpoint tree (fingerprint {saved})")]
            tree_changes = True
        if archive_verified(t):
            holds.append(hold("paused", "fixed", "Task is paused", [*restore, *reopen(saved)]))
        else:
            # durable refuses a missing or changed archive.
            path = t.get("checkpoint", {}).get("path", "")
            holds.append(hold("paused", "fixed", "Task is paused and its local checkpoint archive is missing or changed",
                              [do("recover-archive", f"Recover the verified checkpoint archive at {path}"),
                               *restore, *reopen(saved)],
                              [checkpoint, *reopen(now["fingerprint"])]))
    if t["failed_hypotheses"] >= 2:
        holds.append(hold("hypotheses-exhausted", "soft", "Two failed repair hypotheses", recover))
    # A superseded, invalid or conflicted task refuses run and assess met, so only its successor step is real.
    for final in ("superseded", "contract-invalid", "contract-conflict"):
        chosen = [h for h in holds if h["code"] == final]
        if chosen:
            holds = chosen
            break
    codes = {h["code"] for h in holds}
    if {"paused", "hypotheses-exhausted"} <= codes:
        # resume refuses an exhausted task and diagnose needs a paused one, so diagnosis comes first.
        for h in holds:
            if h["code"] == "hypotheses-exhausted":
                h["steps"] = [[diagnose]]
            elif h["code"] == "paused":
                h["steps"] = [[diagnose, *seq] for seq in h["steps"]]
    # When both hold, the paused steps already diagnose first and end by resuming, so they clear both.
    admission = next((c for c in ("paused", "hypotheses-exhausted") if c in codes), None)
    # Tree-changing check holds (spin, check-failed) move the tree or reset spin_floor, so clearing one
    # changes every other check hold; non-tree-changing holds keep the tree intact, so list each of them.
    tree_changing_check = next((c for c in ("spin", "check-failed") if c in codes), None)
    check_prereqs: list[Step] = (
        [{"clear": tree_changing_check}] if tree_changing_check
        else [{"clear": h["code"]} for h in holds if h["code"].startswith("check-")]
    )
    for h in holds:
        if h["code"] == "spin" and "paused" in codes:
            # Already checkpointed; diagnose needs the task still paused, and resume would undo that.
            h["steps"] = [[*spin_first[id(h)], diagnose, reread]]
        elif h["code"] == "spin" and admission:
            # run is refused until diagnosis, so only the recovery path is real; cleanup still comes first.
            h["steps"] = [[*spin_first[id(h)], *recover]]
        elif admission and h["code"].startswith("check-"):
            # A prerequisite that moves the tree can change which checks are allowed, so re-read the gate.
            h["steps"] = [[{"clear": admission}, reread] if tree_changes else [{"clear": admission}, *seq]
                          for seq in h["steps"]]
        elif h["code"] == "scope-unassessed":
            if admission:
                h["steps"] = [[{"clear": admission}, reread]] if (tree_changes or check_prereqs) else [
                    [{"clear": admission}, *seq] for seq in h["steps"]]
            elif check_prereqs:
                # assess --outcome met requires all contract checks to pass on the current tree first.
                h["steps"] = [[*check_prereqs, reread]]
    for h in holds:
        h["next"] = render(h["steps"])
    return holds


def gate(t: Task, now: Snapshot | None = None, task_id: str = "TASK") -> GateResult:
    now = snapshot(t["repo"], readonly=True) if now is None else now
    # A newer attempt supersedes the old one even if its source no longer matches.
    attempts = {e["check"]: e for e in t["evidence"]}
    latest = {
        name: e for name, e in attempts.items()
        if (e["fingerprint"] == now["fingerprint"] or
            (e["status"] == "INCONCLUSIVE" and e.get("after_fingerprint") == now["fingerprint"])) and
        proof_complete(t["contract"]["checks"].get(name, {}), e)
    }
    missing = [name for name in t["contract"]["checks"] if name not in latest]
    failed = [name for name, e in latest.items() if e["status"] == "FAIL"]
    blocked = [name for name, e in latest.items() if e["status"] == "BLOCKED"]
    inconclusive = [name for name, e in latest.items() if e["status"] == "INCONCLUSIVE"]
    external = []
    # Globally latest receipt per kind supersedes older passes, preventing revival on tree revert.
    latest_ext = {r["kind"]: r for r in t["external"]}
    for kind in t["contract"]["required_external"]:
        r = latest_ext.get(kind)
        receipt = r if (r and r["head"] == now["head"] and r.get("fingerprint") == now["fingerprint"]) else None
        if receipt and receipt["result"] == "FAIL":
            failed.append(kind)
        if not receipt or receipt["result"] != "PASS" or not receipt.get("verified_by"):
            external.append(kind)
        elif kind == "repo-ci" and now["dirty"]:
            external.append(kind)
    reasons = []
    invalid = contract_faults(t["contract"])
    contract_blocked = bool(invalid or t.get("contract_conflicts") or t.get("superseded_by"))
    admission_blocked = t["work_state"] == "PAUSED" or t["failed_hypotheses"] >= 2
    if invalid:
        reasons.append("Stored contract is invalid for this version: " + "; ".join(invalid))
    if t.get("contract_conflicts"):
        reasons.append("Declared contract conflict; reconcile in a new task using start --follows")
    if t.get("superseded_by"):
        reasons.append("Contract superseded by task " + t["superseded_by"])
    if t["work_state"] == "PAUSED":
        reasons.append("Task is paused; confirm durable checkpoint and resume before completion")
    if t["failed_hypotheses"] >= 2:
        reasons.append("Two failed repair hypotheses; checkpoint and diagnose with new causal evidence")
    if external:
        reasons.append("External requirements need independent verification: " + ", ".join(external))
    # PR delivery is reviewed and tested remotely, so local evidence must be on a pushed commit.
    push = unpushed(t["repo"], now) if t["contract"].get("mode") == "pr" else None
    if push:
        reasons.append(push)
    if t["scope_outcome"] != "met" or t["scope_fingerprint"] != now["fingerprint"]:
        reasons.append("Lead must assess the frozen acceptance bar on this exact tree")
    holds = holds_for(t, task_id, now, latest, missing, external, invalid, push)
    status: CheckStatus = ("FAIL" if failed else
              "BLOCKED" if blocked or external or contract_blocked or admission_blocked else
              "INCONCLUSIVE" if missing or reasons or inconclusive or holds else "PASS")
    return {"validation": status, "scope": t["scope_outcome"], "work_state": t["work_state"],
            "head": now["head"], "fingerprint": now["fingerprint"], "missing": missing,
            "failed": failed, "blocked": blocked, "inconclusive": inconclusive, "reasons": reasons,
            "holds": holds,
            "passing": [name for name, e in latest.items() if e["status"] == "PASS"],
            "follows": t.get("follows"), "superseded_by": t.get("superseded_by"),
            "contract_conflicts": t.get("contract_conflicts", []),
            "external_receipts": t["external"],
            "assurance": "Local checks are executed. Scope and external verification are lead-recorded claims; external sources are not fetched by this CLI."}
