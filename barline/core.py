#!/usr/bin/env python3
"""Barline task harness. Python 3.10+, Git, POSIX. No services or dependencies."""
import argparse
import contextlib
import copy
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import signal
import shutil
import shlex
import stat
import subprocess
import sys
import tarfile
import tempfile
import time


class Denied(Exception):
    def __init__(self, message, faults=()):
        super().__init__(message)
        self.faults = list(faults)


RIGOR_ORDER = ("quick", "standard", "reviewed")
DELIVERABLES = ("change", "operation")


def rigor(c):
    # Defaults are read, never written, so stored contracts stay byte-identical.
    return c.get("rigor", "standard")


def deliverable(c):
    return c.get("deliverable", "change")


class CheckpointPublished(Denied):
    def __init__(self, archive, digest, error):
        self.archive, self.sha256 = str(archive), digest
        super().__init__(f"Checkpoint archive published at {archive}; recover it before retrying. "
                         f"Ledger publication not confirmed: {error}")


def hash_stream(stream):
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(block)
    return digest.hexdigest()


def file_sha256(path):
    with open(path, "rb") as stream:
        return hash_stream(stream)


def require(condition, message):
    if not condition:
        raise Denied(message)


GIT_ENV_ALLOW = frozenset({"GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"})
GIT_SAFE_CFG = (
    "-c", "core.fsmonitor=false",
    "-c", "core.untrackedCache=false",
    "-c", "core.trustctime=true",
    "-c", "core.checkStat=default",
    "-c", "core.filemode=true",
    "-c", "core.symlinks=true",
    "-c", "core.ignoreStat=false",
)
GIT_DIFF_FLAGS = ("--no-ext-diff", "--no-textconv", "--no-color", "--src-prefix=a/", "--dst-prefix=b/")


def git(repo, *args, readonly=False, ok=(0,)):
    # Strip repo-location, config-injection and external-diff env overrides;
    # observation must also skip Git's optional index refresh and locks.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in GIT_ENV_ALLOW}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    if readonly:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    p = subprocess.run(["git", "-C", str(repo), *GIT_SAFE_CFG, *args], capture_output=True, env=env)
    require(p.returncode in ok, p.stderr.decode(errors="replace").strip() or "Git failed")
    return p.stdout


def _snapshot_tree(repo, read_git, head, branch, names):
    h = hashlib.sha256((head + "\0" + branch).encode())
    for raw in names:
        path = repo / os.fsdecode(raw)
        h.update(len(raw).to_bytes(8, "big") + raw)
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            digest, mode = hashlib.sha256(b"").digest(), "deleted"
        else:
            if stat.S_ISLNK(st.st_mode):
                digest, mode = hashlib.sha256(os.fsencode(os.readlink(path))).digest(), "link"
            elif stat.S_ISREG(st.st_mode):
                digest, mode = bytes.fromhex(file_sha256(path)), str(st.st_mode & 0o777)
            else:
                raise Denied("Submodules/special files need a repository-specific checkpoint adapter")
        h.update(mode.encode() + b"\0" + digest)
    return h


def snapshot_v1(repo, readonly=False, legacy_diff=False):
    """Legacy unprefixed fingerprint for restoring pre-v0.5 checkpoint archives."""
    repo = Path(repo).resolve()
    def read_git(*args, ok=(0,)):
        return git(repo, *args, readonly=readonly, ok=ok)
    require(read_git("rev-parse", "--show-toplevel").decode().strip() == str(repo),
            "Use the repository root")
    head = read_git("rev-parse", "HEAD").decode().strip()
    branch = read_git("rev-parse", "--abbrev-ref", "HEAD").decode().strip()
    names = sorted(set(read_git("ls-files", "-z", "--cached", "--others",
                                "--exclude-standard").split(b"\0")) - {b""})
    h = _snapshot_tree(repo, read_git, head, branch, names)
    status = read_git("status", "--porcelain=v1", "--untracked-files=all").decode(errors="replace")
    diff_args = ("diff", "--cached", "--binary", "HEAD") if legacy_diff else (
        "diff", "--cached", "--binary", *GIT_DIFF_FLAGS, "HEAD")
    h.update(read_git(*diff_args))
    return {"head": head, "branch": branch, "fingerprint": h.hexdigest(), "dirty": bool(status),
            "status": status, "files": [os.fsdecode(x) for x in names]}


def matches_saved_fingerprint(repo, saved_fp, now=None, readonly=True):
    """Compare repo against a saved checkpoint fingerprint, supporting legacy unprefixed v1."""
    if not isinstance(saved_fp, str) or not saved_fp:
        return False
    if saved_fp.startswith("v2:"):
        current = now if now is not None else snapshot(repo, readonly=readonly)
        return current["fingerprint"] == saved_fp
    if snapshot_v1(repo, readonly=readonly)["fingerprint"] == saved_fp:
        return True
    return snapshot_v1(repo, readonly=readonly, legacy_diff=True)["fingerprint"] == saved_fp


def snapshot(repo, readonly=False):
    repo = Path(repo).resolve()
    def read_git(*args, ok=(0,)):
        return git(repo, *args, readonly=readonly, ok=ok)
    require(read_git("rev-parse", "--show-toplevel").decode().strip() == str(repo),
            "Use the repository root")
    head = read_git("rev-parse", "-q", "--verify", "HEAD", ok=(0, 1)).decode().strip() or "unborn"
    branch = read_git("symbolic-ref", "-q", "--short", "HEAD", ok=(0, 1)).decode().strip() or "HEAD"
    names = sorted(set(read_git("ls-files", "-z", "--cached", "--others",
                                "--exclude-standard").split(b"\0")) - {b""})
    h = _snapshot_tree(repo, read_git, head, branch, names)
    stage = read_git("ls-files", "-z", "--stage")
    h.update(len(stage).to_bytes(8, "big") + stage)
    # Include staged diff without HEAD so unborn repos work; porcelain diff omits intent-to-add
    # entries while stage includes them, distinguishing intent-to-add from staged empty blobs.
    h.update(read_git("diff", "--cached", "--binary", *GIT_DIFF_FLAGS))
    status = read_git("status", "--porcelain=v1", "--untracked-files=all").decode(errors="replace")
    return {"head": head, "branch": branch, "fingerprint": "v2:" + h.hexdigest(), "dirty": bool(status),
            "status": status, "files": [os.fsdecode(x) for x in names]}


