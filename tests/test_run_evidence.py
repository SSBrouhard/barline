"""Which evidence the gate accepts, checked through the real command line."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

CLI = Path(__file__).resolve().parents[1] / "lean.py"


class RunEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "session.json"
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Run evidence test")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], stderr=subprocess.DEVNULL, text=True)

    def commit(self, **files):
        for name, text in files.items():
            (self.repo / name.replace("__", ".")).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture")

    def command(self, *args, state=None):
        return [sys.executable, "-B", str(CLI), "--state", str(state or self.state), *map(str, args)]

    def call(self, *args, code=0, state=None):
        p = subprocess.run(self.command(*args, state=state), capture_output=True, text=True)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return json.loads(p.stdout or p.stderr)

    def quick(self, check, code=0, state=None):
        return self.call("start", "--task", "t", "--repo", self.repo, "--goal", "g", "--check", check,
                         code=code, state=state)

    def pass_checks(self, check="c"):
        self.assertEqual(self.call("run", "--task", "t", "--check", check)["status"], "PASS")
        self.call("assess", "--task", "t", "--outcome", "met", "--evidence", "fixture")

    def codes(self, code=1):
        return [h["code"] for h in self.call("gate", "--task", "t", code=code)["holds"]]

    def start_pr(self, *argv, **check):
        contract = self.root / "contract.json"
        contract.write_text(json.dumps({
            "goal": "g", "owner_request": "o", "mode": "pr",
            "checks": {"c": {"argv": list(argv), "timeout_seconds": 10, **check}},
            "required_external": ["repo-ci", "final-adversarial-review"], "must_happen": ["x"],
            "must_never": ["y"], "non_goals": ["z"], "policy_sources": ["p"]}))
        self.call("init")
        self.call("start", "--task", "t", "--repo", self.repo, "--contract", contract)

    def receipts(self):
        head = self.git("rev-parse", "HEAD").strip()
        for kind in ("repo-ci", "final-adversarial-review"):
            self.call("receipt", "--task", "t", "--kind", kind, "--reference", "https://example.invalid/1",
                      "--head", head, "--result", "PASS", "--verified-by", "fixture")

    def add_remote(self):
        subprocess.check_call(["git", "init", "-q", "--bare", str(self.root / "remote.git")])
        self.git("remote", "add", "origin", str(self.root / "remote.git"))

    def test_runs_from_two_ledgers_take_turns_on_one_checkout(self):
        # The second ledger's check edits a source file while it runs, as a mutation test does.
        self.commit(v__txt="broken\n")
        started, patch = self.root / "started", self.root / "patch.py"
        patch.write_text("import pathlib, sys, time\np = pathlib.Path('v.txt'); old = p.read_text()\n"
                         "p.write_text('fixed\\n'); pathlib.Path(sys.argv[1]).touch(); time.sleep(3); p.write_text(old)\n")
        other = self.root / "other.json"
        self.quick(f"c={sys.executable} -c \"import sys; sys.exit('fixed' not in open('v.txt').read())\"")
        self.quick(f"patch={sys.executable} {patch} {started}", state=other)
        p = subprocess.Popen(self.command("run", "--task", "t", "--check", "patch", state=other),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 10
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(started.exists())
            refused = self.call("run", "--task", "t", "--check", "c", code=2)
            self.assertIn("already running", refused["reason"])
        finally:
            p.wait(timeout=15)
        self.assertEqual(self.call("run", "--task", "t", "--check", "c", code=1)["status"], "FAIL")

    def test_inline_check_asks_for_an_explicit_shell(self):
        self.commit(a__txt="x\n")
        for spec in ("true && false", "echo ok; exit 1", "echo built | grep nope", "echo a\nfalse",
                     "true||false", "echo x > out.txt", "true & false"):
            with self.subTest(spec=spec):
                self.assertIn("shell operator", self.quick("c=" + spec, code=2)["reason"])
                self.assertFalse(self.state.exists())
        # Quoted or escaped characters are ordinary arguments, and an explicit shell still works.
        for index, spec in enumerate(("echo 'a && b' \"c | d\" e\\;f", "sh -c 'true && true'")):
            with self.subTest(spec=spec):
                self.call("start", "--task", f"ok-{index}", "--repo", self.repo, "--goal", "g", "--check", spec)
        self.assertEqual(self.call("run", "--task", "ok-0", "--check", "check")["argv"],
                         ["echo", "a && b", "c | d", "e;f"])

    def test_case_only_rename_needs_a_new_run(self):
        self.commit(mod__py="X = 1\n", use__py="import mod\n")
        if not (self.repo / "MOD.py").exists():
            self.skipTest("needs a case-insensitive filesystem")
        self.git("config", "core.ignorecase", "true")
        self.quick(f"c={sys.executable} -B use.py")
        self.pass_checks()
        self.assertEqual(self.codes(code=0), [])
        os.rename(self.repo / "mod.py", self.repo / "Mod.py")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertIn("check-missing", self.codes())
        self.assertEqual(self.call("run", "--task", "t", "--check", "c", code=1)["status"], "FAIL")
        # The archive stores Git's names, so it could not be restored to this tree.
        refused = self.call("checkpoint", "--task", "t", "--output", self.root / "cp.tar.gz", "--next", "n", code=2)
        self.assertIn("mod.py is Mod.py on disk", refused["reason"])
        os.rename(self.repo / "Mod.py", self.repo / "mod.py")
        self.pass_checks()
        self.assertEqual(self.codes(code=0), [])

    def test_directory_case_rename_changes_the_fingerprint(self):
        (self.repo / "pkg").mkdir()
        (self.repo / "pkg" / "a.py").write_text("1\n")
        self.commit()
        if not (self.repo / "PKG").exists():
            self.skipTest("needs a case-insensitive filesystem")
        self.git("config", "core.ignorecase", "true")
        self.quick("c=true")
        self.pass_checks()
        os.rename(self.repo / "pkg", self.repo / "Pkg")
        self.assertIn("check-missing", self.codes())

    def test_clean_tree_rule_covers_flagged_files(self):
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag=flag):
                self.tmp.cleanup()
                self.setUp()
                self.commit(a__txt="bad\n", b__txt="same\n")
                self.add_remote()
                self.git("push", "-qu", "origin", "main")
                self.git("update-index", "--" + flag, "a.txt", "b.txt")
                self.start_pr("true")
                self.pass_checks()
                self.receipts()
                self.assertEqual(self.codes(code=0), [], "an unedited flagged file is clean")
                (self.repo / "a.txt").write_text("good\n")
                self.assertEqual(self.git("status", "--porcelain"), "")
                self.pass_checks()
                self.receipts()
                holds = self.call("gate", "--task", "t", code=1)["holds"]
                self.assertEqual([h["code"] for h in holds], ["dirty-for-ci"])
                self.assertIn("a.txt", holds[0]["message"])
                self.assertNotIn("b.txt", holds[0]["message"])

    def commit_two_directories(self):
        for name in ("a", "b"):
            (self.repo / name).mkdir()
            (self.repo / name / "f.txt").write_text(name + "\n")
        self.commit()
        self.add_remote()
        self.git("push", "-qu", "origin", "main")

    def pr_codes(self, code):
        self.pass_checks()
        self.receipts()
        return self.codes(code=code)

    def test_real_sparse_checkout_is_a_clean_tree(self):
        self.commit_two_directories()
        self.git("sparse-checkout", "set", "a")
        self.assertFalse((self.repo / "b").exists())
        self.start_pr("true")
        # Git before 2.41 has no check-rules, so there the gate reports the absent file instead of trusting the flag.
        known = subprocess.run(["git", "-C", str(self.repo), "sparse-checkout", "check-rules"],
                               stdin=subprocess.DEVNULL, capture_output=True).returncode == 0
        self.assertEqual(self.pr_codes(code=0 if known else 1), [] if known else ["dirty-for-ci"])
        if not known:
            self.assertIn("b/f.txt", self.call("gate", "--task", "t", code=1)["holds"][0]["message"])
        # Inside a sparse checkout, a file its rules keep is still expected on disk.
        self.git("update-index", "--skip-worktree", "a/f.txt")
        (self.repo / "a" / "f.txt").unlink()
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.pr_codes(code=1), ["dirty-for-ci"])

    def test_clean_tree_rule_covers_absent_flagged_files(self):
        self.commit_two_directories()
        self.git("update-index", "--skip-worktree", "b/f.txt")
        (self.repo / "b" / "f.txt").unlink()
        self.start_pr("true")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.pr_codes(code=1), ["dirty-for-ci"])
        holds = self.call("gate", "--task", "t", code=1)["holds"]
        self.assertIn("b/f.txt", holds[0]["message"])

    def test_push_rule_needs_a_remote_upstream(self):
        self.commit(a__txt="x\n")
        self.git("checkout", "-q", "-b", "feature", "--track", "main")
        self.commit(a__txt="y\n")
        self.git("branch", "-f", "main", "feature")
        self.start_pr("true")
        self.pass_checks()
        self.receipts()
        holds = self.call("gate", "--task", "t", code=1)["holds"]
        self.assertEqual([h["code"] for h in holds], ["unpushed"])
        self.assertIn("local branch main", holds[0]["message"])

    def test_tracked_directory_replaced_by_a_file_can_be_checked(self):
        (self.repo / "pkg").mkdir()
        (self.repo / "pkg" / "a.py").write_text("1\n")
        self.commit()
        (self.repo / "pkg" / "a.py").unlink()
        (self.repo / "pkg").rmdir()
        (self.repo / "pkg").write_text("now a file\n")
        self.quick("c=true")
        self.pass_checks()
        self.assertEqual(self.codes(code=0), [])

    def test_mode_and_symlink_changes_need_a_new_run(self):
        self.commit(a__sh="echo a\n")
        link = self.repo / "link"
        link.symlink_to("a.sh")
        self.git("add", "-A")
        self.git("commit", "-qm", "link")
        self.quick("c=true")
        self.pass_checks()
        self.assertEqual(self.codes(code=0), [])
        (self.repo / "a.sh").chmod(0o755)
        self.assertIn("check-missing", self.codes(), "an executable bit can change what a check does")
        (self.repo / "a.sh").chmod(0o644)
        self.assertEqual(self.codes(code=0), [])
        link.unlink()
        link.symlink_to("b.sh")
        self.assertIn("check-missing", self.codes(), "a link to another file is another tree")

    def test_clean_tree_rule_covers_modes_and_links(self):
        self.commit(a__sh="echo a\n")
        (self.repo / "link").symlink_to("a.sh")
        self.git("add", "-A")
        self.git("commit", "-qm", "link")
        self.add_remote()
        self.git("push", "-qu", "origin", "main")
        self.git("update-index", "--assume-unchanged", "a.sh", "link")
        self.start_pr("true")
        (self.repo / "a.sh").chmod(0o755)
        (self.repo / "link").unlink()
        (self.repo / "link").symlink_to("b.sh")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.pass_checks()
        self.receipts()
        holds = self.call("gate", "--task", "t", code=1)["holds"]
        self.assertEqual([h["code"] for h in holds], ["dirty-for-ci"])
        for name in ("a.sh", "link"):
            self.assertIn(name, holds[0]["message"])

    def test_expected_exit_code_is_compared_exactly(self):
        self.commit(a__txt="x\n")
        self.start_pr("true", expected_exit=3)
        self.assertEqual(self.call("run", "--task", "t", "--check", "c", code=1)["status"], "FAIL")

    def test_repeat_check_needs_every_configured_run(self):
        self.commit(a__txt="x\n")
        self.add_remote()
        self.git("push", "-qu", "origin", "main")
        self.start_pr("true", repeat=3)
        self.pass_checks()
        self.receipts()
        self.assertEqual(self.codes(code=0), [])
        ledger = json.loads(self.state.read_text())
        ledger["tasks"]["t"]["evidence"][-1]["runs"].pop()
        self.state.write_text(json.dumps(ledger))
        self.assertIn("check-missing", self.codes())


if __name__ == "__main__":
    unittest.main()
