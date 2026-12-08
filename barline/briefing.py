"""Role briefs assembled from the packaged guidance that matches a task contract."""
from __future__ import annotations

from typing import TYPE_CHECKING

from barline.contracts import deliverable, rigor
from barline.errors import require
from barline.ledger import semantic_task_bytes
from barline.observation import observation_task

if TYPE_CHECKING:
    from collections.abc import Iterator

    from barline.ledger import StrPath


SELECTORS = ("roles", "rigor", "deliverable", "mode")


def guidance_sections() -> Iterator[tuple[str, dict[str, set[str]], str]]:
    """Packaged guidance: each file opens with selector lines, a blank line, then Markdown."""
    from importlib import resources
    folder = resources.files("barline").joinpath("guidance")
    for item in sorted(folder.iterdir(), key=lambda entry: entry.name):
        if not item.name.endswith(".md"):
            continue
        head, _, body = item.read_text(encoding="utf-8").partition("\n\n")
        tags = {}
        for line in head.splitlines():
            key, _, value = line.partition(":")
            tags[key.strip()] = {v.strip() for v in value.split(",") if v.strip()}
        require(set(tags) == set(SELECTORS) and all(tags.values()),
                f"Guidance {item.name} needs roles, rigor, deliverable and mode lines")
        yield item.name, tags, body.strip()


def brief(state: StrPath, task: str, role: str) -> str:
    """Read-only: the guidance that matches one task's contract and one role."""
    with observation_task(state, task) as (path, raw, t, _target, _repos):
        c = t["contract"]
        wanted = {"roles": role, "rigor": rigor(c), "deliverable": deliverable(c), "mode": c["mode"]}
        sections = [body for name, tags, body in guidance_sections()
                    if all("any" in tags[k] or wanted[k] in tags[k] for k in SELECTORS)]
        require(semantic_task_bytes(path.read_bytes(), task) == semantic_task_bytes(raw, task),
                "Ledger changed while reading; retry")
    header = (f"# Barline brief: task {task}, role {role}\n\n"
              f"Rigor {wanted['rigor']}, deliverable {wanted['deliverable']}, mode {wanted['mode']}. "
              f"Goal: {c['goal']}\n")
    return "\n\n".join([header.rstrip()] + sections) + "\n"
