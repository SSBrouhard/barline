#!/usr/bin/env python3
"""Optional completion guard shared policy. Native protocol adapters are separate."""
from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
from pathlib import Path
import select
import shlex
import sys
import time

# Importing the core must not create __pycache__ inside a target checkout.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Fast-path native hook invocations before importing barline.core/setup/argparse.
if __name__ == '__main__' and len(sys.argv) > 1 and sys.argv[1] == 'native':
    from barline._hook_fast import run_native_h2w
    raise SystemExit(run_native_h2w(sys.argv[1:], Path(__file__).resolve()))

import argparse
from typing import TYPE_CHECKING, Any, NoReturn

from barline import __version__ as _VERSION
from barline import _hook_fast as _fast
from barline import core as lean
from barline.setup import CLIENTS, configure, defaults, session_binding

MAX_REQUEST = _fast.MAX_REQUEST
blocked = _fast.blocked
native_blocked = _fast.native_blocked
native_allow = _fast.native_allow
prompt_unavailable = _fast.prompt_unavailable
IRRELEVANT = _fast.IRRELEVANT
GROK_EVENTS = _fast.GROK_EVENTS
ANTIGRAVITY_IRRELEVANT = _fast.ANTIGRAVITY_IRRELEVANT
ANTIGRAVITY_STOP_IRRELEVANT = _fast.ANTIGRAVITY_STOP_IRRELEVANT
ANTIGRAVITY_KEYS = _fast.ANTIGRAVITY_KEYS
GROK_KEYS = _fast.GROK_KEYS
SNAKE_KEYS = _fast.SNAKE_KEYS
normalize = _fast.normalize
normalize_request = _fast.normalize_request

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from barline.shapes import HookBinding, JSONObject


def supervise(request: JSONObject | str, timeout: float = 5, worker: str = '_evaluate') -> JSONObject:
    """Bound the whole evaluator, including context/ledger JSON, Git and hashing.

    Native callers must choose a deadline below their hook timeout, with headroom
    for import/startup and serializing their native response. No work runs here.
    """
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 60:
        return blocked('Evaluator timeout must be finite and between 0 and 60 seconds')
    payload = request if isinstance(request, str) else json.dumps(request)
    blob = payload.encode('utf-8')
    if len(blob) > MAX_REQUEST:
        return blocked('Completion request too large')
    deadline = time.monotonic() + timeout
    result, reason = _fast.supervise_line(Path(__file__).resolve(), worker, blob, deadline)
    if not isinstance(result, dict) or 'decision' not in result:
        return blocked(reason)
    return result


def required_text(value: Any, description: str) -> str:
    lean.require(isinstance(value, str) and bool(value.strip()), description + ' required')
    return value


def absolute(value: Any, description: str) -> Path:
    path = Path(required_text(value, description))
    lean.require(path.is_absolute(), description + ' must be absolute')
    return path.resolve()


def outside(path: Path, observation: JSONObject) -> None:
    lean.require(not any(path.is_relative_to(Path(repo)) for repo in observation['repos']),
                 'Adapter context and lock must be outside every target checkout')


@contextlib.contextmanager
def context_lock(path: Path, create: bool = False) -> Iterator[None]:
    # Only explicit enrollment can create this lock. Subsequent operations never
    # turn a missing enrolled context into a new enrollment.
    with open(str(path) + '.lock', 'a' if create else 'r') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise lean.Denied('Adapter context is busy; retry the same event') from None
        yield


def validate_identity(request: JSONObject, context: Any) -> None:
    lean.require(type(context.get('version')) is int and context['version'] == 1,
                 'Unsupported adapter context version')
    for field in ('client', 'session_id', 'role'):
        lean.require(context.get(field) == request.get(field), 'Enrolled ' + field + ' differs from native event')
    lean.require(context['client'] in CLIENTS and context['role'] == 'lead', 'Only the enrolled native lead is applicable')
    required_text(context['session_id'], 'Native session identity')
    lean.require(absolute(request.get('repo'), 'Native checkout') == absolute(context.get('repo'), 'Enrolled checkout'),
                 'Native checkout differs from enrollment')
    lean.require(absolute(request.get('native_cwd', request.get('repo')), 'Native working directory') ==
                 absolute(context.get('native_cwd', context.get('repo')), 'Enrolled native working directory'),
                 'Native working directory differs from enrollment')
    required_text(context.get('task'), 'Exact enrolled task')
    absolute(context.get('state'), 'Enrolled ledger')
    lean.require('turn_id' in context and (context['turn_id'] is None or
                 (isinstance(context['turn_id'], str) and bool(context['turn_id'].strip()))),
                 'Invalid native turn context')
    lean.require('handoff' in context and (context['handoff'] is None or isinstance(context['handoff'], dict)),
                 'Invalid handoff context')
    if context['handoff'] is not None:
        handoff = context['handoff']
        lean.require(handoff.get('reason') in ('progress', 'input', 'external-blocker') and
                     isinstance(handoff.get('identity'), dict), 'Invalid handoff record')
        for field in ('next', 'turn_id', 'fingerprint', 'ledger_digest'):
            required_text(handoff.get(field), 'Handoff ' + field)


