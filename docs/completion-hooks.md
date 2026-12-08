# Optional completion guard

Installed use: replace `python3 -B /absolute/path/to/barline/hooks/stop.py` in the examples with the absolute path to your environment's `barline-hook` executable. Find it with `command -v barline-hook`. Keep that environment installed and use its absolute path in native configuration. The source-checkout commands below remain supported.

The shared guard observes one explicitly enrolled native lead session and task. It never runs checks, assesses acceptance, records CI/review receipts, fetches evidence or changes a ledger. Client protocol adapters and opt-in registration are separate from this shared boundary. No configuration is activated by adding these files.

## Reversible setup

`barline-hook` provides reversible `install`, `doctor`, `uninstall`, `list` and `unenroll` commands (plus `enroll`, below, and `--version`). Package installation alone never registers or activates hooks.

```sh
barline-hook install --client codex              # preview only
barline-hook install --client codex --apply      # explicitly register two hooks
barline-hook doctor --client codex
barline-hook list                                # inspect enrolled sessions (optional --bindings-dir)
barline-hook uninstall --client codex --apply    # remove only these registrations
```

For source use, replace `barline-hook` with `python3 -B /absolute/barline/hooks/stop.py`.
Choose one client (`antigravity`, `claude`, `codex`, or `grok`). Defaults are
`~/.gemini/config/hooks.json` (Antigravity; use `--config /absolute/repo/.agents/hooks.json` for workspace scope),
`$CLAUDE_CONFIG_DIR/settings.json` (otherwise `~/.claude/settings.json`),
`$CODEX_HOME/hooks.json` (otherwise `~/.codex/hooks.json`), and
`$GROK_HOME/hooks/barline.json` (otherwise `~/.grok/hooks/barline.json`).
Use `--config /absolute/file.json` for an app-specific supported settings file.
Antigravity uses top-level named hooks (`"barline"`) with flat `PreInvocation` and `Stop` handler arrays; Claude, Codex and Grok use grouped `UserPromptSubmit` and `Stop` arrays under `"hooks"`.
The optional `--bindings-dir /absolute/external/directory` defaults during setup
to `~/.local/state/barline/bindings`. Setup prints its exact paths, preserves
unrelated settings and hooks, metadata keys such as `$schema` and config symlinks, and changes no trust settings,
compatibility scanning, ledger or session enrollment. Invalid config is refused.
Install and uninstall also recognize registrations from older Barline versions, so upgrading leaves no duplicates, and uninstall removes an empty `"hooks"` container it leaves behind.
An existing disabled `"barline"` hook (`"enabled": false`) in Antigravity or a manual fixed-binding Barline hook is also refused during install,
so it cannot silently conflict with directory mode.
Uninstall preserves manual fixed-binding registrations; review them separately.
`doctor` reports configuration only, not proof that the native client ran a hook.

Installed hooks select a file keyed by the **exact client and native session ID**,
not by checkout, agent name, latest task or a transcript guess. An absent session
file is inert; an existing broken/mismatched enrollment blocks completion. Children
remain excluded. A valid foreign compatibility envelope is ignored in this mode,
so Grok can keep its unrelated Claude-compatible hooks. Explicit `--binding`
mode retains strict wrong-client rejection.

Enroll only after the native client has provided its real session ID and the
lead has created the actual Barline task. Use the directory printed by setup:

```sh
barline-hook enroll --client codex --session-id ACTUAL_NATIVE_SESSION_ID \
  --repo /absolute/target-checkout --state /external/session.json --task exact-task \
  --bindings-dir /absolute/external/directory
```

A wrapper app may start the native session outside the task's repository. In that case
also pass `--cwd /absolute/native-working-directory`. This explicitly binds both
the native working directory and the task checkout: matching one cannot substitute
for the other. Wrapper-app thread or agent IDs are not automatically native
provider session IDs. Get identities from that exact session's authoritative
provider records. Recovery may replace them; re-enroll explicitly, never guess.

Enrollment returns the exact binding path for the existing `handoff --binding ...`
command. It never overwrites an enrollment. For a successor or retirement:

```sh
barline-hook unenroll --client codex --session-id ACTUAL_NATIVE_SESSION_ID \
  --bindings-dir /absolute/external/directory
```

This archives the context without deleting its history or ledger, and handles a missing `.lock` file safely after verifying outside-checkout boundaries. Explicitly
enroll the successor afterward. Retirement does not require valid task evidence.
For a corrupt context or dangling symlink, supply the exact target `--repo` as well as the client,
native session ID and bindings directory; it archives the raw context or symlink for recovery.
Uninstall removes registrations while retaining
contexts; reinstall reactivates any remaining enrollments. Unenroll retired
sessions first if that is not intended. Preserve the installed Python environment:
removing its executable before uninstalling hooks can make clients fail open.

### App launch boundaries

Native CLI support does not automatically establish wrapper-app or alternative launch-mode support.
App-server, ACP, sandboxed, and wrapper-app modes require their own loading, trust, Stop and handoff verification.
Use disposable task evidence and exact native identities, retire test enrollments
after testing, and record the observed app/version/mode below before claiming support.

`status`, `gate`, `tasks`, `brief` and `observe` are all read-only. Hooks use the read-only `observe` boundary:

```sh
barline --state /external/session.json observe --task exact-task --timeout 5
```

This prints `decision: observed` plus the repaired gate result, or `decision: block` and an observation error. Exit 0 means an observation succeeded, not that the task passed. Unavailable observation exits 2. A successful observation can contain `validation: INCONCLUSIVE`, `FAIL` or `BLOCKED`.

`observe` reads a consistent ledger snapshot without creating its lock, validates format 2 and the selected task, and checks that neither the repository nor the task's ledger entry changed while it was hashing. Busy or missing locks, malformed evidence, unsupported versions, missing checkouts and a view that changes mid-observation block observation. Reads, and writes to other tasks in the same ledger, do not invalidate a task's recorded handoff. Repository hooks and Git's optional index refresh are disabled, and the tree is hashed with the same `v2:` fingerprint as `run`.

## Shared operations

`barline-hook shared --timeout 5` accepts one JSON object on stdin and returns one JSON object on stdout with exit 0. This is the internal shared protocol, not a native client's hook response. Native adapters handle unenrolled and irrelevant events in-process and start one supervised worker only when an enrolled session matches. They map every `Stop` block, worker failure and timeout to the client's blocking response, while a recognized `UserPromptSubmit` or `PreInvocation` failure always permits human input, with diagnostic context where the client supports it.

For Python callers, use `supervise(request, timeout=5)`. `dispatch(request)` is the worker implementation and is not a safe unbounded hook entry point.

All enrolled requests carry these normalized fields:

| Field | Meaning |
| --- | --- |
| `binding` | Explicit absolute adapter-context path outside every target checkout in the ledger |
| `client` | `antigravity`, `claude`, `codex` or `grok` |
| `session_id` | Exact native session identity |
| `role` | `lead`, after the native adapter has rejected child/fork/irrelevant events |
| `repo` | Canonical absolute checkout from the native event |
| `turn_id` | Native turn identity where available; required for using a handoff |

A generic `evaluate` request with no binding returns `not-applicable`. An explicitly selected binding that is missing, unreadable, unsupported or mismatched blocks. The evaluator never searches for a latest ledger/task or rebinds to a successor. Distinct conversations sharing a checkout use distinct binding files.

Explicit `enroll` adds `state` (absolute ledger path) and `task` (exact task ID). It verifies the task and creates only the chosen external context and its lock. The parent directory must already exist. It never overwrites an enrollment. Recovery or a new task requires explicit new enrollment, using a new context path. An example normalized request is:

```json
{
  "operation": "enroll",
  "binding": "/external/native-session.json",
  "client": "codex",
  "session_id": "native-session-identity",
  "role": "lead",
  "repo": "/absolute/checkout",
  "state": "/external/session.json",
  "task": "exact-task"
}
```

