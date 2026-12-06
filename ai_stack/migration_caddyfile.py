"""核对磁盘 Caddyfile 和运行配置, 准备限定 AI 的持久维护候选."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time


CADDY = Path('/usr/bin/caddy')
BOOT_FILE = Path('/etc/caddy/Caddyfile')
BOOT_ENTITIES = {BOOT_FILE, Path('/opt/ai-stack/caddy/Caddyfile')}
PORTS = {13000, 13001, 13002, 13003}
DIALS = {f'127.0.0.1:{port}' for port in PORTS}
RESPONSE = {'handler': 'static_response', 'status_code': 503, 'body': 'AI maintenance'}
SIMPLE_PROXY = re.compile(r'(?m)^([ \t]*)reverse_proxy[ \t]+127\.0\.0\.1:(1300[0-3])([ \t]*(?:#[^\r\n]*)?)(\r?)$')
FILES = {'Caddyfile.original', 'Caddyfile.candidate', 'baseline.json', 'candidate.json', 'check.sh', 'restore.sh',
         'migration_caddyfile.py'}
MAX_CONFIG = 4 * 1024**2
BASE = Path('/var/lib/howe-migration')
SYSTEMD_PATH = Path('/etc/systemd/system')
SERVICES = ('ai-db', 'ai-redis', 'new-api', 'sub2api', 'kiro-rs', '9router')
DOCKER = ('/usr/bin/docker', '--host', 'unix:///var/run/docker.sock')


class FenceError(Exception):
    """可公开的校验失败, 不带配置正文或命令输出."""


def require(condition, message):
    if not condition:
        raise FenceError(message)


def render(original):
    """只改项目生成器产出的独立、单上游 reverse_proxy 指令."""
    text = original.decode('utf-8')
    lines = '\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('#'))
    require(not re.search(r'(?:^|[\s{])import(?=\s|$)', lines) and '{$' not in lines and '<<' not in lines,
            'Caddyfile 含 import、环境替换或多行文本, 无法证明单文件持久围栏')
    changed = set()

    def replace(match):
        changed.add(int(match[2]))
        return f'{match[1]}respond "AI maintenance" 503{match[3]}{match[4]}'

    candidate = SIMPLE_PROXY.sub(replace, text)
    require(changed == PORTS, 'Caddyfile 缺少四个可精确替换的 AI 单上游指令')
    return candidate.encode('utf-8')


def expected_candidate(baseline):
    """允许的 JSON 差异限于 HTTP handler 树中的 AI 单上游处理器."""
    found = set()

    def replace(value):
        if isinstance(value, dict):
            if value.get('handler') == 'reverse_proxy':
                dials = {upstream.get('dial') for upstream in value.get('upstreams', [])}
                if dials & DIALS:
                    require(len(dials) == 1 and 'dynamic_upstreams' not in value,
                            'AI 处理器有混合、多个或动态上游')
                    found.update(dials)
                    return dict(RESPONSE)
            return {key: replace(item) for key, item in value.items()}
        if isinstance(value, list):
            return [replace(item) for item in value]
        return value

    apps = baseline['apps']
    http = apps['http']
    servers = http['servers']
    result = {**baseline, 'apps': {**apps, 'http': {**http, 'servers': replace(servers)}}}
    require(found == DIALS, '运行配置缺少四个 AI 回环上游')
    return result


def bounded_read(path):
    with path.open('rb') as file:
        data = file.read(MAX_CONFIG + 1)
    require(0 < len(data) <= MAX_CONFIG, '配置文件大小超出边界')
    return data


def boot_command(args):
    require(args[:2] == [str(CADDY), 'run'], 'Caddy 必须由原生 /usr/bin/caddy run 启动')
    flags = args[2:]
    if '--environ' in flags:
        flags.remove('--environ')
    if '--adapter' in flags:
        index = flags.index('--adapter')
        require(flags[index:index + 2] == ['--adapter', 'caddyfile'], 'Caddy 未使用 Caddyfile 适配器')
        del flags[index:index + 2]
    require(flags == ['--config', str(BOOT_FILE)], 'Caddy ExecStart 不是已支持的固定 Caddyfile 入口')


def secure_entity(path):
    status = path.stat(follow_symlinks=False)
    require((stat.S_ISREG(status.st_mode) or stat.S_ISDIR(status.st_mode))
            and status.st_uid == 0 and not status.st_mode & 0o022, 'Caddyfile 实体或路径可被非 root 改写')
    return status


def boot_state():
    result = subprocess.run(
        ['/usr/bin/systemctl', 'show', 'caddy.service', '--property=ExecStart', '--property=MainPID'],
        capture_output=True, timeout=10, check=True,
    )
    data = dict(line.split('=', 1) for line in result.stdout.decode('utf-8').splitlines())
    config = re.fullmatch(r'\{ path=/usr/bin/caddy ; argv\[\]=(.*?) ; .*\}', data['ExecStart'])
    require(config is not None and re.fullmatch(r'[1-9][0-9]*', data['MainPID']), '不能确认 systemd 的真实 Caddy 启动命令')
    service_args = shlex.split(config[1])
    boot_command(service_args)
    process = Path('/proc') / data['MainPID']
    active_args = (process / 'cmdline').read_bytes().rstrip(b'\0').decode('utf-8').split('\0')
    require(active_args == service_args and os.path.samefile(process / 'exe', CADDY),
            '实际运行的 Caddy 启动参数或二进制已偏离 systemd 配置')
    entity = BOOT_FILE.resolve(strict=True)
    require(entity in BOOT_ENTITIES, 'Caddyfile 指向未审查位置')
    secure_entity(BOOT_FILE.parent)
    for parent in entity.parents:
        secure_entity(parent)
    status = secure_entity(entity)
    require(stat.S_ISREG(status.st_mode) and status.st_nlink == 1, 'Caddyfile 实体不是无其他硬链接的普通文件')
    return {'pid': int(data['MainPID']), 'entity': str(entity), 'unit_argv': service_args,
            'uid': status.st_uid, 'gid': status.st_gid, 'mode': stat.S_IMODE(status.st_mode),
            'inode': status.st_ino, 'device': status.st_dev, 'mtime_ns': status.st_mtime_ns,
            'ctime_ns': status.st_ctime_ns, 'size': status.st_size}


def adapt(path):
    completed = subprocess.run([str(CADDY), 'adapt', '--adapter', 'caddyfile', '--config', str(path)],
                               capture_output=True, check=True, timeout=15)
    require(0 < len(completed.stdout) <= MAX_CONFIG, 'Caddy 适配输出大小无效')
    return json.loads(completed.stdout)


def adapt_candidate(candidate, entity):
    # Caddy 的 file_server 会把输入 Caddyfile 路径加入 hide. 用私有 mount namespace 保持真实输入名,
    # 不忽略或改写任何非 AI 字段. 外部 mount namespace 不会收到这个临时绑定.
    helper = '''
        child_ns=$(/usr/bin/readlink /proc/self/ns/mnt)
        parent_ns=$(/usr/bin/readlink "/proc/$1/ns/mnt")
        test -n "$child_ns" -a -n "$parent_ns" -a "$child_ns" != "$parent_ns"
        /usr/bin/mount --bind -- "$2" "$3"
        /usr/bin/mount -o remount,bind,ro -- "$3"
        exec /usr/bin/caddy adapt --adapter caddyfile --config /etc/caddy/Caddyfile
    '''
    completed = subprocess.run(['/usr/bin/unshare', '--mount', '--propagation', 'private', '--',
                                '/bin/sh', '-ec', helper, 'howe-caddy-adapt', str(os.getpid()),
                                str(candidate), str(entity)], capture_output=True, check=True, timeout=15)
    require(0 < len(completed.stdout) <= MAX_CONFIG, '候选 Caddy 适配输出大小无效')
    return json.loads(completed.stdout)


def api(method, body=None, tag=None):
    require(method == 'GET' or (method == 'POST' and tag and body is not None), '拒绝不带 ETag 的 Caddy 修改')
    connection = http.client.HTTPConnection('127.0.0.1', 2019, timeout=10)
    try:
        headers = {'Content-Type': 'application/json', 'If-Match': tag} if tag else {}
        connection.request(method, '/config/', body=body, headers=headers)
        response = connection.getresponse()
        require(response.status == 200, f'Caddy API {method} HTTP {response.status}')
        if method == 'POST':
            return
        tag = response.getheader('ETag')
        require(tag is not None and re.fullmatch(r'"/config/ [^"\r\n]+"', tag),
                'Caddy 未返回可信的根配置和 ETag')
        data = response.read(MAX_CONFIG + 1)
        require(0 < len(data) <= MAX_CONFIG, 'Caddy 生效配置大小无效')
        return json.loads(data), tag
    finally:
        connection.close()


def live():
    return api('GET')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def private_directory(path):
    status = path.stat()
    require(path.is_absolute() and path.resolve() == path and stat.S_ISDIR(status.st_mode)
            and status.st_uid == 0 and stat.S_IMODE(status.st_mode) == 0o700, '围栏目录必须是规范的 root 私有目录 (0700)')


def prepare(directory):
    private_directory(directory.parent)
    require(not directory.exists() and not directory.is_symlink(), '围栏目录已存在')
    state = boot_state()
    original = bounded_read(BOOT_FILE)
    candidate_text = render(original)
    baseline, etag = live()
    require(adapt(BOOT_FILE) == baseline, '磁盘 Caddyfile 与生效 JSON 不等价')
    with tempfile.TemporaryDirectory(prefix='.caddy-fence-', dir=directory.parent) as temporary:
        stage = Path(temporary) / 'candidate'
        stage.mkdir(mode=0o700)
        candidate_path = stage / 'Caddyfile.candidate'
        candidate_path.write_bytes(candidate_text)
        candidate = adapt_candidate(candidate_path, Path(state['entity']))
        require(candidate == expected_candidate(baseline), '适配后的差异不限于四个 AI handler')
        require(boot_state() == state and bounded_read(BOOT_FILE) == original and live() == (baseline, etag),
                '准备期间启动配置或运行配置发生变化')
        (stage / 'Caddyfile.original').write_bytes(original)
        (stage / 'baseline.json').write_text(json.dumps(baseline, indent=2) + '\n', encoding='utf-8')
        (stage / 'candidate.json').write_text(json.dumps(candidate, indent=2) + '\n', encoding='utf-8')
        shutil.copyfile(__file__, stage / 'migration_caddyfile.py')
        for action in ('check', 'restore'):
            (stage / (action + '.sh')).write_text('#!/usr/bin/env bash\nset -eu\n'
                'dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)\n'
                f'exec /usr/bin/python3 -B "$dir/migration_caddyfile.py" {action} "$dir"\n', encoding='utf-8')
        record = {'format': 1, 'kind': 'caddyfile-fence-prepared', 'boot': state, 'etag': etag,
                  'machine': sha(Path('/etc/machine-id').read_bytes()),
                  'files': {name: sha(bounded_read(stage / name)) for name in sorted(FILES)}}
        (stage / 'transaction.json').write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
        stage.rename(directory)


def diagnostics(expected, actual):
    keys_public = {'apps', 'http', 'servers', 'routes', 'handle', 'handler', 'match', 'upstreams',
                   'dial', 'status_code', 'body', 'headers', 'terminal', 'group', 'tls', 'logs', 'named_routes', 'hide'}
    safe_handlers = {'static_response', 'reverse_proxy', 'subroute', 'encode', 'headers', 'vars', 'rewrite', 'file_server'}

    def label(value, key):
        if key == 'handler' and isinstance(value, str) and value in safe_handlers:
            return 'handler=' + value
        if key == 'status_code' and str(value) == '503':
            return '503:' + type(value).__name__
        if isinstance(value, (list, dict)):
            detail = ',handler=' + value['handler'] if isinstance(value, dict) and value.get('handler') in safe_handlers else ''
            return f'{type(value).__name__}[{len(value)}{detail}]'
        return type(value).__name__

    def differences(left, right, path='$', key=''):
        if type(left) is not type(right):
            yield f'{path} expected={label(left, key)} actual={label(right, key)}'
        elif isinstance(left, dict):
            for number, child in enumerate(sorted(set(left) | set(right))):
                part = '/' + child if child in keys_public else f'/key[{number}]'
                new_path = path + part
                if child not in left or child not in right:
                    present = right[child] if child in right else left[child]
                    direction = 'unexpected' if child in right else 'missing'
                    yield f'{new_path} {direction}={label(present, child)}'
                else:
                    yield from differences(left[child], right[child], new_path, child)
        elif isinstance(left, list):
            if len(left) != len(right):
                yield f'{path} expected=list[{len(left)}] actual=list[{len(right)}]'
            for number, (left_item, right_item) in enumerate(zip(left, right)):
                yield from differences(left_item, right_item, path + f'[{number}]', key)
        elif left != right:
            yield f'{path} values_differ expected={label(left, key)} actual={label(right, key)}'

    return differences(expected, actual)


def diagnose(directory):
    from itertools import islice
    private_directory(directory)
    state = boot_state()
    original = bounded_read(BOOT_FILE)
    baseline, tag = live()
    require(adapt(BOOT_FILE) == baseline, '磁盘 Caddyfile 与生效 JSON 不等价')
    with tempfile.TemporaryDirectory(prefix='.caddy-diagnose-', dir=directory) as temporary:
        candidate_path = Path(temporary) / 'Caddyfile.candidate'
        candidate_path.write_bytes(render(original))
        actual = adapt(candidate_path)
        expected = expected_candidate(baseline)
        same_path = adapt_candidate(candidate_path, Path(state['entity']))
        require(boot_state() == state and bounded_read(BOOT_FILE) == original and live() == (baseline, tag),
                '诊断期间启动配置或运行配置发生变化')
    changes = list(islice(diagnostics(expected, actual), 33))
    for change in changes[:32]:
        print(change)
    if len(changes) == 33:
        print('further_differences=omitted')
    for change in islice(diagnostics(expected, same_path), 32):
        print('canonical_path: ' + change)
    print('CADDYFILE_FENCE_DIAGNOSE_MATCH' if same_path == expected else 'CADDYFILE_FENCE_DIAGNOSE_DIFF')


def check(directory, live_check=False):
    private_directory(directory)
    require(not (directory / 'transaction.json').is_symlink(), '围栏事务记录不能是符号链接')
    record = json.loads(bounded_read(directory / 'transaction.json'))
    require(record['format'] == 1 and record['kind'] == 'caddyfile-fence-prepared' and set(record['files']) == FILES,
            '不是完整的 Caddyfile 围栏检查包')
    documents = {}
    for name, digest in record['files'].items():
        path = directory / name
        require(not path.is_symlink(), '围栏检查包存在符号链接')
        documents[name] = bounded_read(path)
        require(sha(documents[name]) == digest, '围栏检查包文件摘要不符')
    original, candidate_text = documents['Caddyfile.original'], documents['Caddyfile.candidate']
    baseline, candidate = (json.loads(documents[name]) for name in ('baseline.json', 'candidate.json'))
    require(candidate_text == render(original) and candidate == expected_candidate(baseline), '围栏变更范围校验未通过')
    transaction = sha(bounded_read(directory / 'transaction.json'))
    state = directory / 'state.json'
    if live_check and (state.exists() or state.is_symlink()):
        restored_for_retry(directory, transaction)
    elif live_check:
        require(record['machine'] == sha(Path('/etc/machine-id').read_bytes()) and boot_state() == record['boot']
                and bounded_read(BOOT_FILE) == original and adapt(BOOT_FILE) == baseline
                and adapt_candidate(directory / 'Caddyfile.candidate', Path(record['boot']['entity'])) == candidate
                and live() == (baseline, record['etag']),
                '现场及已准备凭据发生变化, 需要重新准备')
    return transaction


def current_documents(directory):
    record = json.loads(bounded_read(directory / 'transaction.json'))
    require(record['machine'] == sha(Path('/etc/machine-id').read_bytes()), '恢复包不属于本机')
    current = boot_state()
    for field in ('entity', 'unit_argv', 'uid', 'gid', 'mode'):
        require(current[field] == record['boot'][field], 'Caddy 持久入口或权限已变化')
    files = {name: bounded_read(directory / f'Caddyfile.{name}') for name in ('original', 'candidate')}
    configs = {name: json.loads(bounded_read(directory / f'{file}.json'))
               for name, file in (('original', 'baseline'), ('candidate', 'candidate'))}
    actual_file = bounded_read(BOOT_FILE)
    actual_config, tag = live()
    disk = next((name for name, content in files.items() if content == actual_file), None)
    runtime = next((name for name, content in configs.items() if content == actual_config), None)
    require(disk is not None and runtime is not None and adapt(BOOT_FILE) == configs[disk],
            '磁盘或 API 发生外部漂移, 拒绝覆盖')
    return Path(current['entity']), current, files, configs, disk, runtime, tag


def sync_directory(path):
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def atomic_write(path, content, mode=0o600, owner=None):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.howe-fence-', delete=False) as temp:
        pending = Path(temp.name)
        try:
            os.fchmod(temp.fileno(), mode)
            if owner is not None:
                os.fchown(temp.fileno(), *owner)
            temp.write(content)
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(pending, path)
            sync_directory(path.parent)
        finally:
            pending.unlink(missing_ok=True)


def state_write(directory, state, phase):
    state['phase'] = phase
    atomic_write(directory / 'state.json', (json.dumps(state, indent=2) + '\n').encode())


def state_read(directory):
    path = directory / 'state.json'
    require(not path.is_symlink() and path.is_file(), '没有对应的持久围栏执行状态')
    return json.loads(bounded_read(path))


def grant_exists():
    try:
        (BASE / 'write-release.json').lstat()
    except FileNotFoundError:
        return False
    return True


@contextmanager
def source_lock(directory):
    import fcntl
    private_directory(BASE)
    require(directory.parent == BASE and re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]*', directory.name),
            '持久执行包必须是迁移根下的规范私有子目录')
    fd = os.open(BASE / 'source-cutover.lock', os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'r+b') as lock:
        status = os.fstat(lock.fileno())
        require(stat.S_ISREG(status.st_mode) and status.st_uid == 0 and not status.st_mode & 0o077,
                '源迁移锁不归 root 独占')
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def cmd(*args, timeout=30):
    return subprocess.run(args, capture_output=True, timeout=timeout, check=True).stdout.decode('utf-8').strip()


def containers():
    result = cmd(*DOCKER, 'inspect', '--format', '{{.Name}} {{.Id}} {{.State.Running}}', *SERVICES)
    actual = {}
    for line in result.splitlines():
        name, identity, running = line.split()
        require(re.fullmatch(r'[0-9a-f]{64}', identity) and running in {'true', 'false'}, '源容器状态无效')
        actual[name.removeprefix('/')] = (identity, running == 'true')
    require(set(actual) == set(SERVICES), '源容器集合与登记不一致')
    return actual


def arm(directory, unit, expires, rearm=False):
    service = SYSTEMD_PATH / (unit + '.service')
    timer = SYSTEMD_PATH / (unit + '.timer')
    start = f'/usr/bin/python3 -B {directory}/migration_caddyfile.py restore {directory}'
    service_body = ('[Unit]\nDescription=Howe AI source recovery\nAfter=caddy.service docker.service\n'
                    f'StartLimitIntervalSec=0\n[Service]\nType=oneshot\nExecStart={start}\n'
                    'UMask=0077\nRestart=on-failure\nRestartSec=15s\nTimeoutStartSec=900\n')
    timer_prefix = '[Unit]\nDescription=Howe AI source recovery deadline\n[Timer]\nOnCalendar='
    timer_suffix = ' UTC\nPersistent=true\nAccuracySec=1s\n[Install]\nWantedBy=timers.target\n'
    timer_body = timer_prefix + f'{expires:%Y-%m-%d %H:%M:%S}' + timer_suffix
    if rearm:
        for path in (service, timer):
            require(stat.S_ISREG(secure_entity(path).st_mode), '旧恢复单元不是受管普通文件')
        require(bounded_read(service) == service_body.encode() and re.fullmatch(
            re.escape(timer_prefix) + r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}' + re.escape(timer_suffix),
            bounded_read(timer).decode()), '旧恢复单元与本事务不匹配')
        # 先撤旧的触发计划和可能排队的恢复进程；保留同一个独立执行文件及目录。
        cmd('/usr/bin/systemctl', 'disable', '--now', unit + '.timer')
        cmd('/usr/bin/systemctl', 'stop', unit + '.service')
        require(all(cmd('/usr/bin/systemctl', 'show', '--property=ActiveState', '--value', name) == 'inactive'
                    for name in (unit + '.timer', unit + '.service')), '旧恢复计划未完全停止')
        atomic_write(timer, timer_body.encode())
    else:
        for path, body in ((service, service_body), (timer, timer_body)):
            with path.open('x', encoding='utf-8') as file:
                file.write(body)
                file.flush()
                os.fsync(file.fileno())
    cmd('/usr/bin/systemctl', 'daemon-reload')
    cmd('/usr/bin/systemctl', 'enable', '--now', unit + '.timer')
    require(cmd('/usr/bin/systemctl', 'is-active', unit + '.timer') == 'active'
            and cmd('/usr/bin/systemctl', 'is-enabled', unit + '.timer') == 'enabled',
            '未确认独立恢复计时器 active 且跨重启启用')
    sync_directory(SYSTEMD_PATH / 'timers.target.wants')
    sync_directory(SYSTEMD_PATH)


def change(entity, state, files, configs, disk, runtime, tag, desired):
    if disk != desired:
        require(BOOT_FILE.resolve(strict=True) == entity and bounded_read(entity) == files[disk]
                and not os.listxattr(entity), 'Caddyfile 候选落盘前发现路径漂移或扩展权限')
        atomic_write(entity, files[desired], state['mode'], (state['uid'], state['gid']))
    if runtime != desired:
        api('POST', json.dumps(configs[desired]).encode(), tag)
    require(bounded_read(BOOT_FILE) == files[desired] and adapt(BOOT_FILE) == configs[desired]
            and live()[0] == configs[desired], '磁盘或 API 读回未匹配目标, 保留独立恢复保护')


def restored_for_retry(directory, transaction):
    require(not grant_exists(), '源已交出写权，禁止重试围栏')
    previous = state_read(directory)
    require(previous['phase'] == 'restored' and previous['transaction_sha256'] == transaction
            and previous['unit'] == 'howe-ai-source-recovery-' + transaction[:16],
            '只有已验收恢复的同一事务可重试')
    final = BASE / 'outgoing-final'
    require(not any((final / name).exists() or (final / name).is_symlink()
                    for name in ('artifact.tar', '.transport-seal', '.target-restored.sha256')),
            '已有源最终包、封存或目标恢复回执，禁止重试围栏')
    observed = current_documents(directory)
    require(observed[4:6] == ('original', 'original') and
            adapt_candidate(directory / 'Caddyfile.candidate', observed[0]) == observed[3]['candidate'],
            '恢复后的 Caddy 现场不再匹配已审阅事务')
    return previous


def apply(directory, approval_path):
    with source_lock(directory):
        state_path = directory / 'state.json'
        require(not grant_exists() and not state_path.is_symlink(), '源写授权已存在或事务状态异常')
        retry = state_path.exists()
        transaction = check(directory, live_check=not retry)
        previous = restored_for_retry(directory, transaction) if retry else None
        unit = 'howe-ai-source-recovery-' + transaction[:16]
        approval_stat = approval_path.stat(follow_symlinks=False)
        require(stat.S_ISREG(approval_stat.st_mode) and approval_stat.st_uid == 0 and not approval_stat.st_mode & 0o077,
                '批准文件必须由 root 独占')
        approval = json.loads(bounded_read(approval_path))
        require(approval['transaction_sha256'] == transaction and all(approval.get(field) is True for field in (
            'independent_management_verified', 'backup_line_verified', 'client_config_saved',
            'recovery_instructions_delivered', 'traffic_budget_verified')), '缺少本次配置保护、流量或独立恢复批准')
        expires = datetime.fromisoformat(approval['rollback_at'])
        require(expires.tzinfo is not None, '恢复期限必须提供时区')
        expires = expires.astimezone(timezone.utc)
        seconds = (expires - datetime.now(timezone.utc)).total_seconds()
        require(60 <= seconds <= 86400, '恢复期限必须为未来 60 秒至 24 小时')
        actual = containers()
        require(all(running for _, running in actual.values()), '源原始六容器并非全部运行')
        if retry:
            require(previous['containers'] == {name: values[0] for name, values in actual.items()},
                    '源容器身份变化，禁止重试围栏')
            original_state = bounded_read(state_path)
            history = directory / f'state.restored.{sha(original_state)[:16]}.json'
            if history.exists() or history.is_symlink():
                require(not history.is_symlink() and bounded_read(history) == original_state, '既有恢复状态存档不一致')
            else:
                atomic_write(history, original_state)
        state = {'transaction_sha256': transaction, 'containers': {name: values[0] for name, values in actual.items()},
                 'unit': unit, 'rollback_at': expires.isoformat()}
        state_write(directory, state, 'arming')
        arm(directory, unit, expires, rearm=retry)
        state_write(directory, state, 'applying')
        current = current_documents(directory)
        require(current[4:6] == ('original', 'original'), '加载前磁盘与 API 出现漂移')
        change(*current, 'candidate')
        state_write(directory, state, 'fenced')


def check_fenced(directory):
    """无锁复核; 由持有 source-cutover.lock 的停写、快照或授权入口调用."""
    transaction = check(directory)
    state = state_read(directory)
    require(state['transaction_sha256'] == transaction and state['phase'] == 'fenced'
            and current_documents(directory)[4:6] == ('candidate', 'candidate'), '源端持久维护围栏未生效')
    require(datetime.now(timezone.utc) < datetime.fromisoformat(state['rollback_at'])
            and state['unit'] == 'howe-ai-source-recovery-' + transaction[:16]
            and cmd('/usr/bin/systemctl', 'is-active', state['unit'] + '.timer') == 'active',
            '源端自动恢复期限已到或计时器保护无效')
    return transaction


def wait_applications():
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        for port in sorted(PORTS):
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=2):
                    pass
            except OSError:
                break
        else:
            return
        time.sleep(2)
    raise FenceError('原源应用回环端口未在期限内全部恢复, 继续保持围栏')


def restore(directory):
    with source_lock(directory):
        if grant_exists():
            print('SOURCE_WRITE_RELEASE_PRESENT_RECOVERY_KEEPS_AI_CLOSED')
            return
        transaction = check(directory)
        state = state_read(directory)
        require(state['transaction_sha256'] == transaction and state['phase'] in
                {'arming', 'applying', 'fenced', 'recovering', 'restored'}, '源恢复状态无效')
        current = current_documents(directory)
        if state['phase'] == 'restored':
            require(current[4:6] == ('original', 'original'), '既有恢复结束后发生现场漂移, 拒绝再次启动应用')
            print('SOURCE_RECOVERY_ALREADY_VERIFIED')
            return
        actual = containers()
        require({name: values[0] for name, values in actual.items()} == state['containers']
                and actual['ai-db'][1], '源容器身份已变化或 PostgreSQL 不再运行')
        state_write(directory, state, 'recovering')
        cmd(*DOCKER, 'exec', actual['ai-db'][0], 'pg_isready', '-U', 'ai', '-d', 'postgres')
        redis = actual['ai-redis']
        if not redis[1]:
            cmd(*DOCKER, 'start', redis[0])
        require(cmd(*DOCKER, 'exec', redis[0], 'redis-cli', 'PING') == 'PONG', '原 Redis 尚未恢复')
        for name in SERVICES[2:]:
            identity, running = actual[name]
            if not running:
                cmd(*DOCKER, 'start', identity)
        wait_applications()
        change(*current_documents(directory), 'original')
        state_write(directory, state, 'restored')
        print('SOURCE_AI_RECOVERY_VERIFIED')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'check', 'check-live', 'diagnose', 'check-fenced', 'apply', 'restore'))
    parser.add_argument('directory', type=Path)
    parser.add_argument('--approval', type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        require(os.geteuid() == 0, '真实 Caddy 检查要求 root')
        if args.action == 'diagnose':
            diagnose(args.directory)
            return
        if args.action == 'apply':
            require(args.approval is not None, '加载需要明确批准文件')
            apply(args.directory, args.approval)
            print('CADDYFILE_FENCE_APPLIED')
            return
        if args.action == 'restore':
            restore(args.directory)
            return
        if args.action == 'check-fenced':
            print('CADDYFILE_FENCE_ACTIVE transaction_sha256=' + check_fenced(args.directory))
            return
        if args.action == 'prepare':
            prepare(args.directory)
        transaction = check(args.directory, args.action == 'check-live')
        print(f'CADDYFILE_FENCE_{args.action.upper().replace("-", "_")}_OK transaction_sha256={transaction}')
    except FenceError as exc:
        sys.exit(f'CADDYFILE_FENCE_FAILED: {exc}')
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, http.client.HTTPException):
        sys.exit('CADDYFILE_FENCE_FAILED: Caddyfile、启动参数、适配器或管理 API 无法核对')


if __name__ == '__main__':
    main()
