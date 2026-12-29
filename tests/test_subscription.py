"""订阅校验、配额/到期解析、缓存与原子替换/回滚回归测试（仅本地临时服务器与隔离状态）。"""

import fcntl
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import kit_state
import subscription


SAMPLE_YAML = yaml.safe_dump({
    'proxies': [
        {'name': '日本JP-01', 'type': 'ss', 'server': '192.0.2.1', 'port': 443,
         'cipher': 'aes-128-gcm', 'password': 'SYNTHETIC_PASSWORD_1'},
        {'name': '新加坡SG-01', 'type': 'ss', 'server': '192.0.2.2', 'port': 443,
         'cipher': 'aes-128-gcm', 'password': 'SYNTHETIC_PASSWORD_2'},
    ],
}, allow_unicode=True, sort_keys=False)

NEW_YAML = yaml.safe_dump({
    'proxies': [
        {'name': '美国US-NEW', 'type': 'ss', 'server': '192.0.2.9', 'port': 443,
         'cipher': 'aes-128-gcm', 'password': 'SYNTHETIC_PASSWORD_NEW'},
    ],
}, allow_unicode=True, sort_keys=False)


class SubscriptionTests(unittest.TestCase):
    def test_parse_userinfo_variants(self):
        parsed = subscription.parse_userinfo(
            'upload=1073741824; download=2147483648; total=10737418240; expire=1800000000'
        )
        self.assertEqual(parsed, {
            'upload': 1073741824, 'download': 2147483648,
            'total': 10737418240, 'expire': 1800000000,
        })
        # 毫秒时间戳归一化、total=0/expire=0、科学计数法与大小写兼容。
        ms = subscription.parse_userinfo('Upload=1e6; Download=2e6; Total=0; Expire=1800000000000;')
        self.assertEqual(ms['upload'], 1000000)
        self.assertEqual(ms['download'], 2000000)
        self.assertEqual(ms['total'], 0)
        self.assertEqual(ms['expire'], 1800000000)
        zero_exp = subscription.parse_userinfo('upload=10; download=20; total=100; expire=0')
        self.assertIsNone(zero_exp['expire'])
        self.assertIsNone(subscription.parse_userinfo(''))
        self.assertIsNone(subscription.parse_userinfo('invalid'))

    def test_detect_node_hints_and_no_false_positives(self):
        now = 1798446700  # 2026-12-28
        normal = subscription.detect_node_hints(['日本JP-HY2', '新加坡SG-01', '美国US-01'], now=now)
        self.assertFalse(normal['exhausted'])
        self.assertFalse(normal['expired'])
        self.assertEqual(normal['traffic_text'], '')

        zero = subscription.detect_node_hints(['剩余流量：0.00 GB', '日本JP-HY2'], now=now)
        self.assertTrue(zero['exhausted'])

        expired = subscription.detect_node_hints(['过期时间：2026-01-01', '日本JP-HY2'], now=now)
        self.assertTrue(expired['expired'])
        self.assertEqual(expired['expire_date'], '2026-01-01')

        positive = subscription.detect_node_hints(['剩余流量：45.2 GB', '日本JP-HY2'], now=now)
        self.assertFalse(positive['exhausted'])
        self.assertEqual(positive['traffic_text'], '剩余流量 45.2 GB')

        # 真实机场常见信息节点：“套餐到期：长期有效”“到期时间：2027-06-01”不得误判为已到期。
        permanent = subscription.detect_node_hints(['剩余流量：209.88 GB', '套餐到期：长期有效'], now=now)
        self.assertFalse(permanent['exhausted'])
        self.assertFalse(permanent['expired'])
        self.assertEqual(permanent['expire_label'], '长期有效')

        future_date = subscription.detect_node_hints(['套餐到期：2027-06-01', '日本JP-HY2'], now=now)
        self.assertFalse(future_date['expired'])
        self.assertEqual(future_date['expire_date'], '2027-06-01')

        explicit_expired = subscription.detect_node_hints(['套餐已到期', '日本JP-HY2'], now=now)
        self.assertTrue(explicit_expired['expired'])

    def test_evaluate_subscription_statuses(self):
        now = 1800000000
        gb = 1024 ** 3

        ok_rep, proxies, names = subscription.evaluate_subscription(
            SAMPLE_YAML,
            userinfo={'upload': 2 * gb, 'download': 8 * gb, 'total': 100 * gb, 'expire': now + 30 * 86400},
            now=now,
        )
        self.assertEqual(ok_rep['status'], 'ok')
        self.assertEqual(len(proxies), 2)
        self.assertEqual(len(names), 2)
        self.assertAlmostEqual(ok_rep['usage_ratio'], 0.1)
        self.assertEqual(ok_rep['remaining_bytes'], 90 * gb)

        low_rep, _, _ = subscription.evaluate_subscription(
            SAMPLE_YAML,
            userinfo={'upload': 0, 'download': int(99.5 * gb), 'total': 100 * gb, 'expire': now + 30 * 86400},
            now=now,
        )
        self.assertEqual(low_rep['status'], 'low')

        exhausted_rep, _, _ = subscription.evaluate_subscription(
            SAMPLE_YAML,
            userinfo={'upload': 40 * gb, 'download': 60 * gb, 'total': 100 * gb, 'expire': now + 30 * 86400},
            now=now,
        )
        self.assertEqual(exhausted_rep['status'], 'exhausted')
        self.assertIn('流量已用尽', exhausted_rep['summary'])

        expired_rep, _, _ = subscription.evaluate_subscription(
            SAMPLE_YAML,
            userinfo={'upload': 0, 'download': gb, 'total': 100 * gb, 'expire': now - 3600},
            now=now,
        )
        self.assertEqual(expired_rep['status'], 'expired')
        self.assertIn('已到期', expired_rep['summary'])

        no_header_rep, _, _ = subscription.evaluate_subscription(SAMPLE_YAML, userinfo=None, now=now)
        self.assertEqual(no_header_rep['status'], 'ok')
        self.assertIn('未返回流量额度', no_header_rep['summary'])

        # 响应头明确有余量时不被旧占位节点名误判；缺少响应头时由信息节点识别用尽。
        hint_yaml = yaml.safe_dump({
            'proxies': [
                {'name': '剩余流量：0 GB', 'type': 'ss', 'server': '192.0.2.1', 'port': 443,
                 'cipher': 'aes-128-gcm', 'password': 'a'},
            ],
        }, allow_unicode=True)
        hint_exhausted, _, _ = subscription.evaluate_subscription(hint_yaml, userinfo=None, now=now)
        self.assertEqual(hint_exhausted['status'], 'exhausted')
        header_wins, _, _ = subscription.evaluate_subscription(
            hint_yaml,
            userinfo={'upload': 0, 'download': gb, 'total': 100 * gb, 'expire': now + 30 * 86400},
            now=now,
        )
        self.assertEqual(header_wins['status'], 'ok')

    def test_info_nodes_excluded_from_candidates_while_keeping_hints(self):
        now = 1800000000
        mixed_yaml = yaml.safe_dump({
            'proxies': [
                {'name': '剩余流量：207 GB', 'type': 'vmess', 'server': '192.0.2.1', 'port': 443},
                {'name': '套餐到期：长期有效', 'type': 'vmess', 'server': '192.0.2.2', 'port': 443},
                {'name': '过滤掉14条线路', 'type': 'vmess', 'server': '192.0.2.3', 'port': 443},
                {'name': '日本JP-HY2', 'type': 'hysteria2', 'server': '192.0.2.4', 'port': 443, 'password': 'x'},
                {'name': '新加坡SG-A', 'type': 'anytls', 'server': '192.0.2.5', 'port': 443, 'password': 'y'},
            ],
        }, allow_unicode=True)
        report, proxies, openai_names = subscription.evaluate_subscription(mixed_yaml, userinfo=None, now=now)
        self.assertEqual(len(proxies), 5)
        self.assertEqual(openai_names, ['日本JP-HY2', '新加坡SG-A'])
        self.assertEqual(report['candidate_count'], 2)
        self.assertEqual(report['node_count'], 5)
        self.assertEqual(report['hints']['traffic_text'], '剩余流量 207 GB')
        self.assertEqual(report['hints']['expire_label'], '长期有效')

    def test_fetch_auto_upgrades_legacy_flag_clash_and_falls_back_safely(self):
        self.assertRegex(subscription.USER_AGENT, r'^clash\.meta/\d+\.\d+')
        legacy_yaml = yaml.safe_dump({
            'proxies': [
                {'name': '剩余流量：207 GB', 'type': 'vmess', 'server': '192.0.2.1', 'port': 443},
                {'name': '过滤掉14条线路', 'type': 'vmess', 'server': '192.0.2.2', 'port': 443},
                {'name': '印度-优化', 'type': 'vmess', 'server': '192.0.2.3', 'port': 443},
            ],
        }, allow_unicode=True)
        full_yaml = yaml.safe_dump({
            'proxies': [
                {'name': '剩余流量：207 GB', 'type': 'vmess', 'server': '192.0.2.1', 'port': 443},
                {'name': '日本JP-HY2', 'type': 'hysteria2', 'server': '192.0.2.4', 'port': 443, 'password': 'x'},
                {'name': '新加坡SG-HY2', 'type': 'hysteria2', 'server': '192.0.2.5', 'port': 443, 'password': 'y'},
                {'name': '印度-优化', 'type': 'vmess', 'server': '192.0.2.3', 'port': 443},
            ],
        }, allow_unicode=True)
        seen_paths = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen_paths.append(self.path)
                if self.path.startswith('/upgrade'):
                    body = legacy_yaml if 'flag=clash' in self.path else full_yaml
                    self.send_response(200)
                    self.send_header('Subscription-Userinfo', 'upload=1; download=2; total=1000')
                    self.end_headers()
                    self.wfile.write(body.encode('utf-8'))
                elif self.path.startswith('/base64_without_flag'):
                    body = legacy_yaml if 'flag=clash' in self.path else 'dm1lc3M6Ly9ub3QteWFtbA=='
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body.encode('utf-8'))
                elif self.path.startswith('/err_without_flag'):
                    if 'flag=clash' in self.path:
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(legacy_yaml.encode('utf-8'))
                    else:
                        self.send_response(400)
                        self.end_headers()
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, timeout=5)
        self.addCleanup(server.shutdown)
        base = f'http://127.0.0.1:{server.server_port}'

        upgraded = subscription.fetch_subscription_data(
            f'{base}/upgrade?token=SYNTHETIC&flag=clash', require_http=True,
        )
        self.assertIn('日本JP-HY2', upgraded['text'])
        self.assertIn('/upgrade?token=SYNTHETIC', seen_paths)

        fallback_b64 = subscription.fetch_subscription_data(
            f'{base}/base64_without_flag?token=SYNTHETIC&flag=clash', require_http=True,
        )
        self.assertIn('印度-优化', fallback_b64['text'])

        fallback_err = subscription.fetch_subscription_data(
            f'{base}/err_without_flag?token=SYNTHETIC&flag=clash', require_http=True,
        )
        self.assertIn('印度-优化', fallback_err['text'])

    def test_fetch_bypasses_dead_proxy_reads_header_gzip_and_redacts_errors(self):
        seen_headers = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen_headers.append(self.headers.get('User-Agent'))
                if self.path.startswith('/ok'):
                    body = gzip.compress(SAMPLE_YAML.encode('utf-8'))
                    self.send_response(200)
                    self.send_header('Content-Encoding', 'gzip')
                    self.send_header('Subscription-Userinfo', 'upload=100; download=900; total=1000; expire=1900000000')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.startswith('/forbidden'):
                    self.send_response(403)
                    self.end_headers()
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, timeout=5)
        self.addCleanup(server.shutdown)

        # 即使环境变量指向失效代理端口，订阅校验也直连拉取，不被死代理锁死。
        with patch.dict(os.environ, {'http_proxy': 'http://127.0.0.1:1', 'https_proxy': 'http://127.0.0.1:1'}):
            fetched = subscription.fetch_subscription_data(
                f'http://127.0.0.1:{server.server_port}/ok?token=SYNTHETIC_SECRET_TOKEN',
                require_http=True,
            )
            self.assertEqual(fetched['http_status'], 200)
            self.assertEqual(fetched['userinfo']['total'], 1000)
            self.assertIn('日本JP-01', fetched['text'])
            self.assertEqual(seen_headers[-1], subscription.USER_AGENT)

            with self.assertRaises(subscription.SubscriptionError) as err:
                subscription.fetch_subscription_data(
                    f'http://127.0.0.1:{server.server_port}/forbidden?token=SYNTHETIC_SECRET_TOKEN',
                    require_http=True,
                )
            self.assertEqual(err.exception.http_status, 403)
            self.assertNotIn('SYNTHETIC_SECRET_TOKEN', err.exception.message)
            self.assertNotIn('127.0.0.1', err.exception.message)

    def test_status_cache_is_private_and_recomputes_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {'INSTALL_HOME': tmp}
            report, _, _ = subscription.evaluate_subscription(
                SAMPLE_YAML,
                userinfo={'upload': 0, 'download': 100, 'total': 10000, 'expire': 1800000000},
                now=1799000000,
            )
            path = subscription.save_status(env, report)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertNotIn('SYNTHETIC_PASSWORD', path.read_text())
            self.assertEqual(subscription.load_status(env, now=1799000000)['status'], 'ok')
            self.assertEqual(subscription.load_status(env, now=1800000100)['status'], 'expired')

    def _fixture(self, tmp, sub_url, mode='rule'):
        root = Path(tmp)
        conf = root / 'conf'
        data = root / 'data'
        conf.mkdir()
        data.mkdir()
        config = conf / 'config.yaml'
        config.write_text(yaml.safe_dump({
            'mode': mode,
            'mixed-port': 17890,
            'external-controller': '127.0.0.1:19090',
            'secret': 'a' * 64,
            'dns': {'enable': mode == 'rule'},
            'proxies': [{'name': '旧节点', 'type': 'ss', 'server': '192.0.2.1', 'port': 443,
                         'cipher': 'aes-128-gcm', 'password': 'old'}],
            'proxy-groups': [{'name': 'OpenAI 自动选择', 'type': 'select', 'proxies': ['旧节点']}],
            'rules': ['DOMAIN-SUFFIX,openai.com,OpenAI 自动选择', 'MATCH,DIRECT'],
        }, allow_unicode=True))
        (conf / 'probe-map.json').write_text(json.dumps({'generation': '0' * 64, 'bindings': {'旧节点': 17900}}))
        (data / 'website-routing.json').write_text(json.dumps({
            'schema': 1, 'enabled': ['github'], 'domains': ['extra.example'], 'direct_domains': ['corp.example'],
        }))
        env = {
            'STATE_VERSION': '2',
            'INSTALL_HOME': str(data),
            'MIHOMO_CONF_DIR': str(conf),
            'MIHOMO_BIN': '/usr/bin/true',
            'MIHOMO_SECRET': 'a' * 64,
            'MIXED_PORT': '17890',
            'API_PORT': '19090',
            'DNS_PORT': '1153',
            'PROBE_PORT_BASE': '17900',
            'OPENAI_GROUP': 'OpenAI 自动选择',
            'MAX_NODES': '60',
            'SUB_URL': sub_url,
            'SHADOW': '0',
            'UNIT_MIHOMO': 'mihomo-kit.service',
            'UNIT_CONTROLLER': 'opk-route.service',
            'UNIT_GUARD_SERVICE': 'proxy-guard-kit.service',
            'UNIT_GUARD_TIMER': 'proxy-guard-kit.timer',
        }
        state = data / 'kit.env'
        kit_state.private_write(state, ''.join(f'{k}={kit_state.quote(v)}\n' for k, v in env.items()))
        return env, state, config

    def test_replace_stopped_preserves_direct_mode_websites_and_guards_exhausted(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == '/healthy':
                    self.send_response(200)
                    self.send_header('Subscription-Userinfo', 'upload=0; download=100; total=10737418240; expire=2500000000')
                    self.end_headers()
                    self.wfile.write(NEW_YAML.encode('utf-8'))
                elif self.path == '/exhausted':
                    self.send_response(200)
                    self.send_header('Subscription-Userinfo', 'upload=500; download=500; total=1000; expire=2500000000')
                    self.end_headers()
                    self.wfile.write(NEW_YAML.encode('utf-8'))
                elif self.path == '/bad':
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'not a clash yaml')
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, timeout=5)
        self.addCleanup(server.shutdown)
        base = f'http://127.0.0.1:{server.server_port}'

        with tempfile.TemporaryDirectory() as tmp:
            env, state, config = self._fixture(tmp, base + '/old', mode='direct')
            before_config = config.read_bytes()
            before_state = state.read_bytes()

            # 无效新订阅不得改动现有配置或 kit.env。
            with self.assertRaises(subscription.SubscriptionError):
                subscription.apply_subscription(env, state, sub_url=base + '/bad', require_http=True)
            self.assertEqual(config.read_bytes(), before_config)
            self.assertEqual(state.read_bytes(), before_state)

            # 流量已用尽的新订阅默认返回 needs_confirm 且不修改磁盘。
            confirm = subscription.apply_subscription(env, state, sub_url=base + '/exhausted', require_http=True)
            self.assertFalse(confirm['applied'])
            self.assertTrue(confirm['needs_confirm'])
            self.assertEqual(confirm['status'], 'exhausted')
            self.assertEqual(config.read_bytes(), before_config)
            self.assertEqual(state.read_bytes(), before_state)

            # 健康订阅在停机状态下替换：保留 direct 模式与网站设置，不启动核心。
            with patch.object(subscription.websites, 'active', return_value=False), \
                 patch.object(subscription.subprocess, 'run',
                              return_value=subprocess.CompletedProcess([], 0, '', '')) as run_mock:
                applied = subscription.apply_subscription(env, state, sub_url=base + '/healthy', require_http=True)
            self.assertTrue(applied['applied'])
            self.assertFalse(applied['restarted'])
            self.assertEqual(kit_state.load(state)['SUB_URL'], base + '/healthy')
            self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o600)
            saved = yaml.safe_load(config.read_text())
            self.assertEqual(saved['mode'], 'direct')
            self.assertFalse(saved['dns']['enable'])
            self.assertEqual([p['name'] for p in saved['proxies']], ['美国US-NEW'])
            self.assertIn('DOMAIN-SUFFIX,github.com,OpenAI 自动选择', saved['rules'])
            self.assertIn('DOMAIN-SUFFIX,extra.example,OpenAI 自动选择', saved['rules'])
            self.assertIn('DOMAIN-SUFFIX,corp.example,DIRECT', saved['rules'])
            self.assertFalse(any(call.args[0][0] == 'systemctl' for call in run_mock.call_args_list))
            cached = subscription.load_status(env)
            self.assertEqual(cached['status'], 'ok')
            self.assertEqual(cached['candidate_count'], 1)

    def test_replace_live_restart_and_rollback_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_sub = Path(tmp) / 'old.yaml'
            new_sub = Path(tmp) / 'new.yaml'
            old_sub.write_text(SAMPLE_YAML)
            new_sub.write_text(NEW_YAML)
            env, state, config = self._fixture(tmp, str(old_sub), mode='global')
            mapping = config.parent / 'probe-map.json'
            before = (config.read_bytes(), mapping.read_bytes(), state.read_bytes())

            # 重启失败时完整回滚 config.yaml、probe-map.json 和 kit.env。
            calls = []

            def fail_restart(args, **kwargs):
                calls.append(args)
                if args[:3] == ['systemctl', '--user', 'restart']:
                    return subprocess.CompletedProcess(args, 1, '', 'failed')
                return subprocess.CompletedProcess(args, 0, '', '')

            with patch.object(subscription.websites, 'active', return_value=True), \
                 patch.object(subscription.websites, 'assert_owner'), \
                 patch.object(subscription.subprocess, 'run', side_effect=fail_restart):
                with self.assertRaisesRegex(RuntimeError, '已恢复原配置'):
                    subscription.apply_subscription(env, state, sub_url=str(new_sub))
            self.assertEqual((config.read_bytes(), mapping.read_bytes(), state.read_bytes()), before)

            # 正常在线替换：恢复 global 为 rule，重启核心与路由控制器。
            calls.clear()

            def ok_run(args, **kwargs):
                calls.append(args)
                return subprocess.CompletedProcess(args, 0, '', '')

            with patch.object(subscription.websites, 'active', return_value=True), \
                 patch.object(subscription.websites, 'assert_owner'), \
                 patch.object(subscription, '_wait_core_ready', return_value=True), \
                 patch.object(subscription.subprocess, 'run', side_effect=ok_run):
                result = subscription.apply_subscription(env, state, sub_url=str(new_sub))
            self.assertTrue(result['applied'])
            self.assertTrue(result['restarted'])
            self.assertEqual(yaml.safe_load(config.read_text())['mode'], 'rule')
            self.assertEqual(kit_state.load(state)['SUB_URL'], str(new_sub))
            self.assertIn(['systemctl', '--user', 'restart', 'mihomo-kit.service'], calls)
            self.assertIn(['systemctl', '--user', 'restart', 'opk-route.service'], calls)

    def test_cli_stdin_check_replace_and_lock(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                if 'empty' in self.path:
                    self.send_header('Subscription-Userinfo', 'upload=500; download=500; total=1000')
                else:
                    self.send_header('Subscription-Userinfo', 'upload=0; download=100; total=10737418240')
                self.end_headers()
                self.wfile.write(NEW_YAML.encode('utf-8'))

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, timeout=5)
        self.addCleanup(server.shutdown)
        base = f'http://127.0.0.1:{server.server_port}'

        with tempfile.TemporaryDirectory() as tmp:
            env, state, _ = self._fixture(tmp, base + '/ok?token=ORIG_SECRET')
            # check 候选已用尽链接 -> exit 2，且不覆盖当前 subscription-status.json，不泄露 token。
            cand_url = base + '/empty?token=CANDIDATE_SECRET'
            checked = subprocess.run(
                [sys.executable, str(ROOT / 'scripts/subscription.py'), '--state', str(state),
                 'check', '--stdin', '--require-http', '--format', 'json'],
                input=json.dumps({'sub_url': cand_url}), capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(checked.returncode, 2, checked.stderr)
            self.assertNotIn('CANDIDATE_SECRET', checked.stdout + checked.stderr)
            self.assertFalse(subscription.status_path(env).exists())

            # replace 候选已用尽链接 -> exit 3 (needs_confirm)。
            need_confirm = subprocess.run(
                [sys.executable, str(ROOT / 'scripts/subscription.py'), '--state', str(state),
                 'replace', '--stdin', '--require-http', '--format', 'json'],
                input=json.dumps({'sub_url': cand_url}), capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(need_confirm.returncode, 3, need_confirm.stderr)
            self.assertTrue(json.loads(need_confirm.stdout)['needs_confirm'])
            self.assertEqual(kit_state.load(state)['SUB_URL'], base + '/ok?token=ORIG_SECRET')

            # 并发锁生效。
            with open(str(state) + '.lock', 'a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                locked = subprocess.run(
                    [sys.executable, str(ROOT / 'scripts/subscription.py'), '--state', str(state),
                     'replace', '--stdin', '--require-http', '--format', 'json'],
                    input=json.dumps({'sub_url': base + '/ok'}), capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(locked.returncode, 1)
                self.assertIn('另一个', locked.stderr)


if __name__ == '__main__':
    unittest.main()
