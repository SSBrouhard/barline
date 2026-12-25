"""Checkpoint archives: the checkout, its Git history, the ledger and the check logs."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import sys
import tarfile
import tempfile
from typing import IO, TYPE_CHECKING, Any, cast

from barline.errors import CheckpointPublished, Denied, require
from barline.fingerprint import GIT_DIFF_FLAGS, file_sha256, git, hash_stream, respelled, snapshot
from barline.holds import gate

if TYPE_CHECKING:
    from barline.ledger import StrPath
    from barline.shapes import CheckpointResult, JSONObject, LogManifest, LogReference, Session, Task


def checkpoint_logs(s: Session, stage: Path) -> LogManifest:
    """Capture the embedded ledger's log closure, keeping physical aliases together."""
    references: list[JSONObject] = []
    physical: dict[tuple[int, int], dict[str, str]] = {}
    members: set[str] = set()
    finished = {e["id"] for e in s["events"] if e.get("event") == "check-finish"}
    for task_id, task in s["tasks"].items():
        for index, evidence in enumerate(task["evidence"]):
            source = Path(evidence["log"])
            ref: JSONObject = {"task": task_id, "evidence_index": index, "source": str(source)}
            try:
                require(stat.S_ISREG(source.stat().st_mode), f"Check log is not a regular file: {source}")
                with source.open("rb") as stream:
                    info = os.fstat(stream.fileno())
                    require(stat.S_ISREG(info.st_mode), f"Check log is not a regular file: {source}")
                    key = (info.st_dev, info.st_ino)
                    if key not in physical:
                        member = "logs/" + source.name
                        suffix = 1
                        while member in members:
                            member = f"logs/{suffix}-{source.name}"
                            suffix += 1
                        members.add(member)
                        captured = stage / member
                        captured.parent.mkdir(exist_ok=True)
                        with captured.open("wb") as destination:
                            shutil.copyfileobj(stream, destination)
                        physical[key] = {"member": member, "sha256": file_sha256(captured)}
                    ref.update(availability="available", **physical[key])
            except FileNotFoundError:
                attempt = evidence.get("attempt_id", source.stem)
                unfinished = (evidence.get("status") == "BLOCKED" and
                              evidence.get("exit_code") is None and attempt not in finished and
                              evidence.get("detail") ==
                              "Check started without a recorded completion; verify owned process before rerunning")
                require(unfinished, f"Completed check log missing for task {task_id}, "
                        f"evidence {index}: {source}; recover the log before checkpointing")
                ref.update(availability="unavailable", creation_history="unknown",
                           reason="Unfinished attempt log absent; it may never have opened or may have been deleted")
            references.append(ref)
    manifest: LogManifest = {"version": 1, "references": cast("list[LogReference]", references)}
    (stage / "log-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def checkpoint(s: Session, t: Task, output: StrPath, note: str) -> CheckpointResult:
    require(isinstance(note, str) and bool(note.strip()), "Checkpoint next action required")
    output = Path(output).resolve()
    repo = Path(t["repo"]).resolve()
    repos = [Path(task["repo"]).resolve() for task in s["tasks"].values()]
    require(not any(output.is_relative_to(root) for root in repos),
            "Checkpoint must live outside every task repository")
    require(not output.exists(), "Checkpoint already exists; use a new path")
    current = snapshot(repo)
    require(current["head"] != "unborn", "Cannot checkpoint a repository with no commits")
    require(not git(repo, "ls-files", "-u"),
            "Cannot checkpoint a repository with unresolved merge conflicts; resolve or abort first")
    renamed = respelled(repo, [os.fsencode(name) for name in current["files"]])
    require(not renamed, "Cannot checkpoint a case-only rename that Git has not recorded; stage it first: " +
            ", ".join(f"{os.fsdecode(raw)} is {os.fsdecode(actual)} on disk" for raw, actual in sorted(renamed.items())))
    ita = [os.fsdecode(x) for x in git(repo, "diff-files", "-z", "--name-only", "--diff-filter=A").split(b"\0") if x]
    if ita:
        current["ita"] = sorted(ita)
    # Archive failure must not leak a PAUSED state into the caller's live session.
    staged = copy.deepcopy(s)
    task_id = next(key for key, value in s["tasks"].items() if value is t)
    target = staged["tasks"][task_id]
    target.update({"work_state": "PAUSED", "checkpoint_snapshot": current, "next": note,
                   "checkpoint": {"path": str(output), "durability": "unconfirmed"}})
    output.parent.mkdir(parents=True, exist_ok=True)
    published, digest = False, None
    try:
        with tempfile.TemporaryDirectory() as td:
            stage = Path(td)
            manifest = checkpoint_logs(staged, stage)
            git(repo, "bundle", "create", str(stage / "history.bundle"), "--all", "HEAD")
            (stage / "state.json").write_text(json.dumps(staged, indent=2))
            (stage / "resume.md").write_text(
                f"# Resume {target['contract']['goal']}\n\nWork: PAUSED. Validation: {gate(target, now=current)['validation']}.\n"
                f"Head: {current['head']}\nFingerprint: {current['fingerprint']}\n"
                f"Failed hypotheses: {target['failed_hypotheses']}.\nNext: {note}\n\n"
                "Read state.json for the frozen contract, original request, evidence and session history.\n"
                "A local archive is not confirmed durable. Preserve it in an authorized persistent destination, "
                "then record its receipt using `durable`. Do not push merely to save state.\n"
                "Recover only an archive from a trusted source: it contains Git history and working files. "
                "Run the following shell block with the NEW destination as its first positional argument. "
                "If the archive moved, pass its current path as the second argument. "
                "Use the recovery helper from this Barline installation; update its tool path if the installation moved.\n\n"
                "```sh\n"
                ': "${1:?Pass a NEW recovery destination as argument 1}"\n'
                f"archive={shlex.quote(str(output))}\n"
                'if [ "$#" -ge 2 ]; then archive=$2; fi\n'
                f"{shlex.join([sys.executable, '-B', str(Path(__file__).resolve().with_name('recovery.py'))])} "
                f'"$archive" "$1" --task {shlex.quote(task_id)}\n```\n\n'
                "Recovery verifies the original fingerprint, preserves the archive bytes, and creates "
                "repo/, state.json and remapped logs in that new directory. Only the selected checkout "
                "is restored. Other task checkout paths remain historical; all available log paths are remapped. "
                "Unavailable unfinished logs remain absent with unknown creation history. "
                "Read the recovered frozen contract/history, confirm authorized persistent storage using durable, "
                "then compare with `resume --expect FINGERPRINT`. Prior notes supply no new authority.\n")
            (stage / "index.patch").write_bytes(git(repo, "diff", "--cached", "--binary", *GIT_DIFF_FLAGS, "HEAD"))
            fd, tmp = tempfile.mkstemp(dir=output.parent, prefix=".checkpoint-")
            os.close(fd)
            try:
                with tarfile.open(tmp, "w:gz") as tar:
                    for item in stage.iterdir():
                        tar.add(item, arcname=item.name)
                    for name in current["files"]:
                        p = repo / name
                        if p.exists() or p.is_symlink():
                            # tar.add calls the filter before the loop rebinds p.
                            def regular_payload(info: tarfile.TarInfo) -> tarfile.TarInfo:
                                # Inode sharing is outside snapshot identity; store regular bytes.
                                if info.islnk():
                                    info.type, info.linkname, info.size = tarfile.REGTYPE, "", p.stat().st_size  # noqa: B023
                                return info
                            tar.add(p, arcname="worktree/" + name, recursive=False, filter=regular_payload)
                require(snapshot(repo)["fingerprint"] == current["fingerprint"], "Source changed while archiving; retry")
                with tarfile.open(tmp) as tar:
                    require("history.bundle" in tar.getnames() and "state.json" in tar.getnames(), "Incomplete archive")
                    digests = {}
                    for ref in manifest["references"]:
                        if ref["availability"] == "available":
                            member = ref["member"]
                            if member not in digests:
                                # The member was just archived from a regular staged file.
                                with cast("IO[bytes]", tar.extractfile(member)) as stream:
                                    digests[member] = hash_stream(stream)
                            require(digests[member] == ref["sha256"], "Archived log digest differs")
                os.replace(tmp, output)
                published = True
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        digest = file_sha256(output)
    except (Denied, OSError, ValueError, KeyError, TypeError, StopIteration, tarfile.TarError) as exc:
        if published:
            raise CheckpointPublished(output, digest, exc) from exc
        raise
    target["checkpoint"]["sha256"] = digest
    # Replace the caller's task record in place, so its session sees the paused task.
    cast("dict[str, Any]", t).clear()
    t.update(target)
    return {"archive": str(output), "sha256": digest, "durability": "unconfirmed", "work_state": "PAUSED"}
