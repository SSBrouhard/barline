"""Command-line interface for the barline command."""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tarfile
import time
from typing import TYPE_CHECKING, Any, cast

from barline.briefing import brief
from barline.checkpointing import checkpoint
from barline.contracts import (
    RIGOR_ORDER,
    admit,
    admit_contract,
    contract,
    deliverable,
    rank,
    rigor,
)
from barline.errors import CheckpointPublished, Denied, require
from barline.execution import split_execute
from barline.fingerprint import GIT_ENV_ALLOW, GIT_SAFE_CFG, file_sha256, matches_saved_fingerprint, snapshot
from barline.holds import archive_verified, gate
from barline.ledger import locked, run_guard, save, valid_task_id

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from barline.ledger import StrPath
    from barline.shapes import CheckSpec, Contract, JSONObject, Session, Snapshot, Task

DESCRIPTION = "Barline task harness. Python 3.10+, Git, POSIX. No services or dependencies."


def _command_value(text: object, prop: bool = False) -> str:
    text = str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return text.replace(":", "%3A").replace(",", "%2C") if prop else text


def annotate(command: str, result: Any) -> None:
    """In GitHub Actions, name each blocker as an error annotation so the run summary says why.
    Written to stderr, which the runner also reads, so stdout stays one JSON document."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    if command == "gate":
        lines = [(f"Barline {h['code']}", f"{h['message']}. Next: {h['next']}") for h in result["holds"]]
    elif result.get("status") != "PASS":
        exit_code = result.get("exit_code")
        lines = [(f"Barline check {result['check']}", f"{result['status']}"
                  f"{'' if exit_code is None else f' (exit {exit_code})'}. Log: {result.get('log', 'none')}")]
    else:
        lines = []
    for title, message in lines:
        print(f"::error title={_command_value(title, True)}::{_command_value(message)}", file=sys.stderr)


def _shell_operator(raw: str) -> str | None:
    """The first unquoted shell operator, which a run without a shell would pass on as an argument."""
    quote = ""
    chars = iter(raw.strip())
    for ch in chars:
        if ch == "\\" and quote != "'":
            next(chars, None)
        elif quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch in "|&;<>\n":
            return ch
    return None


def _parse_inline_checks(specs: Sequence[str], timeout: float) -> dict[str, CheckSpec]:
    require(type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0,
            "Check timeout must be a positive finite number")
    checks: dict[str, CheckSpec] = {}
    for index, raw in enumerate(specs, 1):
        if re.match(r"^[A-Za-z0-9_-]+=", raw):
            name, cmd = raw.split("=", 1)
        else:
            name, cmd = ("check" if index == 1 else f"check-{index}"), raw
        require(name and name not in checks, f"Duplicate or empty check name: {name}")
        operator = _shell_operator(cmd)
        # Without a shell, "&&" and "b" in "a && b" would only be arguments of a.
        require(operator is None, f"Check {name} uses the shell operator {operator!r}, but checks run without a "
                "shell. Pass one --check per command, quote the character, or name the shell: sh -c '...'")
        argv = shlex.split(cmd)
        require(argv, f"Check {name} command cannot be empty")
        checks[name] = {"argv": argv, "timeout_seconds": timeout}
    return checks


def _load_start_contract(a: argparse.Namespace) -> tuple[Contract, bool]:
    inline = bool(a.goal or a.check)
    if a.contract is not None and inline:
        raise Denied("Use either --contract or inline --goal/--check, not both")
    if a.contract is not None and any(x is not None for x in (a.rigor, a.mode, a.timeout)):
        raise Denied("--rigor, --mode and --timeout apply only to inline --goal/--check quick-start; "
                     "set them inside the contract JSON")
    if inline:
        chosen_rigor = a.rigor if a.rigor is not None else "quick"
        chosen_mode = a.mode if a.mode is not None else "local"
        chosen_timeout = a.timeout if a.timeout is not None else 120
        require(chosen_rigor == "quick" and chosen_mode == "local",
                "Inline quick-start contracts are only for rigor=quick and mode=local; "
                "pass a full --contract JSON file for standard, reviewed, or pr tasks")
        require(a.goal and a.goal.strip(), "Inline quick-start requires --goal")
        require(a.check, "Inline quick-start requires at least one --check")
        goal = a.goal.strip()
        return contract({
            "goal": goal,
            "owner_request": goal,
            "mode": "local",
            "rigor": "quick",
            "deliverable": "change",
            "must_happen": [goal],
            "must_never": [],
            "non_goals": [],
            "policy_sources": ["inline quick contract"],
            "checks": _parse_inline_checks(a.check, chosen_timeout),
            "required_external": [],
        }), True
    require(a.contract is not None, "Pass --contract PATH (or - for stdin), or use inline --goal and --check")
    raw = sys.stdin.read() if str(a.contract) == "-" else a.contract.read_text()
    return contract(json.loads(raw)), False


def parser() -> argparse.ArgumentParser:
    from barline import __version__
    shared_state = argparse.ArgumentParser(add_help=False)
    shared_state.add_argument("--state", default=argparse.SUPPRESS, type=Path,
                              help="One lead-owned session ledger OUTSIDE target repositories (or set BARLINE_STATE)")
    p = argparse.ArgumentParser(description=DESCRIPTION)
    p.add_argument("--version", action="version", version=f"barline {__version__}")
    p.add_argument("--state", default=None, type=Path,
                   help="One lead-owned session ledger OUTSIDE target repositories (or set BARLINE_STATE)")
    sp = p.add_subparsers(dest="command", required=True)
    sp.add_parser("init", parents=[shared_state], help="Create an empty session ledger outside any checkout")
    sp.add_parser("tasks", parents=[shared_state], help="List tasks in a session ledger without writing")
    observation = sp.add_parser("observe", parents=[shared_state], help="Supervised read-only gate query; never saves the ledger")
    observation.add_argument("--task", required=True)
    observation.add_argument("--timeout", type=float, default=5)
    start = sp.add_parser("start", parents=[shared_state], help="Start a task from a contract, or inline --goal and --check")
    start.add_argument("--repo", required=True, type=Path)
    start.add_argument("--contract", type=Path, help="Contract JSON path, or - to read from stdin")
    start.add_argument("--task", required=True)
    start.add_argument("--follows", help="Preceding task replaced by this authorized material follow-up")
    start.add_argument("--goal", help="Inline quick-start goal (local/quick only; auto-initializes ledger)")
    start.add_argument("--check", action="append", help="Inline quick-start check NAME=CMD or CMD (repeatable)")
    start.add_argument("--rigor", choices=RIGOR_ORDER, default=None, help="Rigor for inline quick-start (quick only)")
    start.add_argument("--mode", choices=("local", "pr"), default=None, help="Mode for inline quick-start (local only)")
    start.add_argument("--timeout", type=float, default=None, help="Per-check timeout seconds for inline quick-start (default 120)")
    task_commands = {
        "status": "Read-only gate result for a task (always exits 0)",
        "gate": "Read-only gate result; exits 0 only when no holds remain",
        "run": "Run one contract check on the current tree and record the result",
        "assess": "Record the lead's acceptance judgment on the current tree",
        "hypothesis": "Record a repair hypothesis and whether it failed",
        "park": "Record out-of-scope work for later",
        "checkpoint": "Pause the task and archive the checkout, ledger and logs",
        "durable": "Record where a checkpoint archive was persisted",
        "resume": "Resume a paused task after verifying its fingerprint",
        "receipt": "Record an external verification receipt (CI, review, readback)",
    }
    for name, summary in task_commands.items():
        x = sp.add_parser(name, parents=[shared_state], help=summary)
        x.add_argument("--task", required=True)
        if name == "run":
            x.add_argument("--check", required=True)
        if name == "assess":
            x.add_argument("--outcome", choices=("met", "not-met", "unknown", "conflict"), required=True)
            x.add_argument("--evidence", required=True)
        if name == "hypothesis":
            x.add_argument("--description", required=True)
            x.add_argument("--result", choices=("failed", "supported"), required=True)
        if name in ("park", "checkpoint"):
            x.add_argument("--next", required=True)
        if name == "checkpoint":
            x.add_argument("--output", required=True, type=Path)
        if name == "durable":
            x.add_argument("--location", required=True)
        if name == "resume":
            x.add_argument("--expect", required=True)
        if name == "receipt":
            x.add_argument("--kind", required=True)
            x.add_argument("--reference", required=True)
            x.add_argument("--head", required=True)
            x.add_argument("--result", choices=("PASS", "FAIL", "BLOCKED", "INCONCLUSIVE"), required=True)
            x.add_argument("--verified-by", help="Named verification source actually consulted by the lead; do not infer from a claim")
    guidance = sp.add_parser("brief", parents=[shared_state], help="Read-only guidance for one task and role, for any host to pass on")
    guidance.add_argument("--task", required=True)
    guidance.add_argument("--role", choices=("lead", "child", "reviewer"), required=True)
    diagnose = sp.add_parser("diagnose", parents=[shared_state], help="After a checkpoint, record new causal evidence that clears spin and exhausted-hypotheses holds")
    diagnose.add_argument("--task", required=True)
    diagnose.add_argument("--new-evidence", required=True)
    return p


def _ensure_outside_git(path: StrPath) -> None:
    probe = Path(path).resolve().parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if probe.is_dir():
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in GIT_ENV_ALLOW}
        env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", LC_ALL="C")
        p = subprocess.run(["git", "-C", str(probe), *GIT_SAFE_CFG, "rev-parse", "--show-toplevel"],
                           capture_output=True, env=env)
        if p.returncode == 0:
            top = Path(p.stdout.decode(errors="replace").strip()).resolve()
            require(not Path(path).resolve().is_relative_to(top), "Session ledger must be outside repository")


def _main_init(path: Path) -> tuple[Session, JSONObject]:
    require(not path.exists(), "Session already exists; preserve its history")
    _ensure_outside_git(path)
    return {"version": 2, "tasks": {}, "events": []}, {"session": str(path), "version": 2}


def _read_session(state_path: StrPath) -> tuple[Path, Session]:
    path = Path(state_path).resolve()
    s = json.loads(path.read_bytes())
    require(type(s) is dict and type(s.get("version")) is int and s["version"] == 2,
            "Unsupported ledger version; preserve the original and review conversion before continuing")
    require(type(s.get("tasks")) is dict, "Invalid ledger tasks")
    return path, s


def _require_not_superseded(t: Task) -> None:
    require(not t.get("superseded_by"), "Contract superseded by task " + str(t.get("superseded_by")))


def _local_checks_pass(t: Task, snap: Snapshot) -> bool:
    current = gate(t, now=snap, task_id="TASK")
    local_failed = [name for name in current["failed"] if name in t["contract"]["checks"]]
    return not (current["missing"] or local_failed or current["blocked"] or current["inconclusive"])


def main(argv: Sequence[str] | None = None) -> int:
    p = parser()
    a = p.parse_args(argv)
    if a.state is None:
        env_state = os.environ.get("BARLINE_STATE", "").strip()
        if not env_state:
            p.error("the following arguments are required: --state (or set BARLINE_STATE)")
        a.state = Path(env_state)
    result: Any  # Each command prints its own JSON shape.
    if a.command == "observe":
        # Keep all traversal, JSON loading and Git work inside the bounded worker.
        sys.dont_write_bytecode = True
        from barline.hook import supervise
        result = supervise({"operation": "observe", "state": str(a.state), "task": a.task}, a.timeout)
        print(json.dumps(result, indent=2))
        return 2 if result.get("decision") == "block" else 0
    if a.command == "brief":
        try:
            print(brief(a.state, a.task, a.role), end="")
            return 0
        except (Denied, OSError, ValueError, KeyError, TypeError) as exc:
            print(json.dumps({"status": "BLOCKED", "reason": str(exc)}), file=sys.stderr)
            return 2
    try:
        if a.command == "tasks":
            path, s = _read_session(a.state)
            listing = []
            for tid, task in s["tasks"].items():
                require(isinstance(task, dict), f"Invalid task record: {tid}")
                c: Mapping[str, Any] = task.get("contract", {}) if isinstance(task.get("contract"), dict) else {}
                listing.append({
                    "task": tid,
                    "goal": c.get("goal"),
                    "repo": task.get("repo"),
                    "work_state": task.get("work_state"),
                    "mode": c.get("mode"),
                    "rigor": rigor(c),
                    "deliverable": deliverable(c),
                    "scope_outcome": task.get("scope_outcome"),
                    "failed_hypotheses": task.get("failed_hypotheses"),
                    "follows": task.get("follows"),
                    "superseded_by": task.get("superseded_by"),
                })
            print(json.dumps({"session": str(path), "tasks": listing}, indent=2))
            return 0
        if a.command in ("status", "gate"):
            # Read-only: never create dirs/locks, never mutate events or invalidate handoffs.
            _, s = _read_session(a.state)
            require(a.task in s["tasks"], f"Task does not exist: {a.task}")
            result = gate(s["tasks"][a.task], task_id=a.task)
            print(json.dumps(result, indent=2))
            if a.command == "gate":
                annotate("gate", result)
                return 0 if result["validation"] == "PASS" else 1
            return 0
        if a.command == "run":
            result = split_execute(a.state, a.task, a.check)
            print(json.dumps(result, indent=2))
            annotate("run", result)
            return 0 if result["status"] == "PASS" else 1
        # Compute Git snapshots outside the ledger lock (read-only so we never contend on .git/index.lock).
        pre_snap: Snapshot | None = None
        start_contract: Contract | None = None
        auto_init = False
        guard_ctx: contextlib.AbstractContextManager[Any] = contextlib.nullcontext()
        if a.command == "start":
            start_contract, auto_init = _load_start_contract(a)
            if auto_init and not Path(a.state).resolve().exists():
                _ensure_outside_git(a.state)
            pre_snap = snapshot(a.repo.resolve(), readonly=True)
        elif a.command in ("assess", "receipt", "resume"):
            _, s0 = _read_session(a.state)
            require(a.task in s0["tasks"], f"Task does not exist: {a.task}")
            if a.command != "assess" or a.outcome != "conflict":
                pre_snap = snapshot(s0["tasks"][a.task]["repo"], readonly=True)
        elif a.command in ("checkpoint", "diagnose"):
            path0, s0 = _read_session(a.state)
            require(a.task in s0["tasks"], f"Task does not exist: {a.task}")
            guard_ctx = run_guard(path0, s0["tasks"][a.task]["repo"])
        if a.command == "init":
            _ensure_outside_git(a.state)
        with guard_ctx, locked(a.state) as path:
            if a.command == "init":
                s, result = _main_init(path)
            else:
                if a.command == "start" and auto_init and not path.exists():
                    s, _ = _main_init(path)
                    s["events"].append({"event": "init", "time": time.time()})
                else:
                    s = json.loads(path.read_text())
                require(type(s) is dict and type(s.get("version")) is int and s["version"] == 2,
                        "Unsupported ledger version; preserve the original and review conversion before continuing")
                if a.command == "start":
                    require(valid_task_id(a.task), "Invalid task identifier")
                    require(a.task not in s["tasks"], "Task already exists")
                    repo = a.repo.resolve()
                    require(not path.is_relative_to(repo), "Session ledger must be outside repository")
                    c = cast("Contract", start_contract)  # Loaded above for every start.
                    preceding = None
                    if a.follows is not None:
                        require(a.follows in s["tasks"], "Preceding task does not exist")
                        preceding = s["tasks"][a.follows]
                        require(preceding["repo"] == str(repo), "Follow-up must use the preceding repository")
                        require(not preceding.get("superseded_by"), "Follow the current task, not a superseded task")
                        require(isinstance(c["owner_request"], str) and c["owner_request"].strip() and
                                c["owner_request"] != preceding["contract"]["owner_request"],
                                "Reference the actual follow-up authorization in owner_request")
                        require(preceding["contract"]["mode"] != "pr" or c["mode"] == "pr",
                                "Follow-up cannot downgrade PR obligations")
                        require(rank(c) >= rank(preceding["contract"]),
                                "Follow-up cannot lower rigor")
                        # An unknown stored deliverable is treated as an operation, the stricter one.
                        require(deliverable(preceding["contract"]) == "change" or deliverable(c) == "operation",
                                "Follow-up must keep the operation deliverable and its readback")
                        require(set(preceding["contract"]["required_external"]) <= set(c["required_external"]),
                                "Follow-up must retain required external obligations")
                    snap = pre_snap if pre_snap is not None else snapshot(repo)
                    s["tasks"][a.task] = {"repo": str(repo), "contract": c, "base": snap,
                        "work_state": "ACTIVE",
                        "scope_outcome": "unknown", "scope_fingerprint": None, "evidence": [], "external": [],
                        "hypotheses": [], "failed_hypotheses": 0, "parked": []}
                    if preceding is not None:
                        s["tasks"][a.task]["follows"] = a.follows
                        preceding["superseded_by"] = a.task
                    result = {"task": a.task, "head": snap["head"], "goal": c["goal"]}
                elif a.command == "diagnose":
                    require(a.task in s["tasks"], f"Task does not exist: {a.task}")
                    t = s["tasks"][a.task]
                    _require_not_superseded(t)
                    require(t["work_state"] == "PAUSED", "Checkpoint before diagnosis")
                    ev = a.new_evidence.strip()
                    require(ev and ev not in [d.strip() for d in t.get("diagnoses", [])], "New causal evidence required")
                    t.setdefault("diagnoses", []).append(ev)
                    t["failed_hypotheses"] = 0
                    t["spin_floor"] = len(t["evidence"])
                    result = {"new_evidence": ev, "history": t["hypotheses"],
                              "assurance": "Lead-recorded evidence, not automatically verified"}
                else:
                    require(a.task in s["tasks"], f"Task does not exist: {a.task}")
                    t = s["tasks"][a.task]
                    _require_not_superseded(t)
                    if a.command == "assess":
                        require(a.evidence.strip(), "Acceptance or conflict evidence required")
                        if a.outcome == "met":
                            admit(t)
                            admit_contract(t)
                            snap = pre_snap if pre_snap is not None else snapshot(t["repo"])
                            require(_local_checks_pass(t, snap),
                                    "Run and pass all contract checks on this exact tree before assessing scope as met")
                            t.update({"scope_outcome": a.outcome, "scope_evidence": a.evidence,
                                      "scope_fingerprint": snap["fingerprint"]})
                            result = gate(t, now=snap, task_id=a.task)
                        elif a.outcome == "conflict":
                            t.setdefault("contract_conflicts", []).append({"evidence": a.evidence, "time": time.time()})
                            result = gate(t, task_id=a.task)
                        else:
                            snap = pre_snap if pre_snap is not None else snapshot(t["repo"])
                            t.update({"scope_outcome": a.outcome, "scope_evidence": a.evidence,
                                      "scope_fingerprint": snap["fingerprint"]})
                            result = gate(t, now=snap, task_id=a.task)
                    elif a.command == "hypothesis":
                        desc = a.description.strip()
                        require(desc, "Hypothesis description required")
                        require(desc not in [h["description"].strip() for h in t["hypotheses"]],
                                "Hypothesis already recorded")
                        t["hypotheses"].append({"description": desc, "result": a.result})
                        if a.result == "failed":
                            t["failed_hypotheses"] += 1
                        result = {"failed_hypotheses": t["failed_hypotheses"]}
                    elif a.command == "park":
                        require(a.next.strip(), "Parked note required")
                        t["parked"].append(a.next)
                        result = {"parked": a.next}
                    elif a.command == "checkpoint":
                        result = checkpoint(s, t, a.output, a.next)
                    elif a.command == "durable":
                        require("checkpoint" in t, "Task has no checkpoint")
                        require(a.location.strip(), "Persistent storage location receipt required")
                        cp = t["checkpoint"]
                        require(file_sha256(cp["path"]) == cp["sha256"], "Archive changed")
                        cp.update({"durability": "operator-confirmed", "location": a.location})
                        result = cp
                    elif a.command == "resume":
                        require(t["work_state"] == "PAUSED", "Only paused work can resume")
                        require("checkpoint" in t and archive_verified(t),
                                "Verified checkpoint archive is missing or changed; recover it before resuming")
                        snap = pre_snap if pre_snap is not None else snapshot(t["repo"], readonly=True)
                        saved_fp = t["checkpoint_snapshot"]["fingerprint"]
                        require(a.expect == saved_fp and matches_saved_fingerprint(t["repo"], saved_fp, now=snap, readonly=True),
                                "Checkpoint tree differs; reconcile before resume")
                        require(t["checkpoint"]["durability"] == "operator-confirmed", "Persistent checkpoint receipt required")
                        require(t["failed_hypotheses"] < 2, "Diagnosis with new causal evidence required; history preserved")
                        t["work_state"] = "ACTIVE"
                        result = {"work_state": "ACTIVE", "next": t["next"]}
                    elif a.command == "receipt":
                        snap = pre_snap if pre_snap is not None else snapshot(t["repo"])
                        require(a.kind in t["contract"]["required_external"], "Receipt is outside required external checks")
                        require(a.head == snap["head"], "External receipt must match candidate HEAD")
                        if a.verified_by:
                            require(a.reference.startswith(("https://", "file://", "/")), "Verified evidence needs an actual URL or absolute artifact path")
                            require(a.verified_by.strip(), "Name the actual verification source")
                        t["external"].append({"kind": a.kind, "reference": a.reference, "head": a.head,
                                              "fingerprint": snap["fingerprint"], "verified_by": a.verified_by,
                                              "result": a.result, "assurance": "Lead-recorded external verification; CLI does not fetch or authenticate source"})
                        result = gate(t, now=snap, task_id=a.task)
            s["events"].append({"event": a.command, "time": time.time()})
            try:
                save(path, s)
            except OSError as exc:
                if a.command == "checkpoint":
                    raise CheckpointPublished(result["archive"], result["sha256"], exc) from exc
                raise
            print(json.dumps(result, indent=2))
            return 0
    except (Denied, OSError, ValueError, KeyError, TypeError, StopIteration, tarfile.TarError) as exc:
        error: JSONObject = {"status": "BLOCKED", "reason": str(exc)}
        faults = getattr(exc, "faults", None)
        if faults:
            error["faults"] = faults
        if isinstance(exc, CheckpointPublished):
            error.update(archive=exc.archive, sha256=exc.sha256, ledger_publication="unconfirmed")
        print(json.dumps(error), file=sys.stderr)
        return 2
