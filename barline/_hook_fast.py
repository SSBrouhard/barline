"""Stdlib-only fast path and watchdog supervision for barline-hook native."""
from __future__ import annotations

import _thread
import hashlib
import json
import math
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

# Avoid importing typing at runtime: unenrolled native events must stay cheap. Type checkers
# treat a module-level TYPE_CHECKING name as true.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import Any

    JSON = dict[str, Any]

CLIENTS = ('claude', 'codex', 'grok', 'antigravity')
MAX_REQUEST = 1024 * 1024
DEADLINE_MSG = 'Observation deadline exceeded; retry observation or use an explicit handoff after access recovers'
PROMPTS = ('UserPromptSubmit', 'PreInvocation')

IRRELEVANT = {'SessionStart', 'SessionEnd', 'SubagentStart', 'SubagentStop',
              'SubagentEnd', 'Interrupt', 'StopFailure', 'StopCancelled',
              'PreToolUse', 'PostToolUse', 'PostToolUseFailure', 'Notification'}
GROK_EVENTS = {'stop': 'Stop', 'user_prompt_submit': 'UserPromptSubmit',
               **{''.join(('_' + c.lower()) if c.isupper() else c for c in name).lstrip('_'): name
                  for name in IRRELEVANT}}
ANTIGRAVITY_IRRELEVANT = {'SessionStart', 'PreToolUse', 'PostToolUse', 'PostInvocation',
                          'SubagentStart', 'SubagentStop', 'SubagentEnd'}
ANTIGRAVITY_STOP_IRRELEVANT = {'MAX_INVOCATIONS', 'MAX_FORCED_INVOCATIONS',
                               'MAX_TOKEN_BUDGET_EXCEEDED', 'ERROR', 'USER_CANCELED',
                               'TERMINAL_STEP_TYPE', 'TERMINAL_CUSTOM_HOOK', 'INJECTED_RESPONSE'}
ANTIGRAVITY_KEYS = ('conversationId', 'continuationActive', 'terminationReason',
                    'fullyIdle', 'invocationNum', 'executionNum')
GROK_KEYS = ('sessionId', 'promptId', 'stopHookActive')
SNAKE_KEYS = ('hook_event_name', 'session_id', 'prompt_id', 'turn_id', 'stop_hook_active')


class FastDenied(Exception):
    pass


def require(condition: object, message: str) -> None:
    if not condition:
        raise FastDenied(message)


def blocked(reason: object) -> JSON:
    return {'decision': 'block', 'reason': str(reason)[:2000]}


def native_blocked(client: str | None, reason: object) -> JSON:
    if client == 'antigravity':
        return {'decision': 'continue', 'reason': str(reason)[:2000]}
    return blocked(reason)


def native_allow(client: str | None, event_name: str | None = None) -> JSON:
    if client == 'antigravity' and event_name == 'Stop':
        return {'decision': ''}
    return {}


def prompt_unavailable(client: str | None, reason: object) -> JSON:
    # Grok discards allowed prompt context. Never veto human recovery input.
    if client == 'grok':
        return {}
    message = ('Barline prompt context unavailable: ' + str(reason)[:2000] +
               '. Completion remains guarded. Recover the selected binding or retry the native prompt; '
               'do not use a previous turn handoff or infer native IDs from text.')
    if client == 'antigravity':
        return {'injectSteps': [{'systemMessage': {'systemMessage': message}}]}
    return {'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': message}}


def required_text(value: Any, description: str) -> str:
    require(isinstance(value, str) and bool(value.strip()), description + ' required')
    return value


def absolute(value: Any, description: str) -> Path:
    path = Path(required_text(value, description))
    require(path.is_absolute(), description + ' must be absolute')
    return path.resolve()


def session_binding(directory: str, client: str, session_id: str) -> Path:
    require(client in CLIENTS, 'Explicit native client required')
    require(isinstance(session_id, str) and bool(session_id.strip()), 'Native session identity required')
    root = absolute(directory, 'Bindings directory')
    digest = hashlib.sha256((client + '\0' + session_id).encode()).hexdigest()
    return root / (digest + '.json')


def _check_child_metadata(event: JSON) -> bool:
    for key in ('agent_id', 'agent_type', 'subagentType', 'subagent_type',
                'parent_session_id', 'parentSessionId', 'parent_thread_id'):
        value = event.get(key)
        require(value is None or isinstance(value, str), 'Ambiguous child metadata: ' + key)
        if value:
            return True
    for key in ('is_subagent', 'isSubagent', 'forked', 'is_fork', 'isFork'):
        value = event.get(key)
        require(value is None or type(value) is bool, 'Ambiguous child/fork metadata: ' + key)
        if value:
            return True
    return False


