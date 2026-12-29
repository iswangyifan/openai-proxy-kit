#!/usr/bin/env python3
"""订阅拉取、流量额度/到期校验、状态缓存与原子替换/更新。"""

import argparse
import datetime
import fcntl
import gzip
import io
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import yaml

from kit_state import KEYS, load as load_state, private_write, quote
from route_model import write_probe_map
import websites

MAX_BYTES = 8 * 1024 * 1024
STATUS_MAX_BYTES = 65536
USER_AGENT = 'clash.meta/1.19.33'
LOW_BYTES_THRESHOLD = 1024 ** 3
LOW_RATIO_THRESHOLD = 0.05
EXPIRING_SOON_SECONDS = 3 * 86400
STATUS_FILENAME = 'subscription-status.json'
INFO_NODE_PATTERN = re.compile(
    r'(?:剩余流量|可用流量|流量(?:已)?(?:用尽|用完|耗尽|清零)|无可用流量|配额(?:已)?(?:用尽|用完)|'
    r'过期时间|到期时间|套餐到期|过期日期|(?:订阅|套餐|账号|会员)已(?:到期|过期)|'
    r'过滤掉\s*\d+\s*条线路|traffic\s*(?:remaining|exhausted|used\s*up)|'
    r'expire\s*(?:date|time)?\s*[:：=]|(?:subscription|plan|account)\s+expired)',
    re.I,
)


