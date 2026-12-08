"""Every next step the gate suggests must be accepted by the command it names, and make progress.

Intent source: docs/reference.md ("Rigor, holds and proof"). Holds give the agent structured steps; an agent that
follows one and is refused, or ends where it started, loses turns. This test builds the hold
combinations listed in SCENARIOS, follows every alternative of every hold from a fresh copy of
that state, and fails when Barline refuses a suggested command or the followed hold is unchanged.
"""
import importlib.util
import itertools
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

# Barline annotates nonpassing gates and runs under GitHub Actions. These tests fail them on purpose,
# so clear the flag to keep CI annotations for real failures; annotation tests set it explicitly.
os.environ.pop("GITHUB_ACTIONS", None)

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "lean.py"
SPEC = importlib.util.spec_from_file_location("barline_core_steps", ROOT / "barline" / "core.py")
CORE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CORE)

# The check's lasting behavior lives in the repository, so "fix the cause" is a real tree change.
# A transient file outside the repository models a one-off hang or side effect.
CHECK = ("import pathlib, sys, time\n"
         "transient = pathlib.Path(sys.argv[1])\n"
         "mode = (transient if transient.exists() else pathlib.Path('behavior.txt')).read_text().strip()\n"
         "if mode == 'hang': time.sleep(30)\n"
         "if mode == 'mutate': pathlib.Path('generated.txt').write_text(str(time.time()))\n"
         "sys.exit(0 if mode == 'pass' else 1)\n")
REFUSED = 2
ACTIONS = {"change-tree", "fix-cause", "clean-up-process", "inspect-changes", "consult-source",
           "commit-or-clean", "restore-checkpoint-tree", "owner-authorization", "continue-in",
           "preserve-archive", "persist-ledger", "recover-archive", "reread-gate", "push-head"}


class Fixture:
    def __init__(self, root):
        self.root = root
        self.repo = root / "repo"
        self.repo.mkdir()
        for args in (["init", "-q"], ["config", "user.email", "test@example.invalid"],
                     ["config", "user.name", "Next steps test"]):
            self.git(*args)
        (self.repo / "behavior.txt").write_text("fail\n")
        (self.repo / "source.txt").write_text("original\n")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        self.state = root / "session.json"
        self.transient_path = root / "transient"
        self.counter = itertools.count()
        self.task, self.check = "one", "test"
        self.restore = self.recover_archive = None
        self.call("init")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], stderr=subprocess.DEVNULL).decode()

    def call(self, *args):
        p = subprocess.run([sys.executable, "-B", str(CLI), "--state", str(self.state), *map(str, args)],
                           capture_output=True, text=True)
        return p.returncode, (p.stdout or p.stderr)

    def ok(self, *args):
        code, out = self.call(*args)
        assert code != REFUSED, f"Fixture setup refused: {args}: {out}"
        return json.loads(out)

    def contract(self, **extra):
        c = {"goal": "Check fixture behavior", "owner_request": "test fixture", "mode": "local",
             "checks": {self.check: {"argv": [sys.executable, "-c", CHECK, str(self.transient_path)],
                                     "timeout_seconds": 10}},
             "required_external": [], "must_happen": ["check passes"], "must_never": ["bypass checks"],
             "non_goals": ["publish"], "policy_sources": ["fixture instructions"]}
        c.update(extra)
        return c

    def start(self, c, task=None, follows=None):
        task = task or self.task
        path = self.root / f"contract-{next(self.counter)}.json"
        path.write_text(json.dumps(c))
        self.ok("start", "--task", task, "--repo", self.repo, "--contract", path,
                *(["--follows", follows] if follows else []))

    def run(self):
        return self.ok("run", "--task", self.task, "--check", self.check)

    def checkpoint(self):
        self.ok("checkpoint", "--task", self.task, "--output", self.root / f"cp-{next(self.counter)}.tar.gz",
                "--next", "pause")

    def hypotheses(self):
        for n in (1, 2):
            self.ok("hypothesis", "--task", self.task, "--description", f"fixture hypothesis {n}", "--result", "failed")

    def transient(self, mode):
        self.transient_path.write_text(mode + "\n")

    def behave(self, mode):
        (self.repo / "behavior.txt").write_text(mode + "\n")

    def ledger(self):
        return json.loads(self.state.read_text())

    def edit_task(self, change):
        state = self.ledger()
        change(state["tasks"][self.task])
        self.state.write_text(json.dumps(state))

    def push(self):
        # A local bare remote stands in for the hosted one; nothing leaves the machine.
        remote = self.root / "remote.git"
        if not remote.exists():
            subprocess.check_call(["git", "init", "-q", "--bare", str(remote)])
            self.git("remote", "add", "origin", str(remote))
        self.git("push", "-q", "-u", "origin", "HEAD")

    def head(self):
        return self.git("rev-parse", "HEAD").strip()

    def unique(self, word):
        return f"{word}-{next(self.counter)}"


