#!/usr/bin/env python3
"""目标 Clash 运行事务. Caddy、FRP、AI 和源机由各自入口管理."""

import argparse
import configparser
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import http.client
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time

import yaml

import migration_caddyfile as durable
from migration_delta import MANIFEST, manifest as read_manifest, members, open_archive
from migration_proxy_local import check_singbox, generator
import migration_proxy_meter as meter
from migration_proxy_prepare import BASE, private, sha256
from migration_proxy_stage import check_clash


SUBS = Path('/opt/ai-stack/clash')
SINGBOX = Path('/etc/sing-box/config.json')
SYSTEMD = Path('/etc/systemd/system')
ONLINE = BASE / 'incoming/artifact.tar'
PORTS = {13443, 13444, 13445, 13446, 13447}
NATIVE = ('clash-subs-serve.service', 'clash-subs-stats.service', 'clash-subs-stats.timer')
METER = 'howe-clash-subs-runtime-meter.service'
DROP_IN = SYSTEMD / 'sing-box.service.d/howe-clash-runtime-meter.conf'
REPO = Path(__file__).resolve().parent
MAX_METER_AGE = 3600


class RuntimeErrorSafe(Exception):
    pass


def require(condition, message):
    if not condition:
        raise RuntimeErrorSafe(message)


def command(*args, stdin=None, timeout=25):
    result = subprocess.run(args, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)
    require(result.returncode == 0, f'{Path(args[0]).name} {args[1]} 执行失败')
    return result.stdout


def systemctl(*args):
    return command('systemctl', *args).decode().strip()


def unit(name):
    fields = 'LoadState,ActiveState,UnitFileState,MainPID,FragmentPath,DropInPaths'
    raw = subprocess.run(['systemctl', 'show', '--all', '--property=' + fields, name],
                         capture_output=True, check=False, timeout=15)
    fields = dict(line.split('=', 1) for line in raw.stdout.decode().splitlines())
    require(raw.returncode == 0 or fields.get('LoadState') == 'not-found', 'systemd 单元状态无法确认')
    return fields


def nft_table():
    records = json.loads(command('nft', '-j', 'list', 'tables'))['nftables']
    names = {item['table']['name'] for item in records if item.get('table', {}).get('family') == 'inet'}
    require(not any(name.startswith('clash_quota_') for name in names), '目标存在独立配额规则, 当前接管不覆盖它')
    if 'clash_subs' in names:
        return command('nft', '-a', '-j', 'list', 'table', 'inet', 'clash_subs')
    return None


def package_ports(package):
    config = json.loads((package / 'singbox.json').read_bytes())
    ports = {entry['listen_port'] for entry in config['inbounds'] if entry['type'] == 'anytls'}
    require(bool(ports) and ports <= PORTS, '代理包的监听端口超出受管范围')
    return ports


def meter_ports(raw, ports=PORTS):
    objects = json.loads(raw)['nftables']
    names = {item['counter']['name'] for item in objects if 'counter' in item}
    expected = {f'c-{direction}-{port}' for port in ports for direction in ('in', 'out')}
    return ports if names == expected else set()


def listeners(expected, *, base):
    owners = {}
    for row in command('ss', '-H', '-lntp').decode().splitlines():
        fields = row.split(maxsplit=5)
        port = int(fields[3].rsplit(':', 1)[1])
        if port in expected:
            pids = set(re.findall(r'pid=(\d+)', fields[5])) if len(fields) == 6 else set()
            require(pids == {expected[port]}, '有范围内目标端口由未核对的进程持有')
            if port == 13888:
                require(fields[3] == '127.0.0.1:13888', '订阅监听必须局限回环')
            owners[port] = True
    require(set(owners) == set(expected), '目标端口尚未全部就绪')
    if base:
        require('13888' not in {row.split()[3].rsplit(':', 1)[1] for row in command('ss', '-H', '-lnt').decode().splitlines()},
                '目标 13888 已占用')


def tree_hash(root):
    if not root.exists() and not root.is_symlink():
        return None
    require(root.is_dir() and not root.is_symlink(), '代理目录不是实际目录')
    found = {}
    for path in sorted([root, *root.rglob('*')]):
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode), '代理范围存在链接或特殊文件')
        found[path.relative_to(root).as_posix()] = [info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode),
                                                        sha256(path) if path.is_file() else None]
    return hashlib.sha256(json.dumps(found, sort_keys=True).encode()).hexdigest()


def sync_tree(root):
    for folder, _, files in os.walk(root, topdown=False):
        for name in files:
            with (Path(folder) / name).open('rb') as stream:
                os.fsync(stream.fileno())
        durable.sync_directory(Path(folder))


