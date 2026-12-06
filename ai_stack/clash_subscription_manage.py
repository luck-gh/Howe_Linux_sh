#!/usr/bin/env python3
"""刷新 Clash 订阅、统一到期日或复位本期用量。"""

import argparse
from contextlib import contextmanager, ExitStack, redirect_stderr, redirect_stdout
from datetime import date
import fcntl
import io
import ipaddress
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

from doc import clash_subs as subs
from doc import clash_subs_stats as stats


PRODUCTION_BASE = Path('/opt/ai-stack/clash')


@contextmanager
def subscription_lock(base):
    # 与 HTTP 和计量刷新保持同一锁顺序，避免覆盖同时入账的用量。
    with ExitStack() as resources:
        if Path(base) == PRODUCTION_BASE:
            stats_fd = os.open(stats.LOCK_PATH, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            resources.callback(os.close, stats_fd)
            fcntl.flock(stats_fd, fcntl.LOCK_EX)
        directory = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
        resources.callback(os.close, directory)
        fcntl.flock(directory, fcntl.LOCK_EX)
        yield


def has_literal_ip(value):
    if not isinstance(value, str):
        return isinstance(value, list) and any(has_literal_ip(item) for item in value)
    try:
        ipaddress.ip_address(value.strip('[]'))
    except ValueError:
        try:
            ipaddress.ip_address(urlsplit(f'//{value}').hostname or '')
        except ValueError:
            return False
    return True


def has_ip_endpoint(node):
    for key, value in node.items():
        if isinstance(value, dict) and has_ip_endpoint(value):
            return True
        if str(key).lower() in {'server', 'sni', 'servername', 'peer', 'host'} and has_literal_ip(value):
            return True
    return False


def validate_external(result):
    if not isinstance(result, dict) or not isinstance(result.get('proxies'), list):
        raise ValueError('外购上游缺少节点列表')
    if any(isinstance(node, dict) and has_ip_endpoint(node) for node in result['proxies']):
        raise ValueError('外购上游含 IP 连接地址')


def load_external(base, subscription, defaults, *, force):
    external = subs.resolve_external_url(subscription, defaults)
    if external:
        with redirect_stderr(io.StringIO()) as errors:
            result = subs.fetch_external_yaml(external, base, 0, force=force, prefer_cache=not force,
                                              validate=validate_external)
        if errors.getvalue() or result is None:
            raise ValueError('该订阅的外购上游刷新失败，已保留原订阅')
        validate_external(result)


def render_document(base, subscription, defaults):
    # 旧生成器的上游错误可能包含订阅 URL，仅向操作者报告失败类别。
    with redirect_stderr(io.StringIO()) as errors:
        document, _ = subs.build_subscription(base, subscription, defaults)
    if any(line.startswith('[external]') for line in errors.getvalue().splitlines()):
        raise ValueError('生成订阅时上游返回错误，已保留原订阅')
    if any(has_ip_endpoint(node) for node in document['proxies']):
        raise ValueError('候选节点连接字段含 IP，已保留原订阅')
    return subs.output_path(base, subscription), document


def refresh_one(base, name):
    subscription = subs.find_sub(subs.read_subs_normalized(base), name)
    if subscription is None:
        raise ValueError('未找到该订阅')
    defaults = subs.read_defaults(base)
    load_external(base, subscription, defaults, force=True)
    previous = subs._REFRESH_QUALITY_FLAG
    subs._REFRESH_QUALITY_FLAG = True
    try:
        subs.publish_subscription_documents(base, [render_document(base, subscription, defaults)])
    finally:
        subs._REFRESH_QUALITY_FLAG = previous
    print(f'已刷新 {name}')


def expiry_candidate(base, value):
    raw = subs.read_subs(base)
    if not raw:
        raise ValueError('没有可设置的订阅')
    for row in raw:
        row['expire'] = value
    with tempfile.TemporaryDirectory(prefix='.expiry-', dir=base) as staged:
        shutil.copyfile(subs.paths(base)['defaults'], subs.paths(staged)['defaults'])
        subs.write_subs(staged, raw)
        with redirect_stdout(io.StringIO()) as output:
            subs.cmd_enforce(argparse.Namespace(base=staged))
            output.truncate(0)
            output.seek(0)
            subs.cmd_nft_disabled_ports(argparse.Namespace(base=staged))
        blocked = {int(port) for port in output.getvalue().splitlines()}
        updated = subs.read_subs_normalized(staged)
    for original, computed in zip(raw, updated, strict=True):
        if (original.get('token') != computed['token'] or not original.get('port')
                or int(original['port']) != int(computed['port'])):
            raise ValueError('订阅标识或端口须先由常规管理入口核对')
        original['disabled'] = computed.get('disabled', False)
    return raw, updated, blocked


def change_ports(before, after):
    commands = []
    for action, ports in (('delete', before - after), ('add', after - before)):
        if ports:
            elements = ', '.join(str(port) for port in sorted(ports))
            commands.append(f'{action} element {stats.NFT_TABLE} disabled_ports {{ {elements} }}')
    if commands:
        subprocess.run(['nft', '-f', '-'], input='\n'.join(commands) + '\n', text=True, capture_output=True,
                       check=True, timeout=10)


def publish_with_ports(base, documents, original, desired):
    change_ports(original, desired)
    try:
        subs.publish_subscription_documents(base, documents)
    except OSError:
        try:
            change_ports(desired, original)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError('订阅保存失败且端口回退未完成，请立即核对停用端口') from exc
        raise


def set_expiry(base, value, apply):
    if not apply:
        rows = subs.read_subs(base)
        if not rows:
            raise ValueError('没有可设置的订阅')
        for row in rows:
            print(f"{row['name']}  {row.get('expire') or '未设置'} → {value}")
        return
    if Path(base) != PRODUCTION_BASE:
        raise ValueError('实际应用要求受管生产订阅目录')
    raw, updated, desired = expiry_candidate(base, value)
    defaults = subs.read_defaults(base)
    # 批量修改日期优先沿用已有外购和评分缓存。
    defaults['stats_refresh_minutes'] = 0
    for row in updated:
        load_external(base, row, defaults, force=False)
    documents = [render_document(base, row, defaults) for row in updated]
    documents.append((subs.paths(base)['subs'], {'subscriptions': raw}))
    publish_with_ports(base, documents, stats.current_disabled_set(), desired)
    print(f'已将 {len(raw)} 条订阅的到期日设置为 {value}')


def reset_usage(base, names):
    if Path(base) != PRODUCTION_BASE:
        raise ValueError('实际复位要求受管生产订阅目录')
    raw = subs.read_subs(base)
    selected = [subs.find_sub(raw, name) for name in dict.fromkeys(names)]
    if any(row is None for row in selected):
        raise ValueError('所选订阅已变更，请返回菜单重新选择')
    if any('shared_quota' in row for row in selected):
        raise ValueError('共享计量订阅需通过共享账本处理')

    defaults = subs.read_defaults(base)
    defaults['stats_refresh_minutes'] = 0
    state_path = Path(base, '.nft_state.yaml')
    state = subs.load_yaml(state_path)
    if not isinstance(state.get('counters'), dict):
        raise ValueError('缺少有效的 nft 计量基线，复位已取消')
    previous = state['counters']
    counters = subs.nft_byte_counters(json.loads(stats.nft_dump_json()))
    original = stats.current_disabled_set()
    desired = original.copy()
    documents = []
    today = date.today()
    for row in selected:
        port = int(row['port'])
        keys = (f'c-in-{port}', f'c-out-{port}')
        if any(key not in counters or key not in previous for key in keys):
            raise ValueError(f"{row['name']} 的端口计数或基线缺失，复位已取消")

        # 先结清复位前尚未入账的字节，再把本期清零。内核计数继续累加。
        usage = row['usage']
        usage['total_bytes'] += sum(subs.nft_counter_delta(counters[key], previous[key]) for key in keys)
        usage['period_bytes'] = 0
        reset_day = int(row.get('reset_day', defaults['reset_day']))
        usage['period_started'] = subs.expected_period_start(today, reset_day).isoformat()
        usage['last_at'] = subs.now_iso()
        previous.update({key: counters[key] for key in keys})
        row['disabled'] = subs.subscription_expired(row)
        if row['disabled']:
            desired.add(port)
        else:
            desired.discard(port)

        candidate = subs._normalize_sub(row.copy(), defaults)
        load_external(base, candidate, defaults, force=False)
        documents.append(render_document(base, candidate, defaults))

    documents.extend([(state_path, state), (subs.paths(base)['subs'], {'subscriptions': raw})])
    publish_with_ports(base, documents, original, desired)
    print(f'已复位 {len(selected)} 条订阅的本期用量')


def expiry_date(text):
    try:
        parsed = date.fromisoformat(text)
        if parsed.isoformat() == text:
            return text
    except ValueError:
        pass
    raise argparse.ArgumentTypeError('日期必须为有效的 YYYY-MM-DD')


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', type=Path, default=PRODUCTION_BASE)
    commands = parser.add_subparsers(dest='command', required=True)
    refresh = commands.add_parser('refresh', help='重新生成一条订阅')
    refresh.add_argument('name')
    expiry = commands.add_parser('expire-all', help='预览或设置现有订阅的统一到期日')
    expiry.add_argument('date', type=expiry_date)
    expiry.add_argument('--apply', action='store_true', help='应用修改，默认只预览')
    reset = commands.add_parser('reset-usage', help='清零指定订阅的本期用量')
    reset.add_argument('names', nargs='+')
    args = parser.parse_args()
    try:
        base = str(args.base.resolve(strict=True))
        if not Path(base, 'subs.yaml').is_file():
            raise ValueError('订阅清单缺失')
        with subscription_lock(base):
            if args.command == 'refresh':
                refresh_one(base, args.name)
            elif args.command == 'expire-all':
                set_expiry(base, args.date, args.apply)
            else:
                reset_usage(base, args.names)
    except ValueError as exc:
        parser.exit(1, f'{exc}\n')
    except (OSError, subprocess.SubprocessError):
        parser.exit(1, '无法读取或更新订阅与计量端口，请核对运行状态\n')


if __name__ == '__main__':
    sys.exit(main())
