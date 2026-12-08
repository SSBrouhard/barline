"""No-write observation of one enrolled task, for completion hooks and briefs."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, cast

from barline.contracts import legacy_shape
from barline.errors import require
from barline.fingerprint import file_sha256, matches_saved_fingerprint, snapshot
from barline.holds import gate
from barline.ledger import _flock, semantic_task_bytes

if TYPE_CHECKING:
    from collections.abc import Iterator

    from barline.ledger import StrPath
    from barline.shapes import JSONObject, Task


@contextlib.contextmanager
def observation_task(state: StrPath, task: str,
                     repo: StrPath | None = None) -> Iterator[tuple[Path, bytes, Task, Path, list[str]]]:
    """Validate exact task identity under its existing read-only ledger lock."""
    path = Path(state).resolve()
    # No mkdir, append-open or save: absence of the existing lock is unavailable.
    # Release LOCK_SH right after reading the atomic file bytes so Git hashing never blocks writers.
    with _flock(str(path) + ".lock", fcntl.LOCK_SH, 80,
                "Lead ledger is busy; retry observation after its atomic action", create=False) as lock:
        raw = path.read_bytes()
        fcntl.flock(lock, fcntl.LOCK_UN)
    s = json.loads(raw)
    require(type(s) is dict and type(s.get("version")) is int and s["version"] == 2,
            "Unsupported ledger version; preserve it unchanged")
    require(type(s.get("tasks")) is dict and task in s["tasks"], "Exact enrolled task is missing")
    t = s["tasks"][task]
    require(type(t) is dict, "Invalid task record")
    legacy_shape(t["contract"])
    require(t["work_state"] in ("ACTIVE", "PAUSED") and
            t["scope_outcome"] in ("unknown", "not-met", "met") and
            type(t["failed_hypotheses"]) is int and t["failed_hypotheses"] >= 0,
            "Invalid task state")
    require(type(t["evidence"]) is list and type(t["external"]) is list, "Invalid evidence records")
    require(type(t.get("contract_conflicts", [])) is list and
            ("superseded_by" not in t or (isinstance(t["superseded_by"], str) and bool(t["superseded_by"]))),
            "Invalid task conflict or successor record")
    for evidence in t["evidence"]:
        require(evidence["check"] in t["contract"]["checks"] and
                evidence["status"] in ("PASS", "FAIL", "BLOCKED", "INCONCLUSIVE") and
                isinstance(evidence["fingerprint"], str), "Invalid check evidence")
    for receipt in t["external"]:
        require(receipt["kind"] in t["contract"]["required_external"] and
                receipt["result"] in ("PASS", "FAIL", "BLOCKED", "INCONCLUSIVE"),
                "Invalid external receipt")
    target = Path(t["repo"]).resolve()
    require(repo is None or target == Path(repo).resolve(), "Enrolled checkout differs from task")
    repos = [str(Path(value["repo"]).resolve()) for value in s["tasks"].values()]
    require(not any(path.is_relative_to(Path(root)) for root in repos),
            "Ledger must be outside every target checkout")
    require(target.is_dir(), "Enrolled checkout is unavailable")
    yield path, raw, t, target, repos


def task_identity(state: StrPath, task: str, repo: StrPath | None) -> JSONObject:
    """No-write turn validation; no Git, source traversal or acceptance claim."""
    with observation_task(state, task, repo) as (path, _raw, _t, target, repos):
        return {"task": task, "repo": str(target), "state": str(path), "repos": repos}


def observe(state: StrPath, task: str, repo: StrPath | None = None) -> JSONObject:
    """No-write observation. Call in a deadline-supervised process for hook use."""
    with observation_task(state, task, repo) as (path, raw, t, target, repos):
        before = snapshot(target, readonly=True)
        # Observation extends the gate result with task identity, so it leaves the GateResult shape.
        result = cast("JSONObject", gate(t, now=before, task_id=task))
        # The hook's response is size-bounded; hosts that want structured steps read gate directly.
        result["holds"] = [{k: v for k, v in h.items() if k != "steps"} for h in result["holds"]]
        pause_valid = False
        if t["work_state"] == "PAUSED":
            cp = t.get("checkpoint", {})
            saved_fp = t.get("checkpoint_snapshot", {}).get("fingerprint")
            try:
                pause_valid = bool(t.get("next", "").strip() and
                    matches_saved_fingerprint(target, saved_fp, now=before, readonly=True) and
                    cp.get("sha256") and file_sha256(cp["path"]) == cp["sha256"])
            except OSError:
                # A broken archive prevents certifying pause, but the lead may
                # still need a truthful input/blocker handoff about its recovery.
                pause_valid = False
        after = snapshot(target, readonly=True)
        task_before = semantic_task_bytes(raw, task)
        task_after = semantic_task_bytes(path.read_bytes(), task)
        require(before == after and task_before == task_after,
                "Repository or ledger changed during observation; retry without starting duplicate checks")
        result.update(task=task, repo=str(target), state=str(path), repos=repos,
                      ledger_digest=hashlib.sha256(task_before).hexdigest(),
                      failed_hypotheses=t["failed_hypotheses"], pause_valid=pause_valid,
                      next=t.get("next"))
        return result