class SubscriptionError(RuntimeError):
    def __init__(self, status, message, http_status=None, report=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.http_status = http_status
        self.report = report


def status_path(env):
    return Path(env.get('INSTALL_HOME', Path.home() / '.local/share/openai-proxy-kit')) / STATUS_FILENAME


def format_bytes(value):
    if value is None or value < 0:
        return '未知'
    size = float(value)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if size < 1024.0 or unit == 'TB':
            if unit == 'B':
                return f'{int(round(size))} B'
            if size >= 100:
                return f'{size:.0f} {unit}'
            if size >= 10:
                return f'{size:.1f} {unit}'
            return f'{size:.2f} {unit}'
        size /= 1024.0
    return f'{int(value)} B'


def format_expire(expire_ts, now=None):
    if not expire_ts or expire_ts <= 0:
        return ''
    now = time.time() if now is None else now
    try:
        date_str = time.strftime('%Y-%m-%d', time.localtime(expire_ts))
    except (OverflowError, OSError, ValueError):
        return ''
    delta_days = (expire_ts - now) / 86400.0
    if expire_ts <= now:
        overdue = max(1, int(math.floor(-delta_days)))
        return f'{date_str}（已过期 {overdue} 天）' if -delta_days >= 1 else f'{date_str}（已到期）'
    days = max(1, int(math.ceil(delta_days))) if delta_days < 1 else int(math.floor(delta_days))
    return f'{date_str}（剩余 {days} 天）'


def parse_userinfo(header):
    """解析 Clash/mihomo 标准 Subscription-Userinfo 响应头。"""
    if not header or not isinstance(header, str):
        return None
    result = {'upload': None, 'download': None, 'total': None, 'expire': None}
    found = False
    for part in header.split(';'):
        part = part.strip()
        if '=' not in part:
            continue
        key, raw = part.split('=', 1)
        key = key.strip().lower()
        raw = raw.strip()
        if key not in result or not raw:
            continue
        try:
            number = float(raw)
        except ValueError:
            continue
        if not math.isfinite(number) or number < 0:
            continue
        value = int(number)
        if key == 'expire':
            if value == 0:
                value = None
            elif value > 10 ** 11:
                value //= 1000
        result[key] = value
        found = True
    return result if found else None


def detect_node_hints(names, now=None):
    """从机场常见的信息占位节点名中提取配额/到期提示（仅保留脱敏摘要）。"""
    now = time.time() if now is None else now
    today = datetime.date.fromtimestamp(now)
    exhausted = False
    expired = False
    traffic_text = ''
    expire_date = ''
    expire_label = ''
    for raw in names:
        if not isinstance(raw, str):
            continue
        name = raw.strip()
        if not name:
            continue
        if re.search(
                r'(?:剩余流量|可用流量|traffic\s*remaining)\s*[:：=]?\s*0(?:\.0+)?\s*(?:[kmgt]?i?b|[kmgt])?(?:\s|$|[^0-9.])',
                name, re.I):
            exhausted = True
            traffic_text = '剩余流量 0 B'
        elif re.search(
                r'(?:流量(?:已)?(?:用尽|用完|耗尽|清零)|无可用流量|配额(?:已)?(?:用尽|用完)|traffic\s*(?:exhausted|used\s*up))',
                name, re.I):
            exhausted = True
        elif not traffic_text:
            match = re.search(
                r'(?:剩余流量|可用流量)\s*[:：=]?\s*([0-9]+(?:\.[0-9]+)?\s*(?:[KMGT]?i?B|[KMGT]))',
                name, re.I)
            if match:
                traffic_text = '剩余流量 ' + re.sub(r'\s+', ' ', match.group(1).strip())
        perm_match = re.search(
            r'(?:过期时间|到期时间|套餐到期|过期日期|expire\s*(?:date|time)?)\s*[:：=]?\s*(长期有效|永不过期|不过期|无限制|无限期|never|unlimited)',
            name, re.I)
        if perm_match:
            label_raw = perm_match.group(1)
            expire_label = '长期有效' if label_raw.lower() in ('never', 'unlimited') else label_raw
        elif re.search(
                r'(?:(?:订阅|套餐|账号|会员)已(?:到期|过期)|(?<![永不未])已过期|(?<![永不未])已到期|(?:subscription|plan|account)\s+expired)',
                name, re.I) and not re.search(r'(?:长期有效|永不过期|不过期|未过期|无限制|无限期)', name):
            expired = True
        date_match = re.search(
            r'(?:过期时间|到期时间|套餐到期|过期日期|expire\s*(?:date|time)?)\s*[:：=]?\s*(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})',
            name, re.I)
        if date_match:
            try:
                parsed = datetime.date(int(date_match.group(1)), int(date_match.group(2)), int(date_match.group(3)))
                expire_date = parsed.isoformat()
                if parsed < today:
                    expired = True
            except ValueError:
                pass
    return {
        'exhausted': exhausted,
        'expired': expired,
        'traffic_text': traffic_text,
        'expire_date': expire_date,
        'expire_label': expire_label,
    }


def _read_bounded(stream, limit=MAX_BYTES):
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise SubscriptionError('invalid', '订阅超过 8 MiB 限制')
    return data


def _decode_payload(payload, encoding=''):
    if encoding.lower() == 'gzip' or payload.startswith(b'\x1f\x8b'):
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(payload)) as gz:
                payload = _read_bounded(gz, MAX_BYTES)
        except (OSError, EOFError, ValueError) as exc:
            raise SubscriptionError('invalid', '订阅压缩内容解压失败') from exc
    return payload.decode('utf-8-sig', errors='replace')


def validate_source(source, require_http=False):
    if not isinstance(source, str):
        raise SubscriptionError('invalid', '订阅地址无效')
    source = source.strip()
    if not source or any(c in source for c in ('\x00', '\r', '\n')):
        raise SubscriptionError('invalid', '订阅地址为空或包含非法控制字符')
    if source.startswith(('http://', 'https://')):
        parsed = urllib.parse.urlsplit(source)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            raise SubscriptionError('invalid', '请输入有效的 HTTP 或 HTTPS 订阅地址')
        try:
            _ = parsed.port
        except ValueError:
            raise SubscriptionError('invalid', '订阅地址端口无效') from None
        return source, 'url'
    if require_http:
        raise SubscriptionError('invalid', '请输入 HTTP 或 HTTPS 格式的 Clash 订阅地址')
    return source, 'file'


def _is_info_node(name):
    return isinstance(name, str) and bool(INFO_NODE_PATTERN.search(name.strip()))


def _strip_legacy_clash_flag(url):
    parsed = urllib.parse.urlsplit(url)
    if not parsed.query:
        return None
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    kept = [(k, v) for k, v in pairs if not (k.lower() == 'flag' and v.lower() == 'clash')]
    if len(kept) == len(pairs):
        return None
    query = urllib.parse.urlencode(kept)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, parsed.fragment))


