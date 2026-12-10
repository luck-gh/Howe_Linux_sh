#!/usr/bin/env python3
"""统一 Clash 订阅到期日或复位本期用量。"""

import argparse
from contextlib import redirect_stderr
from copy import deepcopy
from datetime import date, datetime
import hashlib
import io
import ipaddress
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit

from doc import clash_subs as subs
from doc import clash_port_meter as meter


PRODUCTION_BASE = Path('/opt/ai-stack/clash')


def inputs(base, rows):
    paths = [Path(base, name) for name in ("subs.yaml", "defaults.yaml", "template.yaml", "nodes.yaml")]
    paths.extend(Path(subs.output_path(base, row)) for row in rows)
    return [hashlib.sha256(path.read_bytes()).digest() if path.exists() else None for path in paths]


def current_disabled_set():
    return meter.disabled_ports(meter.nft_json("list", "set", "inet", "clash_subs", "disabled_ports"))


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


def load_external(base, subscription, defaults):
    external = subs.resolve_external_url(subscription, defaults)
    if external:
        with redirect_stderr(io.StringIO()) as errors:
            result = subs.fetch_external_yaml(external, base, 0, prefer_cache=True, validate=validate_external)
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


def expiry_candidate(base, value):
    raw = subs.read_subs(base)
    if not raw:
        raise ValueError('没有可设置的订阅')
    if any("shared_quota" in row for row in raw):
        raise ValueError("共享订阅到期日需要通过共享账本修改")
    defaults = subs.read_defaults(base)
    updated, blocked = [], set()
    for row in raw:
        if not row.get('port') or not row.get('token'):
            raise ValueError('订阅标识或端口须先由常规管理入口核对')
        subs.remember_manual_state(row)
        row['expire'] = value
        candidate = subs._normalize_sub(deepcopy(row), defaults, updated)
        subs.apply_disabled_state(candidate, date.today())
        row['disabled'] = candidate['disabled']
        if row['disabled']:
            blocked.add(int(row['port']))
        updated.append(candidate)
    return raw, updated, blocked


def change_ports(before, after):
    commands = []
    for action, ports in (('delete', before - after), ('add', after - before)):
        if ports:
            elements = ', '.join(str(port) for port in sorted(ports))
            commands.append(f'{action} element inet clash_subs disabled_ports {{ {elements} }}')
    if commands:
        subprocess.run(['nft', '-f', '-'], input='\n'.join(commands) + '\n', text=True, capture_output=True,
                       check=True, timeout=10)
    if current_disabled_set() != after:
        raise ValueError("限额未生效: 停用端口回读不符")


def publish_with_ports(base, documents, original, desired):
    change_ports(original, desired)
    try:
        subs.publish_subscription_documents(base, documents)
    except OSError:
        try:
            change_ports(desired, original)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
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
    with meter.ledger_lock(base, coordinate_nft=True):
        raw, updated, desired = expiry_candidate(base, value)
        original_inputs = inputs(base, updated)
        document = subs.subscription_document(base, raw)
        if 'port_meter' in document:
            document['port_meter']['desired_ports'] = sorted(desired)
        defaults = subs.read_defaults(base)
    # 批量修改日期优先沿用已有外购和评分缓存。
    defaults['stats_refresh_minutes'] = 0
    for row in updated:
        load_external(base, row, defaults)
    documents = [render_document(base, row, defaults) for row in updated]
    documents.append((subs.paths(base)['subs'], document))
    with meter.ledger_lock(base, coordinate_nft=True):
        if inputs(base, updated) != original_inputs:
            raise ValueError('生成期间订阅已变更, 请重新应用')
        publish_with_ports(base, documents, current_disabled_set(), desired)
    print(f'已将 {len(raw)} 条订阅的到期日设置为 {value}')


def reset_usage(base, names):
    if Path(base) != PRODUCTION_BASE:
        raise ValueError('实际复位要求受管生产订阅目录')
    with meter.ledger_lock(base, coordinate_nft=True):
        document = meter.read_document(base)
        raw = document['subscriptions']
        wanted = set(names)
        selected = [row for row in raw if row['name'] in wanted]
        if len(selected) != len(wanted):
            raise ValueError('所选订阅已变更, 请返回菜单重新选择')
        if not document['port_meter']['baselines']:
            raise ValueError('缺少有效的 nft 计量基线, 复位已取消')
        original_inputs = inputs(base, selected)
        snapshot = meter.nft_json("list", "table", "inet", "clash_subs")
        meter.account(document, snapshot, datetime.now().astimezone(), meter.boot_id(), selected=wanted, reset=True)
        defaults = subs.read_defaults(base)

    defaults['stats_refresh_minutes'] = 0
    documents = []
    for row in selected:
        candidate = subs._normalize_sub(row.copy(), defaults)
        load_external(base, candidate, defaults)
        documents.append(render_document(base, candidate, defaults))

    with meter.ledger_lock(base, coordinate_nft=True):
        if inputs(base, selected) != original_inputs:
            raise ValueError('生成期间订阅已变更, 请重新复位')
        original = current_disabled_set()
        desired = original.copy()
        for row in selected:
            if row['disabled']:
                desired.add(row['port'])
            else:
                desired.discard(row['port'])
        document['port_meter']['desired_ports'] = sorted(desired)
        documents.append((subs.paths(base)['subs'], document))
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
        if args.command == 'expire-all':
            set_expiry(base, args.date, args.apply)
        else:
            reset_usage(base, args.names)
    except ValueError as exc:
        parser.exit(1, f'{exc}\n')
    except (OSError, subprocess.SubprocessError):
        parser.exit(1, '无法读取或更新订阅与计量端口，请核对运行状态\n')


if __name__ == '__main__':
    sys.exit(main())
