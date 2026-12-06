#!/usr/bin/env python3
"""Optional completion guard shared policy. Native protocol adapters are separate."""
import argparse
import contextlib
import fcntl
import json
import math
import os
from pathlib import Path
import signal
import select
import shlex
import time
import subprocess
import sys

# Importing the core must not create __pycache__ inside a target checkout.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from barline import core as lean
from barline.setup import CLIENTS, configure, session_binding

MAX_REQUEST = 1024 * 1024


def blocked(reason):
    return {'decision': 'block', 'reason': str(reason)[:2000]}


def native_blocked(client, reason):
    if client == 'antigravity':
        return {'decision': 'continue', 'reason': str(reason)[:2000]}
    return blocked(reason)


def native_allow(client, event_name=None):
    if client == 'antigravity' and event_name == 'Stop':
        return {'decision': ''}
    return {}


def supervise(request, timeout=5, worker='_evaluate'):
    """Bound the whole evaluator, including context/ledger JSON, Git and hashing.

    Native callers must choose a deadline below their hook timeout, with headroom
    for import/startup and serializing their native response. No work runs here.
    """
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 60:
        return blocked('Evaluator timeout must be finite and between 0 and 60 seconds')
    payload = request if isinstance(request, str) else json.dumps(request)
    if len(payload.encode()) > MAX_REQUEST:
        return blocked('Completion request too large')
    process = None
    group_killed = False
    try:
        process = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve()), worker],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True)
        try:
            stdout, stderr = process.communicate(payload, timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            group_killed = True
            # A misbehaving executable may have detached a descendant retaining
            # a pipe. Cleanup must not consume the response serialization budget.
            try:
                process.communicate(timeout=.2)
            except subprocess.TimeoutExpired:
                process.stdout.close()
                process.stderr.close()
            return blocked('Observation deadline exceeded; retry observation or use an explicit handoff after access recovers')
        if process.returncode:
            return blocked('Evaluator unavailable; inspect configuration and retry observation')
        if len(stdout.encode()) > MAX_REQUEST:
            return blocked('Observation response too large; inspect task records before retrying')
        result = json.loads(stdout)
        if not isinstance(result, dict) or 'decision' not in result:
            return blocked('Invalid evaluator response')
        return result
    except (OSError, ValueError, RecursionError) as exc:
        return blocked('Evaluator unavailable: ' + str(exc))
    finally:
        # The evaluator owns this group. Clean any descendant retaining a pipe or
        # outliving its parent, including on interruption of the hook process.
        if process is not None:
            if not group_killed:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait()


def required_text(value, description):
    lean.require(isinstance(value, str) and bool(value.strip()), description + ' required')
    return value


def absolute(value, description):
    path = Path(required_text(value, description))
    lean.require(path.is_absolute(), description + ' must be absolute')
    return path.resolve()


def outside(path, observation):
    lean.require(not any(path.is_relative_to(Path(repo)) for repo in observation['repos']),
                 'Adapter context and lock must be outside every target checkout')


@contextlib.contextmanager
def context_lock(path, create=False):
    # Only explicit enrollment can create this lock. Subsequent operations never
    # turn a missing enrolled context into a new enrollment.
    with open(str(path) + '.lock', 'a' if create else 'r') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise lean.Denied('Adapter context is busy; retry the same event')
        yield


def validate_identity(request, context):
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
                 isinstance(context['turn_id'], str) and bool(context['turn_id'].strip())),
                 'Invalid native turn context')
    lean.require('handoff' in context and (context['handoff'] is None or isinstance(context['handoff'], dict)),
                 'Invalid handoff context')
    if context['handoff'] is not None:
        handoff = context['handoff']
        lean.require(handoff.get('reason') in ('progress', 'input', 'external-blocker') and
                     isinstance(handoff.get('identity'), dict), 'Invalid handoff record')
        for field in ('next', 'turn_id', 'fingerprint', 'ledger_digest'):
            required_text(handoff.get(field), 'Handoff ' + field)


def binding_identity(context):
    identity = {key: context[key] for key in ('client', 'session_id', 'role', 'repo', 'state', 'task')}
    if 'native_cwd' in context:
        identity['native_cwd'] = context['native_cwd']
    return identity


def decision(context, observation, turn_id):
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


def dispatch(request):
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


def _check_child_metadata(event):
    for key in ('agent_id', 'agent_type', 'subagentType', 'subagent_type',
                'parent_session_id', 'parentSessionId', 'parent_thread_id'):
        value = event.get(key)
        lean.require(value is None or isinstance(value, str), 'Ambiguous child metadata: ' + key)
        if value:
            return True
    for key in ('is_subagent', 'isSubagent', 'forked', 'is_fork', 'isFork'):
        value = event.get(key)
        lean.require(value is None or type(value) is bool, 'Ambiguous child/fork metadata: ' + key)
        if value:
            return True
    return False