def _count_yaml_proxies(text):
    stripped = text.lstrip()
    if not re.search(r'(?m)^proxies\s*:', stripped):
        return None
    try:
        data = yaml.safe_load(stripped)
    except yaml.YAMLError:
        return None
    proxies = data.get('proxies') if isinstance(data, dict) else None
    if not isinstance(proxies, list):
        return None
    valid = [p for p in proxies if isinstance(p, dict) and p.get('name')]
    real = [p for p in valid if not _is_info_node(str(p.get('name', '')))]
    return len(real)


def _http_fetch_raw(source, timeout=30):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(
        source,
        headers={
            'User-Agent': USER_AGENT,
            'Accept': 'application/x-yaml, text/yaml, text/plain, */*',
        },
    )
    with opener.open(request, timeout=timeout) as response:
        http_status = getattr(response, 'status', None) or response.getcode()
        payload = _read_bounded(response, MAX_BYTES)
        encoding = response.headers.get('Content-Encoding', '') or ''
        text = _decode_payload(payload, encoding)
        userinfo = parse_userinfo(response.headers.get('Subscription-Userinfo'))
        return {
            'text': text,
            'userinfo': userinfo,
            'http_status': http_status,
            'source_kind': 'url',
        }


def fetch_subscription_data(source, timeout=30, require_http=False):
    """直连拉取订阅内容与元数据（绕过可能失效的本机代理，不输出订阅 URL）。"""
    source, kind = validate_source(source, require_http=require_http)
    if kind == 'url':
        try:
            primary = _http_fetch_raw(source, timeout=timeout)
        except SubscriptionError:
            raise
        except urllib.error.HTTPError as exc:
            code = exc.code
            if code in (401, 403):
                message = f'订阅认证失败或已被禁用（HTTP {code}），请核对链接或更换订阅'
            elif code in (404, 410):
                message = f'订阅地址不存在或已失效（HTTP {code}），请更换订阅'
            elif code == 429:
                message = '订阅拉取过于频繁（HTTP 429），请稍后重试'
            else:
                message = f'订阅服务器返回异常（HTTP {code}），请稍后重试或更换订阅'
            raise SubscriptionError('error', message, http_status=code) from None
        except (OSError, ValueError):
            raise SubscriptionError('error', '订阅拉取失败，请检查地址、网络或证书') from None

        # 部分机场在 URL 含 flag=clash 时会按老 Clash 过滤掉 hysteria2 / anytls 等现代协议节点；
        # 仅在去掉 flag=clash 后同样返回合法 Clash YAML 且有效节点更多时自动升级，失败则无缝保留原响应。
        upgraded_url = _strip_legacy_clash_flag(source)
        if upgraded_url:
            primary_count = _count_yaml_proxies(primary['text'])
            if primary_count is not None:
                try:
                    alt = _http_fetch_raw(upgraded_url, timeout=min(timeout, 15))
                    alt_count = _count_yaml_proxies(alt['text'])
                    if alt_count is not None and alt_count > primary_count:
                        return alt
                except (SubscriptionError, urllib.error.HTTPError, OSError, ValueError):
                    pass
        return primary

    path = Path(source).expanduser()
    if not path.is_file():
        raise SubscriptionError('error', '订阅文件不存在，请检查输入')
    try:
        with path.open('rb') as stream:
            payload = _read_bounded(stream, MAX_BYTES)
    except OSError:
        raise SubscriptionError('error', '订阅文件读取失败，请检查权限') from None
    return {
        'text': _decode_payload(payload),
        'userinfo': None,
        'http_status': None,
        'source_kind': 'file',
    }