Lifecycle `turn` receives the current native `turn_id`. It shares observation's locked format, task, evidence-schema and canonical repository validation, including the requirement that context and lock stay outside every target checkout. It does not run Git, traverse source, compute fingerprints or assess acceptance. Enrollment, handoff and Stop evaluation still use full coherent observation. It clears any previous turn's handoff when identity changes. Duplicate delivery of the same identity preserves context bytes and the handoff. Missing native identity clears the old handoff and disables the handoff path; it does not infer identity from transcript text. Turn context is a correlation record, never authorization.

Explicit `handoff` adds `reason` (`progress`, `input` or `external-blocker`) and nonempty `next`. The operation reads the current native turn from the external context itself. A caller-supplied `turn_id` cannot select a different turn. It records that identity, the current fingerprint and ledger-content digest. An agent must use this explicit operation before returning a non-completion handoff; prose in a final response cannot create one. A later turn, changed source or changed ledger invalidates the record. Repeated unchanged Stop observations return the same decision without changing context or acceptance.

Context operations use an existing exclusive nonblocking lock and atomic replacement. Contention asks the caller to retry the same event. Native prompt failures permit input with diagnostic context for Antigravity (via `injectSteps` without `terminationBehavior: "terminate"`) and Claude/Codex; Grok discards allowed prompt context. Completion failures still block. Only explicit enrollment can create that context lock. All target ledger, log, source and index bytes remain unchanged during shared operations; enrollment, turn, handoff and native rejection diagnostics write only adapter context.

## Stop decisions

| Observed condition | Shared decision | Meaning |
| --- | --- | --- |
| No optional enrollment | `not-applicable` | No completion claim |
| Missing, invalid, mismatched or unavailable enrolled evidence | `block` | Retry observation or resolve the stated error; no fallback initialization |
| Matching current-turn handoff, fingerprint and ledger digest | `handoff` | Allow this non-completion stop; acceptance stays unchanged |
| PAUSED with matching checkpoint fingerprint, intact archive hash and next action | `pause` | Allow pause; this does not confirm durability or readiness to resume |
| ACTIVE gate PASS, fewer than two failed hypotheses and no conflict/successor | `complete` | The configured acceptance claim passes |
| Other active result | `block` | Continue only authorized validation or explicitly record a handoff |
| Two failed hypotheses | `block` | Stop repairs; checkpoint for diagnosis with new causal evidence or record a handoff |

The core cannot authenticate lead-recorded acceptance, external verification or handoff reasons. Optional client hooks can also be skipped or defeated by native trust settings, timeouts, crashes and continuation caps. A forced native stop never changes Barline evidence or becomes a PASS. Fixture tests establish the shared boundary only; they do not prove a native client loaded or enforced a hook.

## Native command adapters

`barline-hook native --client antigravity|claude|codex|grok [--binding /external/context.json | --bindings-dir /external/bindings] --timeout 5` reads one native event from stdin and prints only native response JSON, with exit 0. For Claude, Codex and Grok, the adapter translates complete, valid pause, explicit handoff and not-applicable into `{}` and translates nonpass, unavailable evidence, malformed input, identity mismatch, timeout and configuration errors into `{"decision":"block","reason":"..."}`. For Antigravity, `Stop` translates allowed completion, valid pause, explicit handoff, irrelevant terminations and not-applicable into `{"decision":""}` and translates blocking conditions and errors into `{"decision":"continue","reason":"..."}` (the documented Antigravity signal to re-enter the loop). After native normalization recognizes a valid `UserPromptSubmit` or Antigravity `PreInvocation`, binding, ledger, lock, identity-validation and worker-deadline failures permit that prompt: Claude/Codex receive diagnostic `additionalContext`, Antigravity receives a diagnostic `injectSteps` `systemMessage` without terminating, and Grok receives `{}` because it discards allowed prompt context. Unknown, malformed or wrong-client envelopes remain blocked. Input handling and the evaluation worker share one total deadline, so JSON loading, input pipes and subprocess cleanup remain bounded. It never emits `continue: false`, which can override other native blocking hooks. Its evaluator budget includes pipe ingestion, JSON parsing, identity normalization, binding reads, observation and diagnostic context writes. Native registration must allow at least 10 seconds, leaving startup/cleanup/response headroom around the 5-second evaluator deadline.