def regular(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
            '受管文件不是 root 管理的普通文件')
    return info


def baseline():
    meter.assert_no_shared(SUBS)
    sing = unit('sing-box.service')
    require(sing['ActiveState'] == 'active' and sing['UnitFileState'] == 'enabled' and not sing['DropInPaths']
            and sing['FragmentPath'] == str(SYSTEMD / 'sing-box.service'), '目标旧 sing-box 服务不符合普通受管入口')
    regular(SYSTEMD / 'sing-box.service')
    actual = systemctl('show', 'sing-box.service', '--property=ExecStart', '--value')
    require('argv[]=/usr/local/bin/sing-box run -c /etc/sing-box/config.json ;' in actual, '目标旧 sing-box 启动入口不符')
    require(systemctl('show', 'sing-box.service', '--property=User', '--value') in ('', 'root'),
            '目标 sing-box 用户与原受管服务不同')
    for name in (*NATIVE, METER):
        require(unit(name)['LoadState'] == 'not-found' and not (SYSTEMD / name).is_symlink()
                and not (SYSTEMD / name).exists(), '目标已有同名订阅、计量或辅助单元')
    require(not DROP_IN.exists() and not DROP_IN.is_symlink() and nft_table() is None, '目标已有同名持久计量配置')
    listeners(dict.fromkeys(PORTS, sing['MainPID']), base=True)
    info = regular(SINGBOX)
    return {'singbox': sha256(SINGBOX), 'singbox_unit': sha256(SYSTEMD / 'sing-box.service'),
            'singbox_mode': stat.S_IMODE(info.st_mode), 'singbox_owner': [info.st_uid, info.st_gid],
            'subscriptions': tree_hash(SUBS)}


def validated_units(artifact):
    with open_archive(artifact) as archive:
        entries = members(archive)
        raw, records = read_manifest(archive, entries)
        require(json.loads(raw)['kind'] == 'online-preservation', '订阅单元来源不是已知在线保全包')
        selected = {}
        for name in NATIVE:
            member = 'units/' + name
            require(member in entries and records[member]['size'] == entries[member].size <= 16384, '缺少源受管订阅单元')
            with archive.extractfile(entries[member]) as stream:
                data = stream.read()
            require(hashlib.sha256(data).hexdigest() == records[member]['sha256'], '源受管订阅单元摘要不同')
            config = configparser.ConfigParser(interpolation=None)
            config.optionxform = str
            config.read_string(data.decode())
            allowed = {'Unit': {'Description', 'After'}, 'Install': {'WantedBy'}}
            if name.endswith('.timer'):
                allowed['Timer'] = {'OnCalendar', 'Persistent', 'OnBootSec', 'OnUnitActiveSec', 'AccuracySec'}
                require(config.get('Install', 'WantedBy') == 'timers.target', '订阅计量的启用点异常')
            else:
                allowed['Service'] = {'Type', 'ExecStart', 'Restart', 'RestartSec'}
                base = str(SUBS)
                run = ['/usr/bin/python3', f'{base}/clash_subs_stats.py', '--base', base, '--clash-subs', f'{base}/clash_subs.py']
                target = run[:4]
                expected = [target, run, run + ['--refresh-quality']]
                if name == NATIVE[0]:
                    expected = [['/usr/bin/python3', f'{base}/clash_subs_serve.py', '--base', base,
                                 '--stats-py', f'{base}/clash_subs_stats.py', '--clash-subs', f'{base}/clash_subs.py',
                                 '--listen', '127.0.0.1', '--port', '13888']]
                    target = [arg for arg in expected[0] if arg not in ('--stats-py', f'{base}/clash_subs_stats.py')]
                    expected.append(target)
                    require(config.get('Install', 'WantedBy') == 'multi-user.target', '订阅服务的启用点异常')
                require(shlex.split(config.get('Service', 'ExecStart')) in expected, '源订阅单元并非受管监听或计量入口')
            require(not config.defaults() and all(section in allowed and set(config[section]).issubset(allowed[section])
                                                    for section in config.sections()), '受管订阅单元含额外指令')
            if name.endswith('.timer'):
                config['Timer'] = {'OnCalendar': '*-*-* *:00/10:00', 'Persistent': 'true',
                                   'OnBootSec': '2min', 'AccuracySec': '15s'}
            else:
                config['Service']['ExecStart'] = shlex.join(target)
            unit = io.StringIO()
            config.write(unit, space_around_delimiters=False)
            selected[name] = unit.getvalue().encode()
    return selected


