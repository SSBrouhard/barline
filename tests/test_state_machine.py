"""Seeded random walks drive Barline's task state machine and compare it with a shadow model after every step.

Intent source: AGENT.md and docs/reference.md ("Rigor, holds and proof"). Each walk mixes valid and refused
commands (start, start --follows, run, assess, hypothesis, checkpoint, durable, diagnose, resume, receipt) with
Git edits, reverts, staging, commits and pushes. After every step:

- Unified gate: validation is PASS exactly when holds is empty, and gate exits 0 exactly then.
- Model: hold codes, validation, per-check lists, ledger records and every exit code, refusals included, match
  a model of the commands kept by this test; one model tree has one fingerprint, and one fingerprint one tree.
- No stale revival: a check PASS, a scope met or an external receipt counts only while it is the newest of its
  kind and on this exact tree, and a never-seen tree carries no earlier result.
- Read-only purity: status, gate, tasks, brief and observe leave every file under the walk's root unchanged,
  including the exact ledger and .git/index bytes, and create no lock file.

Midway through each walk, at its end and the first time it meets a rare hold, every alternative of every hold is
followed on a copy of the world with the Follower from tests/test_next_steps.py: Barline must accept each
suggested command, and the followed hold must change.

Walks are deterministic for a given seed and run in parallel worker processes. A failure names the seed and the
action trace; BARLINE_WALK_SEEDS=<seed> reruns one walk in process, where a debugger can follow it.
"""
from collections import Counter
import concurrent.futures
import contextlib
import copy
import io
import itertools
import json
import multiprocessing
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import traceback
import unittest

# Gates fail on purpose here; keep GitHub Actions annotations for real failures.
os.environ.pop("GITHUB_ACTIONS", None)

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
for entry in (str(ROOT), str(HERE)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import test_next_steps as next_steps

from barline import core

CLI = ROOT / "lean.py"
REFUSED = 2
RIGORS = ("quick", "standard", "reviewed")

# A check reads its behavior from a mode file outside the repository, so the walk decides each outcome
# without touching the tree. mutate leaves a lasting change in the checkout, as a code generator would.
CHECK = ('mode=$(cat "$1")\n'
         'case "$mode" in\n'
         '  pass) exit 0 ;;\n'
         '  fail) exit 1 ;;\n'
         "  mutate) printf 'x\\n' >> generated.txt; exit 0 ;;\n"
         "  mutatefail) printf 'x\\n' >> generated.txt; exit 1 ;;\n"
         '  hang) exec sleep 30 ;;\n'
         'esac\n'
         'exit 3\n')
STATUS_OF_MODE = {"pass": "PASS", "fail": "FAIL", "mutate": "INCONCLUSIVE", "mutatefail": "INCONCLUSIVE",
                  "hang": "BLOCKED"}
# Holds a walk meets rarely; each is followed the first time a walk meets it.
RARE_HOLDS = {"check-blocked", "check-inconclusive", "spin", "dirty-for-ci", "external-failed",
              "hypotheses-exhausted", "contract-conflict"}
# Copies are followed with one-off behaviors settled, as test_next_steps does with its transient file.
SETTLED_MODE = {"mutate": "pass", "mutatefail": "fail", "hang": "fail"}

GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
GIT_ENV.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", LC_ALL="C",
               GIT_AUTHOR_DATE="2026-01-01T00:00:00Z", GIT_COMMITTER_DATE="2026-01-01T00:00:00Z")

# Each walk: seed, mode, rigor, deliverable, checks as (name, repeat), steps, whether one hang may occur, and
# optional weight multipliers that steer a walk toward rarer states (conflicts, exhausted hypotheses).
PROFILES = [
    dict(seed=101, mode="local", rigor="quick", deliverable="change", checks=[("unit", None)], steps=40,
         hang=True, task="t1"),
    dict(seed=202, mode="local", rigor="standard", deliverable="change", checks=[("unit", None), ("lint", None)],
         steps=40, hang=False, task="t1", bias={"a_hypothesis": 3}),
    dict(seed=303, mode="pr", rigor="standard", deliverable="change", checks=[("unit", None)], steps=40,
         hang=False, task="t1"),
    dict(seed=404, mode="local", rigor="reviewed", deliverable="operation", checks=[("unit", None)], steps=40,
         hang=False, task="t1", bias={"a_declare_conflict": 8}),
    dict(seed=505, mode="pr", rigor="reviewed", deliverable="change", checks=[("unit", None), ("lint", 2)],
         steps=40, hang=True, task="t1"),
    dict(seed=606, mode="local", rigor="standard", deliverable="operation", checks=[("unit", 2)], steps=40,
         hang=False, task="t1", bias={"a_hypothesis": 4, "a_declare_conflict": 6}),
    dict(seed=707, mode="pr", rigor="quick", deliverable="operation", checks=[("unit", None)], steps=36,
         hang=False, task="t1", bias={"a_hypothesis": 4}),
    # Valid identifiers that break naive templates: braces in the task, a check named like a Git ref.
    dict(seed=808, mode="local", rigor="quick", deliverable="change", checks=[("HEAD", None), ("lint", None)],
         steps=36, hang=False, task="fix{stage}", bias={"a_hypothesis": 3, "a_declare_conflict": 6}),
]


def git(repo, *args):
    p = subprocess.run(["git", "-C", str(repo), *map(str, args)], env=GIT_ENV, capture_output=True)
    if p.returncode:
        raise AssertionError(f"git {' '.join(map(str, args))} failed: {p.stderr.decode(errors='replace')}")
    return p.stdout.decode()