An omitted binding means the optional guard is not enrolled. An explicitly configured binding must exist and match. No latest-session discovery or automatic enrollment occurs. Native event kind and known child/fork metadata are checked before binding reads, including Codex children that share their parent's `session_id`. Unknown or malformed identity metadata blocks rather than selecting the parent. Child events, teardown, interruption and API-failure events return irrelevant allow responses (`{"decision":""}` for Antigravity `Stop`, `{}` otherwise), never a completion receipt. Grok `Stop` is applicable only for `reason: end_turn`; Antigravity `Stop` is applicable only for `terminationReason: NO_TOOL_CALL` (cancellation, error, invocation-cap and budget-cap terminations are treated as irrelevant so hooks never keep a terminated loop alive).

The identity fields are Antigravity `conversationId` (plus optional `turnId` if supplied), Claude `session_id`/`prompt_id`, Codex `session_id`/`turn_id`, and Grok `sessionId`/`promptId`. Antigravity's documented `PreInvocation` and `Stop` payloads do not currently carry a native per-turn ID, so `handoff` stays disabled until one is supplied while `PASS` and valid `PAUSED` checkpoints allow stopping; mid-turn `PreInvocation` calls (`invocationNum > 0`) return `{}` without mutating context or accumulating repeated `systemMessage` steps. Grok supports its camelCase `hookEventName` with snake_case values and its compatibility `hook_event_name` with PascalCase values; contradictory names block. Explicit `--binding` registrations reject foreign client envelopes so loading the wrong compatibility registration cannot silently report acceptance. This is a workflow guard, not an authenticated security boundary. Named custom agents, children and forks with child metadata are deliberately excluded from lead enrollment.

### Explicit enrollment

Choose the exact task and the native lead session's identity from authoritative native session evidence. Create the external parent directory first, then enroll explicitly:

```sh
barline-hook enroll \
  --client codex --session-id ACTUAL_NATIVE_SESSION_ID \
  --repo /absolute/target-checkout --state /external/session.json \
  --task exact-task --binding /external/codex-binding.json
```

Use a different external binding for every client/conversation/task. Enrollment will not overwrite an existing binding. It observes the named task and writes only the context and its lock. Enrollment does not run a check or assert acceptance. The command prints shared JSON and exits 2 on error; it is an explicit setup command, not the native hook entry point.

### Current-turn handoffs

Register both `UserPromptSubmit` and `Stop`. The prompt event captures the native current turn. Missing turn identity clears any older handoff and disables creating a handoff until a supported native prompt arrives; it never extracts an ID from prompt prose or a transcript. Claude and Codex receive a ready-to-run handoff command in `hookSpecificOutput.additionalContext`. Grok currently discards allowed `UserPromptSubmit` stdout and context, so its guide and Stop rejection feedback supply that command instead. Grok still captures native turn identity internally. If recording fails, the diagnostic does not advertise the previous handoff as current. A subsequent Stop must match its own native turn ID to both the recorded turn and handoff, so an unrecorded new turn or missing native ID cannot reuse an old handoff. A duplicate of the same native turn deliberately preserves that turn's handoff. Retry the native prompt after recovering access before recording a handoff for the new turn.

For a legitimate input request, progress update or external blocker, use the explicit command before ending the turn:

```sh
barline-hook handoff \
  --binding /external/codex-binding.json \
  --reason input --next 'Ask the owner for the missing decision'
```

`--reason` accepts `progress`, `input` or `external-blocker`. The command reads the identity and current turn directly from the chosen binding; agents do not copy IDs out of model text. It records a non-completion handoff bound to that turn, fingerprint and ledger digest. This does not grant permission for any additional work, change the task's acceptance, or create a PASS. New native prompts clear the old handoff. Source or ledger changes invalidate it. If the binding is broken, recover the explicit configuration before recording a handoff; do not bypass the guard by inventing identity.

Repeated unchanged rejection returns stable diagnosis/handoff feedback. Minimal rejection history lives only in the external context and compares the observed fingerprint, ledger digest and blocking reason. A changed tree with the same missing-check reason is not called an unchanged rejection. Documented `stop_hook_active` (Grok `stopHookActive`, Antigravity `continuationActive`) markers retain this history across synthetic continuations, whether a continuation reuses or changes native turn identity; prompt wording is never used. Duplicate delivery is idempotent. A marker never allows completion, records a handoff or resumes repairs automatically. The hook cannot force endless continuation: client cancellation, native caps and failures remain possible, with acceptance unchanged.