# Each scenario builds one combination of hold states and names the holds it must produce.
def fresh(f):
    f.start(f.contract())


def failed_once(f):
    fresh(f)
    f.run()


def spun(f):
    failed_once(f)
    f.run()


def blocked(f):
    c = f.contract()
    c["checks"][f.check]["timeout_seconds"] = 0.5
    f.start(c)
    f.transient("hang")
    f.run()
    f.transient_path.unlink()


def inconclusive(f):
    # Leave generated.txt on disk: gate must surface check-inconclusive on the mutated tree.
    fresh(f)
    f.transient("mutate")
    f.run()
    f.transient_path.unlink()


def ready_to_assess(f):
    # Local checks passing on current tree: scope-unassessed points directly to assess --outcome met.
    f.behave("pass")
    fresh(f)
    f.run()


def spun_then_blocked(f):
    # An older release had no spin refusal, so its ledger may hold a later attempt on the spun tree.
    spun(f)
    f.edit_task(lambda t: t["evidence"].append({**t["evidence"][-1], "attempt_id": "check-late",
                                                "status": "BLOCKED", "exit_code": None}))


def external_missing(f):
    f.start(f.contract(required_external=["independent-review"]))


def external_failed(f):
    external_missing(f)
    f.ok("receipt", "--task", f.task, "--kind", "independent-review", "--reference", "https://example.invalid/r",
         "--head", f.head(), "--result", "FAIL", "--verified-by", "fixture reviewer")


def dirty_for_ci(f):
    f.start(f.contract(required_external=["repo-ci"]))
    (f.repo / "scratch.txt").write_text("dirty\n")
    f.ok("receipt", "--task", f.task, "--kind", "repo-ci", "--reference", "https://example.invalid/ci",
         "--head", f.head(), "--result", "PASS", "--verified-by", "fixture CI")


def pr_dirty_without_ci(f):
    f.start(f.contract(mode="pr", required_external=["repo-ci", "final-adversarial-review"]))
    (f.repo / "scratch.txt").write_text("dirty\n")


def pr_unpushed(f):
    # Pushed once with an upstream, then committed again locally.
    f.start(f.contract(mode="pr", required_external=["repo-ci", "final-adversarial-review"]))
    f.push()
    (f.repo / "source.txt").write_text("local only\n")
    f.git("commit", "-qam", "unpushed fixture commit")


def paused(f):
    fresh(f)
    f.checkpoint()


def paused_moved(f):
    paused(f)
    (f.repo / "source.txt").write_text("moved\n")
    f.restore = lambda: (f.repo / "source.txt").write_text("original\n")


def paused_moved_spun(f):
    # The checkpoint tree failed twice; the moved tree did not, so its check steps must re-read the gate.
    spun(f)
    f.checkpoint()
    (f.repo / "source.txt").write_text("moved\n")
    f.restore = lambda: (f.repo / "source.txt").write_text("original\n")


def paused_archive_missing(f):
    paused(f)
    archive = Path(f.ledger()["tasks"][f.task]["checkpoint"]["path"])
    backup = f.root / "archive-backup"
    shutil.move(archive, backup)
    f.recover_archive = lambda: shutil.copy2(backup, archive)


def exhausted(f):
    fresh(f)
    f.hypotheses()


def paused_exhausted(f):
    exhausted(f)
    f.checkpoint()


def paused_spun(f):
    spun(f)
    f.checkpoint()


def exhausted_spun(f):
    spun(f)
    f.hypotheses()


def exhausted_spun_blocked(f):
    spun_then_blocked(f)
    f.hypotheses()


def paused_spun_blocked(f):
    spun_then_blocked(f)
    f.checkpoint()


def conflict(f):
    fresh(f)
    f.ok("assess", "--task", f.task, "--outcome", "conflict", "--evidence", "fixture conflict")


def superseded(f):
    fresh(f)
    f.start(f.contract(owner_request="owner approved a fixture successor"), task="two", follows=f.task)


def invalid(f):
    # A contract frozen by an older release that ignored the rigor field.
    fresh(f)
    f.edit_task(lambda t: t["contract"].update(rigor="reviewed"))


def paused_invalid(f):
    invalid(f)
    f.checkpoint()


def awkward_names(f):
    # Valid identifiers that break naive string templates or placeholder matching.
    f.task, f.check = "fix{stage}", "HEAD"
    f.start(f.contract(required_external=["repo-ci", "design review"]))