def binding_identity(context: HookBinding | JSONObject) -> JSONObject:
    identity = {key: context[key] for key in ('client', 'session_id', 'role', 'repo', 'state', 'task')}
    if 'native_cwd' in context:
        identity['native_cwd'] = context['native_cwd']
    return identity


def decision(context: HookBinding | JSONObject, observation: JSONObject, turn_id: str | None) -> JSONObject:
    handoff = context.get('handoff')
    if isinstance(handoff, dict) and handoff.get('identity') == binding_identity(context) and turn_id and turn_id == context.get('turn_id') == handoff.get('turn_id') and all(
            handoff.get(key) == observation[key] for key in ('fingerprint', 'ledger_digest')):
        return {'decision': 'handoff', 'reason': handoff['reason'], 'next': handoff['next'],
                'validation': observation['validation'], 'task': observation['task']}
    details = {key: observation[key] for key in
               ('validation', 'task', 'missing', 'failed', 'blocked', 'inconclusive', 'reasons')}
    if observation['work_state'] == 'PAUSED':
        if observation['pause_valid']:
            return dict(details, decision='pause', reason='Matching checkpoint and next action recorded; acceptance unchanged',
                        next=observation['next'])
        return dict(details, decision='block', reason='Paused task needs an intact matching checkpoint and next action')
    if observation['failed_hypotheses'] >= 2:
        return dict(details, decision='block', reason='Two failed repair hypotheses: stop repairs, checkpoint for diagnosis with new causal evidence, or explicitly record a non-completion handoff')
    if observation['validation'] == 'PASS':
        return dict(details, decision='complete', reason='Configured acceptance passes on the observed tree')
    outstanding = [name + ': ' + ', '.join(observation[name]) for name in
                   ('missing', 'failed', 'blocked', 'inconclusive') if observation[name]]
    outstanding += observation['reasons']
    return dict(details, decision='block', reason=('; '.join(outstanding) +
        '. Continue only already-authorized validation or explicitly record a progress, input or external-blocker handoff.')[:2000])