def package_manifest(package):
    private(package, directory=True)
    path = package / 'manifest.json'
    private(path)
    data = json.loads(path.read_bytes())
    require(data['format'] == 1 and data['machine'] == sha256(Path('/etc/machine-id')), '目标运行事务身份不符')
    for name, digest in data['files'].items():
        require(re.fullmatch(r'[A-Za-z0-9._-]+', name), '运行事务文件名称异常')
        item = package / name
        private(item)
        require(sha256(item) == digest, '目标运行事务文件摘要不符')
    require(tree_hash(package / 'subscriptions') == data['candidate_subscriptions'], '目标候选订阅树摘要不符')
    require(tree_hash(package / 'tools') == data['tools'], '独立回退实现的摘要不符')
    return data, sha256(path)


def meter_fresh(receipt):
    captured = receipt['captured_at_epoch']
    require(type(captured) is int and 0 <= int(time.time()) - captured <= MAX_METER_AGE,
            '源订阅账本已过期或来自未来，须重新取证与准备')


def checked_meter_stage(stage, source, subscriptions, local):
    private(stage, directory=True)
    require(stage.parent == BASE and set(path.name for path in stage.iterdir()) == {
        'meter.json', 'subs.yaml', '.nft_state.yaml', 'clash-subs.nft'}, '目标临时计量包内容异常')
    receipt_raw = meter.private_bytes(stage / 'meter.json', 16384, private=True)
    receipt = json.loads(receipt_raw)
    require(re.fullmatch(r'[0-9a-f]{64}', source) and source != meter.machine() and receipt['source_machine'] == source
            and receipt['target_machine'] == meter.machine() and receipt['format'] == 1
            and receipt['kind'] == 'target-meter-provisional-zero' and receipt['final_clash_metering'] is False
            and receipt['source_tail_bytes'] is None and re.fullmatch(r'[0-9a-f]{64}', receipt['source_subs_sha256']),
            '临时计量回执与已核对源或目标身份不符')
    meter_fresh(receipt)
    ledger = meter.private_bytes(stage / 'subs.yaml', meter.LIMIT, private=True)
    sidecar = meter.private_bytes(stage / '.nft_state.yaml', meter.LIMIT, private=True)
    require(meter.digest(ledger) == receipt['subs_sha256'] and meter.digest(sidecar) == receipt['nft_state_sha256'],
            '临时订阅账本或零起计数旁账摘要不符')
    _, actual = meter.records(ledger)
    expected_document, _ = meter.merge((subscriptions / 'subs.yaml').read_bytes(), ledger,
                                       ipaddress.ip_address(local['target_exit']))
    require(yaml.safe_load(ledger) == expected_document and len(actual) == receipt['account_count']
            and {row['port'] for row in actual.values()} == PORTS
            and sum(row['usage']['total_bytes'] for row in actual.values()) == receipt['persisted_total_bytes']
            and sum(row['usage']['period_bytes'] for row in actual.values()) == receipt['persisted_period_bytes']
            and sorted(row['port'] for row in actual.values() if row['disabled']) == receipt['disabled_ports'],
            '临时订阅账本与原隔离会话或持久用量回执不符')
    counters = {f'c-{direction}-{port}': 0 for direction in ('in', 'out') for port in PORTS}
    require(sorted(counters) == receipt['counter_names'] and meter.historical_counters(sidecar) == counters
            and yaml.safe_load(sidecar) == {'counters': counters, 'last_at': None}, '临时计量计数未验证为零')
    return receipt_raw, ledger, sidecar, meter.private_bytes(stage / 'clash-subs.nft', meter.LIMIT, private=True)


