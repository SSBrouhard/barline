"""Check execution: owned process groups, deadlines, signals and recorded evidence."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import IO, TYPE_CHECKING, Any

from barline.contracts import admit, admit_contract, failures_on
from barline.errors import Denied, require
from barline.fingerprint import snapshot
from barline.ledger import locked, logs_dir, run_guard, save

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import FrameType

    from barline.ledger import StrPath
    from barline.shapes import CheckEvidence, CheckStatus, RunRecord, Session, Task


def group_alive(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def kill_group(group: int) -> None:
    try:
        os.killpg(group, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


_SPAWN_GUARD = {"active": False, "pending": False}


def _handle_term(signum: int, frame: FrameType | None) -> None:
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.SIG_IGN)
    if _SPAWN_GUARD["active"]:
        _SPAWN_GUARD["pending"] = True
        return
    raise KeyboardInterrupt


def launch(argv: list[str], cwd: StrPath, out: IO[bytes], timeout: float, e: CheckEvidence | dict[str, Any],
           s: Session | None, state_path: StrPath, persist: Callable[[], None] | None = None,
           fence_fd: int | None = None) -> tuple[int | None, str]:
    """Run one owned process group; returns (exit code, interruption detail)."""
    deadline = time.monotonic() + timeout
    _SPAWN_GUARD["active"] = True
    _SPAWN_GUARD["pending"] = False
    try:
        p = subprocess.Popen(
            argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
            start_new_session=True, pass_fds=(fence_fd,) if fence_fd is not None else (),
        )
    finally:
        _SPAWN_GUARD["active"] = False
    try:
        if _SPAWN_GUARD["pending"]:
            _SPAWN_GUARD["pending"] = False
            raise KeyboardInterrupt
        e["process_group"] = p.pid
        if persist is not None:
            persist()
        else:
            save(state_path, s)
        rc = p.wait(timeout=max(0, deadline - time.monotonic()))
        if time.monotonic() > deadline:
            # Seen only after the deadline, so the run cannot be shown to have finished within it.
            raise subprocess.TimeoutExpired(argv, timeout)
        # The run is not over while processes it started in its group are still working.
        while group_alive(p.pid):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                kill_group(p.pid)
                return None, "Processes started by the check were still running at the timeout; owned process group terminated"
            time.sleep(min(0.05, remaining))
        if time.monotonic() > deadline:
            # The group may have ended during the last sleep, after the deadline had already passed.
            raise subprocess.TimeoutExpired(argv, timeout)
        return rc, ""
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        kill_group(p.pid)
        p.wait()
        return None, "Timed out or interrupted; owned process group terminated"
    except BaseException:
        kill_group(p.pid)
        p.wait()
        raise


def execute(s: Session, t: Task, name: str, state_path: StrPath, task_id: str = "TASK") -> CheckEvidence:
    admit(t)
    admit_contract(t)
    require(name in t["contract"]["checks"], "Command is outside frozen contract")
    c = t["contract"]["checks"][name]
    timeout = c["timeout_seconds"]
    expected = c.get("expected_exit", 0)
    before = snapshot(t["repo"])
    # Counted per tree, not consecutively, so returning to an earlier tree cannot reset it.
    require(failures_on(t, name, before["fingerprint"]) < 2,
            f"Spin: check {name} already failed twice on this exact tree. Change the tree before rerunning, "
            f"or checkpoint --task {task_id} and diagnose with new causal evidence")
    rid = f"check-{len(s['events'])}"
    logs = logs_dir(state_path)
    logs.mkdir(exist_ok=True)
    log = logs / (rid + ".log")
    e: CheckEvidence = {"attempt_id": rid, "check": name, "status": "BLOCKED", "exit_code": None, "argv": c["argv"],
         "expected_exit": expected, "fingerprint": before["fingerprint"],
         "head": before["head"], "log": str(log),
         "detail": "Check started without a recorded completion; verify owned process before rerunning",
         "environment": {"python": sys.version.split()[0], "platform": sys.platform}, "time": time.time()}
    repeat = c.get("repeat", 1)
    runs: list[RunRecord] | None = [] if "repeat" in c else None
    if runs is not None:
        e["runs"] = runs
    t["evidence"].append(e)
    s["events"].append({"event": "check-start", "id": rid, "check": name})
    # Persist uncertainty before launch so a killed lead cannot expose an older PASS.
    save(state_path, s)
    rc: int | None = None
    status: CheckStatus = "BLOCKED"
    detail = ""
    try:
        with log.open("wb") as out:
            for index in range(repeat):
                if runs is not None:
                    out.write(f"== run {index + 1} of {repeat} ==\n".encode())
                    out.flush()
                    # Saved with the process group, so a killed lead still leaves this run on record.
                    run_record: RunRecord = {"phase": "repeat", "exit_code": None,
                                  "detail": "Run started without a recorded completion"}
                    runs.append(run_record)
                rc, detail = launch(c["argv"], t["repo"], out, timeout, e, s, state_path)
                if runs is not None:
                    run_record["exit_code"] = rc
                    if detail:
                        run_record["detail"] = detail
                    else:
                        del run_record["detail"]
                if detail or rc != expected:
                    break
                # Each later run must see the same source; a change once seen stays final even if undone.
                if index < repeat - 1 and snapshot(t["repo"])["fingerprint"] != before["fingerprint"]:
                    status, detail = "INCONCLUSIVE", "A repeat run changed the source; rerun after inspecting changes"
                    break
            if not detail:
                status = "PASS" if rc == expected else "FAIL"
    except OSError as exc:
        detail = str(exc)
    except KeyboardInterrupt:
        detail = "Timed out or interrupted; owned process group terminated"
    finally:
        try:
            after = snapshot(t["repo"])
            if before["fingerprint"] != after["fingerprint"]:
                e["after_fingerprint"] = after["fingerprint"]
                if rc is not None and rc != expected:
                    e["exit_failed"] = True
                status, detail = "INCONCLUSIVE", "Check changed source; rerun after inspecting changes"
        except (Denied, OSError) as exc:
            if rc is not None and rc != expected:
                e["exit_failed"] = True
            status, detail = "INCONCLUSIVE", f"Source could not be read after the check: {exc}"
        e.update({"status": status, "exit_code": rc, "detail": detail})
        s["events"].append({"event": "check-finish", "id": rid, "status": status})
        save(state_path, s)
    return e


def split_execute(state_path: StrPath, task_id: str, name: str) -> CheckEvidence:
    """Run a check without holding the ledger lock across Git hashing or subprocess execution."""
    state_path = Path(state_path).resolve()
    s0 = json.loads(state_path.read_bytes())
    require(type(s0) is dict and type(s0.get("version")) is int and s0["version"] == 2,
            "Unsupported ledger version; preserve the original and review conversion before continuing")
    require(type(s0.get("tasks")) is dict and task_id in s0["tasks"], f"Task does not exist: {task_id}")
    t0 = s0["tasks"][task_id]
    admit(t0)
    admit_contract(t0)
    require(name in t0["contract"]["checks"], "Command is outside frozen contract")
    c = t0["contract"]["checks"][name]
    repo = t0["repo"]
    timeout = c["timeout_seconds"]
    expected = c.get("expected_exit", 0)
    repeat = c.get("repeat", 1)

    prev_term = signal.getsignal(signal.SIGTERM)
    prev_hup = signal.getsignal(signal.SIGHUP)
    signal.signal(signal.SIGTERM, _handle_term)
    signal.signal(signal.SIGHUP, _handle_term)
    try:
        with run_guard(state_path, repo) as fence:
            before = snapshot(repo)
            logs = logs_dir(state_path)
            logs.mkdir(exist_ok=True)
            with locked(state_path) as path:
                s = json.loads(path.read_bytes())
                require(type(s) is dict and type(s.get("version")) is int and s["version"] == 2,
                        "Unsupported ledger version; preserve the original and review conversion before continuing")
                t = s["tasks"][task_id]
                admit(t)
                admit_contract(t)
                require(failures_on(t, name, before["fingerprint"]) < 2,
                        f"Spin: check {name} already failed twice on this exact tree. Change the tree before rerunning, "
                        f"or checkpoint --task {task_id} and diagnose with new causal evidence")
                rid = f"check-{len(s['events'])}"
                log = logs / (rid + ".log")
                e: CheckEvidence = {"attempt_id": rid, "check": name, "status": "BLOCKED", "exit_code": None, "argv": c["argv"],
                     "expected_exit": expected, "fingerprint": before["fingerprint"],
                     "head": before["head"], "log": str(log),
                     "detail": "Check started without a recorded completion; verify owned process before rerunning",
                     "environment": {"python": sys.version.split()[0], "platform": sys.platform}, "time": time.time()}
                runs: list[RunRecord] | None = [] if "repeat" in c else None
                if runs is not None:
                    e["runs"] = runs
                t["evidence"].append(e)
                s["events"].append({"event": "check-start", "id": rid, "check": name})
                save(path, s)

            def persist() -> None:
                with locked(state_path) as path:
                    fresh = json.loads(path.read_bytes())
                    rec = next(x for x in fresh["tasks"][task_id]["evidence"] if x.get("attempt_id") == rid)
                    rec.update(e)
                    save(path, fresh)

            rc: int | None = None
            status: CheckStatus = "BLOCKED"
            detail = ""
            try:
                with log.open("wb") as out:
                    for index in range(repeat):
                        if runs is not None:
                            out.write(f"== run {index + 1} of {repeat} ==\n".encode())
                            out.flush()
                            run_record: RunRecord = {"phase": "repeat", "exit_code": None,
                                          "detail": "Run started without a recorded completion"}
                            runs.append(run_record)
                        rc, detail = launch(c["argv"], repo, out, timeout, e, None, state_path,
                                            persist=persist, fence_fd=fence.fileno())
                        if runs is not None:
                            run_record["exit_code"] = rc
                            if detail:
                                run_record["detail"] = detail
                            else:
                                del run_record["detail"]
                        if detail or rc != expected:
                            break
                        if index < repeat - 1 and snapshot(repo)["fingerprint"] != before["fingerprint"]:
                            status, detail = "INCONCLUSIVE", "A repeat run changed the source; rerun after inspecting changes"
                            break
                    if not detail:
                        status = "PASS" if rc == expected else "FAIL"
            except Denied as exc:
                detail = str(exc)
            except OSError as exc:
                detail = str(exc)
            except KeyboardInterrupt:
                detail = "Timed out or interrupted; owned process group terminated"
            finally:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                signal.signal(signal.SIGHUP, signal.SIG_IGN)
                try:
                    after = snapshot(repo)
                    if before["fingerprint"] != after["fingerprint"]:
                        e["after_fingerprint"] = after["fingerprint"]
                        if rc is not None and rc != expected:
                            e["exit_failed"] = True
                        status, detail = "INCONCLUSIVE", "Check changed source; rerun after inspecting changes"
                except (Denied, OSError) as exc:
                    if rc is not None and rc != expected:
                        e["exit_failed"] = True
                    status, detail = "INCONCLUSIVE", f"Source could not be read after the check: {exc}"
                e.update({"status": status, "exit_code": rc, "detail": detail})
                with locked(state_path, bound_ms=60000) as path:
                    fresh = json.loads(path.read_bytes())
                    rec = next(x for x in fresh["tasks"][task_id]["evidence"] if x.get("attempt_id") == rid)
                    rec.update(e)
                    fresh["events"].append({"event": "check-finish", "id": rid, "status": status})
                    fresh["events"].append({"event": "run", "time": time.time()})
                    save(path, fresh)
        return e
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGHUP, prev_hup)
