"""Frozen task contracts: validation, rigor ranking, admission and evidence rules."""
from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, cast

from barline.errors import Denied, require

if TYPE_CHECKING:
    from collections.abc import Mapping

    from barline.shapes import CheckEvidence, CheckSpec, Contract, Task

RIGOR_ORDER = ("quick", "standard", "reviewed")
DELIVERABLES = ("change", "operation")


def rigor(c: Mapping[str, Any]) -> str:
    # Defaults are read, never written, so stored contracts stay byte-identical.
    return c.get("rigor", "standard")


def deliverable(c: Mapping[str, Any]) -> str:
    return c.get("deliverable", "change")


def contract(c: Any) -> Contract:
    # Collect every fault so one refusal names all of them instead of looping fix-retry.
    if not isinstance(c, dict):
        raise Denied("Contract must be a JSON object", ["Contract must be a JSON object"])
    faults: list[str] = []
    def need(condition: object, message: str) -> bool:
        if not condition:
            faults.append(message)
        return bool(condition)
    for field in ("goal", "owner_request", "mode", "checks", "required_external",
                  "must_happen", "must_never", "non_goals", "policy_sources"):
        need(field in c, f"Contract missing {field}")
    if "goal" in c:
        need(isinstance(c["goal"], str) and bool(c["goal"].strip()), "Goal must be non-empty text")
    if "owner_request" in c:
        need(isinstance(c["owner_request"], str) and bool(c["owner_request"].strip()),
             "Owner request must be non-empty text")
    if "policy_sources" in c:
        ps = c["policy_sources"]
        need(isinstance(ps, list) and bool(ps) and all(isinstance(x, str) and bool(x.strip()) for x in ps),
             "Policy sources must be a non-empty list of non-empty strings")
    for list_field in ("must_happen", "must_never", "non_goals"):
        if list_field in c:
            val = c[list_field]
            need(isinstance(val, list) and all(isinstance(x, str) for x in val),
                 f"{list_field} must be a list of strings")
    if "mode" in c:
        need(c["mode"] in ("local", "pr"), "Mode must be local or pr")
    if "rigor" in c:
        need(c["rigor"] in RIGOR_ORDER, "Rigor must be quick, standard or reviewed")
    if "deliverable" in c:
        need(c["deliverable"] in DELIVERABLES, "Deliverable must be change or operation")
    # Raw JSON values: need() records a fault rather than narrowing the type.
    checks: Any = c.get("checks")
    if "checks" in c and need(isinstance(checks, dict) and checks, "At least one real check required"):
        for name, check in checks.items():
            need(name.replace("-", "").replace("_", "").isalnum(), "Unsafe check name")
            if not need(isinstance(check, dict), f"Check {name} must be an object"):
                continue
            need(isinstance(check.get("argv"), list) and check["argv"] and
                 all(isinstance(a, str) for a in check["argv"]), "Check needs argv, no shell string")
            timeout = check.get("timeout_seconds")
            need(type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0,
                 "Check timeout must be a positive finite number")
            need(type(check.get("expected_exit", 0)) is int, "Expected exit must be integer")
            if "repeat" in check:
                need(type(check["repeat"]) is int and 1 <= check["repeat"] <= 100,
                     f"Check {name}: repeat must be an integer from 1 to 100")
            # Refused rather than ignored, so no contract can believe this proof ran.
            need("fail_first" not in check, f"Check {name}: fail_first is not supported by this version")
    external: Any = c.get("required_external")
    if "required_external" in c and need(
            isinstance(external, list) and all(isinstance(k, str) and bool(k.strip()) for k in external),
            "External requirements must be a list of names"):
        if c.get("mode") == "pr":
            need({"repo-ci", "final-adversarial-review"} <= set(external),
                 "PR mode requires repository CI and final adversarial review")
        if c.get("rigor") == "reviewed":
            # In PR mode the required final adversarial review is that independent review.
            need("independent-review" in external or
                 (c.get("mode") == "pr" and "final-adversarial-review" in external),
                 "Reviewed rigor requires independent-review in required_external")
        if c.get("deliverable") == "operation":
            need("operation-readback" in external,
                 "Operation deliverable requires operation-readback in required_external")
    if faults:
        raise Denied("; ".join(faults), faults)
    return cast("Contract", c)


def contract_faults(c: Any) -> list[str]:
    """Faults of a stored contract; one frozen by an older release may break rules it never knew."""
    try:
        contract(c)
    except Denied as exc:
        return exc.faults or [str(exc)]
    return []


def legacy_shape(c: Any) -> None:
    """Validate a stored contract without this version's new rules, which gate reports as a hold."""
    require(isinstance(c, dict), "Invalid task contract")
    shape = {k: v for k, v in c.items() if k not in ("rigor", "deliverable")}
    if isinstance(c.get("checks"), dict):
        shape["checks"] = {name: {k: v for k, v in check.items() if k not in ("repeat", "fail_first")}
                           if isinstance(check, dict) else check for name, check in c["checks"].items()}
    contract(shape)


def admit_contract(t: Task) -> None:
    faults = contract_faults(t["contract"])
    if faults:
        raise Denied("Stored contract is invalid for this version; continue in a linked task using "
                     "start --follows with a valid contract: " + "; ".join(faults), faults)


def admit(task: Task) -> None:
    require(not task.get("superseded_by") and not task.get("contract_conflicts"),
            "Contract is conflicted or superseded; start a linked follow-up task")
    require(task["work_state"] == "ACTIVE", "Task is paused; inspect checkpoint before resuming")
    require(task["failed_hypotheses"] < 2, "Two failed repair hypotheses; diagnosis checkpoint required")


def rank(c: Mapping[str, Any]) -> int:
    # An unknown stored rigor ranks highest, so a follow-up cannot use it to lower the bar.
    return RIGOR_ORDER.index(rigor(c)) if rigor(c) in RIGOR_ORDER else len(RIGOR_ORDER) - 1


def proof_complete(check: CheckSpec | Mapping[str, Any], e: CheckEvidence) -> bool:
    """A PASS for a check with repeat must carry every configured run; an older release recorded one."""
    if e["status"] != "PASS" or "repeat" not in check:
        return True
    expected = check.get("expected_exit", 0)
    runs = e.get("runs")
    return (e.get("expected_exit", 0) == expected and isinstance(runs, list) and
            len(runs) == check["repeat"] and
            all(isinstance(r, dict) and type(r.get("exit_code")) is int and r["exit_code"] == expected
                for r in runs))


def failures_on(t: Task, name: str, fingerprint: str) -> int:
    # Failures before the latest diagnosis stay in history but no longer count toward spin.
    # A failing check that also mutated the tree still counts toward spin on its starting tree.
    return sum(1 for e in t["evidence"][t.get("spin_floor", 0):]
               if e["check"] == name and e["fingerprint"] == fingerprint and
               (e["status"] == "FAIL" or e.get("exit_failed")))