def prepare(candidate, package, meter_stage, source):
    private(candidate, directory=True)
    private(package.parent, directory=True)
    require(package.parent == BASE and re.fullmatch(r'[a-zA-Z0-9._-]+', package.name)
            and not package.exists() and not package.is_symlink(), '目标运行保护包路径异常')
    old = baseline()
    root = candidate / 'root'
    ports, _, _, _ = check_clash(root)
    require(ports == PORTS, '候选端口不同于已确认的五个替换端口')
    local = json.loads((candidate / 'local-check.json').read_bytes())
    require(local['format'] == 1 and local['final_clash_metering'] is False, '候选不是已核验的目标预演')
    units = validated_units(ONLINE)
    with tempfile.TemporaryDirectory(prefix='.proxy-runtime-', dir=BASE) as temp:
        scratch = Path(temp)
        check_singbox(root, scratch)
        staging = scratch / 'runtime'
        staging.mkdir(mode=0o700)
        subscriptions = staging / 'subscriptions'
        tree_hash(root / 'opt/ai-stack/clash')
        shutil.copytree(root / 'opt/ai-stack/clash', subscriptions)
        subscriptions.chmod(0o700)
        receipt, ledger, sidecar, rules = checked_meter_stage(meter_stage, source, subscriptions, local)
        (staging / 'meter.json').write_bytes(receipt)
        (subscriptions / 'subs.yaml').write_bytes(ledger)
        (subscriptions / '.nft_state.yaml').write_bytes(sidecar)
        for name in ('subs.yaml', '.nft_state.yaml'):
            (subscriptions / name).chmod(0o600)
        for script in ('clash_subs.py', 'clash_subs_stats.py', 'clash_subs_serve.py',
                       'clash_port_meter.py', 'clash_host_meter.py'):
            shutil.copyfile(REPO / 'doc' / script, subscriptions / script)
            (subscriptions / script).chmod(0o700)
        tools = staging / 'tools'
        (tools / 'doc').mkdir(parents=True)
        for script in ('migration_proxy_runtime.py', 'migration_caddyfile.py', 'migration_delta.py',
                       'migration_proxy_local.py', 'migration_proxy_meter.py', 'migration_proxy_prepare.py',
                       'migration_proxy_stage.py', 'backup_archive.py'):
            shutil.copyfile(REPO / script, tools / script)
        shutil.copyfile(REPO / 'doc/clash_subs.py', tools / 'doc/clash_subs.py')
        nft = generator('nft-config', base=subscriptions)
        require(nft == rules, '临时计量规则与当前受管生成器输出不同')
        (staging / 'meter.nft').write_bytes(nft)
        command('unshare', '--net', '--', 'nft', '--check', '--file', str(staging / 'meter.nft'))
        (staging / 'previous-singbox.json').write_bytes(SINGBOX.read_bytes())
        (staging / 'previous-singbox.service').write_bytes((SYSTEMD / 'sing-box.service').read_bytes())
        (staging / 'singbox.json').write_bytes((root / 'etc/sing-box/config.json').read_bytes())
        tls_files = {}
        for inbound in json.loads((staging / 'singbox.json').read_bytes())['inbounds']:
            if inbound['type'] == 'anytls':
                for key in ('certificate_path', 'key_path'):
                    path = inbound['tls'][key]
                    require(path.startswith('/var/lib/caddy/'), '需要 Caddy 同一证书缓存的固定路径')
                    tls_files[path] = sha256(root / path.lstrip('/'))
        for name, data in units.items():
            (staging / name).write_bytes(data)
        (staging / 'restore.sh').write_text('#!/bin/bash\nset -eu\n'
            'p=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)\n'
            'exec /usr/bin/python3 -B "$p/tools/migration_proxy_runtime.py" restore "$p"\n', encoding='utf-8')
        record = {'format': 1, 'machine': sha256(Path('/etc/machine-id')), 'baseline': old,
                  'candidate_subscriptions': tree_hash(subscriptions), 'candidate': str(candidate),
                  'ledger_sha256': ledger_hash(subscriptions), 'tools': tree_hash(tools),
                  'tls_files': tls_files, 'source_machine': source,
                  'final_clash_metering': False, 'files': {item.name: sha256(item) for item in staging.iterdir() if item.is_file()}}
        durable.atomic_write(staging / 'manifest.json', json.dumps(record, indent=2).encode())
        require(baseline() == old, '准备期间目标代理基线发生变化')
        sync_tree(staging)
        staging.rename(package)
        durable.sync_directory(BASE)
    return sha256(package / 'manifest.json')


def ledger_hash(base):
    data = yaml.safe_load((base / 'subs.yaml').read_bytes())['subscriptions']
    require(not any('shared_quota' in sub for sub in data), '候选含共享配额账本, 不是当前单主计量范围')
    ledger = sorted((sub['token'], sub['port'], sub['disabled'], sub['usage']) for sub in data)
    return hashlib.sha256(json.dumps(ledger, sort_keys=True, default=str).encode()).hexdigest()


def state(package):
    path = package / 'state.json'
    private(path)
    return json.loads(path.read_bytes())


def save(package, record, phase):
    record['phase'] = phase
    durable.atomic_write(package / 'state.json', json.dumps(record, indent=2).encode())


def owned_file(path, data, mode=0o600):
    require(not path.exists() and not path.is_symlink(), '运行事务路径已被占用')
    durable.atomic_write(path, data, mode)


def meter_files(package):
    exec_start = f'/usr/bin/python3 -B {package}/tools/migration_proxy_runtime.py boot-meter {package}'
    service = ('[Unit]\nDescription=Restore Howe Clash dedicated metering\nAfter=nftables.service\n'
               f'Before={NATIVE[0]} {NATIVE[1]}\n'
               f'[Service]\nType=oneshot\nExecStart={exec_start}\nRemainAfterExit=yes\n')
    drop_in = f'[Unit]\nRequires={METER}\nAfter={METER}\n'
    return {SYSTEMD / METER: service.encode(), DROP_IN: drop_in.encode()}


