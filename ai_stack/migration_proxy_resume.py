#!/usr/bin/env python3
"""从本机已回退的正式 Clash 账本准备并启用一组新事务。"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile

import yaml

from clash_subscription_manage import has_ip_endpoint
import migration_caddyfile as caddy
import migration_proxy_caddy as sites
import migration_proxy_meter as meter
import migration_proxy_runtime as runtime


BASE = runtime.BASE
SOURCE_RUNTIME = BASE / 'clash-runtime-switch-v2'
SOURCE_CADDY = BASE / 'clash-caddy-switch'


def configuration(previous, subscriptions, node):
    config = json.loads(previous.read_bytes())
    paths = {(row['tls']['certificate_path'], row['tls']['key_path'])
             for row in config['inbounds'] if row['type'] == 'anytls'}
    runtime.require(len(paths) == 1, '旧正式配置的证书路径不唯一')
    cert, key = paths.pop()
    settings = {'base': subscriptions}
    config['inbounds'] = json.loads(runtime.generator(
        'sing-box-inbounds', '--tls-cert', cert, '--tls-key', key, '--server-name', node, **settings))
    config['outbounds'] = json.loads(runtime.generator('sing-box-outbounds', **settings))
    rules = json.loads(runtime.generator('sing-box-route-rules', **settings))
    config['route']['rules'] = [{'action': 'sniff'}, {'protocol': 'dns', 'action': 'hijack-dns'}, *rules]
    return config


def prepare(package, site_package):
    old, old_digest = runtime.package_manifest(SOURCE_RUNTIME)
    saved = runtime.state(SOURCE_RUNTIME)
    runtime.require(saved['phase'] == 'restored' and saved['meter_verified'] and
                    saved['transaction'] == old_digest, '旧运行事务尚未正常回退')
    retained = runtime.SUBS.parent / ('.howe-clash-retained-' + old_digest[:16])
    runtime.private(retained, directory=True)
    runtime.require(Path(saved['retained']) == retained and retained.stat().st_ino == saved['new_inode'],
                    '保留目录身份和已回退事务不匹配')
    old_site, old_site_digest, old_payloads = sites.read_package(SOURCE_CADDY)
    closed = json.loads(sites.private_bytes(SOURCE_CADDY / 'state.json', 8192))
    runtime.require(closed['phase'] == 'restored' and closed['transaction_sha256'] == old_site_digest
                    and closed['runtime_transaction_sha256'] == old_digest
                    and sites.current(old_site, old_payloads)[4:6] == ('before', 'before'),
                    '旧订阅路由没有正常回退或共享 Caddy 已变化')
    issuers = {host: record['issuer'] for host, record in old_site['certificates'].items()}
    expected_cache = {host: (issuer, {}) for host, issuer in issuers.items()}
    account, cache = sites.storage_account(caddy.boot_state(), caddy.live()[0], expected_cache)
    bundles = sites.existing_cache_bundles(cache, account, issuers)
    baseline = runtime.baseline()
    runtime.require(baseline == old['baseline'], '大妈回退后的旧代理基线已有变化')
    for target in (package, site_package):
        runtime.require(not target.exists() and not target.is_symlink(), '请为新事务使用另一个代号')
    retained_hash = runtime.tree_hash(retained)
    with tempfile.TemporaryDirectory(prefix='.clash-resume-', dir=BASE) as temporary:
        scratch = Path(temporary) / 'runtime'
        scratch.mkdir(mode=0o700)
        subscriptions = shutil.copytree(retained, scratch / 'subscriptions')
        ledger = meter.private_bytes(subscriptions / 'subs.yaml', meter.LIMIT, private=True)
        book, rows = meter.records(ledger)
        _, original = meter.records((SOURCE_RUNTIME / 'subscriptions/subs.yaml').read_bytes())
        runtime.require(rows.keys() <= original.keys() and all(row['port'] == original[token]['port']
                        and row['usage']['total_bytes'] >= original[token]['usage']['total_bytes']
                        for token, row in rows.items()), '保留账本的订阅身份、端口或累计用量不匹配')
        ports = {row['port'] for row in rows.values()}
        _, previous, _ = meter.read_ledger(subscriptions)
        historical = meter.historical_counters(previous)
        if 'port_meter' in book:
            del book['port_meter']
            ledger = yaml.safe_dump(book, allow_unicode=True, sort_keys=False).encode()
            runtime.durable.atomic_write(subscriptions / 'subs.yaml', ledger)
        counters = {f'c-{direction}-{port}': 0 for port in ports for direction in ('in', 'out')}
        runtime.require(set(counters) <= historical.keys(), '保留的计量旁账缺少端口')
        node = old_site['roles']['node']
        for token in rows:
            document = yaml.safe_load(meter.private_bytes(subscriptions / 'output' / token / 'clash.yaml',
                                                         meter.LIMIT))
            runtime.require(not any(has_ip_endpoint(proxy) for proxy in document['proxies']),
                            '正式订阅含 IP 连接字段，请先核对保留文件')
        config = configuration(SOURCE_RUNTIME / 'singbox.json', subscriptions, node)
        runtime.require({row['listen_port'] for row in config['inbounds']} == ports,
                        '恢复候选的监听端口和账本不匹配')
        issuer, node_files = bundles[node]
        tls_files = {str(cache / issuer / node / f'{node}.{ext}'): caddy.sha(node_files[ext])
                     for ext in ('crt', 'key')}
        runtime.require(all(set(tls_files) == {row['tls']['certificate_path'], row['tls']['key_path']}
                            for row in config['inbounds']), '运行配置与已核对的目标证书路径不一致')
        runtime.durable.atomic_write(scratch / 'singbox.json', json.dumps(config).encode())
        sidecar = yaml.safe_dump({'counters': counters, 'last_at': None}).encode()
        runtime.durable.atomic_write(subscriptions / '.nft_state.yaml', sidecar)
        receipt = {'format': 1, 'kind': 'target-meter-recovered-zero', 'target_machine': meter.machine(),
                   'final_clash_metering': False, 'subs_sha256': meter.digest(ledger),
                   'nft_state_sha256': meter.digest(sidecar), 'counter_names': sorted(counters),
                   'disabled_ports': sorted(row['port'] for row in rows.values() if row['disabled'])}
        runtime.durable.atomic_write(scratch / 'meter.json', json.dumps(receipt).encode())
        rules = runtime.generator('nft-config', base=subscriptions)
        runtime.durable.atomic_write(scratch / 'meter.nft', rules)
        runtime.command('unshare', '--net', '--', 'nft', '--check', '--file', str(scratch / 'meter.nft'))
        for name in ('restore.sh', 'previous-singbox.json', 'previous-singbox.service', *runtime.NATIVE):
            shutil.copy2(SOURCE_RUNTIME / name, scratch / name)
        tools = shutil.copytree(SOURCE_RUNTIME / 'tools', scratch / 'tools')
        for source in (runtime, meter):
            shutil.copyfile(Path(source.__file__), tools / Path(source.__file__).name)
        restore_all = '#!/bin/bash\nset -u\nresult=0\n'
        for target in (site_package, package):
            restore_all += (f'if [[ -f {shlex.quote(str(target / "state.json"))} ]]; then\n'
                            f'  bash {shlex.quote(str(target / "restore.sh"))} || result=1\nfi\n')
        restore_all += 'exit "$result"\n'
        runtime.durable.atomic_write(scratch / 'restore-all.sh', restore_all.encode())
        runtime.command('bash', '-n', str(scratch / 'restore-all.sh'))
        manifest = {**old, 'baseline': baseline, 'resumed_from': old_digest, 'retained': str(retained),
                    'tls_files': tls_files,
                    'retained_sha256': retained_hash, 'ledger_sha256': runtime.ledger_hash(subscriptions),
                    'candidate_subscriptions': runtime.tree_hash(subscriptions), 'tools': runtime.tree_hash(tools),
                    'files': {item.name: runtime.sha256(item) for item in scratch.iterdir() if item.is_file()}}
        runtime.durable.atomic_write(scratch / 'manifest.json', json.dumps(manifest).encode())
        runtime.require(runtime.baseline() == baseline and runtime.tree_hash(retained) == retained_hash,
                        '准备过程中的现场或保留账本发生变化')
        sites.preview(Path(old_site['archive']), site_package, bundles)
        runtime.sync_tree(scratch)
        scratch.rename(package)
        runtime.durable.sync_directory(BASE)
    print(f'CLASH_RESUME_PREPARED subscriptions={len(rows)} rollback={package / "restore-all.sh"}')


def check(package, site_package):
    manifest, runtime_digest = runtime.package_manifest(package)
    record, caddy_digest, payloads = sites.read_package(site_package)
    runtime.require('resumed_from' in manifest and not (package / 'state.json').exists() and
                    not (site_package / 'state.json').exists() and runtime.baseline() == manifest['baseline'] and
                    runtime.tree_hash(Path(manifest['retained'])) == manifest['retained_sha256'],
                    '待恢复包、旧代理基线或保留账本变化')
    sites.cache_check(site_package, record, caddy_digest, payloads)
    runtime.verify_runtime_certificate(package, manifest)
    runtime.command('bash', '-n', str(package / 'restore-all.sh'))
    return manifest, runtime_digest, record, caddy_digest, payloads


def status(package, site_package):
    _, runtime_digest = runtime.package_manifest(package)
    record, caddy_digest, payloads = sites.read_package(site_package)
    runtime_state = runtime.state(package)
    site_state = json.loads(sites.private_bytes(site_package / 'state.json', 8192))
    runtime.require(runtime_state['phase'] in ('active', 'accepted') and
                    runtime_state['transaction'] == runtime_digest and
                    site_state['phase'] in ('applied', 'accepted') and
                    site_state['transaction_sha256'] == caddy_digest and
                    site_state['runtime_transaction_sha256'] == runtime_digest and
                    sites.current(record, payloads)[4:6] == ('after', 'after'), '恢复后的正式代理还未完整运行')
    runtime.active(package)
    return runtime_state, site_state


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'check', 'apply', 'status', 'accept'))
    parser.add_argument('generation')
    parser.add_argument('--rollback-at', type=datetime.fromisoformat)
    parser.add_argument('--protection-verified', action='store_true')
    parser.add_argument('--client-verified', action='store_true')
    args = parser.parse_args()
    if os.geteuid() != 0 or not re.fullmatch(r'clash-resume-[A-Za-z0-9-]{1,44}', args.generation):
        parser.error('需要 root 和规范的恢复事务名称')
    package = BASE / (args.generation + '-runtime')
    site_package = BASE / (args.generation + '-caddy')
    try:
        if args.action == 'apply':
            expiry = args.rollback_at
            runtime.require(args.protection_verified and expiry is not None and expiry.tzinfo is not None
                            and 5 * 60 <= (expiry - datetime.now(timezone.utc)).total_seconds() <= 86400,
                            '加载前须确认独立恢复入口，并设置未来 5 分钟至 24 小时内的回退时间')
            # Caddy 发布会独立调用 runtime status，离开运行锁后再加载路由。
            activation_started = False
            try:
                with caddy.source_lock(site_package), runtime.operation_lock():
                    _, digest, record, site_digest, payloads = check(package, site_package)
                    activation_started = True
                    runtime.activate(package, digest, expiry, site_package, site_digest)
                    sites.durable_publish(site_package / 'cache-ready.json',
                                         (json.dumps({'transaction_sha256': site_digest, 'verified': True}) + '\n').encode())
                with caddy.source_lock(site_package):
                    sites.apply(site_package, record, site_digest, payloads,
                                {'rollback_epoch': int(expiry.timestamp()), 'runtime_package': str(package),
                                 'runtime_transaction_sha256': digest, 'target_runtime_verified': True})
            except (OSError, ValueError, subprocess.SubprocessError, runtime.RuntimeErrorSafe, caddy.FenceError):
                if activation_started and (package / 'state.json').exists():
                    runtime.command('bash', str(package / 'restore-all.sh'), timeout=100)
                raise
            print('CLASH_RESUMED_AWAITING_CLIENT')
            return
        with caddy.source_lock(site_package), runtime.operation_lock():
            if args.action == 'prepare':
                prepare(package, site_package)
            elif args.action == 'check':
                check(package, site_package)
                print('CLASH_RESUME_ROLLBACK_AND_CANDIDATE_VERIFIED')
            else:
                running, routes = status(package, site_package)
                if args.action == 'accept':
                    runtime.require(args.client_verified and (running.get('cutover_ready') is True or
                                    running['phase'] == routes['phase'] == 'accepted'),
                                    '正式线路交接或实际客户端验收尚未完成')
                    runtime.save(package, running, 'accepted')
                    caddy.state_write(site_package, routes, 'accepted')
                    runtime.systemctl('disable', '--now', running['unit'] + '.timer', routes['unit'] + '.timer')
                    print('CLASH_RESUME_CLIENT_ACCEPTED')
                else:
                    print(f"CLASH_RESUME_RUNNING runtime={running['phase']} caddy={routes['phase']}")
    except (runtime.RuntimeErrorSafe, meter.MeterError, caddy.FenceError, sites.CertificateBlock) as exc:
        parser.exit(1, f'Clash 恢复未通过：{exc}\n')
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, yaml.YAMLError):
        parser.exit(1, 'Clash 恢复失败：请核对恢复包和运行状态。\n')


if __name__ == '__main__':
    main()
