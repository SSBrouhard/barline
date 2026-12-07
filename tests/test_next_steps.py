"""Every next step the gate suggests must be accepted by the command it names.

Intent source: PORT-375. Holds give the agent structured steps; an agent that follows one and is
refused loses a turn, and review rounds kept finding steps that disagreed with what the CLI accepts.
This test builds each reachable combination of hold states, follows every alternative of every
hold from a fresh copy of that state, and fails when Barline refuses a step it suggested.
"""
import importlib.util
import itertools
import json
import re
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "lean.py"
SPEC = importlib.util.spec_from_file_location("barline_core_steps", ROOT / "barline" / "core.py")
CORE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CORE)

# The fixture check reads its behavior from the repository, so "fix the cause" is a real tree change.
CHECK = ("import pathlib, sys, time\n"
         "mode = pathlib.Path('behavior.txt').read_text().strip()\n"
         "if mode == 'hang': time.sleep(30)\n"
         "if mode == 'mutate': pathlib.Path('generated.txt').write_text(str(time.time()))\n"
         "sys.exit(0 if mode == 'pass' else 1)\n")
REFUSED = 2
# Upper-case words that are real values, not placeholders.
LITERALS = {"PASS", "FAIL", "BLOCKED", "INCONCLUSIVE"}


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
        self.counter = itertools.count()
        self.restore = None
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
             "checks": {"test": {"argv": [sys.executable, "-c", CHECK], "timeout_seconds": 10}},
             "required_external": [], "must_happen": ["check passes"], "must_never": ["bypass checks"],
             "non_goals": ["publish"], "policy_sources": ["fixture instructions"]}
        c.update(extra)
        return c

    def start(self, c, task="one", follows=None):
        path = self.root / f"{task}.json"
        path.write_text(json.dumps(c))
        self.ok("start", "--task", task, "--repo", self.repo, "--contract", path,
                *(["--follows", follows] if follows else []))

    def behave(self, mode):
        (self.repo / "behavior.txt").write_text(mode + "\n")

    def edit_ledger(self, change):
        state = json.loads(self.state.read_text())
        change(state["tasks"]["one"])
        self.state.write_text(json.dumps(state))

    def head(self):
        return self.git("rev-parse", "HEAD").strip()

    def unique(self, word):
        return f"{word}-{next(self.counter)}"


# Each scenario builds one combination of hold states on task "one".
def fresh(f):
    f.start(f.contract())


def failed_once(f):
    fresh(f)
    f.ok("run", "--task", "one", "--check", "test")


def spun(f):
    failed_once(f)
    f.ok("run", "--task", "one", "--check", "test")


def blocked(f):
    c = f.contract()
    c["checks"]["test"]["timeout_seconds"] = 0.5
    f.start(c)
    f.behave("hang")
    f.ok("run", "--task", "one", "--check", "test")


def inconclusive(f):
    fresh(f)
    f.behave("mutate")
    f.ok("run", "--task", "one", "--check", "test")


def spun_then_blocked(f):
    # An older release had no spin refusal, so its ledger may hold a later attempt on the spun tree.
    spun(f)
    def late(t):
        t["evidence"].append({**t["evidence"][-1], "attempt_id": "check-late", "status": "BLOCKED", "exit_code": None})
    f.edit_ledger(late)


def external_missing(f):
    f.start(f.contract(required_external=["independent-review"]))


def external_failed(f):
    external_missing(f)
    f.ok("receipt", "--task", "one", "--kind", "independent-review", "--reference", "https://example.invalid/r",
         "--head", f.head(), "--result", "FAIL", "--verified-by", "fixture reviewer")


def dirty_for_ci(f):
    f.start(f.contract(required_external=["repo-ci"]))
    f.ok("receipt", "--task", "one", "--kind", "repo-ci", "--reference", "https://example.invalid/ci",
         "--head", f.head(), "--result", "PASS", "--verified-by", "fixture CI")
    (f.repo / "scratch.txt").write_text("dirty\n")


def paused(f):
    fresh(f)
    f.ok("checkpoint", "--task", "one", "--output", f.root / "cp.tar.gz", "--next", "pause")


def paused_moved(f):
    paused(f)
    (f.repo / "source.txt").write_text("moved\n")
    f.restore = lambda: (f.repo / "source.txt").write_text("original\n")


def exhausted(f):
    fresh(f)
    for n in (1, 2):
        f.ok("hypothesis", "--task", "one", "--description", f"fixture hypothesis {n}", "--result", "failed")


def paused_exhausted(f):
    exhausted(f)
    f.ok("checkpoint", "--task", "one", "--output", f.root / "cp.tar.gz", "--next", "pause")


def paused_spun(f):
    spun(f)
    f.ok("checkpoint", "--task", "one", "--output", f.root / "cp.tar.gz", "--next", "pause")


def exhausted_spun(f):
    spun(f)
    for n in (1, 2):
        f.ok("hypothesis", "--task", "one", "--description", f"fixture hypothesis {n}", "--result", "failed")


def conflict(f):
    fresh(f)
    f.ok("assess", "--task", "one", "--outcome", "conflict", "--evidence", "fixture conflict")


def superseded(f):
    fresh(f)
    f.start(f.contract(owner_request="owner approved a fixture successor"), task="two", follows="one")