def dispatch(request: Any) -> JSONObject:
    """Internal worker API. Native event filtering belongs before this boundary."""
    lean.require(isinstance(request, dict), 'Completion request must be an object')
    operation = request.get('operation', 'evaluate')
    if operation == 'observe':
        result = lean.observe(absolute(request.get('state'), 'Ledger'), required_text(request.get('task'), 'Exact task'))
        return dict(result, decision='observed')
    lean.require(operation in ('enroll', 'turn', 'handoff', 'evaluate'), 'Unknown shared operation')
    if request.get('binding') is None:
        lean.require(operation == 'evaluate', 'Explicit binding path required')
        return {'decision': 'not-applicable', 'reason': 'No optional enrollment selected'}
    path = absolute(request['binding'], 'Binding path')
    if operation == 'enroll':
        lean.require(request.get('client') in CLIENTS and request.get('role') == 'lead', 'Explicit native lead enrollment required')
        session = required_text(request.get('session_id'), 'Native session identity')
        repo = absolute(request.get('repo'), 'Checkout')
        state = absolute(request.get('state'), 'Ledger')
        native_cwd = absolute(request.get('native_cwd') or str(repo), 'Native working directory')
        task = required_text(request.get('task'), 'Exact task')
        observation = lean.observe(state, task, repo)
        outside(path, observation)
        outside(Path(str(path) + '.lock').resolve(), observation)
        lean.require(not path.exists(), 'Binding exists; preserve it or explicitly select a new binding')
        # The caller chooses the existing external parent; no hidden context root.
        with context_lock(path, create=True):
            lean.require(not path.exists(), 'Binding already enrolled')
            lean.save(path, {'version': 1, 'client': request['client'], 'session_id': session,
                'role': 'lead', 'repo': str(repo), 'state': str(state), 'task': task,
                'native_cwd': str(native_cwd),
                'repos': observation['repos'],
                'turn_id': None, 'handoff': None})
        return {'decision': 'enrolled', 'binding': str(path), 'task': task}
    # Read once before taking a lock to reject a moved context that would cause a
    # lock open inside source. Then re-read under its existing exclusive lock.
    initial = json.loads(path.read_bytes())
    validate_identity(request, initial)
    observe = lean.task_identity if operation == 'turn' else lean.observe
    observation = observe(initial['state'], initial['task'], initial['repo'])
    outside(path, observation)
    outside(Path(str(path) + '.lock').resolve(), observation)
    with context_lock(path):
        context = json.loads(path.read_bytes())
        lean.require(context == initial, 'Adapter context changed; retry the event')
        validate_identity(request, context)
        if operation == 'turn':
            turn = request.get('turn_id')
            lean.require(turn is None or isinstance(turn, str), 'Invalid native turn identity')
            turn = turn if turn and turn.strip() else None
            turn_changed = context.get('turn_id') != turn
            guidance_needed = turn is not None and not context.get('guidance_sent')
            if turn_changed or (request.get('client') == 'antigravity' and guidance_needed):
                if turn_changed:
                    context.update(turn_id=turn, handoff=None)
                if request.get('client') == 'antigravity' and guidance_needed:
                    context['guidance_sent'] = True
                lean.save(path, context)
            return {'decision': 'context-updated', 'handoff_available': turn is not None,
                    'turn_changed': turn_changed, 'guidance_needed': guidance_needed}
        if operation == 'handoff':
            # Read identity only from native context; caller-supplied turn IDs do
            # not authorize a handoff or replace the current prompt identity.
            turn = required_text(context.get('turn_id'), 'Current native turn identity')
            reason = request.get('reason')
            lean.require(reason in ('progress', 'input', 'external-blocker'), 'Handoff reason must be progress, input or external-blocker')
            next_action = required_text(request.get('next'), 'Handoff next action')
            context['handoff'] = {'reason': reason, 'next': next_action, 'turn_id': turn,
                'identity': binding_identity(context),
                'fingerprint': observation['fingerprint'], 'ledger_digest': observation['ledger_digest']}
            lean.save(path, context)
            return {'decision': 'handoff-recorded', 'reason': reason, 'next': next_action,
                    'task': context['task']}
        return dict(decision(context, observation, request.get('turn_id')),
                    fingerprint=observation['fingerprint'], ledger_digest=observation['ledger_digest'])



def handoff_command(binding: str) -> str:
    return shlex.join([sys.executable, '-B', str(Path(__file__).resolve()), 'handoff',
                       '--binding', str(binding), '--reason', 'input', '--next', 'Describe the next authorized action'])