def normalize(event, client):
    """Reject irrelevant/child events before touching any selected binding."""
    lean.require(isinstance(event, dict), 'Native input must be an object')
    if client == 'antigravity':
        lean.require(not any(key in event for key in SNAKE_KEYS + GROK_KEYS),
                     'Wrong client adapter: Antigravity envelopes use conversationId and hookEventName')
        name = required_text(event.get('hookEventName'), 'Antigravity event kind')
        if name in ANTIGRAVITY_IRRELEVANT:
            return None
        lean.require(name in ('Stop', 'PreInvocation'), 'Unsupported Antigravity event kind')
        if _check_child_metadata(event):
            return None
        if name == 'PreInvocation':
            invocation = event.get('invocationNum', 0)
            lean.require(type(invocation) is int and invocation >= 0, 'Invalid Antigravity invocationNum')
            if invocation > 0:
                return None
        else:
            reason = event.get('terminationReason')
            if reason in ANTIGRAVITY_STOP_IRRELEVANT:
                return None
            lean.require(reason == 'NO_TOOL_CALL',
                         'Antigravity Stop requires terminationReason=NO_TOOL_CALL; unknown end state is not completion')
        session = required_text(event.get('conversationId'), 'Native session identity')
        repo = required_text(event.get('cwd'), 'Native checkout')
        lean.require(Path(repo).is_absolute(), 'Native checkout must be absolute')
        turn = event.get('turnId')
        lean.require(turn is None or isinstance(turn, str), 'Native turn identity must be text')
        turn = turn if turn and turn.strip() else None
        marker = event.get('continuationActive', False)
        lean.require(type(marker) is bool, 'Invalid native stop continuation marker')
        return name, {'client': client, 'session_id': session, 'role': 'lead',
                      'repo': repo, 'native_cwd': repo, 'turn_id': turn}, marker
    if client == 'grok':
        lean.require(not any(key in event for key in ANTIGRAVITY_KEYS),
                     'Wrong client adapter: Antigravity envelopes require --client antigravity and isolated registration')
        camel = event.get('hookEventName')
        snake = event.get('hook_event_name')
        name = GROK_EVENTS.get(camel) if camel is not None else snake
        lean.require(name is not None and (snake is None or snake == name),
                     'Unknown or contradictory Grok event names')
    else:
        lean.require(not any(key in event for key in ('sessionId', 'promptId', 'hookEventName') + ANTIGRAVITY_KEYS),
                     'Wrong client adapter: camelCase envelopes require their matching --client and isolated registration')
        name = required_text(event.get('hook_event_name'), 'Native event kind')
    if name in IRRELEVANT:
        return None
    lean.require(name in ('Stop', 'UserPromptSubmit'), 'Unsupported native event kind')
    if _check_child_metadata(event):
        return None
    if client == 'grok' and name == 'Stop':
        reason = event.get('reason')
        if reason in ('channel_closed', 'shutdown', 'user_interrupt', 'permission_rejected',
                      'permission_cancelled', 'max_turns', 'no_progress', 'api_error'):
            return None
        lean.require(reason == 'end_turn', 'Grok Stop requires reason=end_turn; unknown end state is not completion')
    session_key, turn_key = ('sessionId', 'promptId') if client == 'grok' else (
        'session_id', 'prompt_id' if client == 'claude' else 'turn_id')
    session = required_text(event.get(session_key), 'Native session identity')
    repo = required_text(event.get('cwd'), 'Native checkout')
    lean.require(Path(repo).is_absolute(), 'Native checkout must be absolute')
    turn = event.get(turn_key)
    lean.require(turn is None or isinstance(turn, str), 'Native turn identity must be text')
    turn = turn if turn and turn.strip() else None
    marker = event.get('stopHookActive' if client == 'grok' else 'stop_hook_active', False)
    lean.require(type(marker) is bool, 'Invalid native stop continuation marker')
    return name, {'client': client, 'session_id': session, 'role': 'lead',
                  'repo': repo, 'native_cwd': repo, 'turn_id': turn}, marker


def handoff_command(binding):
    return shlex.join([sys.executable, '-B', str(Path(__file__).resolve()), 'handoff',
                       '--binding', str(binding), '--reason', 'input', '--next', 'Describe the next authorized action'])


def normalize_request(request):
    # Keep parsing/normalization inside a supervised worker. Returning the event
    # kind first lets the parent preserve user input even if evaluation stalls.
    event = json.loads(request['payload'])
    raw_event_name = None
    if isinstance(event, dict):
        raw_event_name = event.get('hookEventName') if request['client'] == 'antigravity' else event.get('hook_event_name')
    # Clients can share or scan hook files (for example Grok scanning Claude
    # hooks). Directory-mode registrations are scoped to their own native
    # identities, so a valid foreign envelope is irrelevant. Explicit --binding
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


