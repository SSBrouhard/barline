# Barline command and recovery reference

The installed commands are `barline`, `barline-recover` and `barline-hook`. Source-checkout commands `python3 lean.py`, `python3 recover.py` and `python3 hooks/stop.py` remain supported.

## Gate and scope

Local checks execute, log their command, exit code, result and environment, and bind evidence to a `v2:` fingerprint of the checkout: HEAD (or `unborn` before the first commit), branch, the full index including staged and intent-to-add (`git add -N`) changes, tracked files, file modes, symlink targets and nonignored untracked files. Fingerprinting ignores Git environment overrides such as `GIT_DIR` and `GIT_INDEX_FILE` and repository settings such as `core.fsmonitor`, external diff drivers and `textconv`, so they cannot hide staged changes. Git clean/smudge filters such as Git LFS may still run. An edit, intent-to-add or branch switch makes old checks stale, and so does a rename that only changes letter case on a case-insensitive filesystem, which Git itself does not report. A check that changes its own source becomes INCONCLUSIVE, and `gate` shows a `check-inconclusive` hold on the changed tree. Ignored dependencies, build output and external state are not fingerprinted; report those limits and add repo-specific behavioral checks when needed.

Only the latest attempt for each check can qualify, and it must PASS on the current fingerprint. Returning to an earlier tree cannot revive its older pass after a newer failed, blocked or inconclusive attempt. External receipts follow the same non-revival rule: only the latest receipt for each required external kind counts, and it must match the current HEAD and fingerprint. A latest attempt on a different tree is reported in `missing`; rerun that check unchanged on the current tree. Other checks keep their own attempt history.

`assess` is the lead's recorded acceptance judgment, separate from command evidence. `assess --outcome met` requires the task to be ACTIVE with a valid, unconflicted, unsuperseded contract, fewer than two failed hypotheses, and all contract local checks passing on the exact current tree. `gate` exits `0` (`PASS`) if and only if `holds` is empty - active holds including `paused` and `hypotheses-exhausted` keep `gate` non-PASS (exit `1`). A PASS says every configured local check passed on this tree and the lead marked its bar met. It does not certify arbitrary semantics, independent review or a deployed system.

`status`, `gate`, `tasks`, `brief` and `observe` are strictly read-only: they never write the ledger, append events, create missing directories/locks or take `.git/index.lock`. Pass `--state PATH` before or after the subcommand, or set `BARLINE_STATE`. Check `--version` on `barline`, `barline-hook` and `barline-recover`.

