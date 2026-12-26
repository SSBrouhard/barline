"""Typed shapes of Barline's JSON records: ledger, contract, evidence, holds and hook bindings.

These are static descriptions for type checkers and readers; nothing validates against them at
runtime, and the runtime modules import them only under TYPE_CHECKING so they add no import cost.
Python 3.10 has no typing.NotRequired, so optional keys live in a `total=False` subclass of a
private base that holds the required keys.

Stored records may come from older releases. Fields whose values this version tolerates but does
not define (an unknown stored rigor, for example) are typed `str` rather than a Literal.
"""
from __future__ import annotations

from typing import Any, Literal, TypedDict

Rigor = Literal["quick", "standard", "reviewed"]
Deliverable = Literal["change", "operation"]
Mode = Literal["local", "pr"]
Role = Literal["lead", "child", "reviewer"]
CheckStatus = Literal["PASS", "FAIL", "BLOCKED", "INCONCLUSIVE"]
ScopeOutcome = Literal["unknown", "not-met", "met"]
WorkState = Literal["ACTIVE", "PAUSED"]
HoldKind = Literal["fixed", "soft"]
HandoffReason = Literal["progress", "input", "external-blocker"]
Client = Literal["claude", "codex", "grok", "antigravity"]

# A free-form JSON object, for requests and results whose keys vary by operation.
JSONObject = dict[str, Any]


class _CheckSpecRequired(TypedDict):
    argv: list[str]
    timeout_seconds: float


class CheckSpec(_CheckSpecRequired, total=False):
    """One contract check: an argv run without a shell, its deadline and its expected exit."""

    expected_exit: int
    repeat: int


class _ContractRequired(TypedDict):
    goal: str
    owner_request: str
    mode: Mode
    checks: dict[str, CheckSpec]
    required_external: list[str]
    must_happen: list[str]
    must_never: list[str]
    non_goals: list[str]
    policy_sources: list[str]


class Contract(_ContractRequired, total=False):
    """The frozen task contract. Missing rigor reads as standard and deliverable as change."""

    rigor: str
    deliverable: str


class _SnapshotRequired(TypedDict):
    head: str
    branch: str
    fingerprint: str
    dirty: bool
    status: str
    files: list[str]


class Snapshot(_SnapshotRequired, total=False):
    """Exact-tree identity of a checkout; `fingerprint` is `v2:`-prefixed for this version.

    A checkpoint's frozen snapshot also lists the intent-to-add paths (`ita`) it must restore.
    `hidden` lists changes that `git status` does not report, which still make the tree dirty.
    """

    ita: list[str]
    hidden: list[str]


class RunRecord(TypedDict, total=False):
    """One run of a check with `repeat`."""

    phase: str
    exit_code: int | None
    detail: str


class _CheckEvidenceRequired(TypedDict):
    attempt_id: str
    check: str
    status: CheckStatus
    exit_code: int | None
    argv: list[str]
    expected_exit: int
    fingerprint: str
    head: str
    log: str
    detail: str
    environment: dict[str, str]
    time: float


class CheckEvidence(_CheckEvidenceRequired, total=False):
    """One recorded check attempt on the tree named by `fingerprint`."""

    runs: list[RunRecord]
    after_fingerprint: str
    exit_failed: bool
    process_group: int


class ExternalReceipt(TypedDict):
    """A lead-recorded external verification (CI, review, readback) for one exact tree."""

    kind: str
    reference: str
    head: str
    fingerprint: str
    verified_by: str | None
    result: CheckStatus
    assurance: str


class Hypothesis(TypedDict):
    description: str
    result: Literal["failed", "supported"]


class ContractConflict(TypedDict):
    evidence: str
    time: float


class _CheckpointRecordRequired(TypedDict):
    path: str
    durability: str


class CheckpointRecord(_CheckpointRecordRequired, total=False):
    """Where a task's checkpoint archive lives and whether its persistence was confirmed."""

    sha256: str | None
    location: str


class _TaskRequired(TypedDict):
    repo: str
    contract: Contract
    base: Snapshot
    work_state: WorkState
    scope_outcome: ScopeOutcome
    scope_fingerprint: str | None
    evidence: list[CheckEvidence]
    external: list[ExternalReceipt]
    hypotheses: list[Hypothesis]
    failed_hypotheses: int
    parked: list[str]


class Task(_TaskRequired, total=False):
    """One task record in the session ledger."""

    follows: str
    superseded_by: str
    contract_conflicts: list[ContractConflict]
    scope_evidence: str
    diagnoses: list[str]
    spin_floor: int
    checkpoint: CheckpointRecord
    checkpoint_snapshot: Snapshot
    next: str


class Event(TypedDict, total=False):
    """One session ledger event; the keys present depend on `event`."""

    event: str
    time: float
    id: str
    check: str
    status: CheckStatus


class Session(TypedDict):
    """The lead-owned session ledger (version 2)."""

    version: int
    tasks: dict[str, Task]
    events: list[Event]


class Placeholder(TypedDict):
    """An argument the agent fills in, such as PATH or RESULT."""

    ph: str


class CliStep(TypedDict):
    """A Barline command: shell-quoted `cli`, literal `argv`, and the `fill` placeholder indexes."""

    cli: str
    argv: list[str]
    fill: list[int]


class DoStep(TypedDict):
    """An action outside Barline, named by a stable key."""

    do: str
    text: str


class ClearStep(TypedDict):
    """Clear the named hold first."""

    clear: str


Step = CliStep | DoStep | ClearStep


class _HoldRequired(TypedDict):
    code: str
    kind: HoldKind
    message: str
    steps: list[list[Step]]


class Hold(_HoldRequired, total=False):
    """One gate blocker. `steps` are alternatives, each an ordered sequence; `next` is their prose."""

    next: str


class GateResult(TypedDict):
    """The read-only gate verdict for one task on one tree."""

    validation: CheckStatus
    scope: ScopeOutcome
    work_state: WorkState
    head: str
    fingerprint: str
    missing: list[str]
    failed: list[str]
    blocked: list[str]
    inconclusive: list[str]
    reasons: list[str]
    holds: list[Hold]
    passing: list[str]
    follows: str | None
    superseded_by: str | None
    contract_conflicts: list[ContractConflict]
    external_receipts: list[ExternalReceipt]
    assurance: str


class CheckpointResult(TypedDict):
    archive: str
    sha256: str | None
    durability: str
    work_state: WorkState


class _LogReferenceRequired(TypedDict):
    task: str
    evidence_index: int
    source: str
    availability: Literal["available", "unavailable"]


class LogReference(_LogReferenceRequired, total=False):
    """Where one evidence log is in a checkpoint archive, or why it is absent."""

    member: str
    sha256: str
    creation_history: str
    reason: str


class LogManifest(TypedDict):
    version: int
    references: list[LogReference]


class Handoff(TypedDict):
    """An explicit non-completion handoff recorded for one native turn and one exact tree."""

    reason: HandoffReason
    next: str
    turn_id: str
    identity: JSONObject
    fingerprint: str
    ledger_digest: str


class _HookBindingRequired(TypedDict):
    version: int
    client: Client
    session_id: str
    role: Literal["lead"]
    repo: str
    state: str
    task: str
    turn_id: str | None
    handoff: Handoff | None


class HookBinding(_HookBindingRequired, total=False):
    """The adapter context binding one native lead session to one task (bindings directory JSON)."""

    native_cwd: str
    repos: list[str]
    guidance_sent: bool
    rejection: JSONObject
