"""会话级代理环境注入回归：归属判定、基线持久化、启停清理；只操作临时目录与 mock。"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import system_proxy

PROXY = 'http://127.0.0.1:17890'


class FakeRun:
    def __init__(self, session_lines=()):
        self.calls = []
        self.session_lines = list(session_lines)

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        if cmd[:3] == ['systemctl', '--user', 'show-environment']:
            return subprocess.CompletedProcess(cmd, 0, '\n'.join(self.session_lines) + '\n', '')
        return subprocess.CompletedProcess(cmd, 0, '', '')

    def has(self, *prefix):
        return any(c[:len(prefix)] == list(prefix) for c in self.calls)


class SessionEnvTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.home = root / 'home'
        self.install = root / 'install'
        self.install.mkdir(parents=True)
        (self.home / '.config').mkdir(parents=True)
        self.env = {'INSTALL_HOME': str(self.install), 'MIXED_PORT': '17890'}
        self.fake = FakeRun()
        self._patches = [
            patch.object(system_proxy.Path, 'home', classmethod(lambda cls: self.home)),
            patch.object(system_proxy.shutil, 'which', return_value='/usr/bin/systemctl'),
            patch.object(system_proxy.subprocess, 'run', self.fake),
            patch.dict(os.environ, {'no_proxy': 'corp.example.com', 'NO_PROXY': ''}, clear=False),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._tmp.cleanup)

    def conf(self):
        return self.home / '.config' / 'environment.d' / system_proxy.SESSION_ENV_CONF_NAME

    def test_start_writes_conf_and_session_env(self):
        system_proxy.session_env_start(self.env)
        text = self.conf().read_text()
        for key in system_proxy.SESSION_ENV_KEYS:
            self.assertIn(f'{key}=', text)
        self.assertIn(f'HTTPS_PROXY={PROXY}', text)
        self.assertIn('no_proxy=localhost,127.0.0.1,corp.example.com', text)
        self.assertTrue(self.fake.has('systemctl', '--user', 'set-environment'))
        saved = json.loads((self.install / 'session-env-no-proxy.json').read_text())
        self.assertEqual(saved['no_proxy'], 'localhost,127.0.0.1,corp.example.com')

    def test_start_reuses_saved_baseline(self):
        system_proxy.session_env_start(self.env)
        with patch.dict(os.environ, {'no_proxy': 'other.example.com', 'NO_PROXY': 'other.example.com'}):
            system_proxy.session_env_start(self.env)
        self.assertIn('no_proxy=localhost,127.0.0.1,corp.example.com', self.conf().read_text())
        self.assertNotIn('other.example.com', self.conf().read_text())

    def test_stop_removes_owned_conf_and_unsets(self):
        system_proxy.session_env_start(self.env)
        self.fake.calls.clear()
        system_proxy.session_env_stop(self.env)
        self.assertFalse(self.conf().exists())
        self.assertTrue(self.fake.has('systemctl', '--user', 'unset-environment'))

    def test_stop_keeps_foreign_session_env(self):
        self.fake.session_lines = ['HTTPS_PROXY=http://127.0.0.1:9999']
        system_proxy.session_env_stop(self.env)
        self.assertFalse(self.fake.has('systemctl', '--user', 'unset-environment'))

    def test_stop_cleans_leftover_session_env_without_conf(self):
        self.fake.session_lines = [f'HTTPS_PROXY={PROXY}']
        system_proxy.session_env_stop(self.env)
        self.assertTrue(self.fake.has('systemctl', '--user', 'unset-environment'))

    def test_start_noop_without_systemd_user_session(self):
        with patch.object(system_proxy.shutil, 'which', return_value=None):
            system_proxy.session_env_start(self.env)
        self.assertFalse(self.conf().exists())
        self.assertFalse(self.fake.has('systemctl', '--user', 'set-environment'))


if __name__ == '__main__':
    unittest.main()