Grok's `backgroundTasks` and `sessionCrons` arrays must both be present and empty before the adapter permits a `complete` decision, and Antigravity's `fullyIdle` boolean must be present and `true`. Missing fields are unknown, not idle. Account for pending background work or scheduled wakeups through a valid pause or explicit non-completion handoff. That handoff preserves the distinction between waiting and accepted completion.

### Optional registration examples

The files under `hooks/examples/` are inactive examples with placeholder absolute paths:

- `antigravity.json` uses `--client antigravity` in Antigravity's top-level named-hook format (`"barline"` with flat `PreInvocation` and `Stop` arrays).
- `claude.json` uses `--client claude` and a Claude-specific external binding.
- `codex.json` uses `--client codex` and a separate Codex binding.
- `grok.json` uses `--client grok` and a separate Grok binding.

Each example registers synchronous pre-turn (`PreInvocation` for Antigravity, `UserPromptSubmit` for Claude/Codex/Grok) and `Stop` command hooks with native timeout 10 seconds and evaluator timeout 5 seconds. Replace paths and explicitly enroll the intended session before opting in. Select only the example for the client you intend to run; do not install all examples into shared settings. Review existing hook registrations and use exactly one registration per event for this guard. Duplicated deliveries are harmless to acceptance but can contend on the context lock. A contended prompt remains allowed with a retry diagnostic where the client supports context; a contended Stop blocks.

Grok scans Claude-compatible hook sources by default. These older **explicit-binding** examples reject a wrong-client event; do not place the Claude example in a source that Grok also scans without reviewing that conflict. The directory-mode installer ignores valid foreign envelopes and needs no change to compatibility scanning. Preserve unrelated hooks and trust settings; do not disable vendor scanning wholesale merely to install Barline. Inspect the actual hook inventory before claiming native support.

## Verification boundary

### Setup and wrapper-app validation, 2026-10-27

The directory-mode installer was validated on macOS with Claude Code 2.1.311 inside T3 Code `0.1.3-nightly.20261027.3754`: an enrolled session blocked nonpassing `Stop`, accepted an explicit `input` handoff, cleared that handoff on the next prompt, and allowed completion on a current-tree `PASS`, while an unenrolled conversation completed without Barline intervention. Disposable enrollments were retired afterward; registration remains inert for unenrolled sessions.

These observations cover only that exact Claude launch mode. Antigravity (CLI, App, IDE, and ACP), Codex app-server, and Grok ACP modes have not yet had live native smoke validation and require separate observed testing before claiming native enforcement. Registration is not automatic task enrollment and native failure behavior can still fail open.

### Preparing an Antigravity smoke test

When you run the first live Antigravity smoke test, keep it away from your own Antigravity setup:

- **Use a disposable `--gemini-dir`.** Run `agy acp --gemini-dir /absolute/disposable/folder`. The program treats that folder as its home and loads the rules, skills, hooks and MCP servers it finds there, and nothing documented for `agy acp` turns that off. Install into that folder with `--config /absolute/disposable/folder/config/hooks.json`, so test hooks never touch `~/.gemini`.
- **Turn off automatic updates.** Set `AGY_CLI_DISABLE_AUTO_UPDATE=true` (the value is `true`) for automated runs, so the program cannot update itself partway through. `AGY_CLI_HIDE_ACCOUNT_INFO=true` also keeps account details out of captured output.
- **Keep the folder minimal.** Agy 1.5.23 gives the tools, skills, workflows, subagents and plugins it loads one customization budget of 20,000 tokens (`AGY_CUSTOMIZATION_BUDGET`) and silently cuts what does not fit. Barline's hooks are not part of that budget, but extra skills in the smoke folder can push the tools you are testing with out of it.