def native_dispatch(request: JSONObject) -> JSONObject:
    event = request['event']
    client = request['client']
    normalized = request['normalized']
    if normalized is None:
        return native_allow(client, request.get('event_name'))
    name, identity, marker = normalized
    is_prompt = name in ('UserPromptSubmit', 'PreInvocation')
    identity['binding'] = request.get('binding')
    directory = request.get('bindings_dir')
    if directory is not None:
        root = absolute(directory, 'Bindings directory')
        lean.require(root.is_dir(), 'Bindings directory unavailable; restore native configuration')
        path = session_binding(str(root), client, identity['session_id'])
        # A broken link is a selected but unavailable context, never an absent
        # enrollment. Never select a different conversation or a latest task.
        if not path.exists() and not path.is_symlink():
            return native_allow(client, name)
        identity['binding'] = str(path)
    if identity['binding'] is None:
        return native_allow(client, name)
    # App hosts may launch a native session in an agent workspace while its
    # explicitly bound task checks a different Git checkout. Keep both exact:
    # the event must match the enrolled cwd; evidence still observes only the
    # target repo named by the ledger, never whatever happens to be in cwd.
    selected = json.loads(absolute(identity['binding'], 'Binding path').read_bytes())
    identity['repo'] = selected['repo']
    # Explicitly selected contexts must exist and match even for prompt events.
    result = dispatch(dict(identity, operation='turn' if is_prompt else 'evaluate'))
    command = handoff_command(identity['binding'])
    if is_prompt:
        if client == 'grok':
            # Grok discards allowed UserPromptSubmit stdout/context.
            return {}
        guidance = ('Barline optional completion guard is enrolled. For an explicit non-completion handoff run: '
                    + command + '. Choose progress, input or external-blocker; do not copy native IDs from text. '
                    'The command reads current turn identity from the binding. Continue only already-authorized work.')
        if client == 'antigravity':
            # Antigravity persists injected systemMessage steps across turns.
            # Inject enrollment guidance at most once when native turn identity is present.
            if result.get('handoff_available') and result.get('guidance_needed'):
                return {'injectSteps': [{'systemMessage': {'systemMessage': guidance}}]}
            return {}
        return {'hookSpecificOutput': {'hookEventName': name, 'additionalContext': guidance}}
    if result['decision'] in ('complete', 'pause', 'handoff', 'not-applicable'):
        if client == 'grok' and result['decision'] == 'complete':
            for field in ('backgroundTasks', 'sessionCrons'):
                lean.require(field in event and isinstance(event[field], list),
                             'Grok ' + field + ' unavailable; do not assume no pending work')
                lean.require(not event[field], 'Grok pending ' + field +
                             ': account for background work and use an explicit non-completion handoff')
        if client == 'antigravity' and result['decision'] == 'complete':
            lean.require('fullyIdle' in event and type(event['fullyIdle']) is bool,
                         'Antigravity fullyIdle unavailable; do not assume no pending background work')
            lean.require(event['fullyIdle'],
                         'Antigravity pending background work (fullyIdle is false): '
                         'wait for background tasks or pause with a checkpoint')
        return native_allow(client, name)
    lean.require(result['decision'] == 'block', 'Unexpected shared completion decision')
    # Persist only minimal diagnostic context. Continuation markers never allow
    # a stop or create a handoff. Preserve history across Codex synthetic turns.
    path = absolute(identity['binding'], 'Binding path')
    with context_lock(path):
        context = json.loads(path.read_bytes())
        validate_identity(identity, context)
        signature = {field: result[field] for field in ('fingerprint', 'ledger_digest', 'reason')}
        previous = context.get('rejection')
        lean.require(previous is None or isinstance(previous, dict), 'Invalid rejection history')
        duplicate = previous is not None and all((previous.get('signature') == signature,
            previous.get('turn_id') == identity['turn_id'], previous.get('marker') == marker))
        repeated = previous.get('repeated', False) if duplicate else bool(
            marker and previous is not None and previous.get('signature') == signature)
        history = {'signature': signature, 'turn_id': identity['turn_id'],
                   'marker': marker, 'repeated': repeated}
        if previous != history:
            context['rejection'] = history
            lean.save(path, context)
    feedback = (' Unchanged rejection after native continuation: stop repairs and diagnose before more work, '
                if repeated else ' Continue only already-authorized validation, ')
    if client == 'antigravity' and identity['turn_id'] is None:
        handoff_hint = 'pause with a valid checkpoint, or record an explicit handoff once native turn identity is available: '
    else:
        handoff_hint = 'or record an explicit non-completion handoff: '
    reason = (result['reason'].replace('missing:', 'missing or stale checks:')[:1200]
              + feedback + handoff_hint + command + '. A continuation marker never means acceptance passed.')[:9000]
    return {'decision': 'continue' if client == 'antigravity' else 'block', 'reason': reason}



def _extract_unenroll_repos(context: Any, request: JSONObject) -> JSONObject:
    repos = None
    if isinstance(context, dict) and isinstance(context.get('client'), str) and isinstance(context.get('session_id'), str):
        lean.require(context['client'] == request['client'] and
                     context['session_id'] == request['session_id'], 'Enrollment identity differs')
        candidate = context.get('repos') if 'repos' in context else (
            [context['repo']] if isinstance(context.get('repo'), str) else None)
        if (isinstance(candidate, list) and candidate and
                all(isinstance(repo, str) and repo.strip() and Path(repo).is_absolute() for repo in candidate)):
            repos = candidate
    if repos is None:
        lean.require(request.get('directory_mode') and request.get('repo'),
                     'Corrupt context recovery needs --bindings-dir and --repo for the exact target checkout')
        repos = [str(absolute(request['repo'], 'Target checkout'))]
    return {'repos': [str(absolute(repo, 'Target checkout')) for repo in repos]}