def save(path, value):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".barline-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(value, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def logs_dir(state_path):
    state_path = Path(state_path)
    if state_path.suffix == ".json":
        return state_path.parent / (state_path.stem + "-logs")
    return state_path.parent / (state_path.name + ".logs")


def run_lock_path(state_path, repo):
    state_path = Path(state_path).resolve()
    digest = hashlib.sha256(str(Path(repo).resolve()).encode()).hexdigest()[:12]
    return state_path.parent / f".{state_path.name}.run-{digest}.lock"


@contextlib.contextmanager
def _flock(lockfile, mode, bound_ms, message, create=True):
    with open(lockfile, "a" if create else "rb") as handle:
        deadline = time.monotonic() + (bound_ms / 1000.0)
        pause = 0.002
        while True:
            try:
                fcntl.flock(handle, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Denied(message)
                time.sleep(min(pause * random.uniform(0.5, 1.5), max(0.0, deadline - time.monotonic())))
                pause = min(pause * 2, 0.02)
        yield handle


@contextlib.contextmanager
def locked(path, bound_ms=10000):
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _flock(str(path) + ".lock", fcntl.LOCK_EX, bound_ms,
                "Lead ledger is busy; retry after the current atomic action", create=True):
        yield path


@contextlib.contextmanager
def run_guard(state_path, repo):
    lockfile = run_lock_path(state_path, repo)
    lockfile.parent.mkdir(parents=True, exist_ok=True)
    with _flock(lockfile, fcntl.LOCK_EX, 0,
                "A check is already running on this checkout (or its orphan is still alive)",
                create=True) as handle:
        yield handle


def semantic_task_bytes(raw, task):
    data = json.loads(raw)
    require(type(data) is dict and type(data.get("tasks")) is dict and task in data["tasks"],
            "Exact enrolled task is missing")
    return json.dumps(data["tasks"][task], sort_keys=True).encode()


def admit(task):
    require(not task.get("superseded_by") and not task.get("contract_conflicts"),
            "Contract is conflicted or superseded; start a linked follow-up task")
    require(task["work_state"] == "ACTIVE", "Task is paused; inspect checkpoint before resuming")
    require(task["failed_hypotheses"] < 2, "Two failed repair hypotheses; diagnosis checkpoint required")


def valid_task_id(task_id):
    return (isinstance(task_id, str) and bool(task_id.strip()) and task_id == task_id.strip() and
            not task_id.startswith("-") and "/" not in task_id and "\\" not in task_id and
            ".." not in task_id and all(ord(ch) >= 32 for ch in task_id))


def contract(c):
    # Collect every fault so one refusal names all of them instead of looping fix-retry.
    if not isinstance(c, dict):
        raise Denied("Contract must be a JSON object", ["Contract must be a JSON object"])
    faults = []
    def need(condition, message):
        if not condition:
            faults.append(message)
        return bool(condition)
    for field in ("goal", "owner_request", "mode", "checks", "required_external",
                  "must_happen", "must_never", "non_goals", "policy_sources"):
        need(field in c, f"Contract missing {field}")
    if "goal" in c:
        need(isinstance(c["goal"], str) and bool(c["goal"].strip()), "Goal must be non-empty text")
    if "owner_request" in c:
        need(isinstance(c["owner_request"], str) and bool(c["owner_request"].strip()),
             "Owner request must be non-empty text")
    if "policy_sources" in c:
        ps = c["policy_sources"]
        need(isinstance(ps, list) and bool(ps) and all(isinstance(x, str) and bool(x.strip()) for x in ps),
             "Policy sources must be a non-empty list of non-empty strings")
    for list_field in ("must_happen", "must_never", "non_goals"):
        if list_field in c:
            val = c[list_field]
            need(isinstance(val, list) and all(isinstance(x, str) for x in val),
                 f"{list_field} must be a list of strings")
    if "mode" in c:
        need(c["mode"] in ("local", "pr"), "Mode must be local or pr")
    if "rigor" in c:
        need(c["rigor"] in RIGOR_ORDER, "Rigor must be quick, standard or reviewed")
    if "deliverable" in c:
        need(c["deliverable"] in DELIVERABLES, "Deliverable must be change or operation")
    checks = c.get("checks")
    if "checks" in c and need(isinstance(checks, dict) and checks, "At least one real check required"):
        for name, check in checks.items():
            need(name.replace("-", "").replace("_", "").isalnum(), "Unsafe check name")
            if not need(isinstance(check, dict), f"Check {name} must be an object"):
                continue
            need(isinstance(check.get("argv"), list) and check["argv"] and
                 all(isinstance(a, str) for a in check["argv"]), "Check needs argv, no shell string")
            timeout = check.get("timeout_seconds")
            need(type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0,
                 "Check timeout must be a positive finite number")
            need(type(check.get("expected_exit", 0)) is int, "Expected exit must be integer")
            if "repeat" in check:
                need(type(check["repeat"]) is int and 1 <= check["repeat"] <= 100,
                     f"Check {name}: repeat must be an integer from 1 to 100")
            # Refused rather than ignored, so no contract can believe this proof ran.
            need("fail_first" not in check, f"Check {name}: fail_first is not supported by this version")
    external = c.get("required_external")
    if "required_external" in c and need(
            isinstance(external, list) and all(isinstance(k, str) and bool(k.strip()) for k in external),
            "External requirements must be a list of names"):
        if c.get("mode") == "pr":
            need({"repo-ci", "final-adversarial-review"} <= set(external),
                 "PR mode requires repository CI and final adversarial review")
        if c.get("rigor") == "reviewed":
            # In PR mode the required final adversarial review is that independent review.
            need("independent-review" in external or
                 c.get("mode") == "pr" and "final-adversarial-review" in external,
                 "Reviewed rigor requires independent-review in required_external")
        if c.get("deliverable") == "operation":
            need("operation-readback" in external,
                 "Operation deliverable requires operation-readback in required_external")
    if faults:
        raise Denied("; ".join(faults), faults)
    return c


def contract_faults(c):
    """Faults of a stored contract; one frozen by an older release may break rules it never knew."""
    try:
        contract(c)
    except Denied as exc:
        return exc.faults or [str(exc)]
    return []


def legacy_shape(c):
    """Validate a stored contract without this version's new rules, which gate reports as a hold."""
    require(isinstance(c, dict), "Invalid task contract")
    shape = {k: v for k, v in c.items() if k not in ("rigor", "deliverable")}
    if isinstance(c.get("checks"), dict):
        shape["checks"] = {name: {k: v for k, v in check.items() if k not in ("repeat", "fail_first")}
                           if isinstance(check, dict) else check for name, check in c["checks"].items()}
    contract(shape)


def admit_contract(t):
    faults = contract_faults(t["contract"])
    if faults:
        raise Denied("Stored contract is invalid for this version; continue in a linked task using "
                     "start --follows with a valid contract: " + "; ".join(faults), faults)


def rank(c):
    # An unknown stored rigor ranks highest, so a follow-up cannot use it to lower the bar.
    return RIGOR_ORDER.index(rigor(c)) if rigor(c) in RIGOR_ORDER else len(RIGOR_ORDER) - 1


def proof_complete(check, e):
    """A PASS for a check with repeat must carry every configured run; an older release recorded one."""
    if e["status"] != "PASS" or "repeat" not in check:
        return True
    expected = check.get("expected_exit", 0)
    runs = e.get("runs")
    return (e.get("expected_exit", 0) == expected and isinstance(runs, list) and
            len(runs) == check["repeat"] and
            all(isinstance(r, dict) and type(r.get("exit_code")) is int and r["exit_code"] == expected
                for r in runs))


def failures_on(t, name, fingerprint):
    # Failures before the latest diagnosis stay in history but no longer count toward spin.
    # A failing check that also mutated the tree still counts toward spin on its starting tree.
    return sum(1 for e in t["evidence"][t.get("spin_floor", 0):]
               if e["check"] == name and e["fingerprint"] == fingerprint and
               (e["status"] == "FAIL" or e.get("exit_failed")))


def unpushed(repo, now):
    """Why HEAD is not on its upstream branch, or None. Reads local refs only, never the network,
    so a push made without updating the remote-tracking ref still looks unpushed."""
    if now["head"] == "unborn":
        return "Branch has no commits to push"
    if now["branch"] == "HEAD":
        return "HEAD is detached; PR work needs a branch pushed to its upstream"
    upstream = git(repo, "rev-parse", "-q", "--verify", "@{upstream}^{commit}",
                   readonly=True, ok=(0, 1)).decode().strip()
    if not upstream:
        return f"Branch {now['branch']} has no upstream branch"
    ahead = int(git(repo, "rev-list", "--count", upstream + "..HEAD", readonly=True).decode())
    return f"HEAD is {ahead} commit{'s' if ahead != 1 else ''} ahead of its upstream branch" if ahead else None


def _command_value(text, prop=False):
    text = str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return text.replace(":", "%3A").replace(",", "%2C") if prop else text


def annotate(command, result):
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


def ph(name):
    """A placeholder argument the agent fills in, such as PATH or RESULT."""
    return {"ph": name}


def cli(*parts):
    """A Barline command as literal arguments plus marked placeholders, so no value is re-parsed."""
    argv = [p["ph"] if isinstance(p, dict) else str(p) for p in parts]
    fill = [i for i, p in enumerate(parts) if isinstance(p, dict)]
    return {"cli": " ".join(a if i in fill else shlex.quote(a) for i, a in enumerate(argv)),
            "argv": argv, "fill": fill}


def do(action, text):
    """An action outside Barline, named by a stable key so hosts and tests can recognize it."""
    return {"do": action, "text": text}


def render(steps):
    """Prose for the structured steps: alternatives joined by "or", each an ordered sequence."""
    def sequence(seq):
        out = ""
        for i, step in enumerate(seq):
            if i:
                out += "; then " if "clear" in seq[i - 1] else ", then "
            out += step.get("cli") or step.get("text") or f"First clear {step['clear']}"
        return out
    return ", or ".join(sequence(seq) for seq in steps)


def archive_verified(t):
    cp = t.get("checkpoint", {})
    try:
        return bool(cp.get("sha256")) and file_sha256(cp["path"]) == cp["sha256"]
    except (OSError, KeyError, TypeError):
        return False


def holds_for(t, task_id, now, latest, missing, external, invalid=(), push=None):
    """Typed view of every blocker. Fixed holds clear only when the fact changes; soft holds
    clear only through the existing owner paths (start --follows, checkpoint plus diagnose).
    Each hold's steps are alternatives, each an ordered list; next is their prose."""
    def hold(code, kind, message, *steps):
        return {"code": code, "kind": kind, "message": message, "steps": [list(seq) for seq in steps]}
    def run(name):
        return cli("run", "--task", task_id, "--check", name)
    reread = do("reread-gate", "Read the gate again and follow its new steps")
    def reopen(fingerprint):
        # The docs require the archive and latest ledger saved before durable, and the finalized ledger after.
        return [do("preserve-archive", "Save the checkpoint archive and the latest session ledger "
                   "to authorized durable storage"),
                cli("durable", "--task", task_id, "--location", ph("RECEIPT")),
                cli("resume", "--task", task_id, "--expect", fingerprint),
                do("persist-ledger", "Save the finalized session ledger to the same storage")]
    checkpoint = cli("checkpoint", "--task", task_id, "--output", ph("PATH"), "--next", ph("NOTE"))
    diagnose = cli("diagnose", "--task", task_id, "--new-evidence", ph("NEW"))
    # Diagnosis needs a paused task, so recovery from an active task ends by resuming the tree it checkpointed.
    recover = [checkpoint, diagnose, *reopen(now["fingerprint"])]
    spin_first = {}
    def spin(name, first=()):
        h = hold("spin", "soft", f"Check {name} failed twice on this exact tree",
                 [*first, do("change-tree", "Change the tree"), run(name)], [*first, *recover])
        spin_first[id(h)] = list(first)
        return h
    def receipt(kind, head):
        return cli("receipt", "--task", task_id, "--kind", kind, "--reference", ph("URL"), "--head", head,
                   "--result", ph("RESULT"), "--verified-by", ph("SOURCE"))
    def successor(why):
        return [do("owner-authorization", f"Write NEW.json {why}, citing the owner's authorization in owner_request"),
                cli("start", "--task", ph("NEW"), "--follows", task_id, "--repo", ph("REPO"),
                    "--contract", ph("NEW.json"))]
    cleanup = {"BLOCKED": do("clean-up-process", "Verify and clean up its owned process"),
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
        new_ci = [do("commit-or-clean", "Commit or clean the tree"),
                  do("consult-source", "Run CI on the new HEAD and read its result"), receipt(kind, ph("HEAD"))]
        if (ci_needs_clean and receipt_now and receipt_now["result"] == "PASS" and receipt_now.get("verified_by")):
            holds.append(hold("dirty-for-ci", "fixed", "Repository CI evidence needs a clean tree", new_ci))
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
    if t["scope_outcome"] != "met" or t["scope_fingerprint"] != now["fingerprint"]:
        holds.append(hold("scope-unassessed", "fixed", "Lead must assess the frozen acceptance bar on this exact tree",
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
    check_prereq = next((h["code"] for h in holds if h["code"].startswith("check-") or h["code"] == "spin"), None)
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
                h["steps"] = [[{"clear": admission}, reread]] if (tree_changes or check_prereq) else [
                    [{"clear": admission}, *seq] for seq in h["steps"]]
            elif check_prereq:
                # assess --outcome met requires all contract checks to pass on the current tree first.
                h["steps"] = [[{"clear": check_prereq}, reread]]
    for h in holds:
        h["next"] = render(h["steps"])
    return holds


def gate(t, now=None, task_id="TASK"):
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
    status = ("FAIL" if failed else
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


@contextlib.contextmanager
def observation_task(state, task, repo=None):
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
            ("superseded_by" not in t or isinstance(t["superseded_by"], str) and bool(t["superseded_by"])),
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


def task_identity(state, task, repo):
    """No-write turn validation; no Git, source traversal or acceptance claim."""
    with observation_task(state, task, repo) as (path, raw, t, target, repos):
        return {"task": task, "repo": str(target), "state": str(path), "repos": repos}


def observe(state, task, repo=None):
    """No-write observation. Call in a deadline-supervised process for hook use."""
    with observation_task(state, task, repo) as (path, raw, t, target, repos):
        before = snapshot(target, readonly=True)
        result = gate(t, now=before, task_id=task)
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


def group_alive(group):
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def kill_group(group):
    try:
        os.killpg(group, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


_SPAWN_GUARD = {"active": False, "pending": False}


def _handle_term(signum, frame):
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.SIG_IGN)
    if _SPAWN_GUARD["active"]:
        _SPAWN_GUARD["pending"] = True
        return
    raise KeyboardInterrupt


def launch(argv, cwd, out, timeout, e, s, state_path, persist=None, fence_fd=None):
    """Run one owned process group; returns (exit code, interruption detail)."""
    deadline = time.monotonic() + timeout
    _SPAWN_GUARD["active"] = True
    _SPAWN_GUARD["pending"] = False
    try:
        p = subprocess.Popen(
            argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
            start_new_session=True, pass_fds=(fence_fd,) if fence_fd is not None else (),
        )
    finally:
        _SPAWN_GUARD["active"] = False
    try:
        if _SPAWN_GUARD["pending"]:
            _SPAWN_GUARD["pending"] = False
            raise KeyboardInterrupt
        e["process_group"] = p.pid
        if persist is not None:
            persist()
        else:
            save(state_path, s)
        rc = p.wait(timeout=max(0, deadline - time.monotonic()))
        if time.monotonic() > deadline:
            # Seen only after the deadline, so the run cannot be shown to have finished within it.
            raise subprocess.TimeoutExpired(argv, timeout)
        # The run is not over while processes it started in its group are still working.
        while group_alive(p.pid):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                kill_group(p.pid)
                return None, "Processes started by the check were still running at the timeout; owned process group terminated"
            time.sleep(min(0.05, remaining))
        if time.monotonic() > deadline:
            # The group may have ended during the last sleep, after the deadline had already passed.
            raise subprocess.TimeoutExpired(argv, timeout)
        return rc, ""
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        kill_group(p.pid)
        p.wait()
        return None, "Timed out or interrupted; owned process group terminated"
    except BaseException:
        kill_group(p.pid)
        p.wait()
        raise


def execute(s, t, name, state_path, task_id="TASK"):
    admit(t)
    admit_contract(t)
    require(name in t["contract"]["checks"], "Command is outside frozen contract")
    c = t["contract"]["checks"][name]
    timeout = c["timeout_seconds"]
    expected = c.get("expected_exit", 0)
    before = snapshot(t["repo"])
    # Counted per tree, not consecutively, so returning to an earlier tree cannot reset it.
    require(failures_on(t, name, before["fingerprint"]) < 2,
            f"Spin: check {name} already failed twice on this exact tree. Change the tree before rerunning, "
            f"or checkpoint --task {task_id} and diagnose with new causal evidence")
    rid = f"check-{len(s['events'])}"
    logs = logs_dir(state_path)
    logs.mkdir(exist_ok=True)
    log = logs / (rid + ".log")
    e = {"attempt_id": rid, "check": name, "status": "BLOCKED", "exit_code": None, "argv": c["argv"],
         "expected_exit": expected, "fingerprint": before["fingerprint"],
         "head": before["head"], "log": str(log),
         "detail": "Check started without a recorded completion; verify owned process before rerunning",
         "environment": {"python": sys.version.split()[0], "platform": sys.platform}, "time": time.time()}
    repeat = c.get("repeat", 1)
    runs = [] if "repeat" in c else None
    if runs is not None:
        e["runs"] = runs
    t["evidence"].append(e)
    s["events"].append({"event": "check-start", "id": rid, "check": name})
    # Persist uncertainty before launch so a killed lead cannot expose an older PASS.
    save(state_path, s)
    rc, status, detail = None, "BLOCKED", ""
    try:
        with log.open("wb") as out:
            for index in range(repeat):
                if runs is not None:
                    out.write(f"== run {index + 1} of {repeat} ==\n".encode())
                    out.flush()
                    # Saved with the process group, so a killed lead still leaves this run on record.
                    run_record = {"phase": "repeat", "exit_code": None,
                                  "detail": "Run started without a recorded completion"}
                    runs.append(run_record)
                rc, detail = launch(c["argv"], t["repo"], out, timeout, e, s, state_path)
                if runs is not None:
                    run_record["exit_code"] = rc
                    if detail:
                        run_record["detail"] = detail
                    else:
                        del run_record["detail"]
                if detail or rc != expected:
                    break
                # Each later run must see the same source; a change once seen stays final even if undone.
                if index < repeat - 1 and snapshot(t["repo"])["fingerprint"] != before["fingerprint"]:
                    status, detail = "INCONCLUSIVE", "A repeat run changed the source; rerun after inspecting changes"
                    break
            if not detail:
                status = "PASS" if rc == expected else "FAIL"
    except OSError as exc:
        detail = str(exc)
    except KeyboardInterrupt:
        detail = "Timed out or interrupted; owned process group terminated"
    finally:
        try:
            after = snapshot(t["repo"])
            if before["fingerprint"] != after["fingerprint"]:
                e["after_fingerprint"] = after["fingerprint"]
                if rc is not None and rc != expected:
                    e["exit_failed"] = True
                status, detail = "INCONCLUSIVE", "Check changed source; rerun after inspecting changes"
        except (Denied, OSError) as exc:
            if rc is not None and rc != expected:
                e["exit_failed"] = True
            status, detail = "INCONCLUSIVE", f"Source could not be read after the check: {exc}"
        e.update(status=status, exit_code=rc, detail=detail)
        s["events"].append({"event": "check-finish", "id": rid, "status": status})
        save(state_path, s)
    return e


def split_execute(state_path, task_id, name):
    """Run a check without holding the ledger lock across Git hashing or subprocess execution."""
    state_path = Path(state_path).resolve()
    s0 = json.loads(state_path.read_bytes())
    require(type(s0) is dict and type(s0.get("version")) is int and s0["version"] == 2,
            "Unsupported ledger version; preserve the original and review conversion before continuing")
    require(type(s0.get("tasks")) is dict and task_id in s0["tasks"], f"Task does not exist: {task_id}")
    t0 = s0["tasks"][task_id]
    admit(t0)
    admit_contract(t0)
    require(name in t0["contract"]["checks"], "Command is outside frozen contract")
    c = t0["contract"]["checks"][name]
    repo = t0["repo"]
    timeout = c["timeout_seconds"]
    expected = c.get("expected_exit", 0)
    repeat = c.get("repeat", 1)

    prev_term = signal.getsignal(signal.SIGTERM)
    prev_hup = signal.getsignal(signal.SIGHUP)
    signal.signal(signal.SIGTERM, _handle_term)
    signal.signal(signal.SIGHUP, _handle_term)
    try:
        with run_guard(state_path, repo) as fence:
            before = snapshot(repo)
            logs = logs_dir(state_path)
            logs.mkdir(exist_ok=True)
            with locked(state_path) as path:
                s = json.loads(path.read_bytes())
                require(type(s) is dict and type(s.get("version")) is int and s["version"] == 2,
                        "Unsupported ledger version; preserve the original and review conversion before continuing")
                t = s["tasks"][task_id]
                admit(t)
                admit_contract(t)
                require(failures_on(t, name, before["fingerprint"]) < 2,
                        f"Spin: check {name} already failed twice on this exact tree. Change the tree before rerunning, "
                        f"or checkpoint --task {task_id} and diagnose with new causal evidence")
                rid = f"check-{len(s['events'])}"
                log = logs / (rid + ".log")
                e = {"attempt_id": rid, "check": name, "status": "BLOCKED", "exit_code": None, "argv": c["argv"],
                     "expected_exit": expected, "fingerprint": before["fingerprint"],
                     "head": before["head"], "log": str(log),
                     "detail": "Check started without a recorded completion; verify owned process before rerunning",
                     "environment": {"python": sys.version.split()[0], "platform": sys.platform}, "time": time.time()}
                runs = [] if "repeat" in c else None
                if runs is not None:
                    e["runs"] = runs
                t["evidence"].append(e)
                s["events"].append({"event": "check-start", "id": rid, "check": name})
                save(path, s)

            def persist():
                with locked(state_path) as path:
                    fresh = json.loads(path.read_bytes())
                    rec = next(x for x in fresh["tasks"][task_id]["evidence"] if x.get("attempt_id") == rid)
                    rec.update(e)
                    save(path, fresh)

            rc, status, detail = None, "BLOCKED", ""
            try:
                with log.open("wb") as out:
                    for index in range(repeat):
                        if runs is not None:
                            out.write(f"== run {index + 1} of {repeat} ==\n".encode())
                            out.flush()
                            run_record = {"phase": "repeat", "exit_code": None,
                                          "detail": "Run started without a recorded completion"}
                            runs.append(run_record)
                        rc, detail = launch(c["argv"], repo, out, timeout, e, None, state_path,
                                            persist=persist, fence_fd=fence.fileno())
                        if runs is not None:
                            run_record["exit_code"] = rc
                            if detail:
                                run_record["detail"] = detail
                            else:
                                del run_record["detail"]
                        if detail or rc != expected:
                            break
                        if index < repeat - 1 and snapshot(repo)["fingerprint"] != before["fingerprint"]:
                            status, detail = "INCONCLUSIVE", "A repeat run changed the source; rerun after inspecting changes"
                            break
                    if not detail:
                        status = "PASS" if rc == expected else "FAIL"
            except Denied as exc:
                detail = str(exc)
            except OSError as exc:
                detail = str(exc)
            except KeyboardInterrupt:
                detail = "Timed out or interrupted; owned process group terminated"
            finally:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                signal.signal(signal.SIGHUP, signal.SIG_IGN)
                try:
                    after = snapshot(repo)
                    if before["fingerprint"] != after["fingerprint"]:
                        e["after_fingerprint"] = after["fingerprint"]
                        if rc is not None and rc != expected:
                            e["exit_failed"] = True
                        status, detail = "INCONCLUSIVE", "Check changed source; rerun after inspecting changes"
                except (Denied, OSError) as exc:
                    if rc is not None and rc != expected:
                        e["exit_failed"] = True
                    status, detail = "INCONCLUSIVE", f"Source could not be read after the check: {exc}"
                e.update(status=status, exit_code=rc, detail=detail)
                with locked(state_path, bound_ms=60000) as path:
                    fresh = json.loads(path.read_bytes())
                    rec = next(x for x in fresh["tasks"][task_id]["evidence"] if x.get("attempt_id") == rid)
                    rec.update(e)
                    fresh["events"].append({"event": "check-finish", "id": rid, "status": status})
                    fresh["events"].append({"event": "run", "time": time.time()})
                    save(path, fresh)
        return e
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGHUP, prev_hup)


def checkpoint_logs(s, stage):
    """Capture the embedded ledger's log closure, keeping physical aliases together."""
    references, physical, members = [], {}, set()
    finished = {e["id"] for e in s["events"] if e.get("event") == "check-finish"}
    for task_id, task in s["tasks"].items():
        for index, evidence in enumerate(task["evidence"]):
            source = Path(evidence["log"])
            ref = {"task": task_id, "evidence_index": index, "source": str(source)}
            try:
                require(stat.S_ISREG(source.stat().st_mode), f"Check log is not a regular file: {source}")
                with source.open("rb") as stream:
                    info = os.fstat(stream.fileno())
                    require(stat.S_ISREG(info.st_mode), f"Check log is not a regular file: {source}")
                    key = (info.st_dev, info.st_ino)
                    if key not in physical:
                        member = "logs/" + source.name
                        suffix = 1
                        while member in members:
                            member = f"logs/{suffix}-{source.name}"
                            suffix += 1
                        members.add(member)
                        captured = stage / member
                        captured.parent.mkdir(exist_ok=True)
                        with captured.open("wb") as destination:
                            shutil.copyfileobj(stream, destination)
                        physical[key] = {"member": member, "sha256": file_sha256(captured)}
                    ref.update(availability="available", **physical[key])
            except FileNotFoundError:
                attempt = evidence.get("attempt_id", source.stem)
                unfinished = (evidence.get("status") == "BLOCKED" and
                              evidence.get("exit_code") is None and attempt not in finished and
                              evidence.get("detail") ==
                              "Check started without a recorded completion; verify owned process before rerunning")
                require(unfinished, f"Completed check log missing for task {task_id}, "
                        f"evidence {index}: {source}; recover the log before checkpointing")
                ref.update(availability="unavailable", creation_history="unknown",
                           reason="Unfinished attempt log absent; it may never have opened or may have been deleted")
            references.append(ref)
    manifest = {"version": 1, "references": references}
    (stage / "log-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def checkpoint(s, t, output, note):
    require(isinstance(note, str) and bool(note.strip()), "Checkpoint next action required")
    output = Path(output).resolve()
    repo = Path(t["repo"]).resolve()
    repos = [Path(task["repo"]).resolve() for task in s["tasks"].values()]
    require(not any(output.is_relative_to(root) for root in repos),
            "Checkpoint must live outside every task repository")
    require(not output.exists(), "Checkpoint already exists; use a new path")
    current = snapshot(repo)
    require(current["head"] != "unborn", "Cannot checkpoint a repository with no commits")
    require(not git(repo, "ls-files", "-u"),
            "Cannot checkpoint a repository with unresolved merge conflicts; resolve or abort first")
    ita = [os.fsdecode(x) for x in git(repo, "diff-files", "-z", "--name-only", "--diff-filter=A").split(b"\0") if x]
    if ita:
        current["ita"] = sorted(ita)
    # Archive failure must not leak a PAUSED state into the caller's live session.
    staged = copy.deepcopy(s)
    task_id = next(key for key, value in s["tasks"].items() if value is t)
    target = staged["tasks"][task_id]
    target.update(work_state="PAUSED", checkpoint_snapshot=current, next=note,
                  checkpoint={"path": str(output), "durability": "unconfirmed"})
    output.parent.mkdir(parents=True, exist_ok=True)
    published, digest = False, None
    try:
        with tempfile.TemporaryDirectory() as td:
            stage = Path(td)
            manifest = checkpoint_logs(staged, stage)
            git(repo, "bundle", "create", str(stage / "history.bundle"), "--all", "HEAD")
            (stage / "state.json").write_text(json.dumps(staged, indent=2))
            (stage / "resume.md").write_text(
                f"# Resume {target['contract']['goal']}\n\nWork: PAUSED. Validation: {gate(target, now=current)['validation']}.\n"
                f"Head: {current['head']}\nFingerprint: {current['fingerprint']}\n"
                f"Failed hypotheses: {target['failed_hypotheses']}.\nNext: {note}\n\n"
                "Read state.json for the frozen contract, original request, evidence and session history.\n"
                "A local archive is not confirmed durable. Preserve it in an authorized persistent destination, "
                "then record its receipt using `durable`. Do not push merely to save state.\n"
                "Recover only an archive from a trusted source: it contains Git history and working files. "
                "Run the following shell block with the NEW destination as its first positional argument. "
                "If the archive moved, pass its current path as the second argument. "
                "Use the recovery helper from this Barline installation; update its tool path if the installation moved.\n\n"
                "```sh\n"
                ': "${1:?Pass a NEW recovery destination as argument 1}"\n'
                f"archive={shlex.quote(str(output))}\n"
                'if [ "$#" -ge 2 ]; then archive=$2; fi\n'
                f"{shlex.join([sys.executable, '-B', str(Path(__file__).resolve().with_name('recovery.py'))])} "
                f'"$archive" "$1" --task {shlex.quote(task_id)}\n```\n\n'
                "Recovery verifies the original fingerprint, preserves the archive bytes, and creates "
                "repo/, state.json and remapped logs in that new directory. Only the selected checkout "
                "is restored. Other task checkout paths remain historical; all available log paths are remapped. "
                "Unavailable unfinished logs remain absent with unknown creation history. "
                "Read the recovered frozen contract/history, confirm authorized persistent storage using durable, "
                "then compare with `resume --expect FINGERPRINT`. Prior notes supply no new authority.\n")
            (stage / "index.patch").write_bytes(git(repo, "diff", "--cached", "--binary", *GIT_DIFF_FLAGS, "HEAD"))
            fd, tmp = tempfile.mkstemp(dir=output.parent, prefix=".checkpoint-")
            os.close(fd)
            try:
                with tarfile.open(tmp, "w:gz") as tar:
                    for item in stage.iterdir():
                        tar.add(item, arcname=item.name)
                    for name in current["files"]:
                        p = repo / name
                        if p.exists() or p.is_symlink():
                            def regular_payload(info):
                                # Inode sharing is outside snapshot identity; store regular bytes.
                                if info.islnk():
                                    info.type, info.linkname, info.size = tarfile.REGTYPE, "", p.stat().st_size
                                return info
                            tar.add(p, arcname="worktree/" + name, recursive=False, filter=regular_payload)
                require(snapshot(repo)["fingerprint"] == current["fingerprint"], "Source changed while archiving; retry")
                with tarfile.open(tmp) as tar:
                    require("history.bundle" in tar.getnames() and "state.json" in tar.getnames(), "Incomplete archive")
                    digests = {}
                    for ref in manifest["references"]:
                        if ref["availability"] == "available":
                            member = ref["member"]
                            if member not in digests:
                                with tar.extractfile(member) as stream:
                                    digests[member] = hash_stream(stream)
                            require(digests[member] == ref["sha256"], "Archived log digest differs")
                os.replace(tmp, output)
                published = True
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        digest = file_sha256(output)
    except (Denied, OSError, ValueError, KeyError, TypeError, StopIteration, tarfile.TarError) as exc:
        if published:
            raise CheckpointPublished(output, digest, exc) from exc
        raise
    target["checkpoint"]["sha256"] = digest
    t.clear()
    t.update(target)
    return {"archive": str(output), "sha256": digest, "durability": "unconfirmed", "work_state": "PAUSED"}


SELECTORS = ("roles", "rigor", "deliverable", "mode")


def guidance_sections():
    """Packaged guidance: each file opens with selector lines, a blank line, then Markdown."""
    from importlib import resources
    folder = resources.files("barline").joinpath("guidance")
    for item in sorted(folder.iterdir(), key=lambda entry: entry.name):
        if not item.name.endswith(".md"):
            continue
        head, _, body = item.read_text(encoding="utf-8").partition("\n\n")
        tags = {}
        for line in head.splitlines():
            key, _, value = line.partition(":")
            tags[key.strip()] = {v.strip() for v in value.split(",") if v.strip()}
        require(set(tags) == set(SELECTORS) and all(tags.values()),
                f"Guidance {item.name} needs roles, rigor, deliverable and mode lines")
        yield item.name, tags, body.strip()


def brief(state, task, role):
    """Read-only: the guidance that matches one task's contract and one role."""
    with observation_task(state, task) as (path, raw, t, target, repos):
        c = t["contract"]
        wanted = {"roles": role, "rigor": rigor(c), "deliverable": deliverable(c), "mode": c["mode"]}
        sections = [body for name, tags, body in guidance_sections()
                    if all("any" in tags[k] or wanted[k] in tags[k] for k in SELECTORS)]
        require(semantic_task_bytes(path.read_bytes(), task) == semantic_task_bytes(raw, task),
                "Ledger changed while reading; retry")
    header = (f"# Barline brief: task {task}, role {role}\n\n"
              f"Rigor {wanted['rigor']}, deliverable {wanted['deliverable']}, mode {wanted['mode']}. "
              f"Goal: {c['goal']}\n")
    return "\n\n".join([header.rstrip()] + sections) + "\n"


def _parse_inline_checks(specs, timeout):
    require(type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0,
            "Check timeout must be a positive finite number")
    checks = {}
    for index, raw in enumerate(specs, 1):
        if re.match(r"^[A-Za-z0-9_-]+=", raw):
            name, cmd = raw.split("=", 1)
        else:
            name, cmd = ("check" if index == 1 else f"check-{index}"), raw
        require(name and name not in checks, f"Duplicate or empty check name: {name}")
        argv = shlex.split(cmd)
        require(argv, f"Check {name} command cannot be empty")
        checks[name] = {"argv": argv, "timeout_seconds": timeout}
    return checks


def _load_start_contract(a):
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


def parser():
    from barline import __version__
    shared_state = argparse.ArgumentParser(add_help=False)
    shared_state.add_argument("--state", default=argparse.SUPPRESS, type=Path,
                              help="One lead-owned session ledger OUTSIDE target repositories (or set BARLINE_STATE)")
    p = argparse.ArgumentParser(description=__doc__)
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
        if name == "run": x.add_argument("--check", required=True)
        if name == "assess":
            x.add_argument("--outcome", choices=("met", "not-met", "unknown", "conflict"), required=True)
            x.add_argument("--evidence", required=True)
        if name == "hypothesis":
            x.add_argument("--description", required=True)
            x.add_argument("--result", choices=("failed", "supported"), required=True)
        if name in ("park", "checkpoint"): x.add_argument("--next", required=True)
        if name == "checkpoint": x.add_argument("--output", required=True, type=Path)
        if name == "durable": x.add_argument("--location", required=True)
        if name == "resume": x.add_argument("--expect", required=True)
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


def _ensure_outside_git(path):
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


def _main_init(path):
    require(not path.exists(), "Session already exists; preserve its history")
    _ensure_outside_git(path)
    return {"version": 2, "tasks": {}, "events": []}, {"session": str(path), "version": 2}


def _read_session(state_path):
    path = Path(state_path).resolve()
    s = json.loads(path.read_bytes())
    require(type(s) is dict and type(s.get("version")) is int and s["version"] == 2,
            "Unsupported ledger version; preserve the original and review conversion before continuing")
    require(type(s.get("tasks")) is dict, "Invalid ledger tasks")
    return path, s


def _require_not_superseded(t):
    require(not t.get("superseded_by"), "Contract superseded by task " + str(t.get("superseded_by")))


def _local_checks_pass(t, snap):
    current = gate(t, now=snap, task_id="TASK")
    local_failed = [name for name in current["failed"] if name in t["contract"]["checks"]]
    return not (current["missing"] or local_failed or current["blocked"] or current["inconclusive"])


def main(argv=None):
    p = parser()
    a = p.parse_args(argv)
    if a.state is None:
        env_state = os.environ.get("BARLINE_STATE", "").strip()
        if not env_state:
            p.error("the following arguments are required: --state (or set BARLINE_STATE)")
        a.state = Path(env_state)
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
                c = task.get("contract", {}) if isinstance(task.get("contract"), dict) else {}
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
        pre_snap = None
        start_contract = None
        auto_init = False
        guard_ctx = contextlib.nullcontext()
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
                    c = start_contract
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
                            t.update(scope_outcome=a.outcome, scope_evidence=a.evidence,
                                     scope_fingerprint=snap["fingerprint"])
                            result = gate(t, now=snap, task_id=a.task)
                        elif a.outcome == "conflict":
                            t.setdefault("contract_conflicts", []).append({"evidence": a.evidence, "time": time.time()})
                            result = gate(t, task_id=a.task)
                        else:
                            snap = pre_snap if pre_snap is not None else snapshot(t["repo"])
                            t.update(scope_outcome=a.outcome, scope_evidence=a.evidence,
                                     scope_fingerprint=snap["fingerprint"])
                            result = gate(t, now=snap, task_id=a.task)
                    elif a.command == "hypothesis":
                        desc = a.description.strip()
                        require(desc, "Hypothesis description required")
                        require(desc not in [h["description"].strip() for h in t["hypotheses"]],
                                "Hypothesis already recorded")
                        t["hypotheses"].append({"description": desc, "result": a.result})
                        if a.result == "failed": t["failed_hypotheses"] += 1
                        result = {"failed_hypotheses": t["failed_hypotheses"]}
                    elif a.command == "park":
                        require(a.next.strip(), "Parked note required")
                        t["parked"].append(a.next)
                        result = {"parked": a.next}
                    elif a.command == "checkpoint": result = checkpoint(s, t, a.output, a.next)
                    elif a.command == "durable":
                        require("checkpoint" in t, "Task has no checkpoint")
                        require(a.location.strip(), "Persistent storage location receipt required")
                        cp = t["checkpoint"]
                        require(file_sha256(cp["path"]) == cp["sha256"], "Archive changed")
                        cp.update(durability="operator-confirmed", location=a.location)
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
        error = {"status": "BLOCKED", "reason": str(exc)}
        if getattr(exc, "faults", None):
            error["faults"] = exc.faults
        if isinstance(exc, CheckpointPublished):
            error.update(archive=exc.archive, sha256=exc.sha256, ledger_publication="unconfirmed")
        print(json.dumps(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
