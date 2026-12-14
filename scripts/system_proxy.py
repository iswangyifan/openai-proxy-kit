"""GNOME 代理的保存与逐协议恢复；不强制抢回其他应用的代理。"""
import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from kit_state import load, private_write

PROTOCOLS = ('http', 'https', 'ftp', 'socks')
SESSION_ENV_KEYS = ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy', 'NO_PROXY', 'no_proxy')
SESSION_ENV_CONF_NAME = '90-openai-proxy-kit.conf'


def settings(action, schema, key, value=None):
    command = ['gsettings', action, 'org.gnome.system.proxy' + ('.' + schema if schema else ''), key]
    if value is not None:
        command.append(value)
    return subprocess.run(command, capture_output=True, text=True, check=True, timeout=10).stdout.strip()


def current():
    return {'mode': settings('get', '', 'mode'),
            **{p: {'host': settings('get', p, 'host'), 'port': settings('get', p, 'port')}
               for p in PROTOCOLS}}


def owned(target, port):
    return target['host'].strip("'") == '127.0.0.1' and target['port'] == str(port)


def snapshot_path(env):
    return Path(env['INSTALL_HOME']) / 'system-proxy-before.json'


def session_env_conf_path():
    return Path.home() / '.config' / 'environment.d' / SESSION_ENV_CONF_NAME


def session_env_available():
    if not shutil.which('systemctl'):
        return False
    return subprocess.run(['systemctl', '--user', 'show-environment'],
                          capture_output=True, timeout=5).returncode == 0


def session_env_baseline(env):
    """no_proxy 基线：优先沿用首次开启时保存的值，保证 GUI/终端不同入口注入一致。"""
    path = Path(env['INSTALL_HOME']) / 'session-env-no-proxy.json'
    if path.is_file():
        try:
            saved = json.loads(path.read_text()).get('no_proxy')
            if saved:
                return saved
        except (OSError, ValueError):
            pass
    merged = ['localhost', '127.0.0.1']
    for item in (os.environ.get('no_proxy', '') + ',' + os.environ.get('NO_PROXY', '')).split(','):
        item = item.strip()
        if item and item not in merged:
            merged.append(item)
    return ','.join(merged)


def session_env_start(env):
    """把代理写入用户会话环境（systemd 用户管理器 + environment.d 持久化）。

    GNOME 系统代理只覆盖读它的应用；Go/Electron 等后端只认环境变量。
    会话级注入覆盖 dock/菜单/systemd scope/应用自重启等所有启动路径，
    与 inject_desktop 的启动器注入互为冗余。无 systemd 用户会话时静默跳过。
    """
    if not session_env_available():
        return
    proxy = f'http://127.0.0.1:{env["MIXED_PORT"]}'
    no_proxy = session_env_baseline(env)
    private_write(Path(env['INSTALL_HOME']) / 'session-env-no-proxy.json',
                  json.dumps({'no_proxy': no_proxy}))
    values = {'HTTP_PROXY': proxy, 'HTTPS_PROXY': proxy,
              'http_proxy': proxy, 'https_proxy': proxy,
              'NO_PROXY': no_proxy, 'no_proxy': no_proxy}
    conf = session_env_conf_path()
    conf.parent.mkdir(parents=True, exist_ok=True)
    private_write(conf, ''.join(f'{k}={v}\n' for k, v in values.items()))
    subprocess.run(['systemctl', '--user', 'set-environment',
                    *[f'{k}={v}' for k, v in values.items()]],
                   capture_output=True, timeout=10, check=True)


def session_env_stop(env):
    """仅清理归属本工具的会话代理变量；他人手动设置的同名校验值不动。"""
    conf = session_env_conf_path()
    owned = conf.exists()
    if not owned and session_env_available():
        proxy = f'http://127.0.0.1:{env["MIXED_PORT"]}'
        out = subprocess.run(['systemctl', '--user', 'show-environment'],
                             capture_output=True, text=True, timeout=5).stdout
        owned = f'HTTPS_PROXY={proxy}' in out.splitlines()
    if not owned:
        return
    conf.unlink(missing_ok=True)
    if session_env_available():
        subprocess.run(['systemctl', '--user', 'unset-environment', *SESSION_ENV_KEYS],
                       capture_output=True, timeout=10)


def start(env):
    path = snapshot_path(env)
    record = json.loads(path.read_text()) if path.exists() else {'before': current()}
    if 'before' not in record:
        record = {'before': record}
    record['phase'] = 'starting'
    private_write(path, json.dumps(record))
    try:
        for protocol in ('http', 'https'):
            settings('set', protocol, 'host', '127.0.0.1')
            settings('set', protocol, 'port', env['MIXED_PORT'])
        settings('set', '', 'mode', 'manual')
        record['phase'] = 'active'
        private_write(path, json.dumps(record))
        private_write(Path(env['INSTALL_HOME']) / 'proxy-enabled', 'enabled\n')
        session_env_start(env)
    except (OSError, ValueError, subprocess.SubprocessError):
        stop(env)
        raise