def arm(package, name, expiry):
    start = f'/usr/bin/python3 -B {package}/tools/migration_proxy_runtime.py restore-auto {package}'
    service = ('[Unit]\nDescription=Howe target Clash rollback\nAfter=network.target\nStartLimitIntervalSec=0\n'
               f'[Service]\nType=oneshot\nExecStart={start}\nRestart=on-failure\nRestartSec=15s\nTimeoutStartSec=240\n')
    timer = f'[Unit]\nDescription=Howe target Clash deadline\n[Timer]\nOnCalendar={expiry:%Y-%m-%d %H:%M:%S} UTC\n' \
             'Persistent=true\nAccuracySec=1s\n[Install]\nWantedBy=timers.target\n'
    for suffix, body in (('service', service), ('timer', timer)):
        owned_file(SYSTEMD / f'{name}.{suffix}', body.encode(), 0o644)
    systemctl('daemon-reload')
    systemctl('enable', '--now', name + '.timer')
    require(systemctl('is-active', name + '.timer') == 'active' and systemctl('is-enabled', name + '.timer') == 'enabled',
            '目标持久回退计时器未就绪')
    durable.sync_directory(SYSTEMD / 'timers.target.wants')


def boot_meter(package):
    package_manifest(package)
    current = state(package)
    require(current['phase'] in ('applying', 'active', 'accepted') and current['meter_introduced'], '计量服务的事务状态无效')
    initialize = not current['meter_verified']
    ports = package_ports(package)
    fd = os.open(meter.LOCK, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    os.close(fd)
    table = nft_table()
    if table is None:
        require(not SUBS.is_symlink() and SUBS.stat().st_ino == current['new_inode'], '计量目录与已装候选不符')
        with meter.stats_lock():
            if initialize:
                rules = (package / 'meter.nft').read_bytes()
            else:
                # 内核表因重启消失时, 从当前账本重建, 持久用量及原始零快照均保留。
                rules = generator('nft-config', base=SUBS)
                initial = package / 'subscriptions' / '.nft_state.yaml'
                document, rows = meter.records((SUBS / 'subs.yaml').read_bytes())
                require({row['port'] for row in rows.values()} == ports, '重启时当前记账端口与事务范围不同')
                if 'port_meter' not in document:
                    durable.atomic_write(SUBS / '.nft_state.yaml', initial.read_bytes())
            command('nft', '-f', '-', stdin=rules)
        table = nft_table()
    require(table is not None and meter_ports(table, ports) == ports, '专用计量表端口不符')
    if initialize:
        meter.target_check(package)


def subscription_responds():
    conn = http.client.HTTPConnection('127.0.0.1', 13888, timeout=5)
    try:
        conn.request('GET', '/sub/00000000000000000000000000000000/clash.yaml')
        require(conn.getresponse().status == 404, '订阅服务未拒绝无效令牌')
    finally:
        conn.close()


def active(package):
    require(sha256(SINGBOX) == sha256(package / 'singbox.json'), '运行的 sing-box 配置偏离候选')
    sing = unit('sing-box.service')
    serve = unit(NATIVE[0])
    require(sing['ActiveState'] == serve['ActiveState'] == 'active' and unit(NATIVE[2])['ActiveState'] == 'active'
            and unit(METER)['ActiveState'] == 'active', '目标代理、订阅或计量服务未就绪')
    ports = package_ports(package)
    listeners({**dict.fromkeys(ports, sing['MainPID']), 13888: serve['MainPID']}, base=False)
    table = nft_table()
    require(table is not None and meter_ports(table, ports) == ports, '专用计量未就绪')
    subscription_responds()


def cert_cache(package, manifest, approval):
    tx = Path(approval['caddy_transaction'])
    expected = approval['caddy_transaction_sha256']
    require(tx.parent == BASE and re.fullmatch(r'[a-f0-9]{64}', expected), '候选证书事务未明确绑定')
    observed = command('/usr/bin/python3', '-B', str(REPO / 'migration_proxy_caddy.py'), 'check-cache', str(tx)).decode().strip()
    require(observed == f'PROXY_CADDY_CACHE_VERIFIED transaction_sha256={expected}', '目标标准 TLS 缓存尚未验收')
    verify_runtime_certificate(package, manifest)


def verify_runtime_certificate(package, manifest):
    require(manifest['tls_files'] and all(sha256(Path(path)) == digest for path, digest in manifest['tls_files'].items()),
            '运行时 TLS 缓存与已验证源证书字节不同')
    for inbound in json.loads((package / 'singbox.json').read_bytes())['inbounds']:
        if inbound['type'] != 'anytls':
            continue
        tls = inbound['tls']
        openssl = command('openssl', 'x509', '-in', tls['certificate_path'], '-pubkey', '-noout')
        require(openssl == command('openssl', 'pkey', '-in', tls['key_path'], '-pubout'), '实际 sing-box 证书与私钥不匹配')
    command('sing-box', 'check', '-c', str(package / 'singbox.json'))


def apply(package, manifest, digest, approval_path):
    private(approval_path)
    approval = json.loads(approval_path.read_bytes())
    require(approval['transaction_sha256'] == digest and approval['verified_source_ledger_sha256'] == manifest['ledger_sha256']
            and all(approval.get(key) is True for key in ('independent_management_verified', 'backup_line_verified',
                    'client_config_saved', 'recovery_instructions_delivered', 'retire_target_old_test_confirmed',
                    'source_ledger_fresh_and_counter_boundary_verified')), '需要本次独立回退、旧目标退役和源账本批准')
    expiry = datetime.fromisoformat(approval['rollback_at'])
    require(expiry.tzinfo is not None and 60 <= (expiry - datetime.now(timezone.utc)).total_seconds() <= 86400,
            '恢复期限须带时区且为未来 60 秒至 24 小时')
    require(not (package / 'state.json').exists() and baseline() == manifest['baseline'], '目标激活前的原状态发生变化')
    meter_fresh(json.loads((package / 'meter.json').read_bytes()))
    cert_cache(package, manifest, approval)
    activate(package, digest, expiry, Path(approval['caddy_transaction']), approval['caddy_transaction_sha256'])


def activate(package, digest, expiry, caddy_package, caddy_digest):
    require(caddy_package.parent == BASE and re.fullmatch(r'[A-Za-z0-9._-]+', caddy_package.name)
            and re.fullmatch(r'[a-f0-9]{64}', caddy_digest), '回退保护需要绑定同一次 HTTPS 事务')
    serial = digest[:16]
    current = {'phase': 'arming', 'unit': 'howe-clash-runtime-revert-' + serial, 'transaction': digest,
               'caddy_package': str(caddy_package), 'caddy_transaction': caddy_digest,
               'rollback_epoch': int(expiry.timestamp()),
               'previous': str(SUBS.parent / ('.howe-clash-original-' + serial)), 'meter_introduced': False,
               'meter_verified': False,
               'new_inode': None, 'retained': str(SUBS.parent / ('.howe-clash-retained-' + serial))}
    require(all(not (path.exists() or path.is_symlink()) for path in map(Path, (current['previous'], current['retained']))), '已存在同名回退资产')
    save(package, current, 'arming')
    arm(package, current['unit'], expiry.astimezone(timezone.utc))
    save(package, current, 'applying')
    systemctl('stop', 'sing-box.service')
    if SUBS.exists():
        SUBS.rename(current['previous'])
        durable.sync_directory(SUBS.parent)
    with tempfile.TemporaryDirectory(prefix='.howe-clash-install-', dir=SUBS.parent) as temporary:
        copy = Path(temporary) / 'subscriptions'
        shutil.copytree(package / 'subscriptions', copy)
        current['new_inode'] = copy.stat().st_ino
        sync_tree(copy)
        save(package, current, 'applying')
        copy.rename(SUBS)
        durable.sync_directory(SUBS.parent)
    durable.atomic_write(SINGBOX, (package / 'singbox.json').read_bytes(), 0o600, (0, 0))
    for name in NATIVE:
        owned_file(SYSTEMD / name, (package / name).read_bytes(), 0o644)
    DROP_IN.parent.mkdir(mode=0o755, exist_ok=True)
    for path, data in meter_files(package).items():
        owned_file(path, data, 0o644)
    require(nft_table() is None, '新建目标计量表前发现同名计量')
    current['meter_introduced'] = True
    save(package, current, 'applying')
    systemctl('daemon-reload')
    if unit(NATIVE[1])['ActiveState'] == 'failed':
        systemctl('reset-failed', NATIVE[1])
    systemctl('start', METER)
    current['meter_verified'] = True
    save(package, current, 'applying')
    systemctl('start', 'sing-box.service')
    systemctl('enable', '--now', NATIVE[0], NATIVE[2])
    deadline = time.monotonic() + 20
    while True:
        try:
            active(package)
            break
        except (RuntimeErrorSafe, OSError, http.client.HTTPException):
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)
    save(package, current, 'active')


