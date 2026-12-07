# Optional T3 setup

Barline works without T3. For a T3 project, read the generic root `AGENT.md` and keep one lead-owned ledger outside the target checkout. Copy `t3.json` into a project only if its local-environment default fits that project.

The preserved `AGENT.legacy.md` records the original Lean/T3 session guide for provenance. It is historical guidance, not an additional dependency or current project policy. Machine-specific startup files and private policy repositories are not required.

After `start`, run `barline --state LEDGER brief --task TASK --role lead` and follow it. Paste the same command's `--role child` output into each delegated child's brief and `--role reviewer` output into each review brief, so every T3 thread gets only the guidance that fits its role and the task's rigor, deliverable and mode.

When delegating in T3, discover capabilities through `orchestrator_capabilities`, delegate through `delegate_task`, and retain task IDs. Inspect `task_status`, durable `t3_thread_read` records and actual artifacts before integration. Worktree children start from committed state. A runtime-mode ceiling does not enforce a read-only brief or prohibit further delegation.

Only the lead updates Barline's ledger. Include live child IDs, providers, worktrees, integration state and next actions in a checkpoint handoff; preserve unintegrated artifacts separately. T3 has no hook of its own; a Claude Code session inside T3 can use the Claude hook (see [completion-hooks.md](../../docs/completion-hooks.md), validated in one T3 nightly).
