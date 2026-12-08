# Barline

**Keep an agent's "done" tied to the work it actually checked.**

[![PyPI](https://img.shields.io/pypi/v/barline)](https://pypi.org/project/barline/)
[![CI](https://github.com/SSBrouhard/barline/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/SSBrouhard/barline/actions/workflows/ci.yml)
[![Python](https://img.shields.io/pypi/pyversions/barline)](https://pypi.org/project/barline/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](https://github.com/SSBrouhard/barline/blob/main/LICENSE)

![A check passes, a file is edited, and the gate drops from PASS to INCONCLUSIVE](https://raw.githubusercontent.com/SSBrouhard/barline/main/docs/demo/demo.gif)

Coding agents can report success after checking the wrong files, reusing an old pass or losing the evidence needed to resume. Barline records a task's agreed outcome, runs named checks and ties their results to the exact Git checkout. Edit a file or switch branches and the earlier pass stops counting.

## How it works

1. **Freeze a contract.** The lead writes down the goal, what must and must never happen, and the checks that prove it.
2. **Run checks on the exact tree.** Each result is bound to HEAD, branch, index and every nonignored file. Any edit makes it stale.
3. **Gate.** `gate` passes (exit `0`) if and only if every check passed on the current tree, the lead assessed the goal as met, and no holds remain. Otherwise it lists holds, each with the next step to take.

One lead owns the task and its ledger; specialist agents can help. Optional completion hooks let Antigravity, Claude Code, Codex CLI and Grok CLI consult the same gate before finishing.

## Install

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install barline
barline --help
```

Python 3.10+, Git and macOS or Linux (WSL on Windows). No third-party runtime dependencies or services. To install from source, clone the repository and run `python3 -m pip install .`, or run `python3 lean.py` directly without installing.

## Try it yourself

The recording above runs the same steps with the JSON output trimmed ([tape](https://github.com/SSBrouhard/barline/blob/main/docs/demo/demo.tape)). Everything lives in a new temporary directory, with the ledger outside the demonstration repository.

<details>
<summary>Two-minute demonstration script</summary>

```sh
demo=$(mktemp -d)
mkdir "$demo/repo"
git -C "$demo/repo" init -q
git -C "$demo/repo" config user.name 'Barline Demo'
git -C "$demo/repo" config user.email 'demo@example.invalid'
printf 'ready\n' > "$demo/repo/source.txt"
git -C "$demo/repo" add source.txt
git -C "$demo/repo" commit -qm 'Initial demo'
cat > "$demo/contract.json" <<'JSON'
{
  "goal": "Keep source.txt ready.",
  "owner_request": "The README demonstration.",
  "mode": "local",
  "non_goals": ["Publication"],
  "must_happen": ["source.txt contains ready followed by a newline"],
  "must_never": ["Use a stale check result"],
  "policy_sources": ["This demonstration"],
  "checks": {
    "content": {
      "argv": ["git", "diff", "--exit-code", "HEAD", "--", "source.txt"],
      "timeout_seconds": 10,
      "expected_exit": 0
    }
  },
  "required_external": []
}
JSON
barline --state "$demo/session.json" init
barline --state "$demo/session.json" start --task demo --repo "$demo/repo" --contract "$demo/contract.json"
barline --state "$demo/session.json" run --task demo --check content
barline --state "$demo/session.json" assess --task demo --outcome met --evidence 'Read source.txt: ready followed by newline'
barline --state "$demo/session.json" gate --task demo
# PASS, exit 0
printf 'changed\n' > "$demo/repo/source.txt"
barline --state "$demo/session.json" gate --task demo
# INCONCLUSIVE, exit 1; content is missing for this checkout
```

</details>

A newer failed check also stops an older pass from reviving if the file returns to its old contents. A check that changes its own source is INCONCLUSIVE.

## Beyond the basics

- **Quick-start local fixes.** For a fast local bug fix (`rigor=quick`, `mode=local`), skip writing a contract file with `barline --state /tmp/s.json start --task fix --repo . --goal 'Fix parser' --check test='python3 -B -m unittest'` (which auto-initializes `--state` if absent). Full contracts can also be piped via `--contract -` (after `init`). Set `BARLINE_STATE` to omit `--state`, and inspect ledgers or hook bindings with `barline tasks` and `barline-hook list`.
- **Holds and next steps.** A gate that does not pass lists `holds`, one per blocker, and each hold's `next` says what to do.
- **Rigor.** Set a contract's `rigor` (`quick`, `standard`, `reviewed`) and `deliverable` (`change`, `operation`); `reviewed` and `operation` add required review and readback receipts.
- **Role guidance.** `barline --state LEDGER brief --task TASK --role lead|child|reviewer` prints the guidance that fits that role and task, for you to pass to agents.
- **Spin detection.** `run` refuses a third attempt at a check that already failed twice on the same tree; change the tree or diagnose first.
- **Repeat proof.** A check can set `repeat` to pass several runs in a row.

For real work, give your agent [AGENT.md](https://github.com/SSBrouhard/barline/blob/main/AGENT.md), your request and the target repository's instructions. Start from [contract.example.json](https://github.com/SSBrouhard/barline/blob/main/contract.example.json) and replace the outcome and checks with meaningful acceptance for that task. Allowed commands can have side effects, so inspect them before running.

## Documentation

- [Command reference](https://github.com/SSBrouhard/barline/blob/main/docs/reference.md): checks, holds, linked tasks, checkpoints and recovery
- [Completion hooks](https://github.com/SSBrouhard/barline/blob/main/docs/completion-hooks.md): `barline-hook install`, `doctor`, `uninstall`, `enroll`, `unenroll`, and tested client limits. Installing the package never activates hooks.
- [T3 guide](https://github.com/SSBrouhard/barline/blob/main/examples/t3/README.md) and [npm contract example](https://github.com/SSBrouhard/barline/blob/main/examples/contracts/npm.json)
- [Building and publishing](https://github.com/SSBrouhard/barline/blob/main/docs/releasing.md)

From a source checkout, run the suite with `python3 -B -m unittest discover -s tests -v`. CI runs it on macOS and Linux with Python 3.10 and 3.14 and verifies installed distributions.

## Limits

- **A workflow guard, not a security boundary.** It is built for cooperative agents. The owner can edit the ledger, and acceptance judgments, CI and review receipts and operation readbacks are lead-recorded declarations.
- **Only the checkout is fingerprinted.** That means HEAD, branch, index, tracked files and nonignored untracked files. Ignored files, dependencies and external services need their own checks.
- **Hooks can fail open.** Native trust settings, missing executables, timeouts, crashes and continuation caps can still let a client stop without a Barline PASS. Pauses and handoffs are not acceptance. Native support is limited to the versions and launch modes in the hook guide.
- **Checkpoints cover one checkout.** A checkpoint captures the selected checkout and the session's available logs, not other child worktrees, and it does not prove persistent storage.
- **Experimental.** Formerly Lean Harness. Usage beyond the original author's workflow remains limited.

MIT licensed. See [LICENSE](https://github.com/SSBrouhard/barline/blob/main/LICENSE).
