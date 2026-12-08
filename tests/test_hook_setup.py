"""Reversible registration and exact-session isolation, using real ledgers."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from barline.setup import configure, session_binding
from barline.core import Denied
from test_completion_hooks import CompletionFixture, HOOK

# Barline annotates nonpassing gates and runs under GitHub Actions. These tests fail them on purpose,
# so clear the flag to keep CI annotations for real failures; annotation tests set it explicitly.
os.environ.pop("GITHUB_ACTIONS", None)


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / 'settings.json'
        self.bindings = self.root / 'bindings'

    def setup(self, **kwargs):
        return configure('claude', str(self.config), str(self.bindings), **kwargs)

    def test_preview_changes_no_files_or_directories(self):
        result = self.setup()
        self.assertTrue(result['changed'])
        self.assertFalse(result['applied'])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_install_uninstall_preserve_links_permissions_and_later_user_changes(self):
        target = self.root / 'owned-settings.json'
        existing = {'env': {'EXAMPLE': 'unchanged'}, 'hooks': {
            'Stop': [{'matcher': '*', 'hooks': [{'type': 'command', 'command': 'existing-hook'}]}],
            'SessionStart': [{'hooks': [{'type': 'command', 'command': 'startup'}]}]}}
        target.write_text(json.dumps(existing))
        target.chmod(0o640)
        self.config.symlink_to(target)
        self.setup(apply=True)
        self.assertTrue(self.config.is_symlink())
        self.assertEqual(target.stat().st_mode & 0o777, 0o640)
        data = json.loads(target.read_text())
        self.assertEqual(data['hooks']['Stop'][0], existing['hooks']['Stop'][0])
        data['later-owner-setting'] = True
        target.write_text(json.dumps(data))
        self.setup(remove=True, apply=True)
        existing['later-owner-setting'] = True
        self.assertEqual(json.loads(target.read_text()), existing)
        self.assertTrue(self.bindings.is_dir(), 'Uninstall must not remove enrollment history')

    def test_install_is_idempotent_and_replaces_only_owned_duplicates(self):
        self.setup(apply=True)
        initial = self.config.read_bytes()
        self.assertFalse(self.setup(apply=True)['changed'])
        self.assertEqual(self.config.read_bytes(), initial)
        data = json.loads(initial)
        data['hooks']['Stop'] *= 2
        self.config.write_text(json.dumps(data))
        self.setup(apply=True)
        self.assertEqual(len(json.loads(self.config.read_text())['hooks']['Stop']), 1)

    def test_malformed_config_is_not_replaced(self):
        for invalid in ('{', '{"hooks": []}', '{"hooks":{"Stop":{}}}',
                        '{"hooks":{"Stop":[{"hooks":["invalid"]}]}}'):
            self.config.write_text(invalid)
            with self.assertRaises((ValueError, Denied)):
                self.setup(apply=True)
            self.assertEqual(self.config.read_text(), invalid)
            self.assertFalse(self.bindings.exists())

    def test_uninstall_absent_registration_does_not_create_config(self):
        result = self.setup(remove=True, apply=True)
        self.assertFalse(result['changed'])
        self.assertFalse(self.config.exists())
        self.assertFalse(self.bindings.exists())
        empty = '{"hooks": {"Stop": []}}'
        self.config.write_text(empty)
        preserved = self.setup(remove=True, apply=True)
        self.assertFalse(preserved['changed'])
        self.assertEqual(self.config.read_text(), empty)

    def test_manual_fixed_binding_is_not_silently_duplicated_or_removed(self):
        for command in (
            '/usr/bin/python3 -B /source/barline/hooks/stop.py native --client claude --binding /external/one.json',
            '/opt/venv/bin/barline-hook native --client claude --binding /external/one.json --timeout 5',
            '/opt/venv/bin/barline-hook native --client=claude --binding=/external/one.json',
        ):
            with self.subTest(command=command):
                data = {'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': command}]}]}}
                self.config.write_text(json.dumps(data))
                before = self.config.read_bytes()
                with self.assertRaises(Denied):
                    self.setup(apply=True)
                self.assertEqual(self.config.read_bytes(), before)
                self.assertFalse(self.bindings.exists())
                self.setup(remove=True, apply=True)
                self.assertEqual(self.config.read_bytes(), before)

    def test_doctor_reports_unconfigured_when_bindings_dir_is_missing(self):
        self.setup(apply=True)
        self.assertTrue(self.setup()['configured'])
        self.bindings.rmdir()
        status = self.setup()
        self.assertFalse(status['configured'])
        self.assertFalse(status['bindings_dir_ready'])
        self.assertTrue(status['changed'])
        repaired = self.setup(apply=True)
        self.assertTrue(repaired['configured'])
        self.assertTrue(self.bindings.is_dir())

    def test_concurrent_setup_preserves_both_updates(self):
        procs = [
            subprocess.Popen(
                [sys.executable, '-B', str(HOOK), 'install', '--client', client,
                 '--config', str(self.config), '--bindings-dir', str(self.bindings), '--apply'],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for client in ('claude', 'codex')
        ]
        for proc in procs:
            out, err = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 0, out + err)
        data = json.loads(self.config.read_text())
        commands = [entry['command'] for group in data['hooks']['Stop'] for entry in group['hooks']]
        self.assertTrue(any('--client claude' in command for command in commands), commands)
        self.assertTrue(any('--client codex' in command for command in commands), commands)

    def test_install_replaces_legacy_dir_mode_and_uninstall_restores_clean_utf8_config(self):
        # Legacy directory-mode registrations (barline-hook or hooks/stop.py) must be replaced, not duplicated.
        for cmd in (
            f'/opt/venv/bin/barline-hook native --client claude --bindings-dir {self.bindings} --timeout 5',
            f'/usr/bin/python3 -B /src/barline/hooks/stop.py native --client claude --bindings-dir {self.bindings} --timeout 5',
        ):
            with self.subTest(cmd=cmd):
                self.config.write_text(json.dumps({
                    'label': 'caf\u00e9',
                    'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': cmd, 'timeout': 10}]}]},
                }, ensure_ascii=False), encoding='utf-8')
                self.setup(apply=True)
                raw = self.config.read_text(encoding='utf-8')
                self.assertIn('caf\u00e9', raw)
                data = json.loads(raw)
                self.assertEqual(len(data['hooks']['Stop']), 1)
                self.setup(remove=True, apply=True)
                # Removing the only hook drops the emptied "hooks" key cleanly.
                self.assertEqual(json.loads(self.config.read_text(encoding='utf-8')), {'label': 'caf\u00e9'})


class AntigravityRegistrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / 'hooks.json'
        self.bindings = self.root / 'bindings'

    def setup(self, **kwargs):
        return configure('antigravity', str(self.config), str(self.bindings), **kwargs)

    def test_preview_and_absent_uninstall_change_nothing(self):
        preview = self.setup()
        self.assertTrue(preview['changed'])
        self.assertFalse(preview['applied'])
        self.assertEqual(list(self.root.iterdir()), [])
        removed = self.setup(remove=True, apply=True)
        self.assertFalse(removed['changed'])
        self.assertFalse(self.config.exists())
        self.assertFalse(self.bindings.exists())
        empty = '{"other": {"Stop": []}}'
        self.config.write_text(empty)
        preserved = self.setup(remove=True, apply=True)
        self.assertFalse(preserved['changed'])
        self.assertEqual(self.config.read_text(), empty)

    def test_install_uninstall_preserve_named_hooks_links_and_permissions(self):
        target = self.root / 'owned-hooks.json'
        existing = {
            'other-hook': {
                'PreToolUse': [{'matcher': 'run_command', 'hooks': [{'type': 'command', 'command': 'check'}]}],
                'Stop': [{'type': 'command', 'command': 'notify', 'timeout': 10}],
            }
        }
        target.write_text(json.dumps(existing))
        target.chmod(0o640)
        self.config.symlink_to(target)
        self.setup(apply=True)
        self.assertTrue(self.config.is_symlink())
        self.assertEqual(target.stat().st_mode & 0o777, 0o640)
        data = json.loads(target.read_text())
        self.assertEqual(data['other-hook'], existing['other-hook'])
        self.assertNotIn('hooks', data)
        self.assertEqual(len(data['barline']['PreInvocation']), 1)
        self.assertEqual(len(data['barline']['Stop']), 1)
        self.assertIn('--client antigravity', data['barline']['Stop'][0]['command'])
        self.assertFalse(self.setup(apply=True)['changed'])
        data['barline']['Stop'] *= 2
        target.write_text(json.dumps(data))
        self.setup(apply=True)
        self.assertEqual(len(json.loads(target.read_text())['barline']['Stop']), 1)
        self.setup(remove=True, apply=True)
        self.assertEqual(json.loads(target.read_text()), existing)
        self.assertTrue(self.bindings.is_dir())

    def test_malformed_disabled_and_manual_fixed_binding_are_refused(self):
        for invalid in ('{', '[]', '{"barline": []}', '{"barline": {"Stop": {}}}',
                        '{"barline": {"Stop": ["bad"]}}', '{"barline": {"enabled": false}}'):
            self.config.write_text(invalid)
            with self.assertRaises((ValueError, Denied)):
                self.setup(apply=True)
            self.assertEqual(self.config.read_text(), invalid)
            self.assertFalse(self.bindings.exists())
        for command in (
            '/usr/bin/python3 -B /source/barline/hooks/stop.py native --client antigravity --binding /external/one.json',
            '/opt/venv/bin/barline-hook native --client antigravity --binding /external/one.json --timeout 5',
        ):
            manual = {'custom': {'Stop': [{'type': 'command', 'command': command}]}}
            self.config.write_text(json.dumps(manual))
            before = self.config.read_bytes()
            with self.assertRaises(Denied):
                self.setup(apply=True)
            self.assertEqual(self.config.read_bytes(), before)
            self.setup(remove=True, apply=True)
            self.assertEqual(self.config.read_bytes(), before)

    def test_antigravity_preserves_dollar_schema_metadata(self):
        existing = {'$schema': 'https://antigravity.google/hooks.schema.json'}
        self.config.write_text(json.dumps(existing))
        self.setup(apply=True)
        data = json.loads(self.config.read_text())
        self.assertEqual(data['$schema'], existing['$schema'])
        self.assertIn('barline', data)
        self.setup(remove=True, apply=True)
        self.assertEqual(json.loads(self.config.read_text()), existing)


class SessionSelectionTests(CompletionFixture):
    def setUp(self):
        super().setUp()
        self.directory = self.root / 'enrollments'
        self.directory.mkdir()

    def command(self, operation, client='codex', session='selected', **extra):
        argv = [sys.executable, '-B', str(HOOK), operation, '--client', client,
                '--bindings-dir', str(self.directory), '--session-id', session]
        if operation == 'enroll':
            argv += ['--state', str(self.state), '--repo', str(self.repo), '--task', 'one']
        for key, value in extra.items():
            argv += ['--' + key.replace('_', '-'), str(value)]
        result = subprocess.run(argv, capture_output=True, text=True, timeout=10)
        return result.returncode, json.loads(result.stdout)

    def event(self, client='codex', session='selected', name='Stop', turn='turn'):
        if client == 'antigravity':
            if name in ('UserPromptSubmit', 'PreInvocation'):
                return {'hookEventName': 'PreInvocation', 'conversationId': session,
                        'cwd': str(self.repo), 'invocationNum': 0, 'turnId': turn}
            return {'hookEventName': 'Stop', 'conversationId': session, 'cwd': str(self.repo),
                    'executionNum': 0, 'terminationReason': 'NO_TOOL_CALL',
                    'fullyIdle': True, 'continuationActive': False, 'turnId': turn}
        if client == 'grok':
            return {'hookEventName': 'stop' if name == 'Stop' else 'user_prompt_submit',
                    'sessionId': session, 'promptId': turn, 'cwd': str(self.repo),
                    'reason': 'end_turn', 'backgroundTasks': [], 'sessionCrons': []}
        return {'hook_event_name': name, 'session_id': session, 'cwd': str(self.repo),
                'prompt_id' if client == 'claude' else 'turn_id': turn}

    def native(self, event, client='codex'):
        result = subprocess.run([sys.executable, '-B', str(HOOK), 'native', '--client', client,
                                 '--bindings-dir', str(self.directory)],
                                input=json.dumps(event), capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_unenrolled_and_other_conversation_remain_unaffected(self):
        before = self.preserved()
        self.assertEqual(self.native(self.event()), {})
        self.assertEqual(list(self.directory.iterdir()), [])
        self.assertEqual(self.command('enroll')[0], 0)
        self.assertEqual(self.native(self.event())['decision'], 'block')
        self.assertEqual(self.native(self.event(session='another')), {})
        self.accepted()
        self.assertEqual(self.native(self.event()), {})
        (self.repo / 'source').write_text('changed after checks')
        self.assertEqual(self.native(self.event())['decision'], 'block')
        self.assertEqual(self.native(self.event(session='another')), {})
        self.assertNotEqual(self.preserved(), before, 'Only explicit test task actions change evidence')

    def test_client_isolation_and_grok_compatibility_do_not_disable_other_hooks(self):
        for client in ('claude', 'codex', 'grok', 'antigravity'):
            self.assertEqual(self.command('enroll', client=client)[0], 0)
            expected_block = 'continue' if client == 'antigravity' else 'block'
            self.assertEqual(self.native(self.event(client), client)['decision'], expected_block)
        for client in ('claude', 'codex'):
            self.assertEqual(self.native(self.event('grok'), client), {})
            self.assertEqual(self.native(self.event('antigravity'), client), {})
        self.assertEqual(self.native(self.event('claude'), 'grok'), {})
        self.assertEqual(self.native(self.event('codex'), 'grok'), {})
        self.assertEqual(self.native(self.event('antigravity'), 'grok'), {})
        for other in ('claude', 'codex', 'grok'):
            self.assertEqual(self.native(self.event(other), 'antigravity'), {})
        self.assertEqual(self.native(self.event('antigravity', session='another'), 'antigravity'), {'decision': ''})

    def test_selected_corrupt_or_dangling_context_blocks_but_input_is_allowed(self):
        self.command('enroll')
        path = session_binding(str(self.directory), 'codex', 'selected')
        for dangling in (False, True):
            if path.exists() or path.is_symlink():
                path.unlink()
            if dangling:
                path.symlink_to(self.root / 'absent')
            else:
                path.write_text('{')
            self.assertEqual(self.native(self.event())['decision'], 'block')
            self.assertNotIn('decision', self.native(self.event(name='UserPromptSubmit')))
            self.assertEqual(self.native(self.event(session='another')), {})

    def test_enrollment_never_overwrites_and_unenrollment_preserves_history(self):
        _, result = self.command('enroll')
        path = Path(result['binding'])
        before = self.preserved()
        self.assertEqual(self.command('enroll')[0], 2)
        original = path.read_bytes()
        code, result = self.command('unenroll')
        self.assertEqual(code, 0, result)
        self.assertEqual(Path(result['archive']).read_bytes(), original)
        self.assertFalse(path.exists())
        self.assertEqual(self.native(self.event()), {})
        self.assertEqual(self.preserved(), before)
        self.assertEqual(self.command('enroll')[0], 0)

    def test_retirement_does_not_require_working_ledger_or_task_checkout(self):
        _, result = self.command('enroll')
        path = Path(result['binding'])
        original = path.read_bytes()
        self.state.write_text('{invalid ledger')
        code, result = self.command('unenroll')
        self.assertEqual(code, 0, result)
        self.assertEqual(Path(result['archive']).read_bytes(), original)
        self.assertEqual(self.native(self.event()), {})

    def test_corrupt_retirement_requires_explicit_target_and_preserves_raw_context(self):
        for corrupt in ('{corrupt context', '[]', '{}', '{"client":"codex","session_id":"selected"}',
                        '{"client":"codex","session_id":"selected","repos":["relative"]}',
                        '{"client":"codex","session_id":"selected","repo":"relative"}'):
            with self.subTest(corrupt=corrupt):
                _, result = self.command('enroll')
                path = Path(result['binding'])
                path.write_text(corrupt)
                self.assertEqual(self.command('unenroll')[0], 2)
                code, result = self.command('unenroll', repo=self.repo)
                self.assertEqual(code, 0, result)
                self.assertEqual(Path(result['archive']).read_text(), corrupt)
                self.assertEqual(self.native(self.event()), {})
        # Valid binding symlink locks the resolved target lock and retires the symlink itself.
        _, result = self.command('enroll')
        path = Path(result['binding'])
        relocated = self.root / 'relocated-context.json'
        path.rename(relocated)
        Path(str(relocated) + '.lock').touch()
        path.symlink_to(relocated)
        self.assertEqual(self.native(self.event())['decision'], 'block')
        with open(str(relocated) + '.lock', 'r') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            busy_code, busy_result = self.command('unenroll')
            self.assertEqual(busy_code, 2, busy_result)
            self.assertIn('busy', busy_result['reason'].lower())
        code, result = self.command('unenroll')
        self.assertEqual(code, 0, result)
        self.assertTrue(Path(result['archive']).is_symlink())
        self.assertTrue(relocated.is_file())
        self.assertFalse(path.exists() or path.is_symlink())
        self.assertEqual(self.native(self.event()), {})
        # Dangling binding symlink can also be retired with explicit --bindings-dir and --repo.
        _, result = self.command('enroll')
        path = Path(result['binding'])
        path.unlink()
        path.symlink_to(self.root / 'missing-target')
        self.assertEqual(self.native(self.event())['decision'], 'block')
        self.assertEqual(self.command('unenroll')[0], 2)
        code, result = self.command('unenroll', repo=self.repo)
        self.assertEqual(code, 0, result)
        self.assertTrue(Path(result['archive']).is_symlink())
        self.assertFalse(path.exists() or path.is_symlink())
        self.assertEqual(self.native(self.event()), {})
        # A valid enrollment for a different session identity is still rejected even with --repo.
        _, result = self.command('enroll')
        path = Path(result['binding'])
        other = json.loads(path.read_text())
        other['session_id'] = 'other-session'
        path.write_text(json.dumps(other))
        self.assertEqual(self.command('unenroll', repo=self.repo)[0], 2)
        self.assertTrue(path.exists())

    def test_handoff_is_noncompletion_and_next_prompt_clears_it(self):
        _, result = self.command('enroll')
        path = result['binding']
        self.native(self.event(name='UserPromptSubmit'))
        process = subprocess.run([sys.executable, '-B', str(HOOK), 'handoff',
                                  '--binding', path, '--reason', 'input', '--next', 'Ask owner'],
                                 capture_output=True, text=True, timeout=8)
        self.assertEqual(process.returncode, 0, process.stdout)
        self.assertEqual(self.native(self.event()), {})
        self.native(self.event(name='UserPromptSubmit', turn='next'))
        self.assertEqual(self.native(self.event(turn='next'))['decision'], 'block')

    def test_opaque_session_ids_cannot_select_another_path(self):
        identity = '../../not-a-path/\N{SNOWMAN}'
        _, result = self.command('enroll', session=identity)
        path = Path(result['binding'])
        self.assertEqual(path.parent, self.directory.resolve())
        self.assertEqual(self.native(self.event(session=identity))['decision'], 'block')
        self.assertEqual(self.native(self.event(session='other')), {})

    def test_app_workspace_identity_is_separate_from_target_evidence(self):
        workspace = self.root / 'agent-workspace'
        workspace.mkdir()
        code, result = self.command('enroll', cwd=workspace)
        self.assertEqual(code, 0, result)
        event = dict(self.event(), cwd=str(workspace))
        self.assertEqual(self.native(event)['decision'], 'block')
        self.accepted()
        self.assertEqual(self.native(event), {})
        self.assertEqual(self.native(self.event())['decision'], 'block')
        (self.repo / 'source').write_text('target changed after checks')
        self.assertEqual(self.native(event)['decision'], 'block')
        self.assertEqual(list(workspace.iterdir()), [])

    def test_unenroll_recovers_when_binding_lock_is_missing(self):
        _, result = self.command('enroll')
        path = Path(result['binding'])
        lock = Path(str(path) + '.lock')
        lock.unlink()
        # Hook stays fail-closed while lock is absent, but unenroll safely recovers.
        self.assertEqual(self.native(self.event())['decision'], 'block')
        code, un = self.command('unenroll')
        self.assertEqual(code, 0, un)
        self.assertFalse(path.exists())
        self.assertEqual(self.native(self.event()), {})

    def test_list_bindings_and_version(self):
        ver = subprocess.run([sys.executable, '-B', str(HOOK), '--version'], capture_output=True, text=True)
        self.assertEqual(ver.returncode, 0, ver.stderr)
        self.assertIn('barline-hook', ver.stdout)
        self.assertEqual(self.command('enroll', client='codex', session='s-one')[0], 0)
        self.assertEqual(self.command('enroll', client='claude', session='s-two')[0], 0)
        # Retired bindings and .lock files are excluded; corrupt/dangling bindings are flagged.
        self.assertEqual(self.command('unenroll', client='claude', session='s-two')[0], 0)
        (self.directory / 'corrupt.json').write_text('{')
        (self.directory / 'dangling.json').symlink_to(self.root / 'missing-target')
        p = subprocess.run([sys.executable, '-B', str(HOOK), 'list', '--bindings-dir', str(self.directory)],
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        data = json.loads(p.stdout)
        statuses = {Path(item['binding']).name: item['status'] for item in data['sessions']}
        self.assertEqual(statuses['corrupt.json'], 'corrupt')
        self.assertEqual(statuses['dangling.json'], 'dangling')
        ok_items = [item for item in data['sessions'] if item['status'] == 'ok']
        self.assertEqual(len(ok_items), 1)
        self.assertEqual(ok_items[0]['session_id'], 's-one')
        self.assertEqual(ok_items[0]['client'], 'codex')


if __name__ == '__main__':
    unittest.main()