def extract_and_clean_proxies(text, max_nodes=60, openai_filter=None):
    stripped = text.lstrip()
    if not re.search(r'(?m)^proxies\s*:', stripped):
        raise SubscriptionError(
            'invalid',
            '订阅不是 Clash YAML 格式（缺少 proxies 段），请向服务商获取 Clash 格式订阅链接',
        )
    try:
        data = yaml.safe_load(stripped)
    except yaml.YAMLError:
        raise SubscriptionError('invalid', '订阅 YAML 解析失败（为保护凭据不显示原文）') from None
    proxies = data.get('proxies') if isinstance(data, dict) else None
    if not proxies or not isinstance(proxies, list):
        raise SubscriptionError('invalid', '订阅 YAML 中 proxies 为空，可能已停用或无可用节点')
    valid = [p for p in proxies if isinstance(p, dict) and p.get('name')]
    if not valid:
        raise SubscriptionError('invalid', '订阅 YAML 中未提取到任何有效节点')

    cleaned, seen = [], set()
    for item in valid:
        name = str(item['name']).strip()
        if not name or len(name) > 120:
            continue
        base, dup = name, 2
        while name in seen:
            name = f'{base}-{dup}'
            dup += 1
        seen.add(name)
        copy = dict(item)
        copy['name'] = name
        cleaned.append(copy)
    if not cleaned:
        raise SubscriptionError('invalid', '清洗后未保留任何有效节点')
    truncated = 0
    if len(cleaned) > max_nodes:
        truncated = len(cleaned) - max_nodes
        cleaned = cleaned[:max_nodes]

    names = [p['name'] for p in cleaned]
    real_names = [n for n in names if not _is_info_node(n)]
    candidate_pool = real_names if real_names else list(names)
    if openai_filter:
        try:
            pattern = re.compile(openai_filter)
        except re.error as exc:
            raise SubscriptionError('invalid', f'OPENAI_FILTER 正则无效：{exc}') from None
        openai_names = [n for n in candidate_pool if pattern.search(n)]
    else:
        openai_names = list(candidate_pool)
    if not openai_names:
        raise SubscriptionError('invalid', '过滤后 OpenAI 组候选节点为空，请检查筛选规则或更换订阅')
    return cleaned, openai_names, truncated


def _recompute_report_status(report, now=None):
    """按给定时间计算状态等级与中文摘要，供实时评估与缓存读取复用。"""
    now = time.time() if now is None else now
    if not report.get('ok'):
        return report

    userinfo = report.get('userinfo') if isinstance(report.get('userinfo'), dict) else None
    hints = report.get('hints') if isinstance(report.get('hints'), dict) else {}

    upload = userinfo.get('upload') if userinfo else None
    download = userinfo.get('download') if userinfo else None
    total = userinfo.get('total') if userinfo else None
    expire = userinfo.get('expire') if userinfo else None

    used = (upload or 0) + (download or 0) if (upload is not None or download is not None) else None
    has_total = isinstance(total, int) and total > 0 and used is not None
    remaining = max(0, total - used) if has_total else None
    usage_ratio = min(1.0, used / total) if has_total else None

    if has_total:
        traffic_exhausted = used >= total
        traffic_low = (not traffic_exhausted) and (
            (remaining / total) < LOW_RATIO_THRESHOLD
            or (total >= 10 * LOW_BYTES_THRESHOLD and remaining < LOW_BYTES_THRESHOLD)
        )
    else:
        traffic_exhausted = bool(hints.get('exhausted'))
        traffic_low = False

    if isinstance(expire, int) and expire > 0:
        expired = expire <= now
        expiring_soon = (not expired) and (expire - now <= EXPIRING_SOON_SECONDS)
    else:
        expired = bool(hints.get('expired'))
        expiring_soon = False

    if expired:
        status = 'expired'
    elif traffic_exhausted:
        status = 'exhausted'
    elif traffic_low or expiring_soon:
        status = 'low'
    else:
        status = 'ok'

    quota_text = ''
    if has_total:
        quota_text = f'已用 {format_bytes(used)} / {format_bytes(total)}（剩余 {format_bytes(remaining)}）'
    elif used is not None:
        quota_text = f'已用 {format_bytes(used)}（不限总量或未返回总量）'
    elif hints.get('traffic_text'):
        quota_text = hints['traffic_text']

    expire_text = format_expire(expire, now=now) if expire else (
        f"{hints['expire_date']}（信息节点提示）" if hints.get('expire_date') else
        hints.get('expire_label') or ''
    )

    candidates = report.get('candidate_count', 0)
    if status == 'expired':
        when = expire_text or '已到期'
        summary = f'订阅已到期（{when}），请续费或更换订阅'
    elif status == 'exhausted':
        if has_total:
            summary = f'订阅流量已用尽（已用 {format_bytes(used)} / {format_bytes(total)}），请更换订阅'
        else:
            summary = '订阅流量已用尽（信息节点提示剩余流量为 0），请更换订阅'
    elif status == 'low':
        parts = []
        if traffic_low and has_total:
            parts.append(f'剩余 {format_bytes(remaining)} / {format_bytes(total)}')
        if expiring_soon and expire_text:
            parts.append(f'到期 {expire_text}')
        summary = f"订阅余量偏低（{' · '.join(parts)}），建议准备备用订阅"
    else:
        parts = []
        if has_total:
            parts.append(f'剩余 {format_bytes(remaining)} / {format_bytes(total)}')
        elif hints.get('traffic_text'):
            parts.append(hints['traffic_text'])
        if expire_text:
            parts.append(f'到期 {expire_text}')
        parts.append(f'{candidates} 个候选节点')
        if not has_total and not hints.get('traffic_text'):
            summary = f"订阅有效 · {' · '.join(parts)}（服务商未返回流量额度）"
        else:
            summary = f"订阅正常 · {' · '.join(parts)}"

    updated = dict(report)
    updated.update({
        'status': status,
        'summary': summary,
        'quota_text': quota_text,
        'expire_text': expire_text,
        'used_bytes': used,
        'total_bytes': total if has_total else None,
        'remaining_bytes': remaining,
        'usage_ratio': usage_ratio,
        'expire_at': expire,
    })
    return updated