def normalize(event: Any, client: str) -> tuple[str, JSON, bool] | None:
    """Reject irrelevant/child events before touching any selected binding."""
    require(isinstance(event, dict), 'Native input must be an object')
    if client == 'antigravity':
        require(not any(key in event for key in SNAKE_KEYS + GROK_KEYS),
                'Wrong client adapter: Antigravity envelopes use conversationId and hookEventName')
        name = required_text(event.get('hookEventName'), 'Antigravity event kind')
        if name in ANTIGRAVITY_IRRELEVANT:
            return None
        require(name in ('Stop', 'PreInvocation'), 'Unsupported Antigravity event kind')
        if _check_child_metadata(event):
            return None
        if name == 'PreInvocation':
            invocation = event.get('invocationNum', 0)
            require(type(invocation) is int and invocation >= 0, 'Invalid Antigravity invocationNum')
            if invocation > 0:
                return None
        else:
            reason = event.get('terminationReason')
            if reason in ANTIGRAVITY_STOP_IRRELEVANT:
                return None
            require(reason == 'NO_TOOL_CALL',
                    'Antigravity Stop requires terminationReason=NO_TOOL_CALL; unknown end state is not completion')
        session = required_text(event.get('conversationId'), 'Native session identity')
        repo = required_text(event.get('cwd'), 'Native checkout')
        require(Path(repo).is_absolute(), 'Native checkout must be absolute')
        turn = event.get('turnId')
        require(turn is None or isinstance(turn, str), 'Native turn identity must be text')
        turn = turn if turn and turn.strip() else None
        marker = event.get('continuationActive', False)
        require(type(marker) is bool, 'Invalid native stop continuation marker')
        return name, {'client': client, 'session_id': session, 'role': 'lead',
                      'repo': repo, 'native_cwd': repo, 'turn_id': turn}, marker
    if client == 'grok':
        require(not any(key in event for key in ANTIGRAVITY_KEYS),
                'Wrong client adapter: Antigravity envelopes require --client antigravity and isolated registration')
        camel = event.get('hookEventName')
        snake = event.get('hook_event_name')
        # Checked non-None just below; require() records that for readers, not the type checker.
        grok_name: Any = GROK_EVENTS.get(camel) if camel is not None else snake
        require(grok_name is not None and (snake is None or snake == grok_name),
                'Unknown or contradictory Grok event names')
        name = grok_name
    else:
        require(not any(key in event for key in ('sessionId', 'promptId', 'hookEventName') + ANTIGRAVITY_KEYS),
                'Wrong client adapter: camelCase envelopes require their matching --client and isolated registration')
        name = required_text(event.get('hook_event_name'), 'Native event kind')
    if name in IRRELEVANT:
        return None
    require(name in ('Stop', 'UserPromptSubmit'), 'Unsupported native event kind')
    if _check_child_metadata(event):
        return None
    if client == 'grok' and name == 'Stop':
        reason = event.get('reason')
        if reason in ('channel_closed', 'shutdown', 'user_interrupt', 'permission_rejected',
                      'permission_cancelled', 'max_turns', 'no_progress', 'api_error'):
            return None
        require(reason == 'end_turn', 'Grok Stop requires reason=end_turn; unknown end state is not completion')
    session_key, turn_key = ('sessionId', 'promptId') if client == 'grok' else (
        'session_id', 'prompt_id' if client == 'claude' else 'turn_id')
    session = required_text(event.get(session_key), 'Native session identity')
    repo = required_text(event.get('cwd'), 'Native checkout')
    require(Path(repo).is_absolute(), 'Native checkout must be absolute')
    turn = event.get(turn_key)
    require(turn is None or isinstance(turn, str), 'Native turn identity must be text')
    turn = turn if turn and turn.strip() else None
    marker = event.get('stopHookActive' if client == 'grok' else 'stop_hook_active', False)
    require(type(marker) is bool, 'Invalid native stop continuation marker')
    return name, {'client': client, 'session_id': session, 'role': 'lead',
                  'repo': repo, 'native_cwd': repo, 'turn_id': turn}, marker