Barline already caps what a hook sends back (see Limits in the [command reference](reference.md#limits)). Record the observed `agy` version and launch mode below before claiming support.

### Fixture verification

Process fixtures in `tests/fixtures/hooks/` are source-derived examples, not native captures. They verify stdin/stdout/exit translation, read-only target observation, malformed and missing context, child filtering, native identities, handoffs, repeated rejection and deadline behavior for Antigravity, Claude Code, Codex CLI and Grok CLI. They cannot establish that a particular installed client loads, trusts or enforces its hooks. Native support must be recorded separately with the exact version, launch mode, isolated configuration and observed outcomes. No client configuration is activated by these examples.

### Native validation status, 2026-10-20

Native loading and Stop behavior were observed in the following exact versions and launch modes using disposable repositories and client profiles/settings. The release preparation suite had 77 tests at that date. The original native smoke run accompanied 71 tests; follow-up regressions cover failed prompt recording, worker deadlines, lightweight turn validation and timeout cleanup. Native prompt-recovery observations are recorded separately. Release preparation passed hosted CI on macOS/Linux with Python 3.10/3.14, including installation smoke tests for both the wheel and sdist.

| Client | Observed launch | Observed outcomes and limits |
| --- | --- | --- |
| Claude Code 2.1.304 | Print mode with explicit disposable settings, other settings sources excluded and session persistence disabled | Current PASS allowed Stop. Nonpassing evidence blocked repeated stops. An explicit input handoff allowed a question without acceptance; a later native prompt cleared it and blocked. Disabled hooks were inactive. A missing executable (exit 127) and native hook timeout allowed the client to finish. The native block cap ended the turn after its warning of nine consecutive blocks; Barline stayed nonpassing. SIGINT interrupted a later blocked turn. Print mode does not establish interactive workspace or hook trust behavior. |
| Codex CLI 0.163.0 | Interactive TUI with disposable CODEX_HOME, normal project trust and exact two-hook review | Untrusted hooks were skipped. Trusted hooks blocked nonpassing stops, allowed current PASS and allowed an explicit input handoff; a new native prompt cleared the handoff. Native continuations in this tested version retained the same turn_id and set stop_hook_active. Missing-executable and native-timeout failures returned to idle without a Barline PASS. User interruption ended repeated rejection. No native cap was reached in the bounded run. Fresh recovery supported immediate explicit enrollment and a valid native pause with unchanged ledger bytes. |
| Grok CLI 1.0.62 | Interactive PTY with disposable GROK_HOME, normal folder trust and a dedicated leader socket; then headless -p using that isolated trusted profile | Native inventory contained one UserPromptSubmit and one Stop hook, with compatibility hook/MCP discovery disabled. Current PASS allowed Stop. Nonpassing evidence blocked eight times, then the native continuation cap ended the turn with acceptance unchanged. An explicit input handoff allowed a question; the next prompt cleared it and blocked again. An untrusted folder ran no hooks. Missing executables and native timeouts failed open. Interactive cancellation preserved nonacceptance. |

These are observed workflow guards, not guarantees that a client cannot stop. Native failures, trust settings, cancellation and continuation caps can bypass enforcement while the Barline task remains nonpassing. A stopped client, exit 0 or a model's final text is never a Barline completion receipt. Do not raise native caps or install trust bypasses automatically.

The smoke fixtures used explicitly selected existing configured model routes; credentials stayed in process memory/environment. No global hook activation or trust configuration was changed, and test processes were stopped or exited. Exact commands and outcomes were recorded in the maintainer's tracker and are not published. Interactive Claude trust, other versions/modes and other operating systems remained unverified at that date; see the 2026-10-27 section for the one validated T3 path. Revalidate after native protocol or trust changes, and enroll a fresh binding after recovery.

The protocol sources consulted for this adapter implementation are the official [Antigravity hooks documentation](https://antigravity.google/docs/hooks.md), [Claude Code hooks reference](https://code.claude.com/docs/en/hooks), [Codex hooks documentation](https://learn.chatgpt.com/docs/hooks#stop), and [Grok CLI hooks guide](https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/10-hooks.md). Native timeout/crash/malformed-output behavior can fail open across clients (including Antigravity and Grok). A client stopping despite a guard failure is a protection limit, never evidence that Barline passed.