def mark_cutover_ready(package, digest, caddy_package, caddy_digest):
    """仅在节点、计量和订阅路由全部就绪后封存交给外部切换的状态。"""
    current = state(package)
    require(current['phase'] == 'active' and current['transaction'] == digest and current['meter_verified']
            and current['caddy_package'] == str(caddy_package) and current['caddy_transaction'] == caddy_digest,
            '目标运行事务与本次 HTTPS 发布未匹配')
    private(caddy_package, directory=True)
    receipt = caddy_package / 'state.json'
    private(receipt)
    web = json.loads(receipt.read_bytes())
    require(web['phase'] == 'applied' and web['runtime_package'] == str(package)
            and web['runtime_transaction_sha256'] == digest and web['transaction_sha256'] == caddy_digest,
            '正式订阅路由尚未加载或两项事务不同')
    active(package)
    require(time.time() < min(current['rollback_epoch'], web['rollback_epoch']),
            '两项本机检查完成时保护窗口已经到期')
    current['cutover_ready'] = True
    save(package, current, 'active')


def restore(package, manifest, digest, automatic=False):
    current = state(package)
    require(current['transaction'] == digest, '运行回退事务身份变化')
    if current['phase'] == 'restored' or automatic and current['phase'] == 'accepted':
        return
    if automatic and current['phase'] == 'active' and current.get('cutover_ready') is True:
        print('TARGET_PROXY_RETAINED_AWAITING_CLIENT_ACCEPTANCE')
        return
    require(current['phase'] in ('arming', 'applying', 'active', 'accepted', 'restoring'), '运行回退状态异常')
    require(sha256(SYSTEMD / 'sing-box.service') == manifest['baseline']['singbox_unit']
            and sha256(SINGBOX) in {manifest['baseline']['singbox'], sha256(package / 'singbox.json')}, '目标代理出现外部配置漂移')
    paths = {**{SYSTEMD / name: (package / name).read_bytes() for name in NATIVE}, **meter_files(package)}
    for path, body in paths.items():
        if path.exists() or path.is_symlink():
            regular(path)
            require(path.read_bytes() == body, '目标已受管单元出现外部变化')
    if current['phase'] == 'arming':
        require(baseline() == manifest['baseline'], '激活前的原代理已发生变化')
        save(package, current, 'restored')
        return
    save(package, current, 'restoring')
    for name in (NATIVE[2], NATIVE[0]):
        if (SYSTEMD / name).exists():
            systemctl('disable', '--now', name)
    if (SYSTEMD / NATIVE[1]).exists():
        systemctl('stop', NATIVE[1])
    systemctl('stop', 'sing-box.service')
    if (SYSTEMD / METER).exists():
        systemctl('stop', METER)
    table = nft_table()
    ports = package_ports(package)
    previous, retained = Path(current['previous']), Path(current['retained'])
    if SUBS.exists() and current['new_inode'] == SUBS.stat().st_ino:
        require(not retained.exists() and not retained.is_symlink(), '已存在同名计量保留目录')
        if table is not None:
            require(current['meter_introduced'] and meter_ports(table, ports) == ports, '目标新计量表身份不能确认')
            command('/usr/bin/python3', '-B', str(SUBS / 'clash_subs.py'), '--base', str(SUBS),
                    'usage-from-nft', '--json', '-', stdin=table)
        SUBS.rename(retained)
        durable.sync_directory(SUBS.parent)
    if table is not None:
        require(current['meter_introduced'] and meter_ports(table, ports) == ports, '拒绝清除不属于本次的计量表')
        command('nft', 'delete', 'table', 'inet', 'clash_subs')
    if previous.exists():
        require(not SUBS.exists() and tree_hash(previous) == manifest['baseline']['subscriptions'], '原目标订阅快照校验失败')
        previous.rename(SUBS)
        durable.sync_directory(SUBS.parent)
    require(tree_hash(SUBS) == manifest['baseline']['subscriptions'], '原目标订阅状态尚未恢复')
    durable.atomic_write(SINGBOX, (package / 'previous-singbox.json').read_bytes(), manifest['baseline']['singbox_mode'],
                         tuple(manifest['baseline']['singbox_owner']))
    for path in paths:
        path.unlink(missing_ok=True)
    systemctl('daemon-reload')
    systemctl('start', 'sing-box.service')
    require(baseline() == manifest['baseline'], '原目标测试代理尚未恢复')
    save(package, current, 'restored')