def normalize_request(request: JSON) -> JSON:
    event = json.loads(request['payload'])
    raw_event_name = None
    if isinstance(event, dict):
        raw_event_name = event.get('hookEventName') if request['client'] == 'antigravity' else event.get('hook_event_name')
    # Clients can share or scan hook files (for example Grok scanning Claude hooks).
    # Directory-mode registrations ignore valid foreign envelopes; explicit --binding
    # retains strict wrong-client rejection.
    if request.get('directory_mode') and isinstance(event, dict):
        ag_event = (any(key in event for key in ANTIGRAVITY_KEYS) or
                    (isinstance(event.get('hookEventName'), str) and event['hookEventName'][:1].isupper()
                     and 'sessionId' not in event and 'hook_event_name' not in event))
        grok_event = not ag_event and any(key in event for key in ('sessionId', 'promptId', 'hookEventName'))
        snake_event = not ag_event and not grok_event and ('session_id' in event or 'hook_event_name' in event)
        if request['client'] != 'antigravity' and ag_event:
            normalize(event, 'antigravity')
            return {'decision': 'normalized', 'normalized': None, 'event': {}, 'event_name': raw_event_name}
        if request['client'] != 'grok' and grok_event:
            normalize(event, 'grok')
            return {'decision': 'normalized', 'normalized': None, 'event': {}, 'event_name': raw_event_name}
        if request['client'] in ('grok', 'antigravity') and snake_event:
            normalize(event, 'codex' if 'turn_id' in event else 'claude')
            return {'decision': 'normalized', 'normalized': None, 'event': {}, 'event_name': raw_event_name}
    normalized = normalize(event, request['client'])
    return {'decision': 'normalized', 'normalized': normalized, 'event_name': raw_event_name,
            'event': {key: event[key] for key in ('backgroundTasks', 'sessionCrons', 'fullyIdle') if key in event}}


def preclassify(parsed: JSON, client: str, binding: str | None, bindings_dir: str | None) -> JSON | None:
    """Return immediate native response dict when unenrolled/irrelevant, or None to invoke worker."""
    normalized = parsed['normalized']
    if normalized is None:
        return native_allow(client, parsed.get('event_name'))
    name, identity, _ = normalized
    if bindings_dir is not None:
        root = absolute(bindings_dir, 'Bindings directory')
        require(root.is_dir(), 'Bindings directory unavailable; restore native configuration')
        path = session_binding(str(root), client, identity['session_id'])
        # A broken symlink is a selected but unavailable context, never an absent enrollment.
        if not path.exists() and not path.is_symlink():
            return native_allow(client, name)
        return None
    if binding is None:
        return native_allow(client, name)
    return None


def read_bounded(timeout: float) -> tuple[bytes, float]:
    """Bound native pipe ingestion within the evaluator deadline."""
    deadline = time.monotonic() + timeout
    fd = sys.stdin.fileno()
    chunks: list[bytes] = []
    size = 0
    while True:
        remaining = deadline - time.monotonic()
        require(remaining > 0, 'Native input deadline exceeded')
        ready, _, _ = select.select([fd], [], [], remaining)
        require(ready, 'Native input deadline exceeded')
        data = os.read(fd, min(65536, MAX_REQUEST + 1 - size))
        if not data:
            return b''.join(chunks), deadline
        chunks.append(data)
        size += len(data)
        require(size <= MAX_REQUEST, 'Completion request too large')


