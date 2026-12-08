"""Barline: exact-tree evidence and optional completion guards for coding agents."""
from pathlib import Path as _Path
import re as _re

_FALLBACK_VERSION = "0.5.2"


def __getattr__(name: str) -> str:
    if name != "__version__":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    pyproject = _Path(__file__).resolve().parents[1] / "pyproject.toml"
    if pyproject.is_file():
        # Only trust a source checkout's own pyproject, not an unrelated one beside site-packages.
        text = pyproject.read_text(encoding="utf-8")
        match = _re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
        if match and _re.search(r'(?m)^name\s*=\s*"barline"\s*$', text):
            return match.group(1)
    from importlib import metadata
    try:
        return metadata.version("barline")
    except metadata.PackageNotFoundError:
        return _FALLBACK_VERSION
