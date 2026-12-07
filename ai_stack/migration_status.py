#!/usr/bin/env python3
"""在目标 VPS 复核迁入服务、自动备份和仍待外部验收的保护。"""

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

from migration_lease import private_bytes
from migration_proxy_caddy import caddy, current, read_package
from migration_proxy_runtime import BASE, METER


def run(*args, timeout=25):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=True)


def unit_state(unit):
    result = subprocess.run(
        ['systemctl', 'show', unit, '-p', 'LoadState', '-p', 'ActiveState', '-p', 'NextElapseUSecRealtime'],
        capture_output=True, text=True, timeout=8,
    )
    values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    if values.get('LoadState') == 'not-found':
        return 'not-found', ''
    result.check_returncode()
    return values['ActiveState'], values.get('NextElapseUSecRealtime', '')


def systemd_package(unit, script, action):
    raw = run('systemctl', 'show', unit, '-p', 'ExecStart', '--value', timeout=8).stdout
    match = re.search(r'argv\[\]=(.*?) ;', raw)
    if not match:
        raise ValueError('无法识别受管 systemd 启动配置')
    argv = shlex.split(match[1])
    if len(argv) != 5 or argv[:2] != ['/usr/bin/python3', '-B'] or argv[3] != action:
        raise ValueError('受管 systemd 启动配置与迁移入口不匹配')
    package = Path(argv[4])
    expected_script = package / 'tools' / script if action == 'boot-meter' else package / script
    if package.parent != BASE or package.resolve(strict=True) != package or Path(argv[2]) != expected_script:
        raise ValueError('迁移包路径与现用服务不匹配')
    return package


def package_state(package):
    return json.loads(private_bytes(package / 'state.json', 8192))


def caddy_package(runtime_hash):
    result = run('systemctl', 'list-unit-files', 'howe-proxy-caddy-recovery-*.service',
                 '--no-legend', '--no-pager', timeout=8)
    candidates = []
    for row in result.stdout.splitlines():
        unit = row.split()[0]
        if re.fullmatch(r'howe-proxy-caddy-recovery-[0-9a-f]{16}\.service', unit):
            package = systemd_package(unit, 'migration_proxy_caddy.py', 'restore-auto')
            state = package_state(package)
            if state.get('runtime_transaction_sha256') == runtime_hash and state.get('phase') in ('applied', 'accepted'):
                candidates.append((package, state))
    if len(candidates) != 1:
        raise ValueError('未找到唯一匹配现用 Clash 的 HTTPS 事务')
    return candidates[0]


def verify_clash(stack):
    package = systemd_package(METER, 'migration_proxy_runtime.py', 'boot-meter')
    state = package_state(package)
    run(sys.executable, '-B', str(stack / 'migration_proxy_runtime.py'), 'status', str(package), timeout=32)
    web, web_state = caddy_package(state['transaction'])
    record, digest, payloads = read_package(web)
    if web_state.get('transaction_sha256') != digest or current(record, payloads)[4:6] != ('after', 'after'):
        raise ValueError('Clash 公网入口与签封方案不同')
    protection = []
    ready = state.get('cutover_ready') is True
    for label, item in (('节点和计量', state), ('订阅 HTTPS', web_state)):
        timer = item['unit'] + '.timer'
        status, deadline = unit_state(timer)
        accepted = item['phase'] == 'accepted'
        if status != ('inactive' if accepted else 'active'):
            raise ValueError(f'{label}回退计时器与事务状态不一致')
        protection.append({'scope': label, 'awaiting_client_acceptance': not accepted,
                           'rollback_timer': status, 'rollback_deadline': deadline,
                           'preserve_live_on_expiry': ready})
    return protection


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json', action='store_true', help='以 JSON 输出本机结果')
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.exit(1, '迁移验收需要以 root 读取私有恢复记录\n')
    stack = Path(__file__).resolve().parent
    report = {}
    for name, script, action in (('AI', 'migration_target_ai.py', 'verify-live'),
                                 ('FRP 服务端', 'migration_frps.py', 'status')):
        try:
            run(sys.executable, '-B', str(stack / script), action, timeout=45)
            report[name] = {'local_check': 'passed'}
        except (OSError, subprocess.SubprocessError):
            report[name] = {'local_check': 'failed', 'verification_entry': f'{script} {action}'}
    try:
        report['Clash'] = {'local_check': 'passed', 'protection': verify_clash(stack)}
    except (caddy.FenceError, ValueError, OSError, KeyError, subprocess.SubprocessError):
        report['Clash'] = {'local_check': 'failed', 'verification_entry': '核对现用计量单元及两份 Clash 事务'}
    try:
        report['自动备份'] = {'timer': unit_state('howe-backup.timer')[0]}
    except (OSError, KeyError, subprocess.SubprocessError):
        report['自动备份'] = {'timer': 'unavailable'}
    report['FRP 服务端']['external_mapping'] = '需从客户端验收'
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for name, result in report.items():
            if 'timer' in result:
                statuses = {'active': '定时器已启用', 'inactive': '定时器未运行', 'not-found': '未部署定时器'}
                print(f"{name}  {statuses.get(result['timer'], '状态待核实')}")
                continue
            label = '本机核验通过' if result['local_check'] == 'passed' else '本机核验失败'
            print(f'{name}  {label}')
            if result.get('verification_entry'):
                print(f"  {result['verification_entry']}")
            for item in result.get('protection', []):
                if not item['awaiting_client_acceptance']:
                    detail = '外部验收已确认'
                elif item['preserve_live_on_expiry']:
                    detail = '等待客户端验收，到期保留正式服务'
                else:
                    detail = '等待客户端验收，自动回退至 ' + item['rollback_deadline']
                print(f"  {item['scope']}  {detail}")
            if result.get('external_mapping'):
                print(f"  实际映射  {result['external_mapping']}")
    return int(any(data.get('local_check') == 'failed' for data in report.values()))


if __name__ == '__main__':
    sys.exit(main())