def supervise_line(hook_script: str | os.PathLike[str], worker: str, blob: bytes,
                   deadline: float) -> tuple[JSON | None, str]:
    """Run one supervised worker; finish on one complete JSON line, never waiting for pipe EOF."""
    process = None
    out = bytearray()
    reason = 'Evaluator unavailable; inspect configuration and retry observation'
    try:
        process = subprocess.Popen(
            [sys.executable, '-B', str(hook_script), worker],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        # Popen with PIPE always provides both streams.
        assert process.stdin is not None and process.stdout is not None
        wfd, rfd = process.stdin.fileno(), process.stdout.fileno()
        os.set_blocking(wfd, False)
        view = memoryview(blob)
        writers = [wfd]
        while b'\n' not in out:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                reason = DEADLINE_MSG
                break
            readable, writable, _ = select.select([rfd], writers, [], remaining)
            if writable:
                try:
                    written = os.write(wfd, view[:65536])
                    view = view[written:]
                except (BrokenPipeError, BlockingIOError):
                    if not isinstance(sys.exc_info()[1], BlockingIOError):
                        view = view[:0]
                if not view:
                    process.stdin.close()
                    writers = []
            if readable:
                chunk = os.read(rfd, 65536)
                if not chunk:
                    break
                out += chunk
                if len(out) > MAX_REQUEST:
                    reason = 'Observation response too large; inspect task records before retrying'
                    break
    except OSError as exc:
        reason = 'Evaluator unavailable: ' + str(exc)
    finally:
        if process is not None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            for stream in (process.stdin, process.stdout):
                try:
                    if stream is not None:
                        stream.close()
                except OSError:
                    pass
            try:
                process.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
    if b'\n' in out:
        line = bytes(out).split(b'\n', 1)[0]
        try:
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                return parsed, reason
        except (ValueError, RecursionError):
            pass
    return None, reason


def extract_client(argv: Sequence[str]) -> str | None:
    for index, token in enumerate(argv):
        if token == '--client' and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith('--client='):
            return token.split('=', 1)[1]
    return None


def parse_native_args(argv: Sequence[str]) -> JSON:
    opts: JSON = {'client': None, 'binding': None, 'bindings_dir': None, 'timeout': 5.0}
    it = iter(argv[1:])
    for token in it:
        if token in ('-h', '--help'):
            raise FastDenied('Usage: barline-hook native --client CLIENT [--binding PATH | --bindings-dir DIR] [--timeout SEC]')
        key, sep, val = token.partition('=')
        name = key[2:].replace('-', '_') if key.startswith('--') else ''
        require(name in opts, 'unrecognized arguments: ' + token)
        if not sep:
            try:
                val = next(it)
            except StopIteration:
                raise FastDenied('argument ' + key + ': expected one argument') from None
        opts[name] = val
    try:
        opts['timeout'] = float(opts['timeout'])
    except (TypeError, ValueError):
        raise FastDenied('invalid float value for --timeout') from None
    require(opts['client'] in CLIENTS, 'Explicit --client required')
    require(math.isfinite(opts['timeout']) and 0 < opts['timeout'] <= 5,
            'Native evaluator deadline must be at most 5 seconds; configure native timeout 10 or greater')
    require(not (opts['binding'] and opts['bindings_dir']), 'Choose --binding or --bindings-dir, not both')
    return opts


def finish_native(client: str | None, kind: str | None, result: JSON | None, reason: str) -> JSON:
    if isinstance(result, dict) and isinstance(result.get('output'), dict):
        return result['output']
    if isinstance(result, dict) and result.get('reason'):
        reason = result['reason']
    if kind == 'prompt':
        return prompt_unavailable(client, reason)
    return native_blocked(client, reason)


def run_native_h2w(argv: Sequence[str], hook_script: str | os.PathLike[str]) -> int:
    """H2w: in-process parse/normalize/binding-check under thread watchdog; 1 worker only if enrolled."""
    state: JSON = {'client': extract_client(argv), 'kind': None}
    done = _thread.allocate_lock()
    done.acquire()
    try:
        opts = parse_native_args(argv)
        state['client'] = opts['client']
        raw_bytes, deadline = read_bounded(opts['timeout'])

        def fast() -> None:
            try:
                parsed = normalize_request({
                    'payload': raw_bytes.decode('utf-8'),
                    'client': opts['client'],
                    'directory_mode': bool(opts['bindings_dir']),
                })
                normalized = parsed['normalized']
                state['kind'] = None if normalized is None else ('prompt' if normalized[0] in PROMPTS else 'stop')
                state['parsed'] = parsed
                state['out'] = preclassify(parsed, opts['client'], opts['binding'], opts['bindings_dir'])
            except BaseException as exc:
                state['error'] = exc
            finally:
                done.release()

        _thread.start_new_thread(fast, ())
        if not done.acquire(True, max(0.0, deadline - time.monotonic())):
            print(json.dumps(finish_native(state['client'], state['kind'], None, DEADLINE_MSG)), flush=True)
            os._exit(0)
        if 'error' in state:
            raise state['error']
        out = state['out']
        if out is None:
            req = dict(state['parsed'], client=opts['client'], binding=opts['binding'], bindings_dir=opts['bindings_dir'])
            result, reason = supervise_line(hook_script, '_native_fast', json.dumps(req).encode('utf-8'), deadline)
            out = finish_native(opts['client'], state['kind'], result, reason)
    except Exception as exc:
        reason = 'Observation unavailable: ' + str(exc)
        out = prompt_unavailable(state['client'], reason) if state['kind'] == 'prompt' else native_blocked(state['client'], reason)
    print(json.dumps(out))
    return 0