SCENARIOS = [
    (fresh, {"check-missing", "scope-unassessed"}), (ready_to_assess, {"scope-unassessed"}),
    (failed_once, {"check-failed"}), (spun, {"spin"}),
    (blocked, {"check-blocked"}), (inconclusive, {"check-inconclusive"}), (spun_then_blocked, {"spin"}),
    (external_missing, {"external-missing"}), (external_failed, {"external-failed"}),
    (dirty_for_ci, {"dirty-for-ci"}), (pr_dirty_without_ci, {"external-missing", "unpushed"}),
    (pr_unpushed, {"unpushed"}),
    (paused, {"paused", "check-missing"}), (paused_moved, {"paused"}),
    (paused_moved_spun, {"paused", "check-missing"}), (paused_archive_missing, {"paused"}),
    (exhausted, {"hypotheses-exhausted", "check-missing"}), (paused_exhausted, {"paused", "hypotheses-exhausted"}),
    (paused_spun, {"paused", "spin"}), (exhausted_spun, {"spin", "hypotheses-exhausted"}),
    (exhausted_spun_blocked, {"spin"}), (paused_spun_blocked, {"spin", "paused"}),
    (conflict, {"contract-conflict"}), (superseded, {"superseded"}), (invalid, {"contract-invalid"}),
    (paused_invalid, {"contract-invalid"}), (awkward_names, {"check-missing", "external-missing"}),
]


class Follower:
    """Follows one alternative of one hold, performing actions outside Barline as an agent would."""

    def __init__(self, f, test, label, source_result="PASS"):
        self.f, self.test, self.label, self.source_result = f, test, label, source_result
        self.successor = f.unique("successor")
        self.diagnosis = None
        self.left_task = False

    def holds(self):
        code, out = self.f.call("gate", "--task", self.f.task)
        self.test.assertNotEqual(code, REFUSED, f"{self.label}: gate refused: {out}")
        return json.loads(out)["holds"]

    def follow(self, sequence):
        self.test.assertTrue(sequence, f"{self.label}: empty step sequence")
        for step in sequence:
            if "clear" in step:
                held = [h for h in self.holds() if h["code"] == step["clear"]]
                self.test.assertTrue(held, f"{self.label}: First clear {step['clear']}, but no such hold")
                self.follow(held[0]["steps"][0])
            elif "cli" in step:
                self.command(step)
            else:
                self.action(step)

    def command(self, step):
        f = self.f
        # The displayed command must parse back to exactly these arguments.
        self.test.assertEqual(shlex.split(step["cli"]), step["argv"], f"{self.label}: display quoting")
        args = list(step["argv"])
        for i in step["fill"]:
            name = args[i]
            if name == "NEW" and args[i - 1] == "--task":
                args[i] = self.successor
            elif name == "NEW":
                args[i] = self.diagnosis = f.unique("fixture causal evidence")
            else:
                values = {"PATH": str(f.root / (f.unique("cp") + ".tar.gz")), "NOTE": "fixture note",
                          "REPO": str(f.repo), "NEW.json": str(f.root / "successor.json"),
                          "RECEIPT": "fixture durable storage receipt", "EVIDENCE": "fixture acceptance evidence",
                          "URL": "https://example.invalid/receipt", "SOURCE": "fixture source",
                          "HEAD": f.head(), "RESULT": self.source_result}
                self.test.assertIn(name, values, f"{self.label}: unknown placeholder {name!r}")
                args[i] = values[name]
        if args[0] == "durable":
            # Durability is recorded only for copies already saved, including any diagnosis just made.
            saved = f.root / "durable" / "session.json"
            self.test.assertTrue(saved.exists(), f"{self.label}: durable before saving the archive and ledger")
            if self.diagnosis:
                self.test.assertIn(self.diagnosis, json.loads(saved.read_text())["tasks"][f.task].get("diagnoses", []),
                                   f"{self.label}: saved ledger lacks the diagnosis just recorded")
        code, out = f.call(*args)
        self.test.assertNotEqual(code, REFUSED, f"{self.label}: suggested step was refused: {step['cli']!r}\n{out}")

    def action(self, step):
        f, key = self.f, step["do"]
        durable = f.root / "durable"
        if key == "change-tree":
            (f.repo / "source.txt").write_text(f.unique("changed") + "\n")
        elif key == "fix-cause":
            f.behave("pass")
        elif key in ("clean-up-process", "inspect-changes", "consult-source"):
            pass  # Barline already terminated the group; the others only read, and RESULT is what the source said.
        elif key == "commit-or-clean":
            f.git("add", "-A")
            f.git("commit", "-qm", "fixture commit")
        elif key == "restore-checkpoint-tree":
            self.test.assertIsNotNone(f.restore, f"{self.label}: no checkpoint tree to restore")
            f.restore()
        elif key == "recover-archive":
            self.test.assertIsNotNone(f.recover_archive, f"{self.label}: no archive to recover")
            f.recover_archive()
        elif key == "preserve-archive":
            durable.mkdir(exist_ok=True)
            task = f.ledger()["tasks"][f.task]
            shutil.copy2(task["checkpoint"]["path"], durable / "archive.tar.gz")
            shutil.copy2(f.state, durable / "session.json")
        elif key == "persist-ledger":
            shutil.copy2(f.state, durable / "session.json")
            saved = json.loads((durable / "session.json").read_text())["tasks"][f.task]
            self.test.assertEqual(saved["checkpoint"]["durability"], "operator-confirmed", self.label)
        elif key == "owner-authorization":
            preceding = f.ledger()["tasks"][f.task]["contract"]
            c = {**preceding, "owner_request": "owner authorized the successor contract"}
            if c.get("rigor") == "reviewed":
                c["required_external"] = sorted(set(c["required_external"]) | {"independent-review"})
            (f.root / "successor.json").write_text(json.dumps(c))
            CORE.contract(c)
        elif key == "continue-in":
            successor = step["text"].rsplit(" ", 1)[-1]
            code, out = f.call("gate", "--task", successor)
            self.test.assertNotEqual(code, REFUSED, f"{self.label}: successor {successor} unusable: {out}")
            self.left_task = True
        elif key == "push-head":
            f.push()
        elif key == "reread-gate":
            self.holds()
        else:
            self.test.fail(f"{self.label}: unrecognized action {key!r}; teach this test how an agent performs it")