def command_dispatch(request: JSONObject) -> JSONObject:
    if request['operation'] == 'unenroll':
        raw_binding = Path(required_text(request.get('binding'), 'Binding path'))
        lean.require(raw_binding.is_absolute(), 'Binding path must be absolute')
        is_link = raw_binding.is_symlink()
        dangling = is_link and not raw_binding.exists()
        lean.require(is_link or raw_binding.exists(), 'Binding does not exist')
        path = raw_binding.parent.resolve() / raw_binding.name
        lock_target = path if dangling else path.resolve()
        # Validate outside-checkout boundaries BEFORE opening/recreating the lock so a
        # missing .lock can be recovered safely without ever writing inside a target checkout.
        pre_context = None
        if not dangling:
            try:
                pre_context = json.loads(path.read_bytes())
            except (ValueError, UnicodeError):
                pre_context = None
        pre_obs = _extract_unenroll_repos(pre_context, request)
        outside(path, pre_obs)
        if not dangling:
            outside(path.resolve(), pre_obs)
        outside(Path(str(lock_target) + '.lock').resolve(), pre_obs)
        with context_lock(lock_target, create=True):
            context = None
            if not dangling:
                try:
                    context = json.loads(path.read_bytes())
                except (ValueError, UnicodeError):
                    context = None
            observation = _extract_unenroll_repos(context, request)
            outside(path, observation)
            if not dangling:
                outside(path.resolve(), observation)
            outside(Path(str(lock_target) + '.lock').resolve(), observation)
            # Preserve the complete context and lock in place. Renaming only
            # the binding entry de-selects this session (including symlinks),
            # without deleting its history or replacing the lock inode.
            import uuid
            archive = path.with_name(path.name + '.retired-' + uuid.uuid4().hex)
            path.rename(archive)
        return {'decision': 'unenrolled', 'binding': str(path), 'archive': str(archive)}
    if request['operation'] == 'handoff-cli':
        path = absolute(request.get('binding'), 'Binding path')
        context = json.loads(path.read_bytes())
        identity = binding_identity(context)
        return dispatch(dict(identity, operation='handoff', binding=str(path),
                             reason=request.get('reason'), next=request.get('next')))
    return dispatch(request)


OPERATIONS_HELP = """operations:
  install     Preview, or with --apply register, completion hooks for --client
  doctor      Check the hook registration for --client
  uninstall   Preview, or with --apply remove, this client's Barline hooks
  enroll      Bind one native lead session to a task and ledger
  unenroll    Retire a session enrollment, keeping its history
  list        Show enrolled sessions in the bindings directory
  handoff     Record an explicit non-completion handoff before ending a turn
  native      Native hook entry point (called by the client, reads stdin)
  shared      Internal shared protocol: one JSON request on stdin

See docs/completion-hooks.md for setup and tested client versions."""


class SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ValueError(message)


def read_bounded(timeout: float) -> tuple[str, float]:
    """Bound native pipe ingestion as well as parsing/observation."""
    deadline = time.monotonic() + timeout
    chunks: list[bytes] = []
    size = 0
    while True:
        remaining = deadline - time.monotonic()
        lean.require(remaining > 0, 'Native input deadline exceeded')
        ready, _, _ = select.select([sys.stdin.fileno()], [], [], remaining)
        lean.require(ready, 'Native input deadline exceeded')
        data = os.read(sys.stdin.fileno(), min(65536, MAX_REQUEST + 1 - size))
        if not data:
            return b''.join(chunks).decode('utf-8'), max(.001, deadline - time.monotonic())
        chunks.append(data)
        size += len(data)
        lean.require(size <= MAX_REQUEST, 'Completion request too large')