def core_owns_port(env):
    if not env.get('UNIT_MIHOMO'):
        return False
    result = subprocess.run(['systemctl', '--user', 'show', env['UNIT_MIHOMO'], '-p', 'MainPID', '--value'],
                            capture_output=True, text=True, timeout=5)
    pid = result.stdout.strip()
    listeners = subprocess.run(['ss', '-tlnpH', 'sport = :' + env['MIXED_PORT']],
                               capture_output=True, text=True, timeout=5).stdout
    return pid.isdigit() and int(pid) > 0 and f'pid={pid},' in listeners


def stop(env, clear_intent=True):
    session_env_stop(env)
    had_intent = (Path(env['INSTALL_HOME']) / 'proxy-enabled').exists()
    if clear_intent:
        (Path(env['INSTALL_HOME']) / 'proxy-enabled').unlink(missing_ok=True)
    path = snapshot_path(env)
    if env.get('STATE_VERSION') == '2' and not path.exists() and not had_intent and not core_owns_port(env):
        return  # 已关闭，无快照/意图且端口不属于本核心；保留同端口的其他代理。
    now = current()
    record = json.loads(path.read_text()) if path.exists() else {}
    before = record.get('before', record) or None
    if record.get('phase') == 'starting':
        # 写入意图先持久化：即使写 host 后在 port 处失败，也能逐字段恢复。
        for protocol in ('http', 'https'):
            for key, expected in (('host', "'127.0.0.1'"), ('port', env['MIXED_PORT'])):
                if now[protocol][key] == expected and before[protocol][key] != expected:
                    settings('set', protocol, key, before[protocol][key])
        if now['mode'] == "'manual'" and before['mode'] != now['mode']:
            settings('set', '', 'mode', before['mode'])
        path.unlink(missing_ok=True)
        return
    restore = record.get('restore')
    if restore is None:
        affected = [p for p in PROTOCOLS if owned(now[p], env['MIXED_PORT'])]
        restore = {}
        for protocol in affected:
            old = before[protocol] if before else {'host': "''", 'port': '0'}
            restore[protocol] = {'host': "''", 'port': '0'} if owned(old, env['MIXED_PORT']) else old
        if not restore:
            path.unlink(missing_ok=True)
            return
        # 在恢复任一字段前记录目标；恢复中断后可继续，不会因半写而丢失归属。
        record = {'before': before, 'restore': restore, 'phase': 'restoring'}
        private_write(path, json.dumps(record))
    for protocol, target in restore.items():
        allowed = {'host': {"'127.0.0.1'", target['host']},
                   'port': {env['MIXED_PORT'], target['port']}}
        if all(now[protocol][key] in allowed[key] for key in ('host', 'port')):
            for key in ('host', 'port'):
                if now[protocol][key] != target[key]:
                    settings('set', protocol, key, target[key])
    final = current()
    changed_by_other = any(final[p] != (restore[p] if p in restore else before[p]) for p in PROTOCOLS) if before else False
    foreign = any(final[p]['host'].strip("'") and int(final[p]['port']) > 0 for p in PROTOCOLS)
    if final['mode'] == "'manual'":
        if before and not changed_by_other:
            mode = before['mode']
            if mode == "'manual'" and not foreign:
                mode = "'none'"
            settings('set', '', 'mode', mode)
        elif not foreign:
            settings('set', '', 'mode', 'none')
    final = current()
    if final['mode'] == "'manual'" and any(owned(final[p], env['MIXED_PORT']) for p in PROTOCOLS):
        raise RuntimeError('仍有本工具的代理设置未恢复')
    path.unlink(missing_ok=True)


def resume(env):
    """登录/核心重启时恢复明确的开启意图，保留其他程序的手动/PAC设置。"""
    if not (Path(env['INSTALL_HOME']) / 'proxy-enabled').exists() or snapshot_path(env).exists():
        return
    if settings('get', '', 'mode') != "'none'":
        return
    for _ in range(20):
        if core_owns_port(env):
            start(env)
            return
        time.sleep(.2)
    raise RuntimeError('核心端口归属尚未确认，未自动接管系统代理')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['start', 'stop', 'recover', 'resume', 'adopt'])
    parser.add_argument('--state', required=True)
    args = parser.parse_args()
    try:
        if not Path(args.state).is_file():
            return
        env = load(args.state)
        if env.get('SHADOW') == '1' or not shutil.which('gsettings'):
            return
        if args.action == 'adopt':
            now = current()
            if now['mode'] == "'manual'" and any(owned(now[p], env['MIXED_PORT']) for p in ('http', 'https')):
                private_write(Path(env['INSTALL_HOME']) / 'proxy-enabled', 'enabled\n')
        elif args.action == 'recover':
            active = subprocess.run(['systemctl', '--user', 'is-active', '--quiet', env['UNIT_MIHOMO']],
                                    capture_output=True, timeout=5).returncode == 0
            if active:
                resume(env)
                return
            stop(env, clear_intent=False)
        elif args.action == 'resume':
            resume(env)
        else:
            (start if args.action == 'start' else stop)(env)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f'系统代理恢复/设置失败：{exc}\n')


if __name__ == '__main__':
    main()
