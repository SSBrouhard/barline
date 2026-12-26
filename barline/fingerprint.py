"""Git observation: exact-tree snapshots, fingerprints and upstream state."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
import subprocess
from typing import IO, TYPE_CHECKING
import unicodedata

from barline.errors import Denied, require

if TYPE_CHECKING:
    from _hashlib import HASH
    from collections.abc import Callable, Iterable

    from barline.ledger import StrPath
    from barline.shapes import Snapshot


GIT_ENV_ALLOW = frozenset({"GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"})


GIT_SAFE_CFG = (
    "-c", "core.fsmonitor=false",
    "-c", "core.untrackedCache=false",
    "-c", "core.trustctime=true",
    "-c", "core.checkStat=default",
    "-c", "core.filemode=true",
    "-c", "core.symlinks=true",
    "-c", "core.ignoreStat=false",
)


GIT_DIFF_FLAGS = ("--no-ext-diff", "--no-textconv", "--no-color", "--src-prefix=a/", "--dst-prefix=b/")


def git(repo: StrPath, *args: str, readonly: bool = False, ok: tuple[int, ...] = (0,),
        stdin: bytes | None = None) -> bytes:
    # Strip repo-location, config-injection and external-diff env overrides;
    # observation must also skip Git's optional index refresh and locks.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in GIT_ENV_ALLOW}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    if readonly:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    p = subprocess.run(["git", "-C", str(repo), *GIT_SAFE_CFG, *args], capture_output=True, env=env, input=stdin)
    require(p.returncode in ok, p.stderr.decode(errors="replace").strip() or "Git failed")
    return p.stdout


def hash_stream(stream: IO[bytes]) -> str:
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(block)
    return digest.hexdigest()


def file_sha256(path: StrPath) -> str:
    with open(path, "rb") as stream:
        return hash_stream(stream)


def _composed(name: bytes) -> str:
    return unicodedata.normalize("NFC", os.fsdecode(name))


def respelled(repo: StrPath, names: Iterable[bytes]) -> dict[bytes, bytes]:
    """Listed paths whose on-disk name differs in letter case, mapped to that name.

    A case-insensitive filesystem still opens mod.py after a rename to Mod.py, and Git reports no
    change, yet imports and other machines see a different file."""
    listings: dict[bytes, set[bytes]] = {}

    def on_disk(parent: bytes, part: bytes) -> bytes:
        if parent not in listings:
            try:
                listings[parent] = set(os.listdir(parent))
            except OSError:
                listings[parent] = set()
        if part in listings[parent] or not os.path.lexists(os.path.join(parent, part)):
            return part
        # Git composes the Unicode names macOS may store decomposed; only a case difference counts.
        wanted = _composed(part)
        return next((name for name in sorted(listings[parent]) if _composed(name) != wanted and
                     _composed(name).casefold() == wanted.casefold()), part)

    found = {}
    for raw in names:
        parent, actual = os.fsencode(repo), []
        for part in raw.split(b"/"):
            actual.append(on_disk(parent, part))
            parent = os.path.join(parent, part)
        if b"/".join(actual) != raw:
            found[raw] = b"/".join(actual)
    return found


def _outside_sparse_checkout(read_git: Callable[..., bytes], absent: list[bytes]) -> set[bytes]:
    """The absent files that the rules of a sparse checkout leave out on purpose."""
    if not absent or read_git("config", "--type=bool", "--get", "core.sparseCheckout", ok=(0, 1)).strip() != b"true":
        return set()
    try:
        kept = read_git("sparse-checkout", "check-rules", "-z", stdin=b"\0".join(absent) + b"\0")
    except Denied:
        return set()  # Git before 2.41 cannot say, so report every absent file.
    return set(absent) - set(kept.split(b"\0"))


def _hidden_edits(repo: Path, read_git: Callable[..., bytes], stage: bytes) -> list[str]:
    """Edited files that `git status` skips because of an assume-unchanged or skip-worktree flag."""
    tagged = [line for line in read_git("ls-files", "-z", "-v").split(b"\0") if line]
    flagged = {line[2:]: line[:1] for line in tagged if line[:1] == b"S" or line[:1].islower()}
    if not flagged:
        return []
    edited, absent, regular = [], [], {}
    for line in stage.split(b"\0"):
        info, _, raw = line.partition(b"\t")
        if raw not in flagged:
            continue
        mode, blob, _ = info.split(b" ")
        try:
            st = os.lstat(repo / os.fsdecode(raw))
        except (FileNotFoundError, NotADirectoryError):
            absent.append(raw)
            continue
        if stat.S_ISLNK(st.st_mode) != (mode == b"120000") or (
                stat.S_ISREG(st.st_mode) and bool(st.st_mode & 0o100) != (mode == b"100755")):
            edited.append(raw)
        elif stat.S_ISLNK(st.st_mode):
            target = os.fsencode(os.readlink(repo / os.fsdecode(raw)))
            digest = hashlib.new("sha1" if len(blob) == 40 else "sha256", b"blob %d\0" % len(target) + target)
            if digest.hexdigest().encode() != blob:
                edited.append(raw)
        else:
            regular[raw] = blob
    skipped = [raw for raw in absent if flagged[raw] in (b"S", b"s")]
    edited += set(absent) - _outside_sparse_checkout(read_git, skipped)
    paths = list(regular)
    for start in range(0, len(paths), 500):
        # Git hashes them so its line-ending and clean filters apply, as they do for status.
        chunk = paths[start:start + 500]
        blobs = read_git("hash-object", "--", *map(os.fsdecode, chunk)).split()
        edited += [raw for raw, blob in zip(chunk, blobs, strict=True) if blob != regular[raw]]
    return [os.fsdecode(raw) for raw in sorted(edited)]


def _snapshot_tree(repo: Path, read_git: Callable[..., bytes], head: str, branch: str,
                   names: Iterable[bytes]) -> HASH:
    h = hashlib.sha256((head + "\0" + branch).encode())
    for raw in names:
        path = repo / os.fsdecode(raw)
        h.update(len(raw).to_bytes(8, "big") + raw)
        try:
            st = os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):  # The latter when a file replaced its directory.
            digest, mode = hashlib.sha256(b"").digest(), "deleted"
        else:
            if stat.S_ISLNK(st.st_mode):
                digest, mode = hashlib.sha256(os.fsencode(os.readlink(path))).digest(), "link"
            elif stat.S_ISREG(st.st_mode):
                digest, mode = bytes.fromhex(file_sha256(path)), str(st.st_mode & 0o777)
            else:
                raise Denied("Submodules/special files need a repository-specific checkpoint adapter")
        h.update(mode.encode() + b"\0" + digest)
    return h


def snapshot_v1(repo: StrPath, readonly: bool = False, legacy_diff: bool = False) -> Snapshot:
    """Legacy unprefixed fingerprint for restoring pre-v0.5 checkpoint archives."""
    repo = Path(repo).resolve()
    def read_git(*args: str, ok: tuple[int, ...] = (0,)) -> bytes:
        return git(repo, *args, readonly=readonly, ok=ok)
    require(read_git("rev-parse", "--show-toplevel").decode().strip() == str(repo),
            "Use the repository root")
    head = read_git("rev-parse", "HEAD").decode().strip()
    branch = read_git("rev-parse", "--abbrev-ref", "HEAD").decode().strip()
    names = sorted(set(read_git("ls-files", "-z", "--cached", "--others",
                                "--exclude-standard").split(b"\0")) - {b""})
    h = _snapshot_tree(repo, read_git, head, branch, names)
    status = read_git("status", "--porcelain=v1", "--untracked-files=all").decode(errors="replace")
    diff_args = ("diff", "--cached", "--binary", "HEAD") if legacy_diff else (
        "diff", "--cached", "--binary", *GIT_DIFF_FLAGS, "HEAD")
    h.update(read_git(*diff_args))
    return {"head": head, "branch": branch, "fingerprint": h.hexdigest(), "dirty": bool(status),
            "status": status, "files": [os.fsdecode(x) for x in names]}


def matches_saved_fingerprint(repo: StrPath, saved_fp: object, now: Snapshot | None = None,
                              readonly: bool = True) -> bool:
    """Compare repo against a saved checkpoint fingerprint, supporting legacy unprefixed v1."""
    if not isinstance(saved_fp, str) or not saved_fp:
        return False
    if saved_fp.startswith("v2:"):
        current = now if now is not None else snapshot(repo, readonly=readonly)
        return current["fingerprint"] == saved_fp
    if snapshot_v1(repo, readonly=readonly)["fingerprint"] == saved_fp:
        return True
    return snapshot_v1(repo, readonly=readonly, legacy_diff=True)["fingerprint"] == saved_fp


def snapshot(repo: StrPath, readonly: bool = False) -> Snapshot:
    repo = Path(repo).resolve()
    def read_git(*args: str, ok: tuple[int, ...] = (0,), stdin: bytes | None = None) -> bytes:
        return git(repo, *args, readonly=readonly, ok=ok, stdin=stdin)
    require(read_git("rev-parse", "--show-toplevel").decode().strip() == str(repo),
            "Use the repository root")
    head = read_git("rev-parse", "-q", "--verify", "HEAD", ok=(0, 1)).decode().strip() or "unborn"
    branch = read_git("symbolic-ref", "-q", "--short", "HEAD", ok=(0, 1)).decode().strip() or "HEAD"
    names = sorted(set(read_git("ls-files", "-z", "--cached", "--others",
                                "--exclude-standard").split(b"\0")) - {b""})
    h = _snapshot_tree(repo, read_git, head, branch, names)
    renamed = respelled(repo, names)
    for raw, actual in sorted(renamed.items()):
        h.update(b"\0on disk\0" + raw + b"\0" + actual)
    stage = read_git("ls-files", "-z", "--stage")
    h.update(len(stage).to_bytes(8, "big") + stage)
    # Include staged diff without HEAD so unborn repos work; porcelain diff omits intent-to-add
    # entries while stage includes them, distinguishing intent-to-add from staged empty blobs.
    h.update(read_git("diff", "--cached", "--binary", *GIT_DIFF_FLAGS))
    status = read_git("status", "--porcelain=v1", "--untracked-files=all").decode(errors="replace")
    hidden = [f"{os.fsdecode(raw)} (now {os.fsdecode(actual)})" for raw, actual in sorted(renamed.items())]
    hidden += _hidden_edits(repo, read_git, stage)
    result: Snapshot = {"head": head, "branch": branch, "fingerprint": "v2:" + h.hexdigest(),
                        "dirty": bool(status or hidden), "status": status, "files": [os.fsdecode(x) for x in names]}
    if hidden:
        result["hidden"] = hidden
    return result


def unpushed(repo: StrPath, now: Snapshot) -> str | None:
    """Why HEAD is not on its upstream branch, or None. Reads local refs only, never the network,
    so a push made without updating the remote-tracking ref still looks unpushed."""
    if now["head"] == "unborn":
        return "Branch has no commits to push"
    if now["branch"] == "HEAD":
        return "HEAD is detached; PR work needs a branch pushed to its upstream"
    upstream = git(repo, "rev-parse", "-q", "--verify", "@{upstream}^{commit}",
                   readonly=True, ok=(0, 1)).decode().strip()
    if not upstream:
        return f"Branch {now['branch']} has no upstream branch"
    ref = git(repo, "rev-parse", "--symbolic-full-name", "@{upstream}", readonly=True).decode().strip()
    if ref.startswith("refs/heads/"):
        # Being level with another local branch says nothing about a push.
        return f"Branch {now['branch']} tracks the local branch {ref[len('refs/heads/'):]}, not a remote one"
    ahead = int(git(repo, "rev-list", "--count", upstream + "..HEAD", readonly=True).decode())
    return f"HEAD is {ahead} commit{'s' if ahead != 1 else ''} ahead of its upstream branch" if ahead else None