def list_bindings(directory: str | None = None) -> JSONObject:
    root = absolute(directory or str(defaults('codex')[1]), 'Bindings directory')
    if not root.exists():
        return {'bindings_dir': str(root), 'exists': False, 'sessions': []}
    lean.require(root.is_dir(), 'Bindings directory is not a directory')
    sessions = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.name.endswith('.json') or '.retired-' in entry.name:
            continue
        item: JSONObject = {'binding': str(entry)}
        if entry.is_symlink() and not entry.exists():
            item['status'] = 'dangling'
        else:
            try:
                data = json.loads(entry.read_bytes())
                if isinstance(data, dict) and data.get('version') == 1:
                    item.update(
                        status='ok',
                        client=data.get('client'),
                        session_id=data.get('session_id'),
                        task=data.get('task'),
                        repo=data.get('repo'),
                        state=data.get('state'),
                        native_cwd=data.get('native_cwd'),
                    )
                else:
                    item['status'] = 'corrupt'
            except (OSError, ValueError, UnicodeError):
                item['status'] = 'corrupt'
        sessions.append(item)
    return {'bindings_dir': str(root), 'exists': True, 'sessions': sessions}


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == 'native':
        return _fast.run_native_h2w(argv, Path(__file__).resolve())
    if argv and argv[0] == '_native_fast':
        try:
            raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
            lean.require(len(raw) <= MAX_REQUEST, 'Completion request too large')
            out = native_dispatch(json.loads(raw.decode('utf-8')))
            sys.stdout.write(json.dumps({'output': out}) + '\n')
        except Exception as exc:
            sys.stdout.write(json.dumps({'reason': 'Observation unavailable: ' + str(exc)}) + '\n')
        sys.stdout.flush()
        return 0
    try:
        parser = SafeParser(description=__doc__, epilog=OPERATIONS_HELP,
                            formatter_class=argparse.RawDescriptionHelpFormatter)
        parser.add_argument('--version', action='version', version=f'barline-hook {_VERSION}')
        parser.add_argument('operation', metavar='operation', help='One of the operations listed below',
                            choices=('shared', '_evaluate', '_normalize', '_native', '_native_fast', '_command', 'native', 'enroll', 'unenroll', 'handoff', 'install', 'uninstall', 'doctor', 'list'))
        parser.add_argument('--timeout', type=float, default=5, help='Evaluator deadline, below native hook timeout')
        parser.add_argument('--client', choices=CLIENTS)
        parser.add_argument('--binding')
        parser.add_argument('--bindings-dir', help='Select only the exact native session enrollment in this directory')
        parser.add_argument('--config', help='Explicit native JSON hook/settings file; setup never changes trust')
        parser.add_argument('--apply', action='store_true', help='Apply install/uninstall; otherwise preview only')
        parser.add_argument('--session-id')
        parser.add_argument('--repo')
        parser.add_argument('--cwd', help='Exact native session working directory; defaults to --repo')
        parser.add_argument('--state')
        parser.add_argument('--task')
        parser.add_argument('--reason', choices=('progress', 'input', 'external-blocker'))
        parser.add_argument('--next')
        args = parser.parse_args(argv)
        lean.require(math.isfinite(args.timeout) and 0 < args.timeout <= 60, 'Evaluator timeout must be between 0 and 60 seconds')
        lean.require(not (args.binding and args.bindings_dir), 'Choose --binding or --bindings-dir, not both')
        if args.operation == 'list':
            result = list_bindings(args.bindings_dir)
        elif args.operation in ('install', 'uninstall', 'doctor'):
            result = configure(args.client, args.config, args.bindings_dir,
                               remove=args.operation == 'uninstall', apply=args.apply and args.operation != 'doctor')
            result['operation'] = args.operation
        elif args.operation in ('enroll', 'unenroll', 'handoff'):
            if args.bindings_dir:
                lean.require(args.operation in ('enroll', 'unenroll'), 'Use the exact --binding from enrollment for handoffs')
                root = absolute(args.bindings_dir, 'Bindings directory')
                lean.require(root.is_dir(), 'Install/create the external bindings directory before enrollment')
                args.binding = str(session_binding(str(root), args.client, args.session_id))
            request = {'operation': 'handoff-cli' if args.operation == 'handoff' else args.operation,
                       'binding': args.binding, 'client': args.client, 'session_id': args.session_id,
                       'role': 'lead', 'repo': args.repo, 'state': args.state, 'task': args.task,
                       'native_cwd': args.cwd,
                       'directory_mode': bool(args.bindings_dir),
                       'reason': args.reason, 'next': args.next}
            result = supervise(request, args.timeout, '_command')
        else:
            raw = sys.stdin.read(MAX_REQUEST + 1)
            lean.require(len(raw.encode()) <= MAX_REQUEST, 'Completion request too large')
            if args.operation == 'shared':
                result = supervise(raw, args.timeout)
            elif args.operation == '_normalize':
                result = normalize_request(json.loads(raw))
            elif args.operation == '_native':
                result = {'decision': 'native', 'output': native_dispatch(json.loads(raw))}
            elif args.operation == '_command':
                result = command_dispatch(json.loads(raw))
            else:
                result = dispatch(json.loads(raw))
    except Exception as exc:
        reason = 'Observation unavailable: ' + str(exc)
        result = blocked(reason)
    print(json.dumps(result), flush=True)
    return 0 if result.get('decision') != 'block' or (argv and argv[0].startswith('_')) or (argv and argv[0] == 'shared') else 2


if __name__ == '__main__':
    raise SystemExit(main())
