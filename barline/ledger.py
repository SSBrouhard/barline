"""Session ledger storage: atomic saves, log paths, ledger and run locks, task identity."""
from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import random
import tempfile
import time
from typing import IO, TYPE_CHECKING, Any

from barline.errors import Denied, require

if TYPE_CHECKING:
    from collections.abc import Iterator

    from barline.shapes import JSONObject

StrPath = str | os.PathLike[str]

RUN_BUSY = "A check is already running on this checkout (or its orphan is still alive)"
# Some network filesystems cannot lock a directory; the ledger's own run lock still applies there.
NO_DIRECTORY_LOCK = {errno.ENOTSUP, errno.EOPNOTSUPP, errno.EBADF, errno.ENOLCK, errno.EINVAL, errno.ENOSYS}


def save(path: StrPath, value: object) -> None:
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".barline-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(value, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def logs_dir(state_path: StrPath) -> Path:
    state_path = Path(state_path)
    if state_path.suffix == ".json":
        return state_path.parent / (state_path.stem + "-logs")
    return state_path.parent / (state_path.name + ".logs")


def run_lock_path(state_path: StrPath, repo: StrPath) -> Path:
    state_path = Path(state_path).resolve()
    digest = hashlib.sha256(str(Path(repo).resolve()).encode()).hexdigest()[:12]
    return state_path.parent / f".{state_path.name}.run-{digest}.lock"


@contextlib.contextmanager
def _flock(lockfile: StrPath, mode: int, bound_ms: float, message: str,
           create: bool = True) -> Iterator[IO[Any]]:
    with open(lockfile, "a" if create else "rb") as handle:
        deadline = time.monotonic() + (bound_ms / 1000.0)
        pause = 0.002
        while True:
            try:
                fcntl.flock(handle, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Denied(message) from None
                time.sleep(min(pause * random.uniform(0.5, 1.5), max(0.0, deadline - time.monotonic())))
                pause = min(pause * 2, 0.02)
        yield handle


@contextlib.contextmanager
def locked(path: StrPath, bound_ms: float = 10000) -> Iterator[Path]:
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _flock(str(path) + ".lock", fcntl.LOCK_EX, bound_ms,
                "Lead ledger is busy; retry after the current atomic action", create=True):
        yield path


@contextlib.contextmanager
def run_guard(state_path: StrPath, repo: StrPath) -> Iterator[tuple[int, ...]]:
    """Allow one run per checkout; yields the lock descriptors a check inherits.

    If the runner is killed, the lock lasts only while some process still holds those descriptors. A child
    started with them closed (Python's subprocess default) does not, so a crash needs a manual check."""
    lockfile = run_lock_path(state_path, repo)
    lockfile.parent.mkdir(parents=True, exist_ok=True)
    with _flock(lockfile, fcntl.LOCK_EX, 0, RUN_BUSY, create=True) as handle:
        # The lock file sits beside one ledger, so runs from another ledger meet on the checkout
        # directory itself. Locking it writes nothing there.
        checkout = os.open(Path(repo).resolve(), os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                fcntl.flock(checkout, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Denied(RUN_BUSY) from None
            except OSError as exc:
                if exc.errno not in NO_DIRECTORY_LOCK:
                    raise
            yield handle.fileno(), checkout
        finally:
            os.close(checkout)


def semantic_task_bytes(raw: bytes, task: str) -> bytes:
    data: JSONObject = json.loads(raw)
    require(type(data) is dict and type(data.get("tasks")) is dict and task in data["tasks"],
            "Exact enrolled task is missing")
    return json.dumps(data["tasks"][task], sort_keys=True).encode()


def valid_task_id(task_id: object) -> bool:
    return (isinstance(task_id, str) and bool(task_id.strip()) and task_id == task_id.strip() and
            not task_id.startswith("-") and "/" not in task_id and "\\" not in task_id and
            ".." not in task_id and all(ord(ch) >= 32 for ch in task_id))