For a fast local bug fix (`rigor=quick`, `mode=local`), `start` accepts inline `--goal TEXT` and repeatable `--check NAME=CMD` (or `--check CMD`, default `--timeout 120`) and auto-initializes `--state` if it does not yet exist. Checks run without a shell, so an inline check with an unquoted shell operator (`&&`, `|`, `;`, `>`, a newline) is refused: pass one `--check` per command, or name the shell with `sh -c '...'`. Contract `argv` lists are always literal, including those stored by an earlier version from an inline check: an `&&` in them is an argument, not an operator. Stored contracts are not rejected, because the original quoting is unknown. If such a check was meant to use a shell, replace it with a new task linked by `--follows` whose contract names the shell. `--rigor`, `--mode` and `--timeout` apply only to inline quick-start and are rejected with `--contract` (set them inside the contract JSON instead). `start --contract -` reads contract JSON from stdin. `standard`, `reviewed` and `pr` tasks require a full contract JSON object with all 9 fields. `barline tasks` lists tasks in a session ledger without modifying it. Task identifiers cannot be blank, start with `-`, or contain `/`, `\`, `..` or control characters; blank evidence, descriptions, notes or locations and mutations on superseded tasks are rejected.

Optional [completion hooks](completion-hooks.md) reuse a read-only gate observation and distinguish acceptance from explicit non-completion handoffs. Antigravity, Claude Code, Codex CLI and Grok CLI adapters have deterministic process coverage; Claude Code, Codex CLI and Grok CLI also have version-specific native smoke evidence. Native failures and continuation caps can still let a client stop while Barline remains nonpassing. See the guide's validation status before opting in. Adding the examples does not activate them.

### Follow-ups and frozen contracts

The lead compares each follow-up against the current contract. Clarifications that leave acceptance criteria, exclusions and authorized actions unchanged continue the same task without another contract or approval. Material changes require a new frozen task in the existing ledger. Put the actual follow-up authorization reference in the new contract's `owner_request`; an already-authorized user request needs no additional approval.

If a contradiction is identified, declare it immediately, even if the replacement contract is not ready:

```bash
barline --state /path/work/session.json assess --task fix --outcome conflict --evidence 'Follow-up request requires input validation excluded by fix'
barline --state /path/work/session.json start --task validate --follows fix --repo /path/repo --contract /path/work/validate.json
```

`conflict` is sticky: later assessments cannot remove it or mark that task met. `start --follows` atomically records both task links and supersedes the predecessor. Its contract, check evidence and receipts remain unchanged as history, but its gate cannot PASS again. Reconciliation consists of completing the successor against its accurate new acceptance bar, not rewriting or reopening the old contract. A material follow-up can use `--follows` directly when no interim conflict declaration is needed.

The successor must reference an existing, not already superseded task in the same repository and supply a nonblank `owner_request` different from the predecessor's. It must retain PR mode and all required external obligations. It starts with empty check evidence and receipts, including on an identical tree. Session identity and history remain intact. `init` continues to reject an existing ledger.

These checks enforce the declared lifecycle, not semantic classification. The CLI does not read arbitrary requests, detect contradictions hidden in acceptance prose, prove that a new contract captures the request, or authenticate authorization. An agent that omits the declaration/link can still misuse an old task. Independent review and repository protections remain necessary where that trust boundary is insufficient. Absent conflict/link fields mean no declaration has been recorded, not that scope was independently verified.

For PR delivery set `mode` to `pr`, retain the existing repo requirements and include `repo-ci` and `final-adversarial-review` in `required_external`. Add any required baseline/platform/security lanes. Ordinary `receipt` pointers leave the gate BLOCKED. After actually reading the authoritative CI result or independent review, the lead can add a matching receipt with `--verified-by 'named source actually consulted'`, its actual `--reference` URL/path, `--head` and `--result`. All required receipts must be PASS on the exact candidate, and repo CI requires a clean tree. Edits that `git status` hides (files flagged `assume-unchanged` or `skip-worktree`, and case-only renames) also count as unclean, and the hold names them; files left out by the rules of a real sparse checkout do not (Git before 2.41 cannot tell, so there they count too). Edits invalidate them. A later FAIL supersedes earlier success.

In PR mode, `gate` also holds with `unpushed` until HEAD is on its upstream branch: when the branch has no upstream or tracks a local branch, HEAD is ahead of its upstream, or HEAD is detached. The check reads local refs only and never contacts the remote, so a push that did not update the remote-tracking branch (for example `git push origin HEAD:other`) still reads as unpushed; push to the upstream, or set it with `git push -u`.

External verification is recorded by the lead, not fetched or authenticated by this CLI. The flag is an evidence declaration, not an approval request or security proof. Do not add it to an unverified agent claim. The lead's final report must name the independently observed checks/revision, required review independence, and this automation limit.

[AGENT.md](../AGENT.md)'s review requirements are unchanged. Local work does not trigger them merely because this harness is used. Repo-specific requirements always win. Switching a PR contract to local to evade an obligation is prohibited.

## Rigor, holds and proof

A contract may set `rigor` to `quick`, `standard` or `reviewed`, and `deliverable` to `change` or `operation`. Absent fields read as `standard` and `change`, and stored contracts are never rewritten. A stored contract that breaks a rule of this version is reported as `contract-invalid` (below). `reviewed` requires `independent-review` in `required_external`; in PR mode the required `final-adversarial-review` serves as that review, so no second receipt is needed. `operation` requires `operation-readback`, because an operation's effect lives outside the tree fingerprint. Both are recorded with `receipt --verified-by` like any external requirement. A `start --follows` successor cannot lower rigor or drop an operation deliverable.

Contract validation reports every fault at once: the error JSON carries a `faults` list beside `reason`.

`gate`, `status`, `assess`, `receipt` and `observe` return `holds`, one per blocker, each with `code`, `kind`, `message` and `next` (prose of the hold's steps; Barline commands in it run after `barline --state LEDGER`), plus `passing`, the checks that pass on this tree. `reasons` and the existing lists keep their meaning, so validation status is unchanged.

| Kind | Codes | Cleared by |
| --- | --- | --- |
| fixed | `check-missing`, `check-failed`, `check-blocked`, `check-inconclusive`, `external-missing`, `external-failed`, `dirty-for-ci`, `unpushed`, `scope-unassessed`, `paused` | Changing the underlying fact |
| soft | `contract-invalid`, `contract-conflict`, `superseded`, `hypotheses-exhausted`, `spin` | Their listed steps only: `start --follows` with the owner's authorization, checkpoint plus `diagnose` with new causal evidence, or for `spin` a changed tree. A superseded task never clears; continue in its successor. |

Each hold in `gate` output also has `steps`: alternatives, each an ordered list. A step is one of:

- `{"cli": TEXT, "argv": [...], "fill": [...]}`: a Barline command whose `fill` indexes the upper-case placeholders in `argv` (literal arguments are never placeholders);
- `{"do": KEY, "text": TEXT}`: an action outside Barline;
- `{"clear": CODE}`: another hold to clear first.

`next` is their prose, and `observe` leaves `steps` out to keep the hook's response small. When `GITHUB_ACTIONS` is `true`, a nonpassing `gate` also writes one `::error` annotation per hold to stderr, and a nonpassing `run` writes one naming the check, its result and log, so the run summary shows why the step failed. Stdout stays a single JSON document. Steps follow these rules:

- A superseded task shows only its successor hold, and a conflicted one only its `start --follows` step, since both refuse check and acceptance work.
- A stored contract that breaks a rule of this version, such as one frozen by an older release that ignored `rigor`, `deliverable` or `fail_first`, is `contract-invalid`: `run` and `assess --outcome met` refuse it, `gate` and `observe` report it, and the only step is a linked task with a valid contract.
- On a paused task or one with two failed hypotheses, check steps start with `First clear CODE`. A task that is both is told to `diagnose` before resuming, with check steps pointing to the paused hold, since its steps clear both.
- Recovery through checkpoint and `diagnose` ends with `durable` and `resume`, because `run` refuses a paused task. A paused task's `spin` hold points straight to `diagnose`, which needs the task still paused.
- When the tree has moved since the checkpoint, the paused hold says to restore the checkpoint tree before `durable` and `resume --expect`. When clearing a hold restores another tree, check steps say to read the gate again.
- Checkpoint recovery saves the archive and latest ledger before `durable` and the finalized ledger after `resume`; a missing or changed local archive is recovered or replaced by a new checkpoint.
- External receipts record the result actually read (`RESULT`), and hosted CI is requested only for a clean candidate.

There is no override command: the CLI cannot authenticate owner words, so soft holds clear only through the existing recorded paths.

A check may set `repeat` (1 to 100): the command runs that many times in a row with no retries and stops at the first failure, or INCONCLUSIVE as soon as a run is seen to change the tree, even if a later run restores it. Each run's exit code is recorded in the evidence's `runs`, every run shares one log and the per-run timeout, and a run cut short by a timeout or interruption is recorded too. The gate counts a repeat PASS only when its evidence holds exactly that many runs, all with the contract's expected exit. Each run is recorded before it starts, so a lead killed mid-run still leaves it on record with no exit code. `fail_first` (proof that a new test rejects the old code) is not supported, and a contract that sets it is refused. A gate-grade version needs per-runner instrumentation and isolation that a zero-dependency, procedural tool cannot provide, so new tests prove themselves through the packaged guidance instead: the author reports each test's failure output, and the reviewer asks for it before accepting the test.

Every run, with or without these options, lasts until its whole process group has exited, within one deadline that also covers Barline's own ledger saves. Processes left running past the timeout are terminated and the attempt is BLOCKED, including a group that exits only after the deadline has passed. A process that starts its own session or process group leaves Barline's ownership; a check that starts detached workers must wait for them before exiting.

`run` refuses a check that already failed twice on the current tree, counted per tree so returning to an earlier tree does not reset it, and `gate` then shows a `spin` hold instead of a run step, while still listing the check as failed. A later BLOCKED or INCONCLUSIVE attempt on that tree also shows `spin`, after its cleanup or inspection step. Change the tree, or checkpoint and `diagnose`: failures recorded before the latest diagnosis stay in the history but stop counting.

`brief --task TASK --role lead|child|reviewer` prints the packaged guidance sections whose `roles`, `rigor`, `deliverable` and `mode` selectors match the task, for any host to pass to an agent. It only reads the ledger. Sections live in `barline/guidance/`.

## Delegation and stopping

Only the lead mutates the ledger and owns integration, evidence and completion. [AGENT.md](../AGENT.md) is the canonical delegation decision rule: the lead may choose useful specialists within authorized scope without redundant approval, and keeps small or sequential work direct. Children follow self-contained briefs and do not initialize separate ledgers. Concurrent writers use separate worktrees; read-only children may safely share a checkout. Host permissions and repository rules remain authoritative; the harness does not spawn or supervise specialists.

Use the current client's authoritative task/session records and inspect actual child artifacts and integration state before relying on a report. See the optional [T3 setup guide](../examples/t3/README.md) for T3-specific APIs and runtime limits, and [PRINCIPLES.md](../PRINCIPLES.md) for self-contained, optional decision guidance.

The ledger is written atomically under a short exclusive lock that is never held while Git hashes the tree or a check runs, so several tasks can share one ledger. A per-checkout run lock stops two `run`, `checkpoint` or `diagnose` operations from overlapping on the same checkout, even when they use different ledgers. While Barline is alive it holds the lock until the check's whole process group has exited. If Barline itself is killed, the lock lasts only as long as a leftover process still holds the lock descriptors that the check inherited. The check's own process does; a child it starts may not, because many launchers (Python's `subprocess` by default) close inherited descriptors. Such a child can keep changing files after the lock is free, so after a crash always verify that the recorded process group is gone before starting another run on that checkout, from any ledger. The lock covers a checkout directory: another worktree of the same repository has its own. It locks the checkout directory without writing to it; a network filesystem that cannot lock a directory gets the lock per ledger only. Each check is recorded as BLOCKED before launch and replaced only after Barline observes it finish, so a lead crash cannot expose an older PASS for the same check, even after source restoration. The record includes the process group when known; after a crash, verify and clean up owned work before rerunning. Never blindly signal a recorded PID, which may have been reused. Timeouts, `SIGINT`, `SIGTERM` and `SIGHUP` stop the check's whole process group and record the result. Checks read stdin from `/dev/null`. Check output goes to local log files; log size is not capped.

`hypothesis --task fix --description 'specific causal explanation' --result failed` records a repair attempt. Two failed hypotheses block new work. `park --task fix --next 'unrelated discovery'` records scope exclusions. These declarations are procedural accounting, not automatic detection of what the agent thinks or does.

A checkpoint plus `diagnose --task fix --new-evidence 'new reproducer/source finding'` can reopen work after the repeated-hypothesis stop while retaining its history. Rewording an old hypothesis is not new evidence. Stop when mandatory validation is blocked, and do not expand into speculative repair campaigns.

## Checkpoint and resume

```bash
barline --state /path/work/session.json checkpoint --task fix --output /path/work/fix-checkpoint.tar.gz --next 'Inspect failing fixture, then rerun test'
```

The archive contains Git history, the actual nonignored working files (including untracked work), staged patch (plus intent-to-add paths), ledger, check logs and a short resume note. Deleted files are absent from `worktree/`; recovery replaces the cloned worktree before overlaying the captured files. Named branches, detached HEAD, staged changes, intent-to-add files, file modes and symlinks retain their fingerprint identity. Unborn repositories (no commits), unresolved merge conflicts (`git ls-files -u`), unstaged case-only renames, checkpoints inside any task checkout, and submodules/special files are rejected up front rather than incompletely preserved. `resume` also verifies the checkpoint archive is still intact. Ignored files, credentials, external services and installed dependencies are outside the archive's coverage. Use an adapter if unfinished work depends on them. Tracked/nonignored files are included as-is; preserve only in an authorized destination with the appropriate access.

`log-manifest.json` maps every task/evidence index in the embedded session to its captured log member and SHA-256. Logs from predecessor tasks and other repositories are included; repeated physical files share one payload and colliding basenames have distinct member names. Only the selected task's checkout and Git history are backed up. A missing completed-run log blocks checkpoint creation. A missing unfinished-attempt log is marked unavailable with unknown creation history: the ledger cannot prove whether it was never opened or was later deleted.

Before archive publication, a checkpoint failure leaves the ledger and requested output unchanged. Archive publication and ledger save are separate operations. If hashing or ledger publication fails after the archive is published, the error identifies the recoverable archive path and its hash when known; inspect that archive and the unchanged ledger before deciding how to reconcile them. Do not blindly repeat checkpoint creation at another path.

Child tasks and separate worktrees are outside this archive. Before checkpointing, consult actual client task records and include task IDs/providers, status/evidence, worktree/branch, integration state and remaining work in `--next` or a referenced external handoff. Separately preserve unintegrated artifacts when needed. On resume, inspect the current client's authoritative task/session records and those worktrees before repeating work; do not automatically cancel tasks or delete worktrees. This uses the existing checkpoint format.

Local archives are explicitly **unconfirmed**. Save the archive AND the latest session ledger in an authorized persistent destination. After observing its successful save receipt, record:

```bash
barline --state /path/work/session.json durable --task fix --location 'returned persistent file/version identity'
barline --state /path/work/session.json resume --task fix --expect RECORDED_FINGERPRINT
```

Persist the finalized ledger as well. The archive's embedded ledger is the pre-receipt recovery record. Restore a trusted checkpoint with `barline-recover` from the same installed version (in a source checkout, `python3 recover.py` beside the same `lean.py`):

```sh
barline-recover /path/fix-checkpoint.tar.gz /path/NEW-recovery-directory --task fix
```

The destination must not exist, and its parent must exist. The helper validates archive paths and member types, creates `repo/`, restores the recorded named branch or detached HEAD, replays the index, and verifies the full fingerprint. It copies the original archive without changing its bytes, restores every available task log using the manifest, and writes a relocated `state.json`. Only the selected task's checkout path is changed; other checkout paths remain historical because their repositories are outside this checkpoint. Contracts, conflicts, check results, external receipts, hypotheses and embedded event history stay intact. Original embedded records remain in `archived-state.json` and `archived-log-manifest.json`. Unavailable unfinished logs remain absent; the recovery result lists them with unknown creation history.

`resume.md` includes the exact executable shell block used by recovery tests. Save that block as a script and pass its NEW destination as argument 1; argument 2 optionally supplies a relocated archive path. Its tool path points to the installed companion; update that path if the harness moved to another machine. Recovery requires Python, Git and this harness installation. It does not install dependencies or establish durability. Read the recovered contract and history, preserve the archive and ledger in an authorized persistent destination, then use `durable` with the real receipt and `resume --expect FINGERPRINT` before continuing.

For older format-2 archives (including legacy unprefixed v1 fingerprints), use the same companion command rather than the old checkout-by-commit instructions. Both `barline-recover` and `barline resume --expect` select legacy v1 or `v2:` verification automatically from the saved fingerprint prefix, restoring and verifying the saved branch and index without editing the old archive or its hash. Legacy archives without a manifest are recoverable only when every referenced log is present with unambiguous basenames. Missing logs or an omitted detached commit cannot be reconstructed: recovery stops and explains the missing evidence instead of inventing it. Unsupported format-1 ledgers, special members, missing required members and mismatched restored fingerprints also stop recovery. Existing user work is never overwritten.

## Ledger format and existing sessions

New ledgers use format `version: 2` with `tasks` and `events`. Tasks have no deadline, and sessions have no `limits`, `used_seconds`, `attention_minutes` or `reservations`. Check records contain results, exact-tree identity, logs, timestamps and the process group when available, with no cumulative spending or elapsed-time accounting. `reserve`, `settle`, `attention` and `extend` are removed, as are `--minutes`, `--execution-seconds`, `--attention-minutes` and `--helpers`.

Format-1 ledgers from the budgeted v0.1 implementation are rejected unchanged, including expired ledgers. There is no compatibility mode, automatic migration or reset. Before continuing one, back up the original, inspect held reservations and unfinished checks, and verify/clean up any owned work. A reviewed conversion must retain task IDs, contracts, links, conflicts, evidence, hypotheses, checkpoints and event history in the same session; remove the obsolete session accounting fields and task deadlines, and set the format to 2. An unfinished check needs a BLOCKED result so an earlier PASS is not exposed. Preserve the old ledger as the historical source for removed accounting. Update recovered checkpoint ledgers consistently and re-confirm any changed archive identity. Do not simply change the version number or initialize another ledger to abandon history. Barline does not convert existing ledgers.

## Limits

Every hard-coded limit, and what kind it is. A **safety bound** keeps Barline or a client's hook protocol within known resources; raising it would trade that guarantee away. A **policy** limit is a judgment about agent behavior; it is cleared through its hold's listed steps, not by a flag.

| Limit | Value | Kind | Adjustable |
| --- | --- | --- | --- |
| Failed repair hypotheses before `hypotheses-exhausted` | 2 | Policy | No; checkpoint plus `diagnose` resets the count |
| Failed runs of one check on one tree before `spin` | 2 | Policy | No; change the tree, or checkpoint plus `diagnose` |
| `repeat` on a check | 1 to 100 | Policy | Per check, within the range |
| Check timeout | Any positive number of seconds; 120 for inline quick start | Safety bound | Per check (`timeout_seconds`), or `--timeout` on inline `start` |
| Waiting for the ledger lock | 10 s; 60 s when recording a finished check | Safety bound | No; contention is reported rather than waited on indefinitely |
| `observe` and shared-hook deadline | 5 s default, at most 60 s | Safety bound | `--timeout` |
| Native hook evaluator deadline | At most 5 s, inside a native hook timeout of at least 10 s | Safety bound | `--timeout` up to 5 s; the installer registers 10 s |
| Hook request size | 1 MiB | Safety bound | No |
| Hook block message | Gate reason up to 1,200 characters, whole message up to 9,000 | Safety bound | No |
| Check log size | Not capped | None | Manage logs outside Barline |

## What Barline controls

| Boundary | Behavior |
| --- | --- |
| Checks executed through this CLI | Allowlisted argv, per-command timeout, exact-tree evidence |
| Agent's normal coding and tool use | Session guidance; no sandbox or interception |
| Delegation | Lead-owned decisions and briefs; client permissions and repository rules apply; see optional [T3 setup](../examples/t3/README.md) for runtime limits |
| Human attention | Task boundaries, evidence and stopping; no numerical accounting |
| CI/publication | No launcher or cost meter; external requirements remain explicit |
| Persistent checkpoint | Archive verified locally, then operator-confirmed save receipt |

The ledger is editable by its owner. This is a workflow guard, not a hostile-agent security boundary. There is no hidden root authority or orchestrator. `AGENT.md` is this executable's session guide, not a published skill. Repo adapters are command/source indexes to refresh in the actual checkout.

Run the meaningful boundary tests from this package:

```bash
python3 -B -m unittest discover -s tests -v
```

GitHub Actions runs the same full suite for pull requests and pushes to `main`, on macOS and Linux with Python 3.10 and 3.14. See `.github/workflows/ci.yml`. These checks exercise the CLI; fresh T3 conversations remain separate integration validation.