def evaluate_subscription(text, userinfo=None, http_status=None, source_kind='url',
                          openai_filter=None, max_nodes=60, now=None):
    now = time.time() if now is None else now
    proxies, openai_names, truncated = extract_and_clean_proxies(
        text, max_nodes=max_nodes, openai_filter=openai_filter
    )
    hints = detect_node_hints([p['name'] for p in proxies], now=now)
    report = {
        'schema': 1,
        'checked_at': int(now),
        'source_kind': source_kind,
        'ok': True,
        'status': 'ok',
        'summary': '',
        'quota_text': '',
        'expire_text': '',
        'node_count': len(proxies),
        'candidate_count': len(openai_names),
        'truncated': truncated,
        'http_status': http_status,
        'userinfo': userinfo,
        'hints': hints,
        'error': '',
    }
    return _recompute_report_status(report, now=now), proxies, openai_names


def error_report(status, message, http_status=None, source_kind='url', now=None):
    now = time.time() if now is None else now
    return {
        'schema': 1,
        'checked_at': int(now),
        'source_kind': source_kind,
        'ok': False,
        'status': status,
        'summary': message,
        'quota_text': '',
        'expire_text': '',
        'node_count': 0,
        'candidate_count': 0,
        'truncated': 0,
        'http_status': http_status,
        'userinfo': None,
        'hints': {},
        'used_bytes': None,
        'total_bytes': None,
        'remaining_bytes': None,
        'usage_ratio': None,
        'expire_at': None,
        'error': message,
    }


def save_status(env, report):
    path = status_path(env)
    private_write(path, json.dumps(report, ensure_ascii=False))
    return path


def load_status(env, now=None):
    path = status_path(env)
    try:
        if not path.is_file() or path.stat().st_size > STATUS_MAX_BYTES:
            return None
        value = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(value, dict) or value.get('schema') != 1:
            return None
        return _recompute_report_status(value, now=now)
    except (OSError, ValueError, TypeError):
        return None


def inspect_source(source, openai_filter=None, max_nodes=60, now=None, require_http=False, timeout=30):
    now = time.time() if now is None else now
    source_kind = 'url' if isinstance(source, str) and source.strip().startswith(('http://', 'https://')) else 'file'
    try:
        fetched = fetch_subscription_data(source, timeout=timeout, require_http=require_http)
        report, proxies, openai_names = evaluate_subscription(
            fetched['text'],
            userinfo=fetched['userinfo'],
            http_status=fetched['http_status'],
            source_kind=fetched['source_kind'],
            openai_filter=openai_filter,
            max_nodes=max_nodes,
            now=now,
        )
        return report, proxies, openai_names
    except SubscriptionError as exc:
        return error_report(exc.status, exc.message, http_status=exc.http_status,
                            source_kind=source_kind, now=now), None, None


