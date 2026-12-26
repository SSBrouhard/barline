# Barline

**Keep an agent's "done" tied to the work it actually checked.**

[![PyPI](https://img.shields.io/pypi/v/barline)](https://pypi.org/project/barline/)
[![CI](https://github.com/SSBrouhard/barline/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/SSBrouhard/barline/actions/workflows/ci.yml)
[![Python](https://img.shields.io/pypi/pyversions/barline)](https://pypi.org/project/barline/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](https://github.com/SSBrouhard/barline/blob/main/LICENSE)

![A check passes, a file is edited, and the gate drops from PASS to INCONCLUSIVE](https://raw.githubusercontent.com/SSBrouhard/barline/main/docs/demo/demo.gif)

Coding agents can report success after checking the wrong files, reusing an old pass or losing the evidence needed to resume. Barline records a task's agreed outcome, runs named checks and ties their results to the exact Git checkout. Edit a file or switch branches and the earlier pass stops counting.

## How it works

1. **Freeze a contract.** Write a JSON contract with the goal, what must and must never happen, and the checks that prove it (or use inline `--goal` and `--check` flags for a quick local fix).
2. **Run checks on the exact tree.** Each result is bound to a hardened `v2:` Git fingerprint covering HEAD, branch, full index (staged changes and intent-to-add), tracked files, file modes, symlink targets and nonignored untracked files. Any edit makes it stale.
3. **Gate.** Once every contract check passes on the current tree, record `assess --outcome met`. `gate` passes (exit `0`) if and only if no holds remain; otherwise it exits `1` and lists every hold with its next step.

One lead owns the task and its ledger; specialist agents can help. Optional completion hooks let Antigravity, Claude Code, Codex CLI and Grok CLI consult the same gate before finishing.

## Install

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install barline
barline --version
barline --help
```

This installs `barline`, `barline-hook` and `barline-recover`. Python 3.10+, Git and macOS or Linux (WSL on Windows). No third-party runtime dependencies or services. To install from source, clone the repository and run `python3 -m pip install .`, or run `python3 lean.py` directly without installing.

## Quick start

For a fast local fix (`rigor=quick`, `mode=local`), skip writing a contract JSON file - `start --goal ... --check ...` auto-initializes the ledger if it does not yet exist. Set `BARLINE_STATE` to avoid repeating `--state` (which also works before or after any subcommand):

```sh
export BARLINE_STATE=/tmp/barline-session.json
barline start --task fix --repo . --goal 'Fix parser edge case' --check test='python3 -B -m unittest'
barline run --task fix --check test
barline assess --task fix --outcome met --evidence 'Verified failing edge case passes'
barline gate --task fix
```

Use `barline tasks` to inspect tasks in a ledger without modifying it, or pipe a full contract JSON via `barline start --contract -` (after `barline init`) for `standard`, `reviewed` or `pr` tasks.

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

A newer failed check also stops an older pass from reviving if the file returns to its old contents. A check that changes its own source is INCONCLUSIVE and records its post-check fingerprint so `gate` surfaces `check-inconclusive` directly on the mutated tree.

## Beyond the basics

- **Holds and next steps.** A gate that does not pass lists `holds`, one per blocker, and each hold's `next` and `steps` say what to do. `gate` passes if and only if `holds` is empty. In PR mode a commit that is not on its upstream branch holds too, and in GitHub Actions each hold also appears as an error annotation.
- **Rigor and deliverables.** Set a contract's `rigor` (`quick`, `standard`, `reviewed`) and `deliverable` (`change`, `operation`); `reviewed` and `operation` add required review and readback receipts.
- **Read-only queries and concurrency.** `status`, `gate`, `tasks`, `brief` and `observe` never write the ledger. Several tasks can share one ledger and run checks at once; Barline refuses overlapping runs on the same checkout and stops a check's whole process group on timeout or interrupt. If Barline itself is killed, make sure the check's processes are gone before the next run; [the lock may not outlive it](docs/reference.md).
- **Role guidance.** `barline brief --task TASK --role lead|child|reviewer` prints the guidance that fits that role and task, for you to pass to agents.
- **Spin detection and repeat proof.** `run` refuses a third attempt at a check that already failed twice on the same tree (change the tree or checkpoint and `diagnose` first), and a check can set `repeat` to require consecutive passes with no retries.
- **Checkpoints and recovery.** `checkpoint` archives Git history, working files, staged state, ledger and logs; `barline-recover` restores a trusted archive into a new directory and verifies its fingerprint.

For real work, give your agent [AGENT.md](https://github.com/SSBrouhard/barline/blob/main/AGENT.md), your request and the target repository's instructions. Start from [contract.example.json](https://github.com/SSBrouhard/barline/blob/main/contract.example.json) and replace the outcome and checks with meaningful acceptance for that task. Allowed commands can have side effects, so inspect them before running.

## Documentation

- [Command reference](https://github.com/SSBrouhard/barline/blob/main/docs/reference.md): checks, holds, linked tasks, checkpoints and recovery
- [Completion hooks](https://github.com/SSBrouhard/barline/blob/main/docs/completion-hooks.md): `barline-hook install`, `doctor`, `uninstall`, `enroll`, `unenroll`, `list`, and tested client limits. Installing the package never activates hooks.
- [T3 guide](https://github.com/SSBrouhard/barline/blob/main/examples/t3/README.md), [npm contract example](https://github.com/SSBrouhard/barline/blob/main/examples/contracts/npm.json) and [layered checks example](https://github.com/SSBrouhard/barline/blob/main/examples/contracts/layered.json) (typecheck, lint, import boundaries, integration and mutation tests)
- [Building and publishing](https://github.com/SSBrouhard/barline/blob/main/docs/releasing.md)

From a source checkout, run the suite with `python3 -B -m unittest discover -s tests -v`. CI runs it on macOS and Linux with Python 3.10 and 3.14 and verifies installed distributions. To lint and type-check, install the development tools into a virtual environment with `python3 -m pip install --group dev` (pip 25.1 or newer), then run `ruff check` and `mypy`; CI runs both, and mypy checks against Python 3.10. The runtime itself has no dependencies.

## Limits

- **A workflow guard, not a security boundary.** It is built for cooperative agents. The owner can edit the ledger, and acceptance judgments, CI and review receipts and operation readbacks are lead-recorded declarations.
- **Only the checkout is fingerprinted.** That means HEAD, branch, index, tracked files, file modes, symlink targets and nonignored untracked files (Git clean/smudge filters such as Git LFS may still run during `git status`). Ignored files, dependencies and external services need their own checks.
- **Hooks can fail open.** Native trust settings, missing executables, timeouts, crashes and continuation caps can still let a client stop without a Barline PASS. Pauses and handoffs are not acceptance. Native support is limited to the versions and launch modes in the hook guide.
- **Checkpoints cover one checkout.** A checkpoint captures the selected checkout and the session's available logs, not other child worktrees, and it does not prove persistent storage.
- **Experimental.** Formerly Lean Harness. Usage beyond the original author's workflow remains limited.

MIT licensed. See [LICENSE](https://github.com/SSBrouhard/barline/blob/main/LICENSE).
