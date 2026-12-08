"""Barline: exact-tree evidence and optional completion guards for coding agents."""
from importlib import metadata as _metadata
from pathlib import Path as _Path
import re as _re

_FALLBACK_VERSION = "0.4.0"


def _resolve_version():
    pyproject = _Path(__file__).resolve().parents[1] / "pyproject.toml"
    if pyproject.is_file():
        match = _re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject.read_text(encoding="utf-8"))
        if match:
            return match.group(1)
    try:
        return _metadata.version("barline")
    except _metadata.PackageNotFoundError:
        return _FALLBACK_VERSION


__version__ = _resolve_version()