def prompt_unavailable(client, reason):
    # Grok discards allowed prompt context. Never veto human recovery input.
    if client == 'grok':
        return {}
    message = ('Barline prompt context unavailable: ' + str(reason)[:2000] +
               '. Completion remains guarded. Recover the selected binding or retry the native prompt; '
               'do not use a previous turn handoff or infer native IDs from text.')
    if client == 'antigravity':
        return {'injectSteps': [{'systemMessage': {'systemMessage': message}}]}
    return {'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': message}}


def native_dispatch(request):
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



def command_dispatch(request):
    if request['operation'] == 'unenroll':
        raw_binding = Path(required_text(request.get('binding'), 'Binding path'))
        lean.require(raw_binding.is_absolute(), 'Binding path must be absolute')
        is_link = raw_binding.is_symlink()
        dangling = is_link and not raw_binding.exists()
        path = raw_binding.parent.resolve() / raw_binding.name
        if dangling:
            lean.require(request.get('directory_mode') and request.get('repo'),
                         'Corrupt context recovery needs --bindings-dir and --repo for the exact target checkout')
            observation = {'repos': [str(absolute(request['repo'], 'Target checkout'))]}
            outside(path, observation)
            outside(Path(str(path) + '.lock').resolve(), observation)
        lock_target = path if dangling else path.resolve()
        with context_lock(lock_target, create=dangling):
            context = None
            if not dangling:
                try:
                    context = json.loads(path.read_bytes())
                except (ValueError, UnicodeError):
                    context = None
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
            observation = {'repos': [str(absolute(repo, 'Target checkout')) for repo in repos]}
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


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def read_bounded(timeout):
    """Bound native pipe ingestion as well as parsing/observation."""
    deadline = time.monotonic() + timeout
    chunks, size = [], 0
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


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    native = bool(argv and argv[0] == 'native')
    native_client = None
    if native:
        for index, token in enumerate(argv):
            if token == '--client' and index + 1 < len(argv):
                native_client = argv[index + 1]
                break
            if token.startswith('--client='):
                native_client = token.split('=', 1)[1]
                break
    try:
        parser = SafeParser(description=__doc__)
        parser.add_argument('operation', choices=('shared', '_evaluate', '_normalize', '_native', '_command', 'native', 'enroll', 'unenroll', 'handoff', 'install', 'uninstall', 'doctor'))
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
        native_client = args.client
        lean.require(math.isfinite(args.timeout) and 0 < args.timeout <= 60, 'Evaluator timeout must be between 0 and 60 seconds')
        lean.require(not (args.binding and args.bindings_dir), 'Choose --binding or --bindings-dir, not both')
        if args.operation in ('install', 'uninstall', 'doctor'):
            result = configure(args.client, args.config, args.bindings_dir,
                               remove=args.operation == 'uninstall', apply=args.apply and args.operation != 'doctor')
            result['operation'] = args.operation
        elif args.operation == 'native':
            lean.require(args.client in CLIENTS, 'Explicit --client required')
            # Native examples use timeout=10, leaving five seconds of headroom.
            lean.require(args.timeout <= 5, 'Native evaluator deadline must be at most 5 seconds; configure native timeout 10 or greater')
            raw, remaining = read_bounded(args.timeout)
            deadline = time.monotonic() + remaining
            parsed = supervise({'payload': raw, 'client': args.client, 'directory_mode': bool(args.bindings_dir)}, remaining, '_normalize')
            if parsed.get('decision') != 'normalized':
                result = native_blocked(args.client, parsed.get('reason', 'Invalid native input'))
            else:
                normalized = parsed['normalized']
                result = supervise(dict(parsed, client=args.client, binding=args.binding, bindings_dir=args.bindings_dir),
                                   max(.001, deadline - time.monotonic()), '_native')
                output = result.get('output') if result.get('decision') == 'native' else None
                if isinstance(output, dict):
                    result = output
                elif normalized is not None and normalized[0] in ('UserPromptSubmit', 'PreInvocation'):
                    result = prompt_unavailable(args.client, result.get('reason', 'Invalid native response'))
                else:
                    result = native_blocked(args.client, result.get('reason', 'Invalid native response'))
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
        result = native_blocked(native_client, reason) if native else blocked(reason)
    print(json.dumps(result))
    # Native protocol failures must be explicit blocks with exit 0. Barline's
    # ordinary CLI exit 1 would fail open in several clients.
    return 0 if native or result.get('decision') != 'block' or (argv and argv[0].startswith('_')) or (argv and argv[0] == 'shared') else 2


if __name__ == '__main__':
    raise SystemExit(main())