def invalid(f):
    # A contract frozen by an older release that ignored the rigor field.
    fresh(f)
    f.edit_ledger(lambda t: t["contract"].update(rigor="reviewed"))


SCENARIOS = [fresh, failed_once, spun, blocked, inconclusive, spun_then_blocked, external_missing,
             external_failed, dirty_for_ci, paused, paused_moved, exhausted, paused_exhausted, paused_spun,
             exhausted_spun, conflict, superseded, invalid]


class Follower:
    """Follows one alternative of one hold, performing actions outside Barline as an agent would."""

    def __init__(self, f, test, label):
        self.f, self.test, self.label = f, test, label

    def holds(self):
        code, out = self.f.call("gate", "--task", "one")
        self.test.assertNotEqual(code, REFUSED, f"{self.label}: gate refused: {out}")
        return json.loads(out)["holds"]

    def follow(self, sequence):
        for step in sequence:
            if "clear" in step:
                held = [h for h in self.holds() if h["code"] == step["clear"]]
                self.test.assertTrue(held, f"{self.label}: First clear {step['clear']}, but no such hold")
                self.follow(held[0]["steps"][0])
            elif "cli" in step:
                self.command(step["cli"])
            else:
                self.action(step)

    def command(self, text):
        f = self.f
        args = shlex.split(text)
        for i, word in enumerate(args):
            flag = args[i - 1] if i else ""
            if word == "NEW" and flag == "--task":
                args[i] = self.successor
            elif word == "NEW":
                args[i] = f.unique("fixture causal evidence")
            else:
                args[i] = {"PATH": str(f.root / (f.unique("cp") + ".tar.gz")), "NOTE": "fixture note",
                           "REPO": str(f.repo), "NEW.json": str(f.root / "successor.json"),
                           "RECEIPT": "fixture durable storage receipt", "EVIDENCE": "fixture acceptance evidence",
                           "URL": "https://example.invalid/receipt", "SOURCE": "fixture source",
                           "HEAD": f.head()}.get(word, word)
        placeholders = [w for w in args if w.isupper() and w.isalpha() and w not in LITERALS]
        self.test.assertFalse(placeholders, f"{self.label}: unknown placeholder in {text!r}")
        code, out = f.call(*args)
        self.test.assertNotEqual(code, REFUSED, f"{self.label}: suggested step was refused: {text!r}\n{out}")

    def action(self, step):
        f, key = self.f, step["do"]
        if key in ("change-tree",):
            (f.repo / "source.txt").write_text(f.unique("changed") + "\n")
        elif key == "fix-cause":
            f.behave("pass")
        elif key in ("clean-up-process", "inspect-changes", "consult-source", "preserve-archive"):
            pass  # Barline already terminated the group; the others read or copy outside the fixture.
        elif key == "commit-or-clean":
            f.git("add", "-A")
            f.git("commit", "-qm", "fixture commit")
        elif key == "restore-checkpoint-tree":
            self.test.assertIsNotNone(f.restore, f"{self.label}: no checkpoint tree to restore")
            f.restore()
        elif key == "owner-authorization":
            preceding = json.loads(f.state.read_text())["tasks"]["one"]["contract"]
            c = {**preceding, "owner_request": "owner authorized the successor contract"}
            if c.get("rigor") == "reviewed":
                c["required_external"] = sorted(set(c["required_external"]) | {"independent-review"})
            (f.root / "successor.json").write_text(json.dumps(c))
            CORE.contract(c)
        elif key == "continue-in":
            successor = step["text"].rsplit(" ", 1)[-1]
            code, out = f.call("gate", "--task", successor)
            self.test.assertNotEqual(code, REFUSED, f"{self.label}: successor {successor} unusable: {out}")
        else:
            self.test.fail(f"{self.label}: unrecognized action {key!r}; teach this test how an agent performs it")


class NextStepTests(unittest.TestCase):
    def build(self, scenario):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        f = Fixture(Path(tmp.name).resolve())
        scenario(f)
        return f

    def test_every_suggested_step_is_accepted(self):
        for scenario in SCENARIOS:
            listing = json.loads(self.build(scenario).call("gate", "--task", "one")[1])["holds"]
            self.assertTrue(listing, f"{scenario.__name__}: expected holds")
            for index, hold in enumerate(listing):
                self.assertEqual(hold["next"], CORE.render(hold["steps"]))
                for alt in range(len(hold["steps"])):
                    label = f"{scenario.__name__}/{hold['code']}/alternative {alt + 1}"
                    with self.subTest(label):
                        f = self.build(scenario)
                        follower = Follower(f, self, label)
                        follower.successor = f.unique("successor")
                        current = follower.holds()[index]
                        self.assertEqual(current["code"], hold["code"])
                        follower.follow(current["steps"][alt])

    def test_steps_name_only_known_actions(self):
        # A new action kind must be taught to Follower above, with how an agent performs it.
        known = {"change-tree", "fix-cause", "clean-up-process", "inspect-changes", "consult-source",
                 "commit-or-clean", "restore-checkpoint-tree", "owner-authorization", "continue-in",
                 "preserve-archive"}
        source = (ROOT / "barline" / "core.py").read_text()
        self.assertEqual(set(re.findall(r'do\("([a-z-]+)"', source)), known)


if __name__ == "__main__":
    unittest.main()