def run_cli(state, *args):
    """Barline's own CLI entry point, in process: the same parsing, ledger writes and exit codes, minus startup."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = core.main(["--state", str(state), *map(str, args)])
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else REFUSED
    return code, out.getvalue(), err.getvalue()


def run_subprocess(state, *args):
    p = subprocess.run([sys.executable, "-B", str(CLI), "--state", str(state), *map(str, args)],
                       capture_output=True, text=True)
    return p.returncode, p.stdout, p.stderr


def worktree_files(repo):
    found = set()
    for dirpath, dirnames, filenames in os.walk(repo):
        if Path(dirpath) == repo:
            dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in filenames:
            found.add(str((Path(dirpath) / name).relative_to(repo)))
    return found


def realize(repo, target):
    """Put the checkout in exactly the model tree: HEAD, index and worktree."""
    if git(repo, "rev-parse", "HEAD").strip() != target.head:
        git(repo, "reset", "-q", "--soft", target.head)
    present = worktree_files(repo)
    for path in present | set(target.index):
        if path in target.index:
            (repo / path).write_text(target.index[path])
        else:
            (repo / path).unlink()
    git(repo, "add", "-A")
    for path in present | set(target.index) | set(target.files):
        if path in target.files:
            (repo / path).write_text(target.files[path])
        elif (repo / path).exists():
            (repo / path).unlink()


class Tree:
    """The checkout as the model believes it: HEAD and its files, the index and the worktree."""

    def __init__(self, head, committed, index, files):
        self.head, self.committed, self.index, self.files = head, dict(committed), dict(index), dict(files)

    def key(self):
        return (self.head, tuple(sorted(self.index.items())), tuple(sorted(self.files.items())))

    def dirty(self):
        return self.files != self.index or self.index != self.committed

    def copy(self):
        return Tree(self.head, self.committed, self.index, self.files)


class TaskModel:
    def __init__(self, tid, contract, follows=None):
        self.tid, self.c, self.follows = tid, contract, follows
        self.checks = list(contract["checks"])
        self.evidence = []      # {"check", "status", "key", "after", "exit_failed"}
        self.spin_floor = 0
        self.receipts = []      # {"kind", "head", "key", "result", "verified"}
        self.scope, self.scope_key = "unknown", None
        self.assessments = []   # accepted (outcome, key) in order
        self.hypotheses, self.failed_hyp = [], 0
        self.conflicts = 0
        self.superseded_by = None
        self.paused = False
        self.cp = None          # {"key", "path", "durable", "archive_ok", "backup"}
        self.diagnoses = []

    def failures_on(self, check, key):
        return sum(1 for e in self.evidence[self.spin_floor:]
                   if e["check"] == check and e["key"] == key and (e["status"] == "FAIL" or e["exit_failed"]))

    def admitted(self):
        return not (self.superseded_by or self.conflicts or self.paused or self.failed_hyp >= 2)


def contract_ok(c):
    """The contract rules as documented, written independently of barline.core.contract."""
    if not all(k in c for k in ("goal", "owner_request", "mode", "checks", "required_external", "must_happen",
                                "must_never", "non_goals", "policy_sources")):
        return False
    ext = set(c["required_external"])
    if c["mode"] == "pr" and not {"repo-ci", "final-adversarial-review"} <= ext:
        return False
    if c.get("rigor") == "reviewed" and not ("independent-review" in ext or
                                             (c["mode"] == "pr" and "final-adversarial-review" in ext)):
        return False
    if c.get("deliverable") == "operation" and "operation-readback" not in ext:
        return False
    return bool(c["checks"])


def follow_ok(old, new):
    """A linked follow-up may only keep or raise the preceding bar."""
    return (new.get("owner_request") != old["owner_request"] and
            (old["mode"] != "pr" or new.get("mode") == "pr") and
            RIGORS.index(new.get("rigor", "standard")) >= RIGORS.index(old.get("rigor", "standard")) and
            (old.get("deliverable", "change") == "change" or new.get("deliverable") == "operation") and
            set(old["required_external"]) <= set(new.get("required_external", [])))


class CloneFixture:
    """The interface test_next_steps.Follower drives, over a copy of a walk's world."""

    def __init__(self, root, task, restore, recover_archive):
        self.root, self.repo, self.state, self.task = root, root / "repo", root / "session.json", task
        self.restore, self.recover_archive = restore, recover_archive
        self.counter = itertools.count()

    def call(self, *args):
        code, out, err = run_cli(self.state, *args)
        return code, (out or err)

    def git(self, *args):
        return git(self.repo, *args)

    def behave(self, mode):
        for path in self.root.glob("mode-*"):
            path.write_text(mode + "\n")

    def ledger(self):
        return json.loads(self.state.read_text())

    def push(self):
        remote = self.root / "remote.git"
        if not remote.exists():
            subprocess.check_call(["git", "init", "-q", "--bare", str(remote)], env=GIT_ENV)
        if "origin" not in self.git("remote").split():
            self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "-u", "origin", "HEAD")

    def head(self):
        return self.git("rev-parse", "HEAD").strip()

    def unique(self, word):
        return f"{word}-{next(self.counter)}"


