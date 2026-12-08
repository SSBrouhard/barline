"""Rigor levels, typed holds, proof options, spin refusal and briefs.

Intent source: docs/reference.md, "Rigor, holds and proof", and review findings on that change.
"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

# Barline annotates nonpassing gates and runs under GitHub Actions. These tests fail them on purpose,
# so clear the flag to keep CI annotations for real failures; annotation tests set it explicitly.
os.environ.pop("GITHUB_ACTIONS", None)

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "lean.py"
SPEC = importlib.util.spec_from_file_location("barline_core_rigor", ROOT / "barline" / "core.py")
CORE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CORE)
# core.py re-exports; patch collaborators where execution looks them up.
from barline import execution as EXECUTION


class RigorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        for args in (["init", "-q"], ["config", "user.email", "test@example.invalid"],
                     ["config", "user.name", "Rigor test"]):
            self.git(*args)
        (self.repo / "source.txt").write_text("original\n")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        self.state = self.root / "session.json"
        self.call("init")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], stderr=subprocess.DEVNULL)

    def call(self, *args, code=0, raw=False):
        p = subprocess.run([sys.executable, "-B", str(CLI), "--state", str(self.state), *map(str, args)],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p.stdout if raw else json.loads(p.stdout or p.stderr)

    def contract(self, script="print('ok')", **extra):
        c = {"goal": "Check fixture behavior", "owner_request": "test fixture", "mode": "local",
             "checks": {"test": {"argv": [sys.executable, "-c", script], "timeout_seconds": 10}},
             "required_external": [], "must_happen": ["check passes"], "must_never": ["bypass checks"],
             "non_goals": ["publish"], "policy_sources": ["fixture instructions"]}
        c.update(extra)
        return c

    def start(self, c, task="one", code=0, follows=None):
        path = self.root / f"{task}.json"
        path.write_text(json.dumps(c))
        args = ["start", "--task", task, "--repo", self.repo, "--contract", path]
        if follows:
            args += ["--follows", follows]
        return self.call(*args, code=code)

    def head(self):
        return self.git("rev-parse", "HEAD").decode().strip()

    def run_check(self, task="one", code=0):
        return self.call("run", "--task", task, "--check", "test", code=code)

    def stored_contract(self, task="one"):
        return json.loads(self.state.read_text())["tasks"][task]["contract"]

    # R1: absent fields keep today's behavior and stored bytes.
    def test_contract_without_new_fields_is_unchanged(self):
        c = self.contract()
        self.start(c)
        self.assertEqual(self.stored_contract(), c)
        self.run_check()
        self.call("assess", "--task", "one", "--outcome", "met", "--evidence", "accepted")
        gate = self.call("gate", "--task", "one")
        self.assertEqual(gate["validation"], "PASS")
        self.assertEqual(gate["holds"], [])

    # R2, R4: every contract fault in one refusal.
    def test_contract_reports_every_fault_at_once(self):
        c = self.contract(rigor="careful-ish", deliverable="answer")
        del c["goal"]
        error = self.start(c, code=2)
        self.assertIn("Contract missing goal", error["faults"])
        self.assertIn("Rigor must be quick, standard or reviewed", error["faults"])
        self.assertIn("Deliverable must be change or operation", error["faults"])
        self.assertEqual(len(error["faults"]), 3)

    def test_reviewed_rigor_requires_independent_review(self):
        error = self.start(self.contract(rigor="reviewed"), code=2)
        self.assertEqual(error["faults"], ["Reviewed rigor requires independent-review in required_external"])
        self.start(self.contract(rigor="reviewed", required_external=["independent-review"]))

    def test_operation_needs_verified_readback_on_current_head(self):
        error = self.start(self.contract(deliverable="operation"), code=2)
        self.assertEqual(error["faults"], ["Operation deliverable requires operation-readback in required_external"])
        self.start(self.contract(deliverable="operation", required_external=["operation-readback"]))
        self.run_check()
        self.call("assess", "--task", "one", "--outcome", "met", "--evidence", "accepted")
        gate = self.call("gate", "--task", "one", code=1)
        self.assertEqual(gate["validation"], "BLOCKED")
        self.assertEqual([h["code"] for h in gate["holds"]], ["external-missing"])
        head = self.git("rev-parse", "HEAD").decode().strip()
        gate = self.call("receipt", "--task", "one", "--kind", "operation-readback", "--reference",
                         "https://example.invalid/status", "--head", head, "--result", "PASS",
                         "--verified-by", "status page read back")
        self.assertEqual(gate["validation"], "PASS")

    # R3: follow-ups keep rigor and operation obligations.
    def test_follow_up_cannot_lower_rigor_or_drop_operation(self):
        self.start(self.contract(rigor="reviewed", deliverable="operation",
                                 required_external=["independent-review", "operation-readback"]))
        lowered = self.contract(owner_request="follow-up", required_external=["operation-readback"],
                                deliverable="operation")
        self.assertIn("lower rigor", self.start(lowered, task="two", follows="one", code=2)["reason"])
        dropped = self.contract(owner_request="follow-up", rigor="reviewed",
                                required_external=["independent-review", "operation-readback"])
        self.assertIn("operation", self.start(dropped, task="two", follows="one", code=2)["reason"])
        kept = self.contract(owner_request="follow-up", rigor="reviewed", deliverable="operation",
                             required_external=["independent-review", "operation-readback"])
        self.start(kept, task="two", follows="one")

    def test_follow_up_may_raise_rigor(self):
        self.start(self.contract(rigor="quick"))
        self.start(self.contract(owner_request="follow-up", rigor="standard"), task="two", follows="one")

    # R5: typed holds with next commands, reasons kept.
    def test_gate_lists_every_hold_with_next_command(self):
        self.start(self.contract(required_external=["independent-review"], rigor="reviewed"))
        gate = self.call("gate", "--task", "one", code=1)
        holds = {h["code"]: h for h in gate["holds"]}
        self.assertEqual(set(holds), {"check-missing", "external-missing", "scope-unassessed"})
        self.assertTrue(all(h["kind"] == "fixed" for h in holds.values()))
        self.assertEqual(holds["check-missing"]["next"], "run --task one --check test")
        self.assertIn("receipt --task one --kind independent-review", holds["external-missing"]["next"])
        self.assertTrue(holds["scope-unassessed"]["next"].startswith("First clear check-missing"))
        self.assertEqual(gate["passing"], [])
        self.assertTrue(gate["reasons"])
        self.run_check()
        holds_after = {h["code"]: h for h in self.call("gate", "--task", "one", code=1)["holds"]}
        self.assertIn("assess --task one --outcome met", holds_after["scope-unassessed"]["next"])

    def test_passing_lists_checks_that_pass_on_this_tree(self):
        self.start(self.contract())
        self.run_check()
        gate = self.call("gate", "--task", "one", code=1)
        self.assertEqual(gate["passing"], ["test"])
        self.assertEqual([h["code"] for h in gate["holds"]], ["scope-unassessed"])

    def test_conflict_is_a_soft_hold_pointing_to_a_successor(self):
        self.start(self.contract())
        self.call("assess", "--task", "one", "--outcome", "conflict", "--evidence", "request changed")
        hold = next(h for h in self.call("gate", "--task", "one", code=1)["holds"] if h["code"] == "contract-conflict")
        self.assertEqual(hold["kind"], "soft")
        self.assertIn("start --task NEW --follows one", hold["next"])

    def test_two_failed_hypotheses_are_a_soft_hold(self):
        self.start(self.contract())
        for n in ("first cause", "second cause"):
            self.call("hypothesis", "--task", "one", "--description", n, "--result", "failed")
        hold = next(h for h in self.call("gate", "--task", "one", code=1)["holds"] if h["code"] == "hypotheses-exhausted")
        self.assertEqual(hold["kind"], "soft")
        self.assertIn("diagnose --task one", hold["next"])

    # R7: repeat runs, stop at first failure.
    def test_repeat_records_every_pass(self):
        c = self.contract()
        c["checks"]["test"]["repeat"] = 3
        self.start(c)
        e = self.run_check()
        self.assertEqual(e["status"], "PASS")
        self.assertEqual([r["phase"] for r in e["runs"]], ["repeat"] * 3)

    def test_repeat_stops_at_first_failure(self):
        counter = self.root / "count"
        script = (f"import pathlib,sys; p=pathlib.Path({str(counter)!r}); n=int(p.read_text()) if p.exists() else 0; "
                  "p.write_text(str(n+1)); sys.exit(1 if n == 1 else 0)")
        c = self.contract(script)
        c["checks"]["test"]["repeat"] = 3
        self.start(c)
        e = self.run_check(code=1)
        self.assertEqual(e["status"], "FAIL")
        self.assertEqual([r["exit_code"] for r in e["runs"]], [0, 1])
        self.assertEqual(counter.read_text(), "2")

    def test_repeat_must_be_bounded_integer(self):
        c = self.contract()
        c["checks"]["test"]["repeat"] = 0
        self.assertEqual(self.start(c, code=2)["faults"], ["Check test: repeat must be an integer from 1 to 100"])

    # R9: spin refusal per check per tree.
    def test_third_run_on_twice_failed_tree_is_refused(self):
        marker = self.root / "runs"
        self.start(self.contract(f"import pathlib,sys; p=pathlib.Path({str(marker)!r}); "
                                 "p.write_text(p.read_text() + 'x' if p.exists() else 'x'); sys.exit(1)"))
        self.run_check(code=1)
        self.run_check(code=1)
        error = self.run_check(code=2)
        self.assertIn("failed twice on this exact tree", error["reason"])
        self.assertEqual(marker.read_text(), "xx")
        spin = next(h for h in self.call("gate", "--task", "one", code=1)["holds"] if h["code"] == "spin")
        self.assertEqual(spin["kind"], "soft")
        (self.repo / "source.txt").write_text("changed\n")
        self.run_check(code=1)
        self.assertEqual(marker.read_text(), "xxx")

    def test_spin_counts_interleaved_returns_to_a_tree(self):
        self.start(self.contract("import sys; sys.exit(1)"))
        source = self.repo / "source.txt"
        self.run_check(code=1)
        source.write_text("b\n")
        self.run_check(code=1)
        source.write_text("original\n")
        self.run_check(code=1)
        self.assertIn("failed twice", self.run_check(code=2)["reason"])

    # Review finding: the documented diagnose path must actually clear spin.
    def test_diagnose_clears_spin_and_keeps_history(self):
        self.start(self.contract("import sys; sys.exit(1)"))
        self.run_check(code=1)
        self.run_check(code=1)
        self.run_check(code=2)
        fingerprint = self.call("gate", "--task", "one", code=1)["fingerprint"]
        self.call("checkpoint", "--task", "one", "--output", self.root / "cp.tar.gz", "--next", "diagnose spin")
        self.call("durable", "--task", "one", "--location", "fixture storage receipt")
        self.call("diagnose", "--task", "one", "--new-evidence", "fixture reproducer shows a new cause")
        self.call("resume", "--task", "one", "--expect", fingerprint)
        self.assertNotIn("spin", [h["code"] for h in self.call("gate", "--task", "one", code=1)["holds"]])
        self.run_check(code=1)
        self.assertEqual(len(json.loads(self.state.read_text())["tasks"]["one"]["evidence"]), 3)

    # Review finding: returning to a twice-failed tree shows spin, not a run step that would be refused.
    def test_gate_shows_spin_after_returning_to_failed_tree(self):
        self.start(self.contract("import sys; sys.exit(1)"))
        source = self.repo / "source.txt"
        self.run_check(code=1)
        self.run_check(code=1)
        source.write_text("b\n")
        self.run_check(code=1)
        source.write_text("original\n")
        holds = self.call("gate", "--task", "one", code=1)["holds"]
        codes = [h["code"] for h in holds]
        self.assertIn("spin", codes)
        self.assertNotIn("check-missing", codes)

    # Review finding: an unverified PASS on a dirty tree is missing verification, not a dirty-tree problem.
    def test_unverified_ci_receipt_on_dirty_tree_is_missing(self):
        self.start(self.contract(required_external=["repo-ci"]))
        (self.repo / "scratch.txt").write_text("dirty\n")
        head = self.git("rev-parse", "HEAD").decode().strip()
        gate = self.call("receipt", "--task", "one", "--kind", "repo-ci", "--reference", "pending run",
                         "--head", head, "--result", "PASS")
        codes = [h["code"] for h in gate["holds"]]
        self.assertIn("external-missing", codes)
        self.assertNotIn("dirty-for-ci", codes)

    def test_non_string_external_requirement_is_a_fault(self):
        error = self.start(self.contract(required_external=[{}]), code=2)
        self.assertEqual(error["faults"], ["External requirements must be a list of names"])

    # Review decision: in PR mode the final adversarial review is the reviewed rigor's review.
    def test_reviewed_pr_task_uses_final_adversarial_review(self):
        self.start(self.contract(mode="pr", rigor="reviewed",
                                 required_external=["repo-ci", "final-adversarial-review"]))

    def test_repeat_stops_when_a_run_changes_the_tree(self):
        source = self.repo / "source.txt"
        c = self.contract(f"import pathlib; p=pathlib.Path({str(source)!r}); "
                          "p.write_text('x\\n' if p.read_text() == 'original\\n' else 'original\\n')")
        c["checks"]["test"]["repeat"] = 2
        self.start(c)
        e = self.run_check(code=1)
        self.assertEqual(e["status"], "INCONCLUSIVE")
        self.assertEqual(len(e["runs"]), 1)

    def test_run_waits_for_processes_the_check_started(self):
        marker = self.root / "child-finished"
        child = f"import time,pathlib; time.sleep(0.5); pathlib.Path({str(marker)!r}).write_text('done')"
        self.start(self.contract(f"import subprocess,sys; subprocess.Popen([sys.executable, '-c', {child!r}])"))
        e = self.run_check()
        self.assertEqual(e["status"], "PASS")
        self.assertTrue(marker.exists())

    def test_leftover_process_past_timeout_blocks(self):
        child = "import time; time.sleep(30)"
        c = self.contract(f"import subprocess,sys; subprocess.Popen([sys.executable, '-c', {child!r}])")
        c["checks"]["test"]["timeout_seconds"] = 1
        self.start(c)
        e = self.run_check(code=1)
        self.assertEqual(e["status"], "BLOCKED")

    def test_conflicted_task_only_points_to_its_successor(self):
        self.start(self.contract())
        self.call("assess", "--task", "one", "--outcome", "conflict", "--evidence", "request changed")
        holds = self.call("gate", "--task", "one", code=1)["holds"]
        self.assertEqual([h["code"] for h in holds], ["contract-conflict"])

    def test_paused_task_steps_name_the_admission_hold_first(self):
        self.start(self.contract())
        self.call("checkpoint", "--task", "one", "--output", self.root / "cp.tar.gz", "--next", "pause")
        hold = next(h for h in self.call("gate", "--task", "one", code=1)["holds"] if h["code"] == "check-missing")
        self.assertTrue(hold["next"].startswith("First clear paused"), hold["next"])

    def test_non_object_contract_reports_faults(self):
        self.assertEqual(self.start([], code=2)["faults"], ["Contract must be a JSON object"])

    # Review finding: a tree change seen between repeats is final, even if a later snapshot matches again.
    def test_repeat_change_seen_midway_is_inconclusive(self):
        c = self.contract()
        c["checks"]["test"]["repeat"] = 3
        self.start(c)
        state = json.loads(self.state.read_text())
        real = CORE.snapshot
        calls = []
        def flicker(repo, readonly=False):
            result = real(repo, readonly)
            calls.append(1)
            if len(calls) == 2:
                result = dict(result, fingerprint="moved")
            return result
        with mock.patch.object(EXECUTION, "snapshot", side_effect=flicker):
            e = CORE.execute(state, state["tasks"]["one"], "test", self.state, task_id="one")
        self.assertEqual(e["status"], "INCONCLUSIVE")
        self.assertEqual(len(e["runs"]), 1)

    # Review finding: one deadline covers ledger saves, the leader and its group.
    def test_timeout_includes_time_spent_saving(self):
        e = {}
        def slow_save(path, value):
            time.sleep(0.3)
        with open(self.root / "log", "wb") as out, mock.patch.object(EXECUTION, "save", side_effect=slow_save):
            rc, detail = CORE.launch([sys.executable, "-c", "import time; time.sleep(0.2)"], self.repo, out, 0.1,
                                     e, {}, self.state)
        self.assertIsNone(rc)
        self.assertTrue(detail)

    # Review finding: a superseded task's only real step is its successor.
    def test_superseded_task_shows_only_its_successor(self):
        self.start(self.contract())
        self.call("assess", "--task", "one", "--outcome", "conflict", "--evidence", "request changed")
        self.start(self.contract(owner_request="follow-up"), task="two", follows="one")
        holds = self.call("gate", "--task", "one", code=1)["holds"]
        self.assertEqual([h["code"] for h in holds], ["superseded"])

    def test_paused_and_exhausted_task_diagnoses_before_resuming(self):
        self.start(self.contract())
        for n in ("first cause", "second cause"):
            self.call("hypothesis", "--task", "one", "--description", n, "--result", "failed")
        self.call("checkpoint", "--task", "one", "--output", self.root / "cp.tar.gz", "--next", "pause")
        holds = {h["code"]: h for h in self.call("gate", "--task", "one", code=1)["holds"]}
        self.assertTrue(holds["paused"]["next"].startswith("diagnose --task one"), holds["paused"]["next"])
        self.assertTrue(holds["hypotheses-exhausted"]["next"].startswith("diagnose --task one"))
        # The paused steps diagnose first and end by resuming, so clearing them clears both.
        self.assertTrue(holds["check-missing"]["next"].startswith("First clear paused"))

    # fail_first is shelved in favor of guidance; a contract naming it must not believe it ran.
    def test_fail_first_is_refused(self):
        c = self.contract()
        c["checks"]["test"]["fail_first"] = {"commit": "a" * 40, "paths": ["checks"]}
        self.assertEqual(self.start(c, code=2)["faults"], ["Check test: fail_first is not supported by this version"])

    # Review finding: a group that ends during the last wait still has to end before the deadline.
    def test_group_ending_after_deadline_is_a_timeout(self):
        real_sleep = time.sleep
        alive = iter([True, False])
        slow = []
        def group_alive(group):
            # Only the drain wait is slowed; subprocess's own wait also calls time.sleep.
            slow.append(True)
            return next(alive)
        with open(self.root / "log", "wb") as out, \
                mock.patch.object(EXECUTION, "group_alive", side_effect=group_alive), \
                mock.patch.object(EXECUTION, "save"), \
                mock.patch.object(CORE.time, "sleep", side_effect=lambda seconds: real_sleep(0.3 if slow else seconds)):
            rc, detail = CORE.launch([sys.executable, "-c", "pass"], self.repo, out, 0.2, {}, {}, self.state)
        self.assertIsNone(rc)
        self.assertTrue(detail)

    # Review finding: a PASS an older release recorded for a repeat check ran it only once.
    def test_repeat_pass_without_its_runs_does_not_count(self):
        c = self.contract()
        c["checks"]["test"]["repeat"] = 3
        self.start(c)
        fingerprint = self.call("gate", "--task", "one", code=1)["fingerprint"]
        state = json.loads(self.state.read_text())
        state["tasks"]["one"]["evidence"].append({"attempt_id": "check-old", "check": "test", "status": "PASS",
            "exit_code": 0, "argv": c["checks"]["test"]["argv"], "expected_exit": 0, "fingerprint": fingerprint,
            "head": self.head(), "log": str(self.root / "old.log"), "detail": "", "environment": {}, "time": 0})
        self.state.write_text(json.dumps(state))
        self.call("assess", "--task", "one", "--outcome", "met", "--evidence", "accepted", code=2)
        gate = self.call("gate", "--task", "one", code=1)
        self.assertNotEqual(gate["validation"], "PASS")
        self.assertEqual(gate["missing"], ["test"])

    def test_timed_out_repeat_run_is_recorded(self):
        c = self.contract("import time; time.sleep(5)")
        c["checks"]["test"].update(repeat=2, timeout_seconds=0.5)
        self.start(c)
        e = self.run_check(code=1)
        self.assertEqual(e["status"], "BLOCKED")
        self.assertEqual(len(e["runs"]), 1)
        self.assertIsNone(e["runs"][0]["exit_code"])
        self.assertTrue(e["runs"][0]["detail"])

    # Review finding: a contract frozen by an older release that ignored these fields cannot pass now.
    def test_stored_contract_invalid_for_this_version_is_refused(self):
        self.start(self.contract())
        for change in ({"rigor": "reviewed"}, {"deliverable": "operation"}, {"checks": {"test": {
                **self.contract()["checks"]["test"], "fail_first": {"commit": "x", "paths": ["t"]}}}}):
            with self.subTest(change=change):
                state = json.loads(self.state.read_text())
                state["tasks"]["one"]["contract"] = {**self.contract(), **change}
                self.state.write_text(json.dumps(state))
                self.assertIn("Stored contract is invalid", self.run_check(code=2)["reason"])
                self.call("assess", "--task", "one", "--outcome", "met", "--evidence", "accepted", code=2)
                gate = self.call("gate", "--task", "one", code=1)
                self.assertEqual(gate["validation"], "BLOCKED")
                self.assertEqual([h["code"] for h in gate["holds"]], ["contract-invalid"])
        follow = self.contract(owner_request="owner approved a valid successor", rigor="reviewed",
                               required_external=["independent-review"])
        self.start(follow, task="two", follows="one")

    # Review finding: the expected exit comes from the frozen contract, not the evidence's own claim.
    def test_repeat_pass_must_match_frozen_expected_exit(self):
        c = self.contract("import sys; sys.exit(7)")
        c["checks"]["test"].update(repeat=2, expected_exit=7)
        self.start(c)
        fingerprint = self.call("gate", "--task", "one", code=1)["fingerprint"]
        state = json.loads(self.state.read_text())
        state["tasks"]["one"]["evidence"].append({"attempt_id": "check-x", "check": "test", "status": "PASS",
            "exit_code": 0, "argv": c["checks"]["test"]["argv"], "expected_exit": 0, "fingerprint": fingerprint,
            "head": self.head(), "log": str(self.root / "x.log"), "detail": "", "environment": {}, "time": 0,
            "runs": [{"phase": "repeat", "exit_code": 0}, {"phase": "repeat", "exit_code": 0}]})
        self.state.write_text(json.dumps(state))
        self.assertEqual(self.call("gate", "--task", "one", code=1)["missing"], ["test"])
        self.assertEqual(self.run_check()["status"], "PASS")
        self.assertEqual(self.call("gate", "--task", "one", code=1)["passing"], ["test"])

    # Review finding: a lead killed mid-run must still leave that run on record.
    def test_started_repeat_run_is_on_record_before_it_finishes(self):
        c = self.contract()
        c["checks"]["test"]["repeat"] = 2
        self.start(c)
        seen = []
        def launch(argv, cwd, out, timeout, e, s, state_path):
            CORE.save(state_path, s)
            seen.append(json.loads(state_path.read_text())["tasks"]["one"]["evidence"][-1]["runs"])
            return 0, ""
        s = json.loads(self.state.read_text())
        with mock.patch.object(EXECUTION, "launch", side_effect=launch):
            CORE.execute(s, s["tasks"]["one"], "test", self.state, "one")
        self.assertEqual([len(runs) for runs in seen], [1, 2])
        self.assertIsNone(seen[0][0]["exit_code"])
        self.assertEqual(s["tasks"]["one"]["evidence"][-1]["runs"],
                         [{"phase": "repeat", "exit_code": 0}, {"phase": "repeat", "exit_code": 0}])

    # Review finding: run refuses a twice-failed tree, so the gate must not also offer a rerun.
    def test_spun_failed_check_shows_only_spin(self):
        self.start(self.contract("import sys; sys.exit(1)"))
        self.run_check(code=1)
        self.run_check(code=1)
        gate = self.call("gate", "--task", "one", code=1)
        self.assertEqual(gate["failed"], ["test"])
        codes = [h["code"] for h in gate["holds"]]
        self.assertIn("spin", codes)
        self.assertNotIn("check-failed", codes)

    # Review finding: after checkpointing for spin, the step is diagnose while paused, not resume first.
    def test_paused_spin_points_to_diagnose(self):
        self.start(self.contract("import sys; sys.exit(1)"))
        self.run_check(code=1)
        self.run_check(code=1)
        self.call("checkpoint", "--task", "one", "--output", self.root / "cp.tar.gz", "--next", "diagnose spin")
        spin = next(h for h in self.call("gate", "--task", "one", code=1)["holds"] if h["code"] == "spin")
        self.assertTrue(spin["next"].startswith("diagnose --task one"), spin["next"])
        self.call("diagnose", "--task", "one", "--new-evidence", "fixture reproducer shows a new cause")
        self.assertNotIn("spin", [h["code"] for h in self.call("gate", "--task", "one", code=1)["holds"]])

    # Review finding: an older ledger may hold a later non-FAIL attempt on a twice-failed tree.
    def test_spun_tree_with_later_blocked_attempt_shows_spin(self):
        self.start(self.contract("import sys; sys.exit(1)"))
        self.run_check(code=1)
        self.run_check(code=1)
        state = json.loads(self.state.read_text())
        evidence = state["tasks"]["one"]["evidence"]
        evidence.append({**evidence[-1], "attempt_id": "check-late", "status": "BLOCKED", "exit_code": None})
        self.state.write_text(json.dumps(state))
        holds = self.call("gate", "--task", "one", code=1)["holds"]
        self.assertEqual([h["code"] for h in holds if h["code"] in ("spin", "check-blocked")], ["spin"])
        self.assertTrue(holds[0]["next"].startswith("Verify and clean up its owned process"), holds[0]["next"])

    # Review finding: observe must report the contract-invalid hold rather than fail to observe.
    def test_observe_reports_invalid_stored_contract_as_a_hold(self):
        self.start(self.contract())
        state = json.loads(self.state.read_text())
        state["tasks"]["one"]["contract"]["rigor"] = "reviewed"
        self.state.write_text(json.dumps(state))
        result = self.call("observe", "--task", "one")
        self.assertEqual(result["validation"], "BLOCKED")
        self.assertEqual([h["code"] for h in result["holds"]], ["contract-invalid"])

    # Review finding: resume refuses a moved tree, so the paused step says to restore it first.
    def test_paused_hold_names_tree_restore_when_tree_moved(self):
        self.start(self.contract())
        self.call("checkpoint", "--task", "one", "--output", self.root / "cp.tar.gz", "--next", "pause")
        (self.repo / "source.txt").write_text("moved\n")
        hold = next(h for h in self.call("gate", "--task", "one", code=1)["holds"] if h["code"] == "paused")
        self.assertTrue(hold["next"].startswith("Restore the checkpoint tree"), hold["next"])

    # R10, R11: briefs carry only matching guidance and never write the ledger.
    def brief(self, role, task="one"):
        return self.call("brief", "--task", task, "--role", role, raw=True)

    def test_quick_change_lead_brief(self):
        self.start(self.contract(rigor="quick"))
        text = self.brief("lead")
        self.assertIn("## Report shape", text)
        self.assertNotIn("## Reviewed ordering", text)
        self.assertNotIn("## Operation readback", text)
        self.assertNotIn("## Reviewing tests", text)
        self.assertNotIn("roles:", text)

    def test_reviewed_reviewer_brief(self):
        self.start(self.contract(rigor="reviewed", required_external=["independent-review"]))
        text = self.brief("reviewer")
        self.assertIn("## Sorting findings", text)
        self.assertIn("## Reviewed ordering", text)
        self.assertIn("## Reviewing tests", text)
        self.assertNotIn("## Report shape", text)

    def test_operation_brief(self):
        self.start(self.contract(deliverable="operation", required_external=["operation-readback"]))
        self.assertIn("## Operation readback", self.brief("lead"))

    def test_brief_does_not_write_ledger(self):
        self.start(self.contract())
        before = self.state.read_bytes()
        self.brief("child")
        self.assertEqual(self.state.read_bytes(), before)

    # R12: the always-loaded guide stays short.
    def test_agent_guide_stays_within_word_cap(self):
        self.assertLessEqual(len((ROOT / "AGENT.md").read_text().split()), 1200)

    def test_gate_never_passes_with_holds_and_assess_met_is_gated(self):
        self.start(self.contract())
        # assess met refused before checks pass.
        self.call("assess", "--task", "one", "--outcome", "met", "--evidence", "too early", code=2)
        self.run_check()
        # assess met refused when hypotheses exhausted; gate cannot PASS either.
        for n in ("cause 1", "cause 2"):
            self.call("hypothesis", "--task", "one", "--description", n, "--result", "failed")
        self.call("assess", "--task", "one", "--outcome", "met", "--evidence", "exhausted", code=2)
        gate = self.call("gate", "--task", "one", code=1)
        self.assertEqual(gate["validation"], "BLOCKED")
        self.assertIn("hypotheses-exhausted", [h["code"] for h in gate["holds"]])
        # Even if assessed before exhausting or pausing, gate never returns PASS/exit 0 while holds exist.
        self.start(self.contract(), task="two")
        self.run_check(task="two")
        self.call("assess", "--task", "two", "--outcome", "met", "--evidence", "verified")
        self.assertEqual(self.call("gate", "--task", "two")["validation"], "PASS")
        cp = self.root / "two.tgz"
        self.call("checkpoint", "--task", "two", "--output", cp, "--next", "paused work")
        paused_gate = self.call("gate", "--task", "two", code=1)
        self.assertEqual(paused_gate["validation"], "BLOCKED")
        self.assertEqual([h["code"] for h in paused_gate["holds"]], ["paused"])
        self.call("assess", "--task", "two", "--outcome", "met", "--evidence", "while paused", code=2)
        # Deleted archive blocks resume even after durable confirmation.
        self.call("durable", "--task", "two", "--location", "receipt")
        cp.unlink()
        self.call("resume", "--task", "two", "--expect", paused_gate["fingerprint"], code=2)

    def test_external_receipt_does_not_revive_on_tree_revert(self):
        self.start(self.contract(deliverable="operation", required_external=["operation-readback"]))
        self.run_check()
        self.call("assess", "--task", "one", "--outcome", "met", "--evidence", "verified")
        head = self.head()
        self.call("receipt", "--task", "one", "--kind", "operation-readback",
                  "--reference", "https://example.invalid/1", "--head", head,
                  "--result", "PASS", "--verified-by", "live check")
        self.assertEqual(self.call("gate", "--task", "one")["validation"], "PASS")
        (self.repo / "source.txt").write_text("changed\n")
        self.call("receipt", "--task", "one", "--kind", "operation-readback",
                  "--reference", "https://example.invalid/2", "--head", head,
                  "--result", "FAIL", "--verified-by", "live check")
        (self.repo / "source.txt").write_text("original\n")
        self.run_check()
        gate = self.call("gate", "--task", "one", code=1)
        self.assertEqual(gate["validation"], "BLOCKED")
        self.assertIn("external-missing", [h["code"] for h in gate["holds"]])

    def test_mutating_failure_still_counts_toward_spin(self):
        c = self.contract("import pathlib, sys; pathlib.Path('gen.txt').write_text('x'); sys.exit(1)")
        self.start(c)
        self.assertEqual(self.run_check(code=1)["status"], "INCONCLUSIVE")
        (self.repo / "gen.txt").unlink()
        self.assertEqual(self.run_check(code=1)["status"], "INCONCLUSIVE")
        (self.repo / "gen.txt").unlink()
        err = self.run_check(code=2)
        self.assertIn("failed twice", err["reason"])

    def test_strict_validation_rejects_blank_inputs_bad_ledger_and_superseded_mutations(self):
        # Weak contract fields rejected.
        bad_c = self.contract(goal="   ", owner_request=123, policy_sources=42, must_happen=None)
        err = self.start(bad_c, code=2)
        self.assertGreaterEqual(len(err["faults"]), 4)
        # Invalid task IDs rejected.
        c_path = self.root / "bad-task-contract.json"
        c_path.write_text(json.dumps(self.contract()))
        for bad_id in ("", "   ", "-flag", "../escape", "a/b"):
            self.call("start", f"--task={bad_id}", "--repo", self.repo, "--contract", c_path, code=2)
        # Non-dict ledger returns exit 2 JSON, never AttributeError traceback.
        bad_state = self.root / "bad.json"
        bad_state.write_text("[]")
        p = subprocess.run([sys.executable, "-B", str(CLI), "--state", str(bad_state), "status", "--task", "one"],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)
        self.assertEqual(json.loads(p.stderr)["status"], "BLOCKED")
        # init inside git repo refused.
        p_in = subprocess.run([sys.executable, "-B", str(CLI), "--state", str(self.repo / "inside.json"), "init"],
                              capture_output=True, text=True)
        self.assertEqual(p_in.returncode, 2)
        self.assertFalse((self.repo / "inside.json").exists())
        # Blank next/location/description and whitespace-padded duplicate diagnosis rejected.
        self.start(self.contract())
        self.call("hypothesis", "--task", "one", "--description", "   ", "--result", "failed", code=2)
        self.call("park", "--task", "one", "--next", "   ", code=2)
        self.call("checkpoint", "--task", "one", "--output", self.root / "blank.tgz", "--next", "   ", code=2)
        self.call("checkpoint", "--task", "one", "--output", self.root / "ok.tgz", "--next", "valid pause")
        self.call("durable", "--task", "one", "--location", "   ", code=2)
        self.call("diagnose", "--task", "one", "--new-evidence", "root cause")
        self.call("diagnose", "--task", "one", "--new-evidence", "root cause  ", code=2)
        # Superseded task refuses further mutations.
        self.start(self.contract(owner_request="owner follow-up"), task="two", follows="one")
        self.call("park", "--task", "one", "--next", "late note", code=2)
        self.call("hypothesis", "--task", "one", "--description", "late", "--result", "failed", code=2)
        self.call("diagnose", "--task", "one", "--new-evidence", "late evidence", code=2)

    def test_quick_start_inline_auto_init_stdin_state_placement_env_tasks_and_version(self):
        # --version works without --state.
        ver = subprocess.run([sys.executable, "-B", str(CLI), "--version"], capture_output=True, text=True)
        self.assertEqual(ver.returncode, 0, ver.stderr)
        self.assertIn("barline", ver.stdout)

        # Inline quick-start auto-initializes a new ledger and accepts --state after the subcommand.
        quick_state = self.root / "quick-session.json"
        p = subprocess.run([
            sys.executable, "-B", str(CLI), "start", "--state", str(quick_state),
            "--task", "fix", "--repo", str(self.repo),
            "--goal", "Fix off-by-one", "--check", f"test={sys.executable} -c 'print(1)'",
        ], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(quick_state.is_file())
        stored = json.loads(quick_state.read_text())["tasks"]["fix"]["contract"]
        self.assertEqual(stored["rigor"], "quick")
        self.assertEqual(stored["mode"], "local")
        self.assertEqual(stored["checks"]["test"]["timeout_seconds"], 120)

        # Inline quick-start refuses standard/reviewed/pr (requires full contract JSON).
        for bad_flags in (["--rigor", "standard"], ["--rigor", "reviewed"], ["--mode", "pr"]):
            bad = subprocess.run([
                sys.executable, "-B", str(CLI), "--state", str(quick_state), "start",
                "--task", "bad", "--repo", str(self.repo), "--goal", "g", "--check", "t=true", *bad_flags,
            ], capture_output=True, text=True)
            self.assertEqual(bad.returncode, 2, bad.stdout + bad.stderr)

        # BARLINE_STATE env var lets commands omit --state, and `tasks` lists tasks without writing.
        env = dict(os.environ, BARLINE_STATE=str(quick_state))
        before = quick_state.read_bytes()
        listing = subprocess.run([sys.executable, "-B", str(CLI), "tasks"], capture_output=True, text=True, env=env)
        self.assertEqual(listing.returncode, 0, listing.stderr)
        tasks_data = json.loads(listing.stdout)
        self.assertEqual([item["task"] for item in tasks_data["tasks"]], ["fix"])
        self.assertEqual(quick_state.read_bytes(), before)

        # --contract - reads contract JSON from stdin.
        p_stdin = subprocess.run([
            sys.executable, "-B", str(CLI), "start", "--task", "from-stdin",
            "--repo", str(self.repo), "--contract", "-",
        ], input=json.dumps(self.contract()), capture_output=True, text=True, env=env)
        self.assertEqual(p_stdin.returncode, 0, p_stdin.stdout + p_stdin.stderr)
        listing2 = json.loads(subprocess.check_output([sys.executable, "-B", str(CLI), "tasks"], text=True, env=env))
        self.assertEqual([item["task"] for item in listing2["tasks"]], ["fix", "from-stdin"])

        # Bare --check CMD containing '=' is not misparsed as NAME=CMD.
        p_eq = subprocess.run([
            sys.executable, "-B", str(CLI), "--state", str(quick_state), "start",
            "--task", "eq-check", "--repo", str(self.repo),
            "--goal", "Handle = in command", "--check", f"{sys.executable} -c 'x=1; print(x)'",
        ], capture_output=True, text=True)
        self.assertEqual(p_eq.returncode, 0, p_eq.stdout + p_eq.stderr)
        self.assertIn("check", json.loads(quick_state.read_text())["tasks"]["eq-check"]["contract"]["checks"])

        # --rigor/--mode/--timeout with --contract are refused instead of silently ignored.
        c_file = self.root / "explicit.json"
        c_file.write_text(json.dumps(self.contract()))
        p_mix = subprocess.run([
            sys.executable, "-B", str(CLI), "--state", str(quick_state), "start",
            "--task", "mix", "--repo", str(self.repo), "--contract", str(c_file), "--rigor", "reviewed",
        ], capture_output=True, text=True)
        self.assertEqual(p_mix.returncode, 2)

        # status/gate never refresh .git/index (readonly=True prevents index.lock races with running checks).
        idx = self.repo / ".git" / "index"
        (self.repo / "source.txt").touch()
        idx_before = (idx.stat().st_mtime_ns, idx.read_bytes())
        subprocess.check_call([sys.executable, "-B", str(CLI), "--state", str(quick_state),
                               "status", "--task", "fix"], stdout=subprocess.DEVNULL)
        self.assertEqual((idx.stat().st_mtime_ns, idx.read_bytes()), idx_before)

        # `tasks` returns clean exit 2 JSON on non-dict task records.
        corrupt_state = self.root / "corrupt-tasks.json"
        corrupt_state.write_text(json.dumps({"version": 2, "tasks": {"bad": []}, "events": []}))
        p_corrupt = subprocess.run([sys.executable, "-B", str(CLI), "--state", str(corrupt_state), "tasks"],
                                   capture_output=True, text=True)
        self.assertEqual(p_corrupt.returncode, 2)
        self.assertEqual(json.loads(p_corrupt.stderr)["status"], "BLOCKED")

        # Importing barline stays lazy: importlib.metadata is not loaded until __version__ is read.
        lazy_check = subprocess.check_output([
            sys.executable, "-B", "-c",
            f"import sys; sys.path.insert(0, {str(ROOT)!r}); import barline; "
            "print('importlib.metadata' in sys.modules)"
        ], text=True).strip()
        self.assertEqual(lazy_check, "False")

    def test_version_ignores_unrelated_pyproject(self):
        # A pyproject.toml beside an installed package (for example dropped into site-packages)
        # must not supply barline's version unless it is barline's own.
        with tempfile.TemporaryDirectory() as tmp:
            site = Path(tmp)
            (site / "barline").mkdir()
            (site / "barline" / "__init__.py").write_text((ROOT / "barline" / "__init__.py").read_text())
            (site / "pyproject.toml").write_text('[project]\nname = "other"\nversion = "9.9.9"\n')
            code = f"import sys; sys.path.insert(0, {str(site)!r}); import barline; print(barline.__version__)"
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            # -S skips site-packages, so an installed barline cannot answer and the fallback is used.
            found = subprocess.check_output([sys.executable, "-B", "-S", "-c", code], text=True, env=env).strip()
            self.assertNotEqual(found, "9.9.9")
            (site / "pyproject.toml").write_text('[project]\nname = "barline"\nversion = "9.9.9"\n')
            found = subprocess.check_output([sys.executable, "-B", "-S", "-c", code], text=True, env=env).strip()
            self.assertEqual(found, "9.9.9")

    def test_github_actions_annotations_name_each_blocker_on_stderr(self):
        state = self.root / "annotate.json"
        env = {**os.environ, "GITHUB_ACTIONS": "true"}
        def cli(*args, env=env):
            return subprocess.run([sys.executable, "-B", str(CLI), "--state", str(state), *args],
                                  capture_output=True, text=True, env=env)
        self.assertEqual(cli("start", "--task", "fix", "--repo", str(self.repo), "--goal", "Fix it",
                             "--check", "test=false").returncode, 0)
        run = cli("run", "--task", "fix", "--check", "test")
        self.assertEqual(run.returncode, 1)
        self.assertEqual(json.loads(run.stdout)["status"], "FAIL")  # stdout stays one JSON document
        self.assertRegex(run.stderr, r"^::error title=Barline check test::FAIL \(exit 1\)\. Log: \S+\n$")
        gate = cli("gate", "--task", "fix")
        holds = json.loads(gate.stdout)["holds"]
        lines = gate.stderr.splitlines()
        self.assertEqual(len(lines), len(holds))
        for line, h in zip(lines, holds, strict=True):
            self.assertTrue(line.startswith(f"::error title=Barline {h['code']}::{h['message']}. Next: "), line)
        quiet = {k: v for k, v in os.environ.items() if k != "GITHUB_ACTIONS"}
        self.assertEqual(cli("gate", "--task", "fix", env=quiet).stderr, "")
        # Values are percent-encoded so a newline or comma cannot end the command or add a property.
        self.assertEqual(CORE._command_value("50% a\nb\r"), "50%25 a%0Ab%0D")
        self.assertEqual(CORE._command_value("a:b,c", prop=True), "a%3Ab%2Cc")

    def test_pr_mode_holds_until_head_is_pushed(self):
        state = self.root / "pr.json"
        contract = self.root / "pr-contract.json"
        contract.write_text(json.dumps({
            "goal": "g", "owner_request": "o", "mode": "pr",
            "checks": {"test": {"argv": ["true"], "timeout_seconds": 10}},
            "required_external": ["repo-ci", "final-adversarial-review"], "must_happen": ["x"],
            "must_never": ["y"], "non_goals": ["z"], "policy_sources": ["p"]}))
        def gate():
            out = subprocess.run([sys.executable, "-B", str(CLI), "--state", str(state), "gate", "--task", "pr"],
                                 capture_output=True, text=True).stdout
            return [h["message"] for h in json.loads(out)["holds"] if h["code"] == "unpushed"]
        subprocess.check_call([sys.executable, "-B", str(CLI), "--state", str(state), "init"], stdout=subprocess.DEVNULL)
        subprocess.check_call([sys.executable, "-B", str(CLI), "--state", str(state), "start", "--task", "pr",
                               "--repo", str(self.repo), "--contract", str(contract)], stdout=subprocess.DEVNULL)
        branch = self.git("symbolic-ref", "--short", "HEAD").decode().strip()
        self.assertEqual(gate(), [f"Branch {branch} has no upstream branch"])
        subprocess.check_call(["git", "init", "-q", "--bare", str(self.root / "remote.git")])
        self.git("remote", "add", "origin", str(self.root / "remote.git"))
        self.git("push", "-q", "-u", "origin", "HEAD")
        self.assertEqual(gate(), [])
        self.git("commit", "-q", "--allow-empty", "-m", "local only")
        self.assertEqual(gate(), ["HEAD is 1 commit ahead of its upstream branch"])
        self.git("checkout", "-q", "--detach")
        self.assertEqual(gate(), ["HEAD is detached; PR work needs a branch pushed to its upstream"])

    def test_every_command_has_help(self):
        out = subprocess.check_output([sys.executable, "-B", str(CLI), "--help"], text=True)
        listed = out.split("positional arguments:", 1)[1].split("options:", 1)[0]
        for name in ("init", "tasks", "observe", "start", "status", "gate", "run", "assess", "hypothesis",
                     "park", "checkpoint", "durable", "resume", "receipt", "brief", "diagnose"):
            self.assertRegex(listed, rf"(?m)^    {name} +\S", f"{name} has no --help description")
        hook = subprocess.check_output([sys.executable, "-B", "-m", "barline.hook", "--help"], text=True, cwd=ROOT)
        for name in ("install", "doctor", "uninstall", "enroll", "unenroll", "list", "handoff", "native"):
            self.assertRegex(hook, rf"(?m)^  {name} +\S")
        self.assertNotIn("_evaluate", hook)


if __name__ == "__main__":
    unittest.main()
