"""Explicit native hook registration; no client trust or ledger changes."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
from typing import TYPE_CHECKING, Any

from barline import core

if TYPE_CHECKING:
    from collections.abc import Sequence

    from barline.shapes import JSONObject

CLIENTS = ('claude', 'codex', 'grok', 'antigravity')


def absolute(value: Any, label: str) -> Path:
    core.require(value and Path(value).is_absolute(), label + ' must be absolute')
    return Path(value).resolve()


def defaults(client: str) -> tuple[Path, Path]:
    core.require(client in CLIENTS, 'Explicit native client required')
    home = Path.home()
    config = {'claude': Path(os.environ.get('CLAUDE_CONFIG_DIR', home / '.claude')) / 'settings.json',
              'codex': Path(os.environ.get('CODEX_HOME', home / '.codex')) / 'hooks.json',
              'grok': Path(os.environ.get('GROK_HOME', home / '.grok')) / 'hooks/barline.json',
              'antigravity': home / '.gemini/config/hooks.json'}[client]
    return config, home / '.local/state/barline/bindings'


def session_binding(directory: str, client: str, session_id: str) -> Path:
    core.require(client in CLIENTS, 'Explicit native client required')
    core.require(isinstance(session_id, str) and session_id.strip(), 'Native session identity required')
    root = absolute(directory, 'Bindings directory')
    digest = hashlib.sha256((client + '\0' + session_id).encode()).hexdigest()
    return root / (digest + '.json')


def _option_value(args: Sequence[str], name: str) -> str | None:
    for index, token in enumerate(args):
        if token == name and index + 1 < len(args):
            return args[index + 1]
        if token.startswith(name + '='):
            return token.split('=', 1)[1]
    return None


def _has_option(args: Sequence[str], name: str) -> bool:
    return any(token == name or token.startswith(name + '=') for token in args)


def _native_args(command: object, allow_legacy: bool = False) -> list[str] | None:
    if not isinstance(command, str):
        return None
    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    if (len(parts) > 4 and parts[1] == '-B' and parts[3] == 'native'
            and ((Path(parts[2]).name == 'hook.py' and Path(parts[2]).parent.name == 'barline')
                 or (allow_legacy and Path(parts[2]).name == 'stop.py' and Path(parts[2]).parent.name == 'hooks'))):
        return parts[4:]
    if allow_legacy and len(parts) > 2 and Path(parts[0]).name == 'barline-hook' and parts[1] == 'native':
        return parts[2:]
    return None


def _ours(command: object, client: str) -> bool:
    # Identify Barline directory-mode registrations (hook.py, stop.py, or barline-hook),
    # while leaving arbitrary user wrappers and manual explicit --binding hooks untouched.
    args = _native_args(command, allow_legacy=True)
    return args is not None and _has_option(args, '--bindings-dir') and _option_value(args, '--client') == client


def _explicit_binding(command: object, client: str) -> bool:
    args = _native_args(command, allow_legacy=True)
    return args is not None and _has_option(args, '--binding') and _option_value(args, '--client') == client


def _configure_antigravity(data: JSONObject, wanted: JSONObject, remove: bool) -> None:
    for name, spec in list(data.items()):
        if isinstance(name, str) and name.startswith('$') and not isinstance(spec, dict):
            continue
        core.require(isinstance(spec, dict), 'Antigravity hook definition must be an object: ' + str(name))
        removed_any = False
        for event in ('PreInvocation', 'Stop'):
            if event not in spec:
                continue
            entries = spec[event]
            core.require(isinstance(entries, list) and all(isinstance(entry, dict) for entry in entries),
                         event + ' hooks must be an array of objects')
            core.require(remove or not any(_explicit_binding(entry.get('command'), 'antigravity') for entry in entries),
                         'Manual explicit-binding Barline hook exists; review/remove it before directory-mode install')
            retained = [entry for entry in entries if not _ours(entry.get('command'), 'antigravity')]
            if len(retained) != len(entries):
                removed_any = True
                if retained:
                    spec[event] = retained
                else:
                    spec.pop(event, None)
        if name == 'barline' and removed_any and not spec:
            data.pop('barline', None)
    if not remove:
        barline = data.get('barline')
        if barline is None:
            barline = {}
            data['barline'] = barline
        else:
            core.require(barline.get('enabled', True) is True,
                         'Existing barline hook is disabled; review before installing')
        for event in ('PreInvocation', 'Stop'):
            barline[event] = list(barline.get(event, [])) + [wanted]


def _configure_grouped(client: str, data: JSONObject, wanted: JSONObject, remove: bool) -> None:
    hooks = data.get('hooks', {})
    core.require(isinstance(hooks, dict), 'Native hooks must be an object')
    removed_any = False
    for event in ('UserPromptSubmit', 'Stop'):
        groups = hooks.get(event, [])
        core.require(isinstance(groups, list), event + ' hooks must be an array')
        kept = []
        for group in groups:
            core.require(isinstance(group, dict) and isinstance(group.get('hooks'), list),
                         'Unsupported native hook group; preserve config and review manually')
            entries = group['hooks']
            core.require(all(isinstance(entry, dict) for entry in entries), 'Invalid hook entry')
            core.require(remove or not any(_explicit_binding(entry.get('command'), client) for entry in entries),
                         'Manual explicit-binding Barline hook exists; review/remove it before directory-mode install')
            retained = [entry for entry in entries if not _ours(entry.get('command'), client)]
            if len(retained) != len(entries):
                removed_any = True
            if len(retained) == len(entries):
                kept.append(group)
            elif retained:
                kept.append(dict(group, hooks=retained))
        if not remove:
            kept.append({'hooks': [wanted]})
        if kept != groups:
            if kept:
                hooks[event] = kept
            else:
                hooks.pop(event, None)
    if remove and removed_any and not hooks:
        data.pop('hooks', None)
    elif hooks or 'hooks' in data:
        data['hooks'] = hooks


def _plan(client: str, target: Path, root: Path, wanted: JSONObject,
          remove: bool) -> tuple[bytes | None, JSONObject, bool, bool]:
    before = target.read_bytes() if target.exists() else None
    original = json.loads(before) if before is not None else {}
    core.require(isinstance(original, dict), 'Native config must be a JSON object')
    data = json.loads(before) if before is not None else {}
    if client == 'antigravity':
        _configure_antigravity(data, wanted, remove)
    else:
        _configure_grouped(client, data, wanted, remove)
    config_changed = data != original
    dir_missing = not remove and not root.is_dir()
    return before, data, config_changed, config_changed or dir_missing


def configure(client: str, config: str | None, directory: str | None, remove: bool = False,
              apply: bool = False) -> JSONObject:
    core.require(client in CLIENTS, 'Explicit native client required')
    default_config, default_directory = defaults(client)
    config = config or str(default_config)
    directory = directory or str(default_directory)
    target = absolute(config, 'Native JSON config')
    requested = Path(config)
    root = absolute(directory, 'Bindings directory')
    wanted = {'type': 'command', 'command': shlex.join([
        sys.executable, '-B', str(Path(__file__).with_name('hook.py').resolve()),
        'native', '--client', client, '--bindings-dir', str(root), '--timeout', '5']), 'timeout': 10}
    _, data, config_changed, changed = _plan(client, target, root, wanted, remove)
    result = {'operation': 'uninstall' if remove else 'install', 'client': client,
              'config': str(requested), 'target': str(target), 'bindings_dir': str(root),
              'bindings_dir_ready': root.is_dir(),
              'changed': changed, 'applied': False,
              'configured': not changed and not remove and root.is_dir(),
              'note': 'Client loading/trust and native behavior require separate verification. No sessions enrolled.'}
    if not apply:
        return result
    if remove and not target.exists():
        result['applied'] = True
        return result
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.parent / ('.' + target.name + '.barline.lock')
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(lock_fd, 'r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _, data, config_changed, changed = _plan(client, target, root, wanted, remove)
        # An inaccessible/missing root is a configuration fault at runtime; install
        # creates it explicitly, without silently creating any enrollment.
        if not remove:
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            core.require(root.is_dir(), 'Bindings directory unavailable')
        if config_changed:
            mode = target.stat().st_mode & 0o777 if target.exists() else 0o600
            fd, name = tempfile.mkstemp(prefix='.barline-', dir=target.parent)
            try:
                os.fchmod(fd, mode)
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    json.dump(data, stream, indent=2, ensure_ascii=False)
                    stream.write('\n')
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, target)
            finally:
                if os.path.exists(name):
                    os.unlink(name)
    result['changed'] = changed
    result['applied'] = True
    result['bindings_dir_ready'] = root.is_dir()
    result['configured'] = not remove and root.is_dir()
    return result