@contextmanager
def operation_lock():
    import fcntl
    private(BASE, directory=True)
    fd = os.open(BASE / 'target-proxy-runtime.lock', os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'r+b') as file:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def seal_local_access(package, digest):
    current = state(package)
    require(current['transaction'] == digest and current['phase'] in ('active', 'accepted')
            and not SUBS.is_symlink() and SUBS.stat().st_ino == current['new_inode']
            and SUBS.stat().st_uid == 0, '目标代理运行目录未匹配本次事务')
    for name in ('sing-box.service', NATIVE[0], NATIVE[1], METER):
        require(systemctl('show', name, '--property=User', '--value') in ('', 'root'),
                '目标服务用户无法读取私有账本和配置')
    active(package)
    SUBS.chmod(0o700)
    for path in (SINGBOX, SUBS / 'subs.yaml', SUBS / '.nft_state.yaml'):
        regular(path)
        path.chmod(0o600)
    active(package)
    print('TARGET_PROXY_FILES_PRIVATE')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'check', 'apply', 'status', 'restore', 'restore-auto', 'accept',
                                          'boot-meter', 'seal-local-access', 'mark-cutover-ready'))
    parser.add_argument('package', type=Path)
    parser.add_argument('--candidate', type=Path, default=BASE / 'proxy-local')
    parser.add_argument('--meter-stage', type=Path)
    parser.add_argument('--source-sha256')
    parser.add_argument('--approval', type=Path)
    parser.add_argument('--caddy-package', type=Path)
    parser.add_argument('--caddy-sha256')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        require(os.geteuid() == 0 and args.package.parent == BASE and re.fullmatch(r'[A-Za-z0-9._-]+', args.package.name), '运行事务要求目标 root 私有包')
        if args.action == 'boot-meter':
            boot_meter(args.package)
            return
        with operation_lock():
            if args.action == 'prepare':
                require(args.meter_stage is not None and args.source_sha256 is not None,
                        '准备需要独立核验源身份和目标临时计量包')
                digest = prepare(args.candidate, args.package, args.meter_stage, args.source_sha256)
                print(f'TARGET_PROXY_RUNTIME_PREPARED transaction_sha256={digest}')
                return
            manifest, digest = package_manifest(args.package)
            if args.action == 'check':
                require(baseline() == manifest['baseline'], '目标快照已过时')
                receipt = json.loads((args.package / 'meter.json').read_bytes())
                meter_fresh(receipt)
                print(f'TARGET_PROXY_RUNTIME_CHECKED transaction_sha256={digest} ledger_sha256={manifest["ledger_sha256"]} '
                      f'source_subs_sha256={receipt["source_subs_sha256"]}')
            elif args.action == 'apply':
                require(args.approval is not None, '运行启用缺少批准')
                apply(args.package, manifest, digest, args.approval)
                print(f'TARGET_PROXY_RUNTIME_ACTIVE transaction_sha256={digest}')
            elif args.action == 'status':
                current = state(args.package)
                require(current['phase'] in ('active', 'accepted') and current['transaction'] == digest
                        and current['meter_verified'], '目标事务尚未运行')
                active(args.package)
                print(f'TARGET_PROXY_RUNTIME_ACTIVE transaction_sha256={digest}')
            elif args.action in ('restore', 'restore-auto'):
                restore(args.package, manifest, digest, args.action == 'restore-auto')
                print('TARGET_PROXY_RUNTIME_RESTORE_HANDLED')
            elif args.action == 'seal-local-access':
                seal_local_access(args.package, digest)
            elif args.action == 'mark-cutover-ready':
                require(args.caddy_package is not None and args.caddy_sha256 is not None, '缺少订阅 HTTPS 事务')
                mark_cutover_ready(args.package, digest, args.caddy_package, args.caddy_sha256)
                print('TARGET_PROXY_CUTOVER_READY')
            else:
                require(args.approval is not None, '结束保护缺少客户端验收')
                private(args.approval)
                confirmation = json.loads(args.approval.read_bytes())
                current = state(args.package)
                require(current['transaction'] == digest
                        and (current['phase'] == 'accepted' or
                             current['phase'] == 'active' and current.get('cutover_ready') is True)
                        and confirmation['transaction_sha256'] == digest
                        and confirmation['actual_client_subscription_and_proxy_verified'] is True, '实际客户端尚未验收本次订阅及线路')
                active(args.package)
                save(args.package, current, 'accepted')
                systemctl('disable', '--now', current['unit'] + '.timer')
                print('TARGET_PROXY_RUNTIME_ACCEPTED')
    except RuntimeErrorSafe as exc:
        parser.exit(1, f'目标代理运行事务失败: {exc}\n')
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, http.client.HTTPException, RuntimeError):
        parser.exit(1, '目标代理运行事务失败，检查阶段并保留自动恢复。\n')


if __name__ == '__main__':
    main()