def _write_kit_env(state_path, values):
    filtered = {k: str(values[k]) for k in sorted(KEYS) if k in values}
    if any('\n' in v or '\r' in v or '\x00' in v for v in filtered.values()):
        raise ValueError('配置值不能包含换行或空字符')
    content = '# openai-proxy-kit managed state; data only\n' + ''.join(
        f'{k}={quote(v)}\n' for k, v in filtered.items()
    )
    private_write(state_path, content)


def _wait_core_ready(env, timeout=6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if websites.active(env):
            try:
                websites.api(env, '/version')
                return True
            except (OSError, ValueError):
                pass
        time.sleep(0.2)
    return False


def _existing_mode(env, config_path):
    if not config_path.is_file():
        return 'rule'
    from mihomo_mode import saved_mode
    try:
        return saved_mode(env) or 'rule'
    except ValueError:
        raw = websites.read_config(config_path)
        if raw.get('mode') in ('global', 'script'):
            return 'rule'
        raise


def apply_subscription(env, state_path, sub_url=None, allow_exhausted=False,
                       require_http=False, templates_dir=None, timeout=30):
    """校验并原子更新或替换订阅；运行中核心重启失败时完整回滚。"""
    import gen_config

    state_path = Path(state_path)
    if not state_path.is_file():
        raise SubscriptionError('error', '尚未完成首次配置，请先配置订阅')
    if not env.get('MIHOMO_CONF_DIR'):
        raise SubscriptionError('error', '安装状态缺少核心配置目录，请重新配置')

    replacing = sub_url is not None
    target = sub_url if replacing else env.get('SUB_URL', '')
    if not target:
        raise SubscriptionError('invalid', '未配置订阅地址，请先输入新的订阅地址')

    install_home = Path(env.get('INSTALL_HOME', state_path.parent))
    website_settings = install_home / 'website-routing.json'
    if website_settings.with_name('website-routing.pending.json').exists():
        raise SubscriptionError('error', '上次网站设置未完成，请先在“代理网站”页重新保存以恢复')

    max_nodes = int(env.get('MAX_NODES', '60') or '60')
    openai_filter = env.get('OPENAI_FILTER') or None
    report, proxies, openai_names = inspect_source(
        target, openai_filter=openai_filter, max_nodes=max_nodes,
        require_http=require_http, timeout=timeout,
    )
    if not report['ok']:
        if not replacing:
            save_status(env, report)
        raise SubscriptionError(report['status'], report['error'] or report['summary'],
                                http_status=report.get('http_status'), report=report)

    if replacing and not allow_exhausted and report['status'] in ('exhausted', 'expired'):
        return dict(report, applied=False, needs_confirm=True, restarted=False, replaced=False)

    conf_dir = Path(env['MIHOMO_CONF_DIR'])
    conf_dir.mkdir(parents=True, exist_ok=True)
    config_path = conf_dir / 'config.yaml'
    mapping_path = conf_dir / 'probe-map.json'
    mode = _existing_mode(env, config_path)

    secret = env.get('MIHOMO_SECRET') or secrets.token_hex(32)
    old_secret = os.environ.get('MIHOMO_SECRET')
    os.environ['MIHOMO_SECRET'] = secret
    try:
        args = SimpleNamespace(
            templates_dir=str(templates_dir or (Path(__file__).resolve().parent.parent / 'templates')),
            mixed_port=int(env.get('MIXED_PORT', '7890')),
            api_port=int(env.get('API_PORT', '9090')),
            dns_port=int(env.get('DNS_PORT', '1053')),
            probe_port_base=int(env.get('PROBE_PORT_BASE', '17900')),
            openai_group=env.get('OPENAI_GROUP', 'OpenAI 自动选择'),
            website_settings=str(website_settings),
            mode=mode,
        )
        config = gen_config.build_config(proxies, openai_names, args)
    finally:
        if old_secret is None:
            os.environ.pop('MIHOMO_SECRET', None)
        else:
            os.environ['MIHOMO_SECRET'] = old_secret

    rendered = gen_config.GENERATED_HEADER + yaml.safe_dump(
        config, allow_unicode=True, sort_keys=False, default_flow_style=False, width=200
    )

    fd, temporary = tempfile.mkstemp(prefix='.subscription-', suffix='.yaml', dir=conf_dir)
    tmp = Path(temporary)
    os.close(fd)
    try:
        private_write(tmp, rendered)
        mihomo_bin = env.get('MIHOMO_BIN', '')
        if mihomo_bin:
            result = subprocess.run(
                [mihomo_bin, '-t', '-d', str(conf_dir), '-f', str(tmp)],
                capture_output=True, text=True, timeout=45,
            )
            if result.returncode != 0:
                raise SubscriptionError('invalid', 'mihomo -t 语法校验失败（配置与节点凭据不写入日志）')
    finally:
        tmp.unlink(missing_ok=True)

    shadow = env.get('SHADOW') == '1'
    live = (not shadow) and websites.active(env)
    if live:
        websites.assert_owner(env)
    controller_unit = env.get('UNIT_CONTROLLER', '')
    controller_was_active = (
        live and mode == 'rule' and bool(controller_unit)
        and subprocess.run(
            ['systemctl', '--user', 'is-active', '--quiet', controller_unit],
            capture_output=True, timeout=5,
        ).returncode == 0
    )

    old_config = config_path.read_bytes() if config_path.is_file() else None
    old_map = mapping_path.read_bytes() if mapping_path.is_file() else None
    old_state = state_path.read_bytes()

    new_env = dict(env)
    new_env['SUB_URL'] = target
    new_env['MIHOMO_SECRET'] = secret

    try:
        if old_config is not None:
            private_write(conf_dir / 'config.yaml.kit-bak', old_config.decode('utf-8', errors='replace'))
        private_write(config_path, rendered)
        write_probe_map(config, mapping_path)
        if replacing or not env.get('MIHOMO_SECRET'):
            _write_kit_env(state_path, new_env)
        if live:
            restarted = subprocess.run(
                ['systemctl', '--user', 'restart', env['UNIT_MIHOMO']],
                capture_output=True, text=True, timeout=30,
            )
            if restarted.returncode != 0 or not _wait_core_ready(new_env):
                raise RuntimeError('核心重启失败或管理接口未就绪')
            if controller_was_active:
                subprocess.run(
                    ['systemctl', '--user', 'restart', controller_unit],
                    capture_output=True, text=True, timeout=15,
                )
    except BaseException as exc:
        try:
            if old_config is None:
                config_path.unlink(missing_ok=True)
            else:
                private_write(config_path, old_config.decode('utf-8', errors='replace'))
            if old_map is None:
                mapping_path.unlink(missing_ok=True)
            else:
                private_write(mapping_path, old_map.decode('utf-8', errors='replace'))
            private_write(state_path, old_state.decode('utf-8', errors='replace'))
            if live:
                subprocess.run(['systemctl', '--user', 'restart', env['UNIT_MIHOMO']],
                               capture_output=True, text=True, timeout=30)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise RuntimeError('订阅应用失败，且原配置恢复不完整，请检查核心服务后重试') from exc
        if isinstance(exc, KeyboardInterrupt):
            raise
        raise RuntimeError('订阅应用失败，已恢复原配置') from exc

    save_status(new_env, report)
    return dict(report, applied=True, needs_confirm=False, restarted=live, replaced=replacing)


def _format_text(result):
    lines = [result.get('summary') or '订阅状态未知']
    if result.get('quota_text'):
        lines.append('流量：' + result['quota_text'])
    if result.get('expire_text'):
        lines.append('到期：' + result['expire_text'])
    if result.get('ok'):
        lines.append(f"节点：{result.get('candidate_count', 0)} 个候选 / {result.get('node_count', 0)} 个总节点")
    return '\n'.join(lines)


def _read_stdin_payload():
    raw = sys.stdin.read(65537)
    if len(raw) > 65536:
        raise SubscriptionError('invalid', '输入内容过大')
    raw = raw.strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        raise SubscriptionError('invalid', '输入格式无效') from None
    if not isinstance(data, dict):
        raise SubscriptionError('invalid', '输入格式无效')
    return data


def main():
    parser = argparse.ArgumentParser(description='openai-proxy-kit 订阅校验、更新与替换')
    parser.add_argument('--state', default=os.environ.get('KIT_ENV', str(Path.home() / '.local/share/openai-proxy-kit/kit.env')))
    parser.add_argument('action', choices=['check', 'update', 'replace', 'cached'])
    parser.add_argument('--stdin', action='store_true', help='从标准输入读取 JSON 参数（避免凭据进入命令行）')
    parser.add_argument('--allow-exhausted', action='store_true', help='允许替换流量已用尽或已到期的订阅')
    parser.add_argument('--require-http', action='store_true', help='仅接受 http(s) 订阅链接')
    parser.add_argument('--format', choices=['json', 'text'], default='json')
    parser.add_argument('--timeout', type=int, default=30)
    args = parser.parse_args()

    os.umask(0o077)

    def interrupted(*_):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, interrupted)
    state = Path(args.state)

    def emit(payload):
        if args.format == 'text':
            print(_format_text(payload))
        else:
            print(json.dumps(payload, ensure_ascii=False))

    try:
        payload = _read_stdin_payload() if args.stdin else {}
        if args.action == 'cached':
            env = load_state(state) if state.is_file() else {'INSTALL_HOME': str(state.parent)}
            cached = load_status(env)
            emit(cached or {'schema': 1, 'status': 'unknown', 'summary': '尚未校验订阅'})
            return 0

        if args.action == 'check':
            env = load_state(state) if state.is_file() else {'INSTALL_HOME': str(state.parent)}
            candidate = payload.get('sub_url') if args.stdin else os.environ.get('SUB_URL_CANDIDATE')
            if isinstance(candidate, str):
                candidate = candidate.strip()
            checking_candidate = bool(candidate)
            target = candidate if checking_candidate else env.get('SUB_URL', '')
            if not target:
                raise SubscriptionError('invalid', '尚未配置订阅地址，请先输入 Clash YAML 订阅链接')
            max_nodes = int(env.get('MAX_NODES', '60') or '60')
            openai_filter = env.get('OPENAI_FILTER') or None
            report, _, _ = inspect_source(
                target,
                openai_filter=openai_filter,
                max_nodes=max_nodes,
                require_http=args.require_http,
                timeout=args.timeout,
            )
            report['candidate'] = checking_candidate
            if not checking_candidate and state.is_file():
                save_status(env, report)
            emit(report)
            if not report['ok']:
                return 1
            return 2 if report['status'] in ('exhausted', 'expired') else 0

        state.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(str(state) + '.lock', 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('另一个配置或启停操作正在进行，请稍后重试') from None
            if not state.is_file():
                raise SubscriptionError('error', '尚未完成首次配置，请先配置订阅')
            env = load_state(state)
            if args.action == 'update':
                result = apply_subscription(env, state, sub_url=None, allow_exhausted=True, timeout=args.timeout)
            else:
                new_url = payload.get('sub_url') if args.stdin else os.environ.get('SUB_URL', '')
                allow = args.allow_exhausted or bool(payload.get('allow_exhausted'))
                result = apply_subscription(
                    env, state, sub_url=(new_url or '').strip(), allow_exhausted=allow,
                    require_http=args.require_http, timeout=args.timeout,
                )
            emit(result)
            if result.get('needs_confirm'):
                return 3
            return 0
    except SubscriptionError as exc:
        report = exc.report or error_report(exc.status, exc.message, http_status=exc.http_status)
        if args.format == 'json':
            emit(report)
        print(exc.message, file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        message = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else '订阅操作失败，请检查网络和服务状态'
        if args.format == 'json':
            emit(error_report('error', message))
        print(message, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('订阅操作已取消', file=sys.stderr)
        return 130


if __name__ == '__main__':
    raise SystemExit(main())