class World:
    """One temporary checkout and ledger, the shadow model of both, and the actions of one walk."""

    def __init__(self, test, root, profile, coverage):
        self.test, self.root, self.profile, self.coverage = test, root, profile, coverage
        self.rng = random.Random(profile["seed"])
        self.repo, self.state = root / "repo", root / "session.json"
        self.counter = itertools.count(1)
        self.trace, self.step_no = [], 0
        self.tasks, self.order, self.current = {}, [], None
        self.fp_of, self.key_of, self.trees = {}, {}, {}
        self.upstream = None
        self.hang_budget = 1 if profile["hang"] else 0
        self.followed, self.follow_budget = set(), 2
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "symbolic-ref", "HEAD", "refs/heads/main")
        git(self.repo, "config", "user.email", "walk@example.invalid")
        git(self.repo, "config", "user.name", "State machine walk")
        files = {"source.txt": "original\n", "notes.txt": "notes\n"}
        for path, text in files.items():
            (self.repo / path).write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "fixture")
        self.tree = Tree(git(self.repo, "rev-parse", "HEAD").strip(), files, files, files)
        self.contents = {path: [text] for path, text in files.items()}
        code, _out, err = run_cli(self.state, "init")
        self.ok(code == 0, f"init failed: {err}")

    # ----- helpers -----

    def ok(self, condition, message):
        if not condition:
            raise AssertionError(message)

    def eq(self, actual, expected, message):
        if actual != expected:
            raise AssertionError(f"{message}\n  live:  {actual!r}\n  model: {expected!r}")

    def n(self):
        return next(self.counter)

    def cli(self, *args):
        return run_cli(self.state, *args)

    def expect(self, what, refused, code, err):
        if refused:
            self.ok(code == REFUSED, f"{what}: model expected refusal, Barline exited {code}")
            self.coverage["refused:" + what.split()[0]] += 1
        else:
            self.ok(code != REFUSED, f"{what}: unexpected refusal: {err.strip()}")

    def key(self):
        return self.tree.key()

    def pick_task(self):
        if len(self.order) > 1 and self.rng.random() < 0.15:
            return self.rng.choice(self.order)
        return self.current

    def write_mode(self, check, mode):
        (self.root / f"mode-{check}").write_text(mode + "\n")

    def learn(self, key, fp):
        self.ok(isinstance(fp, str) and fp.startswith("v2:"), f"unexpected fingerprint {fp!r}")
        known = self.fp_of.setdefault(key, fp)
        self.ok(known == fp, f"one model tree has two fingerprints: {known} and {fp}")
        other = self.key_of.setdefault(fp, key)
        self.ok(other == key, f"fingerprint {fp} names two different model trees (an edit went unnoticed)")

    def disk(self):
        """Everything a read-only command could touch: every file's size and mtime, plus exact ledger and index."""
        entries = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames.sort()
            rel = os.path.relpath(dirpath, self.root)
            entries.append((rel, "dir"))
            for name in sorted(filenames):
                st = os.lstat(os.path.join(dirpath, name))
                entries.append((os.path.join(rel, name), st.st_size, st.st_mtime_ns))
        return entries, self.state.read_bytes(), (self.repo / ".git" / "index").read_bytes()

    def readonly(self, what, call):
        before = self.disk()
        result = call()
        after = self.disk()
        if before != after:
            changed = sorted(set(before[0]) ^ set(after[0]))
            raise AssertionError(f"read-only {what} changed the disk: ledger changed={before[1] != after[1]}, "
                                 f"index changed={before[2] != after[2]}, entries={changed[:8]}")
        self.coverage["readonly:" + what] += 1
        return result

    def contract(self, mode, rigor, deliverable, checks, owner=None):
        ext = []
        if mode == "pr":
            ext += ["repo-ci", "final-adversarial-review"]
        if rigor == "reviewed" and mode != "pr":
            ext.append("independent-review")
        if deliverable == "operation":
            ext.append("operation-readback")
        # Short enough to keep a hang cheap, long enough that a loaded machine still finishes a real run.
        timeout = 1.0 if self.profile["hang"] else 30
        spec = {}
        for name, repeat in checks:
            spec[name] = {"argv": ["/bin/sh", "-c", CHECK, "sh", str(self.root / f"mode-{name}")],
                          "timeout_seconds": timeout}
            if repeat:
                spec[name]["repeat"] = repeat
            if not (self.root / f"mode-{name}").exists():
                self.write_mode(name, "pass")
        return {"goal": "Keep the walk fixture healthy", "owner_request": owner or f"walk owner request {self.n()}",
                "mode": mode, "rigor": rigor, "deliverable": deliverable, "checks": spec,
                "required_external": ext, "must_happen": ["checks pass"], "must_never": ["bypass checks"],
                "non_goals": ["publish"], "policy_sources": ["tests/test_state_machine.py"]}

    def start(self, tid, c, follows=None):
        path = self.root / f"contract-{self.n()}.json"
        path.write_text(json.dumps(c))
        args = ["start", "--task", tid, "--repo", self.repo, "--contract", path]
        if follows:
            args += ["--follows", follows]
        return self.cli(*args)

    # ----- the shadow model's view of gate -----

    def expected(self, m):
        key, tree = self.key(), self.tree
        latest = {}
        for e in m.evidence:
            latest[e["check"]] = e
        usable = {n: e for n, e in latest.items()
                  if e["key"] == key or (e["status"] == "INCONCLUSIVE" and e["after"] == key)}

        def named(status):
            return sorted(n for n, e in usable.items() if e["status"] == status)
        missing = sorted(n for n in m.checks if n not in usable)
        codes = Counter()
        for name in m.checks:
            spun = m.failures_on(name, key) >= 2
            e = usable.get(name)
            if e is None:
                codes["spin" if spun else "check-missing"] += 1
            elif e["status"] == "FAIL":
                codes["spin" if spun else "check-failed"] += 1
            elif e["status"] != "PASS":
                codes["spin" if spun else "check-" + e["status"].lower()] += 1
        latest_r = {}
        for r in m.receipts:
            latest_r[r["kind"]] = r
        external, ext_failed = [], []
        for kind in m.c["required_external"]:
            r = latest_r.get(kind)
            now = r if r and r["head"] == tree.head and r["key"] == key else None
            if now and now["result"] == "FAIL":
                ext_failed.append(kind)
            verified_pass = bool(now and now["result"] == "PASS" and now["verified"])
            if verified_pass and not (kind == "repo-ci" and tree.dirty()):
                continue
            external.append(kind)
            if kind == "repo-ci" and tree.dirty() and verified_pass:
                codes["dirty-for-ci"] += 1
            elif now and now["result"] == "FAIL":
                codes["external-failed"] += 1
            else:
                codes["external-missing"] += 1
        push = m.c["mode"] == "pr" and self.upstream != tree.head
        if push:
            codes["unpushed"] += 1
        scope_ok = m.scope == "met" and m.scope_key == key
        if not scope_ok:
            codes["scope-unassessed"] += 1
        if m.conflicts:
            codes["contract-conflict"] += 1
        if m.superseded_by:
            codes["superseded"] += 1
        if m.paused:
            codes["paused"] += 1
        if m.failed_hyp >= 2:
            codes["hypotheses-exhausted"] += 1
        # A superseded or conflicted task can only move on through its successor.
        for final in ("superseded", "contract-conflict"):
            if codes[final]:
                codes = Counter({final: codes[final]})
                break
        failed = named("FAIL") + ext_failed
        contract_blocked = bool(m.conflicts or m.superseded_by)
        admission = m.paused or m.failed_hyp >= 2
        reasons = contract_blocked or admission or external or push or not scope_ok
        validation = ("FAIL" if failed else
                      "BLOCKED" if named("BLOCKED") or external or contract_blocked or admission else
                      "INCONCLUSIVE" if missing or reasons or named("INCONCLUSIVE") or codes else "PASS")
        return {"validation": validation, "codes": codes, "missing": missing, "failed": sorted(failed),
                "blocked": named("BLOCKED"), "inconclusive": named("INCONCLUSIVE"), "passing": named("PASS"),
                "external": sorted(external), "scope": m.scope}

    # ----- invariants -----

    def verify(self, fresh):
        targets = [self.current]
        others = [t for t in self.order if t != self.current]
        if others and self.step_no % 3 == 0:
            targets.append(others[self.step_no // 3 % len(others)])
        gates = {}
        for tid in targets:
            gates[tid] = self.verify_gate(tid, fresh)
        self.verify_ledger()
        self.verify_queries(gates[self.current])
        self.trees.setdefault(self.key(), self.tree.copy())
        return gates[self.current]

    def verify_gate(self, tid, fresh):
        m = self.tasks[tid]
        code, out, err = self.readonly("gate", lambda: self.cli("gate", "--task", tid))
        self.ok(code != REFUSED, f"gate {tid} refused: {err}")
        g = json.loads(out)
        codes = [h["code"] for h in g["holds"]]
        # Unified gate: PASS exactly when nothing holds, and the exit code says the same.
        self.ok((g["validation"] == "PASS") == (not g["holds"]),
                f"gate {tid}: validation {g['validation']} with holds {codes}")
        self.eq(code, 0 if g["validation"] == "PASS" else 1, f"gate {tid} exit code")
        self.coverage["validation:" + g["validation"]] += 1
        for c in codes:
            self.coverage["hold:" + c] += 1
        for h in g["holds"]:
            self.ok(h["steps"] and h["next"] == core.render(h["steps"]), f"gate {tid}: {h['code']} steps/next")
        self.learn(self.key(), g["fingerprint"])
        self.eq(g["head"], self.tree.head, f"gate {tid} head")
        exp = self.expected(m)
        self.eq(Counter(codes), exp["codes"], f"gate {tid} hold codes")
        self.eq(g["validation"], exp["validation"], f"gate {tid} validation")
        for field in ("missing", "failed", "blocked", "inconclusive", "passing"):
            self.eq(sorted(g[field]), exp[field], f"gate {tid} {field}")
        self.eq(g["scope"], exp["scope"], f"gate {tid} scope")
        self.verify_no_revival(m, g, fresh)
        return g

    def verify_no_revival(self, m, g, fresh):
        key = self.key()
        t = json.loads(self.state.read_text())["tasks"][m.tid]
        # Only the globally newest attempt of a check can count, and only on its own tree.
        for name in g["passing"]:
            newest = [e for e in t["evidence"] if e["check"] == name][-1]
            self.ok(newest["status"] == "PASS" and newest["fingerprint"] == g["fingerprint"],
                    f"{m.tid}: {name} counted as passing from an older or foreign attempt")
        for name in m.checks:
            attempts = [i for i, e in enumerate(m.evidence) if e["check"] == name]
            passes_here = [i for i in attempts if m.evidence[i]["status"] == "PASS" and m.evidence[i]["key"] == key]
            if passes_here and attempts[-1] > passes_here[-1]:
                self.ok(name not in g["passing"], f"{m.tid}: stale PASS of {name} revived on an earlier tree")
                self.coverage["stale-pass-not-revived"] += 1
        unassessed = any("Lead must assess" in r for r in g["reasons"])
        if (("met", key) in m.assessments and m.assessments[-1] != ("met", key)):
            self.ok(unassessed, f"{m.tid}: stale scope met revived on an earlier tree")
            self.coverage["stale-scope-not-revived"] += 1
        external = set()
        for reason in g["reasons"]:
            if reason.startswith("External requirements need independent verification: "):
                external = set(reason.split(": ", 1)[1].split(", "))
        for kind in m.c["required_external"]:
            history = [r for r in m.receipts if r["kind"] == kind]
            good = [i for i, r in enumerate(history) if r["result"] == "PASS" and r["verified"] and
                    r["key"] == key and r["head"] == self.tree.head]
            if good and good[-1] != len(history) - 1:
                self.ok(kind in external, f"{m.tid}: stale {kind} receipt revived on an earlier tree")
                self.coverage["stale-receipt-not-revived"] += 1
        if fresh:
            # Any change to the tree invalidates every earlier result.
            self.ok(not g["passing"] and unassessed and set(m.c["required_external"]) <= external,
                    f"{m.tid}: results survived a change to a never-seen tree")
            self.coverage["fresh-tree-invalidated"] += 1

    def verify_ledger(self):
        s = json.loads(self.state.read_text())
        self.eq(list(s["tasks"]), self.order, "ledger task order")
        for tid, m in self.tasks.items():
            t = s["tasks"][tid]
            self.eq([(e["check"], e["status"], bool(e.get("exit_failed"))) for e in t["evidence"]],
                    [(e["check"], e["status"], e["exit_failed"]) for e in m.evidence], f"{tid} evidence")
            for me, le in zip(m.evidence, t["evidence"], strict=True):
                self.learn(me["key"], le["fingerprint"])
                if me["after"] is None:
                    self.ok("after_fingerprint" not in le, f"{tid}: unexpected after_fingerprint")
                else:
                    self.learn(me["after"], le["after_fingerprint"])
            self.eq([(r["kind"], r["result"], r["head"], bool(r["verified_by"])) for r in t["external"]],
                    [(r["kind"], r["result"], r["head"], r["verified"]) for r in m.receipts], f"{tid} receipts")
            for mr, lr in zip(m.receipts, t["external"], strict=True):
                self.learn(mr["key"], lr["fingerprint"])
            self.eq(t["work_state"], "PAUSED" if m.paused else "ACTIVE", f"{tid} work_state")
            self.eq(t["scope_outcome"], m.scope, f"{tid} scope_outcome")
            if m.scope_key is None:
                self.eq(t["scope_fingerprint"], None, f"{tid} scope_fingerprint")
            else:
                self.learn(m.scope_key, t["scope_fingerprint"])
            self.eq(t["failed_hypotheses"], m.failed_hyp, f"{tid} failed_hypotheses")
            self.eq(len(t.get("contract_conflicts", [])), m.conflicts, f"{tid} conflicts")
            self.eq(t.get("superseded_by"), m.superseded_by, f"{tid} superseded_by")
            self.eq(t.get("follows"), m.follows, f"{tid} follows")
            self.eq(t.get("spin_floor", 0), m.spin_floor, f"{tid} spin_floor")
            if m.cp:
                self.learn(m.cp["key"], t["checkpoint_snapshot"]["fingerprint"])
                self.eq((t["checkpoint"]["path"], t["checkpoint"]["durability"]),
                        (str(m.cp["path"]), "operator-confirmed" if m.cp["durable"] else "unconfirmed"),
                        f"{tid} checkpoint")

    def verify_queries(self, g):
        tid, m = self.current, self.tasks[self.current]
        which = ("status", "tasks", "brief", "observe")[self.step_no % 4]
        if which == "status":
            code, out, err = self.readonly("status", lambda: self.cli("status", "--task", tid))
            self.eq(code, 0, f"status exit: {err}")
            self.eq(json.loads(out), g, "status differs from gate")
        elif which == "tasks":
            code, out, err = self.readonly("tasks", lambda: self.cli("tasks"))
            self.eq(code, 0, f"tasks exit: {err}")
            live = [(x["task"], x["work_state"], x["mode"], x["rigor"], x["deliverable"], x["scope_outcome"],
                     x["failed_hypotheses"], x["follows"], x["superseded_by"]) for x in json.loads(out)["tasks"]]
            model = [(t, "PAUSED" if self.tasks[t].paused else "ACTIVE", self.tasks[t].c["mode"],
                      self.tasks[t].c["rigor"], self.tasks[t].c["deliverable"], self.tasks[t].scope,
                      self.tasks[t].failed_hyp, self.tasks[t].follows, self.tasks[t].superseded_by)
                     for t in self.order]
            self.eq(live, model, "tasks listing")
        elif which == "brief":
            role = ("lead", "child", "reviewer")[self.step_no // 4 % 3]
            code, out, err = self.readonly("brief", lambda: self.cli("brief", "--task", tid, "--role", role))
            self.eq(code, 0, f"brief exit: {err}")
            self.ok(f"Rigor {m.c['rigor']}, deliverable {m.c['deliverable']}, mode {m.c['mode']}." in out,
                    f"brief header: {out[:200]}")
        else:
            o = self.readonly("observe", lambda: core.observe(self.state, tid))
            self.verify_observation(o, g, m)
        if self.step_no % 8 == 0:
            # The real executable: exit codes and output must match the in-process entry point.
            code, out, err = self.readonly("gate-cli", lambda: run_subprocess(self.state, "gate", "--task", tid))
            self.eq((code, json.loads(out)), (0 if g["validation"] == "PASS" else 1, g), "gate subprocess")
            code, out, err = self.readonly("observe-cli", lambda: run_subprocess(self.state, "observe", "--task", tid))
            self.eq(code, 0, f"observe exit: {err}")
            o = json.loads(out)
            self.eq(o.get("decision"), "observed", f"observe decision: {o}")
            self.verify_observation(o, g, m)

    def verify_observation(self, o, g, m):
        self.eq((o["validation"], o["fingerprint"]), (g["validation"], g["fingerprint"]), "observe vs gate")
        self.eq(o["holds"], [{k: v for k, v in h.items() if k != "steps"} for h in g["holds"]], "observe holds")
        pause_valid = bool(m.paused and m.cp["archive_ok"] and m.cp["key"] == self.key())
        self.eq(o["pause_valid"], pause_valid, "observe pause_valid")
        self.eq(o["failed_hypotheses"], m.failed_hyp, "observe failed_hypotheses")

    def follow_holds(self, label, tid=None):
        """Every alternative of every hold must be accepted by Barline and move the hold."""
        tid = tid or self.current
        _code, out, _err = self.cli("gate", "--task", tid)
        listing = json.loads(out)["holds"]
        self.followed |= {h["code"] for h in listing}
        for index, hold in enumerate(listing):
            for alt in range(len(hold["steps"])):
                name = f"seed {self.profile['seed']} {label}/{hold['code']}/alternative {alt + 1}"
                with self.clone(tid) as fx:
                    follower = next_steps.Follower(fx, self.test, name)
                    current = follower.holds()[index]
                    self.eq(current["code"], hold["code"], f"{name}: copy differs")
                    follower.follow(current["steps"][alt])
                    self.coverage["followed:" + hold["code"]] += 1
                    if follower.left_task:
                        continue
                    _code, out = fx.call("gate", "--task", tid)
                    after = json.loads(out)
                    self.ok((after["validation"] == "PASS") == (not after["holds"]), f"{name}: unified gate")
                    same = [h for h in after["holds"] if (h["code"], h["message"], h["next"]) ==
                            (current["code"], current["message"], current["next"])]
                    self.ok(not same, f"{name}: following the steps left the same hold in place")

    @contextlib.contextmanager
    def clone(self, tid):
        dest = self.root.parent / f"clone-{self.n()}"
        shutil.copytree(self.root, dest, symlinks=True)
        try:
            ledger = dest / "session.json"
            ledger.write_text(ledger.read_text().replace(str(self.root), str(dest)))
            if (dest / "remote.git").exists():
                git(dest / "repo", "remote", "set-url", "origin", dest / "remote.git")
            for path in dest.glob("mode-*"):
                mode = path.read_text().strip()
                path.write_text(SETTLED_MODE.get(mode, mode) + "\n")
            m = self.tasks[tid]
            restore = recover = None
            if m.cp:
                target = self.trees[m.cp["key"]]
                restore = lambda: realize(dest / "repo", target)  # noqa: E731
                if not m.cp["archive_ok"]:
                    backup, archive = dest / m.cp["backup"].name, dest / m.cp["path"].name
                    recover = lambda: shutil.copy2(backup, archive)  # noqa: E731
            yield CloneFixture(dest, tid, restore, recover)
        finally:
            shutil.rmtree(dest, ignore_errors=True)

    # ----- tree actions (outside Barline) -----

    def set_file(self, path, text):
        if text is None:
            (self.repo / path).unlink()
            self.tree.files.pop(path)
        else:
            (self.repo / path).write_text(text)
            self.tree.files[path] = text
            seen = self.contents.setdefault(path, [])
            if text not in seen:
                seen.append(text)

    def a_edit(self, path=None):
        path = path or self.rng.choice(sorted(self.tree.files))
        self.set_file(path, f"{path} edit {self.n()}\n")
        return f"edit {path}"

    def a_revert_file(self):
        choices = [(p, t) for p, seen in sorted(self.contents.items()) for t in seen if self.tree.files.get(p) != t]
        if not choices:
            return self.a_edit()
        path, text = self.rng.choice(choices)
        self.set_file(path, text)
        return f"revert {path} to an earlier content"

    def revert_targets(self):
        key = self.key()
        return [k for k, tree in self.trees.items() if tree.head == self.tree.head and k != key]

    def a_revert_tree(self, key=None):
        targets = self.revert_targets()
        if key is None:
            if not targets:
                return self.a_edit()
            # Prefer trees that carry evidence, where a revived stale result would show.
            seen = {e["key"] for m in self.tasks.values() for e in m.evidence}
            weighted = [k for k in targets if k in seen] or targets
            key = self.rng.choice(weighted)
        target = self.trees[key]
        realize(self.repo, target)
        self.tree = target.copy()
        return f"revert whole tree to an earlier state ({self.fp_of.get(key, '?')[:15]})"

    def a_add_untracked(self):
        path = f"extra-{self.n()}.txt"
        self.set_file(path, f"{path}\n")
        return f"add untracked {path}"

    def a_remove_file(self):
        choices = sorted(p for p in self.tree.files if p != "source.txt")
        if not choices:
            return self.a_add_untracked()
        path = self.rng.choice(choices)
        self.set_file(path, None)
        return f"remove {path}"

    def a_stage(self):
        if self.rng.random() < 0.5:
            git(self.repo, "add", "-A")
            self.tree.index = dict(self.tree.files)
            return "git add -A"
        paths = sorted(set(self.tree.files) | set(self.tree.index))
        path = self.rng.choice(paths)
        git(self.repo, "add", "-A", "--", path)
        if path in self.tree.files:
            self.tree.index[path] = self.tree.files[path]
        else:
            self.tree.index.pop(path, None)
        return f"git add {path}"

    def a_commit(self):
        git(self.repo, "add", "-A")
        self.tree.index = dict(self.tree.files)
        if self.tree.index == self.tree.committed:
            return "commit (nothing to commit; staged all)"
        git(self.repo, "commit", "-qm", f"walk commit {self.n()}")
        self.tree.head = git(self.repo, "rev-parse", "HEAD").strip()
        self.tree.committed = dict(self.tree.index)
        return f"commit {self.tree.head[:10]}"

    def a_push(self):
        remote = self.root / "remote.git"
        if not remote.exists():
            subprocess.check_call(["git", "init", "-q", "--bare", str(remote)], env=GIT_ENV)
            git(self.repo, "remote", "add", "origin", remote)
        git(self.repo, "push", "-q", "-u", "origin", "HEAD")
        self.upstream = self.tree.head
        return f"push {self.tree.head[:10]}"

    # ----- Barline commands -----

    def a_run(self, tid=None, check=None, mode=None):
        tid = tid or self.pick_task()
        m = self.tasks[tid]
        if check is None:
            check = self.rng.choice(m.checks) if self.rng.random() > 0.03 else "not-in-contract"
        if mode is None:
            modes = [("pass", 45), ("fail", 35), ("mutate", 9), ("mutatefail", 6)]
            if self.hang_budget:
                modes.append(("hang", 4))
            mode = self.rng.choices([x for x, _ in modes], [w for _, w in modes])[0]
        key = self.key()
        refused = check not in m.checks or not m.admitted() or m.failures_on(check, key) >= 2
        if check in m.checks:
            self.write_mode(check, mode)
        code, out, err = self.cli("run", "--task", tid, "--check", check)
        what = f"run {tid}/{check} [{mode}]"
        self.expect(what, refused, code, err)
        if refused:
            if check in m.checks and m.admitted():
                self.coverage["refused:spin"] += 1
            return what + " -> refused"
        if mode == "hang":
            self.hang_budget -= 1
            self.write_mode(check, "fail")
        status = STATUS_OF_MODE[mode]
        after = None
        if mode in ("mutate", "mutatefail"):
            text = self.tree.files.get("generated.txt", "") + "x\n"
            self.tree.files["generated.txt"] = text
            after = self.key()
        m.evidence.append({"check": check, "status": status, "key": key, "after": after,
                           "exit_failed": mode == "mutatefail"})
        self.eq(json.loads(out)["status"], status, f"{what} status")
        self.eq(code, 0 if status == "PASS" else 1, f"{what} exit code")
        return f"{what} -> {status}"

    def local_checks_pass(self, m):
        exp = self.expected(m)
        return not (exp["missing"] or set(exp["failed"]) & set(m.checks) or exp["blocked"] or exp["inconclusive"])

    def a_assess(self, tid=None, outcome=None):
        tid = tid or self.pick_task()
        m = self.tasks[tid]
        if outcome is None:
            outcome = self.rng.choices(["met", "not-met", "unknown", "conflict"], [70, 12, 10, 2])[0]
        evidence = f"walk evidence {self.n()}" if self.rng.random() > 0.04 else "   "
        refused = bool(m.superseded_by) or not evidence.strip()
        if outcome == "met":
            refused = refused or not m.admitted() or not self.local_checks_pass(m)
        code, _out, err = self.cli("assess", "--task", tid, "--outcome", outcome, "--evidence", evidence)
        what = f"assess {tid} {outcome}"
        self.expect(what, refused, code, err)
        if refused:
            return what + " -> refused"
        if outcome == "conflict":
            m.conflicts += 1
        else:
            m.scope, m.scope_key = outcome, self.key()
            m.assessments.append((outcome, self.key()))
        return what

    def a_declare_conflict(self):
        return self.a_assess(outcome="conflict")

    def a_hypothesis(self, tid=None, result=None):
        tid = tid or self.pick_task()
        m = self.tasks[tid]
        result = result or self.rng.choices(["failed", "supported"], [70, 30])[0]
        if m.hypotheses and self.rng.random() < 0.15:
            desc = self.rng.choice(m.hypotheses)
        else:
            desc = f"walk hypothesis {self.n()}"
        refused = bool(m.superseded_by) or desc in m.hypotheses
        code, _out, err = self.cli("hypothesis", "--task", tid, "--description", desc, "--result", result)
        what = f"hypothesis {tid} {result}"
        self.expect(what, refused, code, err)
        if refused:
            return what + " -> refused"
        m.hypotheses.append(desc)
        if result == "failed":
            m.failed_hyp += 1
        return what

    def a_checkpoint(self, tid=None, variant=None):
        tid = tid or self.pick_task()
        m = self.tasks[tid]
        variant = variant or self.rng.choices(["new", "existing", "inside"], [90, 5, 5])[0]
        if variant == "existing" and m.cp and m.cp["path"].exists():
            output = m.cp["path"]
        elif variant == "inside":
            output = self.repo / "cp.tar.gz"
        else:
            variant, output = "new", self.root / f"cp-{self.n()}.tar.gz"
        refused = bool(m.superseded_by) or variant != "new"
        code, _out, err = self.cli("checkpoint", "--task", tid, "--output", output, "--next", f"walk next {self.n()}")
        what = f"checkpoint {tid} ({variant})"
        self.expect(what, refused, code, err)
        if refused:
            return what + " -> refused"
        m.paused = True
        m.cp = {"key": self.key(), "path": output, "durable": False, "archive_ok": True, "backup": None}
        return what

    def a_durable(self, tid=None):
        tid = tid or self.pick_task()
        m = self.tasks[tid]
        refused = bool(m.superseded_by) or not m.cp or not m.cp["archive_ok"]
        code, _out, err = self.cli("durable", "--task", tid, "--location", f"walk storage receipt {self.n()}")
        what = f"durable {tid}"
        self.expect(what, refused, code, err)
        if refused:
            return what + " -> refused"
        m.cp["durable"] = True
        return what

    def a_resume(self, tid=None, honest=None):
        tid = tid or self.pick_task()
        m = self.tasks[tid]
        honest = self.rng.random() > 0.1 if honest is None else honest
        expect = self.fp_of[m.cp["key"]] if m.cp and honest else "v2:" + "0" * 64
        refused = (bool(m.superseded_by) or not m.paused or not m.cp["archive_ok"] or not honest or
                   m.cp["key"] != self.key() or not m.cp["durable"] or m.failed_hyp >= 2)
        code, _out, err = self.cli("resume", "--task", tid, "--expect", expect)
        what = f"resume {tid}{'' if honest else ' (wrong fingerprint)'}"
        self.expect(what, refused, code, err)
        if refused:
            return what + " -> refused"
        m.paused = False
        return what

    def a_diagnose(self, tid=None):
        tid = tid or self.pick_task()
        m = self.tasks[tid]
        if m.diagnoses and self.rng.random() < 0.15:
            ev = self.rng.choice(m.diagnoses)
        else:
            ev = f"walk causal evidence {self.n()}"
        refused = bool(m.superseded_by) or not m.paused or ev in m.diagnoses
        code, _out, err = self.cli("diagnose", "--task", tid, "--new-evidence", ev)
        what = f"diagnose {tid}"
        self.expect(what, refused, code, err)
        if refused:
            return what + " -> refused"
        m.diagnoses.append(ev)
        m.failed_hyp = 0
        m.spin_floor = len(m.evidence)
        return what

    def a_lose_archive(self, tid=None):
        m = self.tasks[tid or self.current]
        if not (m.cp and m.cp["archive_ok"]):
            return self.a_edit()
        archive = m.cp["path"]
        backup = self.root / f"backup-{self.n()}.tar.gz"
        shutil.copy2(archive, backup)
        if self.rng.random() < 0.5:
            archive.unlink()
            how = "delete"
        else:
            archive.write_bytes(archive.read_bytes() + b"tampered")
            how = "corrupt"
        m.cp.update(archive_ok=False, backup=backup)
        return f"{how} checkpoint archive of {m.tid}"

    def a_recover_archive(self, tid=None):
        m = self.tasks[tid or self.current]
        if not (m.cp and not m.cp["archive_ok"]):
            return self.a_edit()
        shutil.copy2(m.cp["backup"], m.cp["path"])
        m.cp["archive_ok"] = True
        return f"recover checkpoint archive of {m.tid}"

    def a_receipt(self, tid=None, kind=None, result=None, verified=None):
        tid = tid or self.pick_task()
        m = self.tasks[tid]
        kinds = m.c["required_external"]
        if kind is None:
            kind = self.rng.choice(kinds) if kinds and self.rng.random() > 0.06 else "unlisted-kind"
        result = result or self.rng.choices(["PASS", "FAIL", "BLOCKED", "INCONCLUSIVE"], [65, 20, 8, 7])[0]
        verified = self.rng.random() > 0.15 if verified is None else verified
        honest_head = self.rng.random() > 0.06
        head = self.tree.head if honest_head else "0" * 40
        bad_ref = verified and self.rng.random() < 0.05
        reference = "ci-run-7" if bad_ref else f"https://example.invalid/r/{self.n()}"
        args = ["receipt", "--task", tid, "--kind", kind, "--reference", reference, "--head", head, "--result", result]
        if verified:
            args += ["--verified-by", "walk verifier"]
        refused = bool(m.superseded_by) or kind not in kinds or not honest_head or bad_ref
        code, _out, err = self.cli(*args)
        what = f"receipt {tid} {kind} {result}{'' if verified else ' unverified'}"
        self.expect(what, refused, code, err)
        if refused:
            return what + " -> refused"
        m.receipts.append({"kind": kind, "head": head, "key": self.key(), "result": result, "verified": verified})
        return what

    def successor_contract(self, old):
        c = copy.deepcopy(old)
        c["owner_request"] = f"owner authorized follow-up {self.n()}"
        variant = self.rng.choice(["same", "same", "raise-rigor", "to-pr", "to-operation", "lower-rigor",
                                   "drop-pr", "same-owner", "drop-external", "drop-operation", "broken"])
        ext = c["required_external"]
        if variant == "raise-rigor" and c["rigor"] != "reviewed":
            c["rigor"] = RIGORS[RIGORS.index(c["rigor"]) + 1]
            if c["rigor"] == "reviewed" and c["mode"] != "pr" and "independent-review" not in ext:
                ext.append("independent-review")
        elif variant == "to-pr":
            c["mode"] = "pr"
            ext += [k for k in ("repo-ci", "final-adversarial-review") if k not in ext]
        elif variant == "to-operation":
            c["deliverable"] = "operation"
            ext += [] if "operation-readback" in ext else ["operation-readback"]
        elif variant == "lower-rigor" and c["rigor"] != "quick":
            c["rigor"] = RIGORS[RIGORS.index(c["rigor"]) - 1]
        elif variant == "drop-pr":
            c["mode"] = "local"
        elif variant == "same-owner":
            c["owner_request"] = old["owner_request"]
        elif variant == "drop-external" and ext:
            ext.pop()
        elif variant == "drop-operation":
            c["deliverable"] = "change"
        elif variant == "broken":
            del c["goal"]
        return variant, c

    def a_follow(self, tid=None, valid=False):
        preceding = tid or self.pick_task()
        old = self.tasks[preceding]
        if valid:
            variant, c = "same", copy.deepcopy(old.c)
            c["owner_request"] = f"owner authorized follow-up {self.n()}"
        else:
            variant, c = self.successor_contract(old.c)
        new = f"{self.profile['task']}-f{self.n()}"
        duplicate = not valid and self.rng.random() < 0.05
        if duplicate:
            new = self.order[0]
        refused = (duplicate or bool(old.superseded_by) or not contract_ok(c) or not follow_ok(old.c, c))
        code, _out, err = self.start(new, c, follows=preceding)
        what = f"start {new} --follows {preceding} ({variant}{', duplicate id' if duplicate else ''})"
        self.expect(what, refused, code, err)
        if refused:
            return what + " -> refused"
        self.tasks[new] = TaskModel(new, c, follows=preceding)
        self.order.append(new)
        old.superseded_by = new
        if preceding == self.current or self.rng.random() < 0.8:
            self.current = new
        return what

    def a_start_task(self, initial=False):
        p = self.profile
        if initial:
            tid, c, broken = p["task"], self.contract(p["mode"], p["rigor"], p["deliverable"], p["checks"]), None
        else:
            tid = f"side-{self.n()}"
            c = self.contract(self.rng.choice(["local", "pr"]), self.rng.choice(RIGORS),
                              self.rng.choice(["change", "operation"]), p["checks"])
            broken = self.rng.choice([None, None, None, "pr-without-ci", "reviewed-without-review",
                                      "operation-without-readback", "shell-string"])
            if broken == "pr-without-ci":
                c["mode"], c["required_external"] = "pr", []
            elif broken == "reviewed-without-review":
                c.update(mode="local", rigor="reviewed", required_external=[])
            elif broken == "operation-without-readback":
                c.update(deliverable="operation", required_external=[])
            elif broken == "shell-string":
                c["checks"][next(iter(c["checks"]))]["argv"] = "sh -c true"
        refused = broken is not None
        code, _out, err = self.start(tid, c)
        what = f"start {tid} ({c['mode']}/{c['rigor']}/{c['deliverable']}{', ' + broken if broken else ''})"
        self.expect(what, refused, code, err)
        if refused:
            return what + " -> refused"
        self.ok(contract_ok(c), f"{what}: model thought this contract invalid")
        self.tasks[tid] = TaskModel(tid, c)
        self.order.append(tid)
        if initial or self.rng.random() < 0.3:
            self.current = tid
        return what

    def a_switch(self):
        live = [t for t in self.order if not self.tasks[t].superseded_by and t != self.current]
        if not live:
            return self.a_edit()
        self.current = self.rng.choice(live)
        return f"switch to {self.current}"

    def a_query_missing(self):
        command = self.rng.choice(["status", "gate", "brief"])
        args = [command, "--task", "no-such-task"] + (["--role", "lead"] if command == "brief" else [])
        code, _out, _err = self.readonly("missing-task", lambda: self.cli(*args))
        self.eq(code, REFUSED, f"{command} on a missing task")
        return f"{command} no-such-task -> refused"

    # ----- policies -----

    def random_action(self):
        m = self.tasks[self.current]
        cp = m.cp
        options = [
            (30, "a_run"), (5, "a_edit"), (3, "a_revert_file"), (6 if self.revert_targets() else 0, "a_revert_tree"),
            (3, "a_add_untracked"), (3, "a_remove_file"), (4, "a_stage"), (4, "a_commit"),
            (4 if m.c["mode"] == "pr" else 1, "a_push"), (10, "a_assess"), (4, "a_hypothesis"),
            (4, "a_checkpoint"), (5 if cp else 1, "a_durable"), (6 if m.paused else 1, "a_resume"),
            (5 if m.paused else 2, "a_diagnose"), (1 if cp and cp["archive_ok"] else 0, "a_lose_archive"),
            (3 if cp and not cp["archive_ok"] else 0, "a_recover_archive"),
            (8 if m.c["required_external"] else 1, "a_receipt"), (2, "a_follow"), (1, "a_start_task"),
            (2, "a_switch"), (1, "a_query_missing"), (0.5, "a_declare_conflict"),
        ]
        bias = self.profile.get("bias", {})
        weights = [w * bias.get(name, 1) for w, name in options]
        return getattr(self, self.rng.choices([name for _, name in options], weights)[0])()

    def guided(self, g):
        """Act as a diligent lead would: work the most fundamental hold first."""
        m = self.tasks[self.current]
        codes = [h["code"] for h in g["holds"]]
        if "superseded" in codes:
            self.current = m.superseded_by
            return f"guided: continue in {self.current}"
        if "contract-conflict" in codes:
            return "guided: " + self.a_follow(self.current, valid=True)
        if "paused" in codes:
            if not m.cp["archive_ok"]:
                return "guided: " + self.a_recover_archive()
            if m.cp["key"] != self.key():
                if self.trees[m.cp["key"]].head == self.tree.head:
                    return "guided: " + self.a_revert_tree(m.cp["key"])
                return "guided: " + self.a_checkpoint(self.current, "new")
            if m.failed_hyp >= 2:
                return "guided: " + self.a_diagnose(self.current)
            if not m.cp["durable"]:
                return "guided: " + self.a_durable(self.current)
            return "guided: " + self.a_resume(self.current, honest=True)
        if "hypotheses-exhausted" in codes:
            return "guided: " + self.a_checkpoint(self.current, "new")
        if "spin" in codes:
            return "guided: " + self.a_edit("source.txt")
        if self.tree.dirty() and ("repo-ci" in m.c["required_external"] or m.c["mode"] == "pr"):
            return "guided: " + self.a_commit()
        if "unpushed" in codes:
            return "guided: " + self.a_push()
        for h in g["holds"]:
            if h["code"].startswith("check-"):
                name = next(n for n in m.checks if h["message"].startswith(f"Check {n} "))
                return "guided: " + self.a_run(self.current, name, "pass")
        if "scope-unassessed" in codes:
            return "guided: " + self.a_assess(self.current, "met")
        for kind in m.c["required_external"]:
            if any(kind in h["message"] for h in g["holds"]):
                return "guided: " + self.a_receipt(self.current, kind, "PASS", True)
        return "guided: " + self.a_run(self.current, None, "pass")

    def walk(self):
        self.step_no = 0
        self.trace.append(f"  0 {self.a_start_task(initial=True)}")
        g = self.verify(fresh=False)
        follow_at = {self.profile["steps"] // 2}
        for step_no in range(1, self.profile["steps"] + 1):
            self.step_no = step_no
            before = set(self.trees)
            if g["holds"] and self.rng.random() < 0.4:
                desc = self.guided(g)
            else:
                desc = self.random_action()
            self.trace.append(f"{self.step_no:>3} {desc}")
            g = self.verify(fresh=self.key() not in before)
            unfollowed = {h["code"] for h in g["holds"]} - self.followed
            if self.step_no in follow_at:
                self.follow_holds(f"step {self.step_no}")
            elif unfollowed & RARE_HOLDS or (unfollowed and self.follow_budget):
                # A hold this walk has not followed yet: follow it while its state is at hand.
                if not unfollowed & RARE_HOLDS:
                    self.follow_budget -= 1
                self.follow_holds(f"step {self.step_no}")
            if "superseded" not in self.followed and self.tasks[self.current].follows:
                self.follow_holds(f"step {self.step_no}", self.tasks[self.current].follows)
        self.follow_holds("final")


def failure_report(world, exc):
    detail = str(exc) if isinstance(exc, AssertionError) else traceback.format_exc()
    trace = "\n".join(world.trace[-60:])
    return (f"seed {world.profile['seed']} failed at step {world.step_no}: {detail}\n"
            f"Trace (reproduce with BARLINE_WALK_SEEDS={world.profile['seed']}):\n{trace}")


def walk_profile(profile):
    """One complete walk; returns its coverage and a failure report or None. Runs in a worker process."""
    coverage = Counter()
    test = StateMachineWalkTests("test_random_walks_match_the_model")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve() / "world"
        root.mkdir()
        world = World(test, root, profile, coverage)
        try:
            world.walk()
        except Exception as exc:  # every failure is reported with its seed and trace
            return dict(coverage), failure_report(world, exc)
    return dict(coverage), None


class StateMachineWalkTests(unittest.TestCase):
    def world(self, profile, coverage):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve() / "world"
        root.mkdir()
        return World(self, root, profile, coverage)

    def run_walk(self, world, body):
        try:
            body()
        except Exception as exc:
            raise AssertionError(failure_report(world, exc)) from None

    def test_random_walks_match_the_model(self):
        wanted = os.environ.get("BARLINE_WALK_SEEDS")
        profiles = [p for p in PROFILES if not wanted or str(p["seed"]) in wanted.split(",")]
        self.assertTrue(profiles, "no profile matches BARLINE_WALK_SEEDS")
        if len(profiles) == 1:
            results = [walk_profile(profiles[0])]
        else:
            # Walks share nothing, and most of their time is spent waiting on Git, so they run side by side.
            workers = min(len(profiles), os.cpu_count() or 1)
            with concurrent.futures.ProcessPoolExecutor(
                    workers, mp_context=multiprocessing.get_context("spawn")) as pool:
                results = list(pool.map(walk_profile, profiles))
        coverage = Counter()
        for profile, (walk_coverage, failure) in zip(profiles, results, strict=True):
            coverage.update(walk_coverage)
            with self.subTest(seed=profile["seed"]):
                if failure:
                    self.fail(failure)
        if wanted or any(failure for _, failure in results):
            return
        # The walks must actually reach the states the invariants are about.
        required = {"validation:PASS", "validation:FAIL", "validation:BLOCKED", "validation:INCONCLUSIVE",
                    "hold:check-missing", "hold:check-failed", "hold:check-inconclusive", "hold:check-blocked",
                    "hold:spin", "hold:scope-unassessed", "hold:external-missing", "hold:external-failed",
                    "hold:dirty-for-ci", "hold:unpushed", "hold:paused", "hold:hypotheses-exhausted",
                    "hold:contract-conflict", "hold:superseded", "refused:spin", "refused:run", "refused:resume",
                    "refused:start", "refused:receipt", "refused:assess", "refused:diagnose",
                    "stale-pass-not-revived", "stale-scope-not-revived", "stale-receipt-not-revived",
                    "fresh-tree-invalidated", "readonly:gate", "readonly:status", "readonly:tasks",
                    "readonly:brief", "readonly:observe", "readonly:gate-cli", "readonly:observe-cli",
                    "followed:check-missing", "followed:check-failed", "followed:scope-unassessed",
                    "followed:external-missing", "followed:paused", "followed:unpushed", "followed:spin",
                    "followed:check-inconclusive", "followed:check-blocked", "followed:external-failed",
                    "followed:dirty-for-ci", "followed:hypotheses-exhausted", "followed:contract-conflict",
                    "followed:superseded"}
        if os.environ.get("BARLINE_WALK_COVERAGE"):
            print(json.dumps(dict(sorted(coverage.items())), indent=1), file=sys.stderr)
        missing = sorted(k for k in required if not coverage[k])
        self.assertFalse(missing, f"walks never reached: {missing}\ncoverage: {dict(sorted(coverage.items()))}")

    def test_scope_hold_advances_when_two_checks_are_missing(self):
        """Smallest form of what the two-check walks (seeds 202, 505, 808) found.

        With two checks missing, scope-unassessed lists both prerequisites so following it runs both checks."""
        profile = dict(seed=2, mode="local", rigor="quick", deliverable="change",
                       checks=[("unit", None), ("lint", None)], steps=0, hang=False, task="two")
        w = self.world(profile, Counter())

        def script():
            w.trace.append(f"  0 {w.a_start_task(initial=True)}")
            w.verify(fresh=False)
            w.follow_holds("fresh two-check task")

        self.run_walk(w, script)

    def test_scope_hold_advances_when_two_checks_fail_or_spin(self):
        """Tree-changing check holds (check-failed, spin) move the tree or reset spin_floor for every check,
        so scope-unassessed lists one prerequisite plus reread and advances cleanly without a vanished second hold."""
        profile = dict(seed=3, mode="local", rigor="quick", deliverable="change",
                       checks=[("unit", None), ("lint", None)], steps=0, hang=False, task="two")
        w = self.world(profile, Counter())

        def script():
            w.trace.append(f"  0 {w.a_start_task(initial=True)}")
            w.verify(fresh=False)
            w.step_no += 1
            w.trace.append(f"  1 {w.a_run('two', 'unit', 'fail')}")
            w.step_no += 1
            w.trace.append(f"  2 {w.a_run('two', 'lint', 'fail')}")
            w.verify(fresh=False)
            w.follow_holds("two failed checks")
            w.step_no += 1
            w.trace.append(f"  3 {w.a_run('two', 'unit', 'fail')}")
            w.step_no += 1
            w.trace.append(f"  4 {w.a_run('two', 'lint', 'fail')}")
            w.verify(fresh=False)
            w.follow_holds("two spun checks")

        self.run_walk(w, script)

    def test_scripted_stale_results_never_revive(self):
        """A fixed trace through the revival cases, so they are covered whatever the random walks choose."""
        profile = dict(seed=1, mode="local", rigor="quick", deliverable="operation", checks=[("unit", None)],
                       steps=0, hang=False, task="s1")
        coverage = Counter()
        w = self.world(profile, coverage)

        def script():
            w.trace.append(w.a_start_task(initial=True))
            g = w.verify(fresh=False)
            tree_a = w.key()

            def step(desc, fresh=False):
                w.step_no += 1
                w.trace.append(f"{w.step_no:>3} {desc}")
                return w.verify(fresh)

            step(w.a_run("s1", "unit", "pass"))
            step(w.a_assess("s1", "met"))
            g = step(w.a_receipt("s1", "operation-readback", "PASS", True))
            self.assertEqual(g["validation"], "PASS")
            g = step(w.a_edit("source.txt"), fresh=True)
            tree_b = w.key()
            step(w.a_run("s1", "unit", "fail"))
            step(w.a_assess("s1", "not-met"))
            step(w.a_receipt("s1", "operation-readback", "FAIL", True))
            g = step(w.a_revert_tree(tree_a))
            # Tree A again: its PASS, met and receipt are all older than newer results elsewhere.
            self.assertEqual((g["passing"], g["missing"]), ([], ["unit"]))
            self.assertNotEqual(g["validation"], "PASS")
            for key in ("stale-pass-not-revived", "stale-scope-not-revived", "stale-receipt-not-revived"):
                self.assertTrue(coverage[key], key)
            # Spin counts per tree: two failures on A, a detour to B, and A still refuses a third run.
            step(w.a_run("s1", "unit", "fail"))
            step(w.a_run("s1", "unit", "mutatefail"))  # A failing check that also mutated still counts on A.
            step(w.a_revert_tree(tree_b))
            step(w.a_revert_tree(tree_a))
            step(w.a_run("s1", "unit", "pass"))
            self.assertTrue(coverage["refused:spin"], "a third run on the twice-failed tree was accepted")
            g = step(w.a_edit("notes.txt"), fresh=True)
            step(w.a_run("s1", "unit", "pass"))
            step(w.a_assess("s1", "met"))
            g = step(w.a_receipt("s1", "operation-readback", "PASS", True))
            self.assertEqual(g["validation"], "PASS")
            w.follow_holds("scripted final")

        self.run_walk(w, script)


if __name__ == "__main__":
    unittest.main()
