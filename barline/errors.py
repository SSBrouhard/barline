"""Barline refusals: every rule violation surfaces as Denied with its named faults."""
from __future__ import annotations


class Denied(Exception):
    def __init__(self, message, faults=()):
        super().__init__(message)
        self.faults = list(faults)


class CheckpointPublished(Denied):
    def __init__(self, archive, digest, error):
        self.archive, self.sha256 = str(archive), digest
        super().__init__(f"Checkpoint archive published at {archive}; recover it before retrying. "
                         f"Ledger publication not confirmed: {error}")


def require(condition, message):
    if not condition:
        raise Denied(message)