class NextStepTests(unittest.TestCase):
    def build(self, scenario):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        f = Fixture(Path(tmp.name).resolve())
        scenario(f)
        return f

    def test_every_suggested_step_is_accepted_and_makes_progress(self):
        for scenario, expected in SCENARIOS:
            f = self.build(scenario)
            listing = json.loads(f.call("gate", "--task", f.task)[1])["holds"]
            self.assertLessEqual(expected, {h["code"] for h in listing}, f"{scenario.__name__}: wrong holds")
            for index, hold in enumerate(listing):
                self.assertTrue(hold["steps"], f"{scenario.__name__}/{hold['code']}: no alternatives")
                self.assertEqual(hold["next"], CORE.render(hold["steps"]))
                for alt in range(len(hold["steps"])):
                    label = f"{scenario.__name__}/{hold['code']}/alternative {alt + 1}"
                    with self.subTest(label):
                        f = self.build(scenario)
                        follower = Follower(f, self, label)
                        current = follower.holds()[index]
                        self.assertEqual(current["code"], hold["code"])
                        follower.follow(current["steps"][alt])
                        if follower.left_task:
                            continue
                        after = follower.holds()
                        same = [h for h in after if (h["code"], h["message"], h["next"]) ==
                                (current["code"], current["message"], current["next"])]
                        self.assertFalse(same, f"{label}: following the steps left the same hold in place")

    def test_external_steps_record_the_result_actually_read(self):
        f = self.build(external_failed)
        follower = Follower(f, self, "external still failing", source_result="FAIL")
        hold = next(h for h in follower.holds() if h["code"] == "external-failed")
        follower.follow(hold["steps"][0])
        gate = json.loads(f.call("gate", "--task", f.task)[1])
        self.assertNotEqual(gate["validation"], "PASS")
        self.assertIn("external-failed", [h["code"] for h in gate["holds"]])

    def test_spin_recovery_keeps_process_cleanup(self):
        for scenario in (exhausted_spun_blocked, paused_spun_blocked):
            f = self.build(scenario)
            spin = next(h for h in Follower(f, self, scenario.__name__).holds() if h["code"] == "spin")
            for seq in spin["steps"]:
                self.assertEqual(seq[0].get("do"), "clean-up-process", f"{scenario.__name__}: {spin['next']}")

    def test_observe_omits_structured_steps(self):
        # The hook's response is size-bounded; steps are for hosts reading gate.
        f = self.build(fresh)
        holds = json.loads(f.call("observe", "--task", f.task)[1])["holds"]
        self.assertTrue(holds)
        self.assertTrue(all("steps" not in h and h["next"] for h in holds))

    def test_steps_name_only_known_actions(self):
        # A new action kind must be taught to Follower above, with how an agent performs it.
        source = "".join(path.read_text() for path in sorted((ROOT / "barline").glob("*.py")))
        self.assertIn('do("', source)
        self.assertEqual(set(re.findall(r'do\("([a-z-]+)"', source)), ACTIONS)


if __name__ == "__main__":
    unittest.main()
