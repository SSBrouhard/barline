"""Barline refusals: every rule violation surfaces as Denied with its named faults."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable


class Denied(Exception):
    def __init__(self, message: str, faults: Iterable[str] = ()) -> None:
        super().__init__(message)
        self.faults = list(faults)


class CheckpointPublished(Denied):
    def __init__(self, archive: object, digest: str | None, error: BaseException) -> None:
        self.archive, self.sha256 = str(archive), digest
        super().__init__(f"Checkpoint archive published at {archive}; recover it before retrying. "
                         f"Ledger publication not confirmed: {error}")


def require(condition: object, message: str) -> None:
    if not condition:
        raise Denied(message)
