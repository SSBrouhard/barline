#!/usr/bin/env python3
"""Barline task harness. Python 3.10+, Git, POSIX. No services or dependencies.

Compatibility facade: the implementation lives in focused modules, and this module re-exports every
name it historically defined (including the standard-library modules it imported) so
`from barline.core import *`, `barline.core.NAME` and the `barline` console script keep working.
To replace a collaborator in a test, patch the module that looks the name up, not this facade.
"""
import argparse
import contextlib
import copy
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time

# A script run or a file-location import has no package; make the checkout's barline importable.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from barline.briefing import SELECTORS, brief, guidance_sections
from barline.checkpointing import checkpoint, checkpoint_logs
from barline.commands import (
    _command_value,
    _ensure_outside_git,
    _load_start_contract,
    _local_checks_pass,
    _main_init,
    _parse_inline_checks,
    _read_session,
    _require_not_superseded,
    annotate,
    main,
    parser,
)
from barline.contracts import (
    DELIVERABLES,
    RIGOR_ORDER,
    admit,
    admit_contract,
    contract,
    contract_faults,
    deliverable,
    failures_on,
    legacy_shape,
    proof_complete,
    rank,
    rigor,
)
from barline.errors import CheckpointPublished, Denied, require
from barline.execution import (
    _SPAWN_GUARD,
    _handle_term,
    execute,
    group_alive,
    kill_group,
    launch,
    split_execute,
)
from barline.fingerprint import (
    GIT_DIFF_FLAGS,
    GIT_ENV_ALLOW,
    GIT_SAFE_CFG,
    _snapshot_tree,
    file_sha256,
    git,
    hash_stream,
    matches_saved_fingerprint,
    snapshot,
    snapshot_v1,
    unpushed,
)
from barline.holds import archive_verified, cli, do, gate, holds_for, ph, render
from barline.ledger import (
    _flock,
    locked,
    logs_dir,
    run_guard,
    run_lock_path,
    save,
    semantic_task_bytes,
    valid_task_id,
)
from barline.observation import observation_task, observe, task_identity

if __name__ == "__main__":
    raise SystemExit(main())
