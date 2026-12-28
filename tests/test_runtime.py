import json
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import runtime
from tray import Tray, ITEM_XML, MENU_XML
from gi.repository import GLib, Gio


class RuntimeTests(unittest.TestCase):
    @staticmethod
    def owner_command(args, timeout):
        if args[0] == 'systemctl':
            if args != ['systemctl', '--user', 'show', runtime.UNITS['mihomo'],
                        '-p', 'MainPID', '--value']:
                raise AssertionError(f'Unexpected MainPID query: {args}')
            return subprocess.CompletedProcess(args, 0, '4321\n', '')
        if args[0] == 'ss':
            if args != ['ss', '-4', '-tlnpH',
                        f'( sport = :{runtime.API_PORT} or sport = :{runtime.MIXED_PORT} )']:
                raise AssertionError(f'Unexpected listener query: {args}')
            output = '\n'.join(
                f'LISTEN 0 128 127.0.0.1:{port} 0.0.0.0:* users:(("mihomo",pid=4321,fd=8))'
                for port in (runtime.API_PORT, runtime.MIXED_PORT))
            return subprocess.CompletedProcess(args, 0, output, '')
        raise AssertionError(f'Unexpected command: {args}')

    def test_command_can_send_private_payload_through_stdin(self):
        result = runtime.command([sys.executable, '-c', 'import sys; print(sys.stdin.read())'],
                                 input_text='SYNTHETIC_STDIN')
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), 'SYNTHETIC_STDIN')

    def test_status_reloads_external_port_secret_and_group_changes(self):
        requests = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'kit.env'

            def write(port, api, group, secret):
                path.write_text(f"STATE_VERSION='1'\nINSTALL_HOME='{tmp}'\nMIHOMO_CONF_DIR='{tmp}'\nMIXED_PORT='{port}'\n"
                                f"API_PORT='{api}'\nOPENAI_GROUP='{group}'\nMIHOMO_SECRET='{secret}'\n")

            def opened(request, timeout):
                requests.append((request.full_url, request.get_header('Authorization')))
                if request.full_url.endswith('/configs'):
                    return io.StringIO(json.dumps({'mode': 'rule'}))
                node = 'new-node' if ':9090/' in request.full_url else 'old-node'
                return io.StringIO(json.dumps({'all': [node], 'now': node}))

            try:
                with patch.dict(os.environ, {'KIT_ENV': str(path)}), \
                     patch.object(runtime, 'unit_active', return_value=True), \
                     patch.object(runtime, 'sys_proxy_mode', return_value='manual'), \
                     patch.object(runtime, 'proxy_setting', side_effect=lambda schema, key:
                                  '127.0.0.1' if key == 'host' else runtime.MIXED_PORT), \
                     patch.object(runtime, 'count_injected', return_value=0), \
                     patch.object(runtime, 'saved_mode', return_value='rule'), \
                     patch.object(runtime, 'command', side_effect=self.owner_command), \
                     patch('node_checks.check_context', return_value='fixture-generation'), \
                     patch.object(runtime.HTTP, 'open', side_effect=opened):
                    write('17890', '19090', 'old-group', 'SYNTHETIC_OLD')
                    self.assertEqual(runtime.query_status()['nodes'], ['old-node'])
                    write('7890', '9090', 'new-group', 'SYNTHETIC_NEW')
                    result = runtime.query_status()
                    self.assertEqual(result['phase'], 'on')
                    self.assertEqual(result['nodes'], ['new-node'])
                    self.assertEqual(runtime.MIXED_PORT, '7890')
                    self.assertEqual(requests[-1], ('http://127.0.0.1:9090/proxies/new-group',
                                                   'Bearer SYNTHETIC_NEW'))
            finally:
                runtime.refresh_config()

    def test_switch_failure_is_returned(self):
        result = subprocess.CompletedProcess([], 7, 'detail', 'failed')
        with patch.object(runtime, 'command', return_value=result):
            self.assertIs(runtime.run_switch(True), result)

    def test_timeout_is_actionable(self):
        result = runtime.command(['/bin/sh', '-c', 'sleep 5 & wait'], timeout=.05)
        self.assertEqual(result.returncode, 124)

    def test_missing_command_is_actionable(self):
        self.assertEqual(runtime.command(['/does-not-exist/opk']).returncode, 127)

    def status(self, core, mode='none', host='127.0.0.1', port=None, group=True,
               disk_mode=None, api_mode=None, controller=None, guard=None, injected=0,
               owner_command=None):
        if core and disk_mode is None and api_mode is None:
            disk_mode = api_mode = 'rule'
        rule = disk_mode == api_mode == 'rule'
        controller = core and rule if controller is None else controller
        guard = core and rule if guard is None else guard
        active = {'mihomo': core, 'controller': controller, 'guard': guard}

        def setting(schema, key):
            return host if key == 'host' else port or runtime.MIXED_PORT

        def get(path):
            if path == '/configs':
                return {'mode': api_mode} if api_mode else None
            return {'all': ['A'], 'now': 'A'} if group else None

        with patch.object(runtime, 'refresh_config'), \
             patch.dict(runtime.ENV, {'STATE_VERSION': '1', 'MIHOMO_CONF_DIR': '/offline-fixture'}, clear=True), \
             patch.object(runtime, 'unit_active', side_effect=lambda u: active.get(
                 next((key for key, unit in runtime.UNITS.items() if unit == u), ''), False)), \
             patch.object(runtime, 'sys_proxy_mode', return_value=mode), \
             patch.object(runtime, 'proxy_setting', side_effect=setting), \
             patch.object(runtime, 'count_injected', return_value=injected), \
             patch.object(runtime, 'saved_mode', return_value=disk_mode), \
             patch.object(runtime, 'mihomo_get', side_effect=get), \
             patch.object(runtime, 'command', side_effect=owner_command or self.owner_command), \
             patch('node_checks.check_context', return_value='fixture-generation'):
            return runtime.query_status()

    def test_stopped_state(self):
        self.assertEqual(self.status(False)['phase'], 'off')

    def test_full_stop_is_off_even_when_disk_mode_is_rule(self):
        def unexpected(*args, **kwargs):
            self.fail('Fully stopped status must not inspect host listeners')

        status = self.status(False, disk_mode='rule', owner_command=unexpected)
        self.assertEqual(status['phase'], 'off')
        self.assertFalse(status['running'])
        self.assertEqual(status['issues'], [])

    def test_missing_or_foreign_listener_is_partial(self):
        for port in (runtime.API_PORT, runtime.MIXED_PORT):
            for failure in ('missing', 'foreign', 'hidden', 'remote-only'):
                for mode in ('rule', 'direct'):
                    with self.subTest(port=port, failure=failure, mode=mode):
                        def command(args, timeout):
                            result = self.owner_command(args, timeout)
                            if args[0] == 'ss':
                                rows = result.stdout.splitlines()
                                for index, row in enumerate(rows):
                                    if f'127.0.0.1:{port} ' in row:
                                        rows[index] = {
                                            'missing': '',
                                            'foreign': row.replace('pid=4321,', 'pid=54321,'),
                                            'hidden': row.split(' users:')[0],
                                            'remote-only': row.replace('127.0.0.1:', '192.0.2.1:'),
                                        }[failure]
                                result.stdout = '\n'.join(rows)
                            return result

                        status = self.status(True, 'manual' if mode == 'rule' else 'none',
                                             disk_mode=mode, api_mode=mode, owner_command=command)
                        self.assertEqual(status['phase'], 'partial')
                        self.assertFalse(status['running'])
                        self.assertTrue(any(port in issue for issue in status['issues']))

    def test_owner_probe_failures_are_partial_and_bounded(self):
        for binary, code, output in (('systemctl', 0, '0'), ('systemctl', 0, 'invalid'),
                                     ('systemctl', 1, ''), ('systemctl', 124, ''),
                                     ('ss', 127, ''), ('ss', 124, '')):
            with self.subTest(binary=binary, code=code, output=output):
                calls = []

                def command(args, timeout):
                    calls.append(args)
                    self.assertLessEqual(timeout, 1)
                    if args[0] == binary:
                        return subprocess.CompletedProcess(args, code, output, '')
                    return self.owner_command(args, timeout)

                status = self.status(True, 'manual', owner_command=command)
                self.assertEqual(status['phase'], 'partial')
                self.assertFalse(status['running'])
                self.assertTrue(status['issues'])
                self.assertLessEqual(len(calls), 2)

    def test_ipv4_wildcard_listeners_owned_by_core_are_ready(self):
        for address in ('0.0.0.0', '*'):
            with self.subTest(address=address):
                calls = []

                def command(args, timeout):
                    calls.append(args)
                    result = self.owner_command(args, timeout)
                    if args[0] == 'ss':
                        result.stdout = result.stdout.replace('127.0.0.1:', address + ':')
                    return result

                self.assertTrue(self.status(True, 'manual', owner_command=command)['running'])
                self.assertEqual(len(calls), 2)

    def test_conflicting_listener_is_not_hidden_by_owned_listener(self):
        def command(args, timeout):
            result = self.owner_command(args, timeout)
            if args[0] == 'ss':
                result.stdout += '\n' + result.stdout.splitlines()[-1].replace('pid=4321,', 'pid=99,')
            return result

        status = self.status(True, 'manual', owner_command=command)
        self.assertEqual(status['phase'], 'partial')
        self.assertTrue(any(runtime.MIXED_PORT in issue for issue in status['issues']))

    def test_direct_idle_core_is_normal_off(self):
        status = self.status(True, disk_mode='direct', api_mode='direct')
        self.assertEqual(status['phase'], 'off')
        self.assertFalse(status['running'])
        self.assertTrue(status['services']['mihomo'])
        self.assertEqual(status['issues'], [])

    def test_direct_mode_mismatch_is_partial(self):
        status = self.status(True, disk_mode='direct', api_mode='rule')
        self.assertEqual(status['phase'], 'partial')
        self.assertTrue(any('模式不一致' in issue for issue in status['issues']))

    def test_global_api_mode_is_partial_with_clear_issue(self):
        status = self.status(True, 'manual', disk_mode='rule', api_mode='global')
        self.assertEqual(status['phase'], 'partial')
        self.assertTrue(any('global' in issue for issue in status['issues']))

    def test_subscription_helpers_pass_url_via_stdin_never_argv(self):
        fake = subprocess.CompletedProcess([], 0, json.dumps({'ok': True, 'status': 'ok', 'summary': '订阅正常'}), '')
        with patch.object(runtime, 'command', return_value=fake) as run_cmd:
            data, _ = runtime.check_subscription('https://example.invalid/sub?token=SYNTHETIC')
        self.assertEqual(data['status'], 'ok')
        args = run_cmd.call_args.args[0]
        self.assertFalse(any('SYNTHETIC' in str(a) for a in args))
        self.assertIn('SYNTHETIC', run_cmd.call_args.kwargs['input_text'])

        with patch.object(runtime, 'command', return_value=fake) as run_cmd:
            runtime.replace_subscription('https://example.invalid/new?token=SYNTHETIC_NEW', allow_exhausted=True)
        args = run_cmd.call_args.args[0]
        self.assertFalse(any('SYNTHETIC_NEW' in str(a) for a in args))
        payload = json.loads(run_cmd.call_args.kwargs['input_text'])
        self.assertEqual(payload['sub_url'], 'https://example.invalid/new?token=SYNTHETIC_NEW')
        self.assertTrue(payload['allow_exhausted'])

    def test_direct_residuals_are_partial(self):
        cases = (
            {'controller': True},
            {'guard': True},
            {'mode': 'manual'},
            {'injected': 1},
        )
        for changes in cases:
            with self.subTest(changes=changes):
                status = self.status(True, disk_mode='direct', api_mode='direct', **changes)
                self.assertEqual(status['phase'], 'partial')

    def test_incomplete_rule_chain_is_not_running(self):
        for changes in ({'controller': False}, {'guard': False}):
            with self.subTest(changes=changes):
                status = self.status(True, 'manual', **changes)
                self.assertEqual(status['phase'], 'partial')
                self.assertFalse(status['running'])

    def test_repeated_status_refresh_never_probes_public_endpoints(self):
        with patch('websites.probe_services') as probe:
            self.status(True, disk_mode='direct', api_mode='direct')
            self.status(True, disk_mode='direct', api_mode='direct')
        probe.assert_not_called()

    def test_openai_check_returns_only_openai_result(self):
        openai = {'ok': True, 'detail': '公开端点可达'}
        with patch.object(runtime, 'check_websites', return_value={
                'openai': openai, 'github': {'ok': False, 'detail': '失败'}}):
            self.assertIs(runtime.check_openai(), openai)

    def test_running_requires_correct_proxy_and_api(self):
        self.assertTrue(self.status(True, 'manual')['running'])
        self.assertFalse(self.status(True, 'manual', port='1')['running'])
        self.assertFalse(self.status(True, 'manual', host='other')['running'])
        self.assertFalse(self.status(True, 'manual', group=False)['running'])

    def test_failed_node_read_is_reported_as_unavailable(self):
        status = self.status(True, 'manual', group=False)
        self.assertFalse(status['api_available'])
        self.assertTrue(any('节点读取失败' in issue for issue in status['issues']))

    def test_external_proxy_is_not_owned(self):
        status = self.status(False, 'manual', port='1')
        self.assertFalse(status['proxy_owned'])
        self.assertEqual(status['phase'], 'off')

    def test_dead_owned_proxy_is_partial(self):
        self.assertEqual(self.status(False, 'manual')['phase'], 'partial')

    def test_auxiliary_process_is_not_reported_as_stopped(self):
        with patch.object(runtime, 'refresh_config'), \
             patch.object(runtime, 'unit_active', side_effect=lambda unit: unit == runtime.UNITS['controller']), \
             patch.object(runtime, 'sys_proxy_mode', return_value='none'), \
             patch.object(runtime, 'mihomo_get', return_value=None), \
             patch.object(runtime, 'count_injected', return_value=0):
            self.assertEqual(runtime.query_status()['phase'], 'partial')

    def test_redacts_credentials(self):
        for value in ['Authorization: Bearer abc123', 'password="a b c"',
                      '{"token":"abc123"}', 'secret=abc123', 'https://example.org/sub?secret=abc123']:
            redacted = runtime.redact(value)
            self.assertNotIn('abc123', redacted)
            self.assertNotIn('a b c', redacted)

    def test_logs_bounded_filter_and_clear(self):
        store = runtime.LogStore(limit=3)
        store.add('操作', 'old')
        store.add('操作', 'first', 'ERROR')
        store.add('mihomo', 'SECOND')
        store.add('操作', 'third')
        self.assertEqual(len(store.snapshot()), 3)
        self.assertEqual(len(store.snapshot(level='ERROR')), 1)
        self.assertEqual(len(store.snapshot(source='操作')), 2)
        self.assertEqual(len(store.snapshot(query='second')), 1)
        store.clear()
        self.assertEqual(store.snapshot(), [])

    def test_journal_source_priority_and_cursor(self):
        store = runtime.LogStore()
        reader = runtime.LogFollower(store)
        reader._record(json.dumps({'__CURSOR': 'cursor', '_SYSTEMD_USER_UNIT': runtime.UNITS['controller'],
            'PRIORITY': '3', 'MESSAGE': 'token=abc123', '__REALTIME_TIMESTAMP': '1000000'}))
        entry = store.snapshot()[0]
        self.assertEqual((entry.source, entry.level), ('controller', 'ERROR'))
        self.assertNotIn('abc123', entry.message)
        self.assertEqual(reader.cursor, 'cursor')

    def test_guard_rotation_and_partial_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'guard.log'
            store = runtime.LogStore()
            reader = runtime.LogFollower(store)
            with patch.dict(runtime.ENV, {'GUARD_LOG': str(path)}):
                path.write_text('one\npartial')
                reader._guard_file()
                self.assertEqual([e.message for e in store.snapshot()], ['one'])
                with path.open('a') as stream:
                    stream.write(' end\n')
                reader._guard_file()
                self.assertEqual(store.snapshot()[-1].message, 'partial end')
                path.rename(Path(tmp) / 'old')
                path.write_text('rotated\n')
                reader._guard_file()
                self.assertEqual(store.snapshot()[-1].message, 'rotated')

    def test_component_level_overrides_stdout_priority(self):
        store = runtime.LogStore()
        reader = runtime.LogFollower(store)
        for message in ['{"level":"error","event":"failed"}', 'level=warning msg=failed']:
            reader._record(json.dumps({'PRIORITY': '6', 'MESSAGE': message}))
        self.assertEqual([entry.level for entry in store.snapshot()], ['ERROR', 'WARN'])

    def test_log_reader_stops_and_reaps_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / 'journalctl'
            script.write_text('#!/usr/bin/python3\nimport time\nprint(\'{"MESSAGE":"ready"}\', flush=True)\ntime.sleep(60)\n')
            script.chmod(0o755)
            reader = runtime.LogFollower(runtime.LogStore())
            with patch.dict(os.environ, {'PATH': tmp}):
                reader.start()
                deadline = time.monotonic() + 3
                while not reader.store.snapshot() and time.monotonic() < deadline:
                    time.sleep(.02)
                process = reader.process
                self.assertIsNotNone(process)
                reader.stop()
                self.assertFalse(reader.thread.is_alive())
                self.assertIsNotNone(process.poll())
                self.assertIsNone(reader.process)

    def test_tray_menu_shapes_and_disabled_actions(self):
        actions = []
        tray = Tray(actions.append, lambda _: None)
        GLib.Variant('(u(ia{sv}av))', (0, tray._layout(0, -1, [])))
        self.assertTrue(Gio.DBusNodeInfo.new_for_xml(ITEM_XML).interfaces)
        self.assertTrue(Gio.DBusNodeInfo.new_for_xml(MENU_XML).interfaces)
        tray._event(3, 'clicked')
        self.assertEqual(actions, ['toggle'])
        tray.update('busy', '正在停止')
        tray._event(3, 'clicked')
        tray._event(5, 'clicked')
        self.assertEqual(actions, ['toggle'])

    def test_tray_icons_are_argb_pixmaps(self):
        tray = Tray(lambda _: None, lambda _: None)
        for phase in ('on', 'off', 'partial', 'busy'):
            tray.phase = phase
            width, height, pixels = tray._pixmap()[0]
            self.assertEqual(len(pixels), width * height * 4)


if __name__ == '__main__':
    unittest.main()
