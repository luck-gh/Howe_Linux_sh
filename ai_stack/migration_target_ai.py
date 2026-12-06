"""最终 AI 归档的目标恢复入口. prepare 只恢复隔离数据库, start 需要源写权和目标围栏."""

import argparse
from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from urllib.parse import urlsplit

from backup_archive import archive_filter
import migration_caddyfile as caddy
from migration_delta import MANIFEST, manifest as archive_manifest, members, open_archive, verify as verify_members, verify_final
from migration_images import DIGEST, SERVICES
from migration_rehearse import DOCKER, Engine, MIB, RehearsalError, private_directory, private_file, rehearse_redis, sql


AI = Path('/opt/ai-stack')
BASE = Path('/var/lib/howe-migration')
FINAL = BASE / 'incoming-final/artifact.tar'
ONLINE = BASE / 'incoming/artifact.tar'
STATE = BASE / 'target-ai-state.json'
PORTS = {'new-api': '13000', 'sub2api': '13001', 'kiro-rs': '13002', '9router': '13003'}
LIVE_PATHS = {
    'new-api': ('/api/status', '/api/user/self'),
    'sub2api': ('/api/v1/settings/public', '/api/v1/auth/me'),
    'kiro-rs': ('/admin', '/v1/models'),
    '9router': ('/login', '/dashboard'),
}
HTTP_REDIRECTS = {301, 302, 303, 307, 308}
DATA_DIRS = ('new-api', 'sub2api', '9router', 'kiro-rs', 'ai-db', 'ai-redis')
APP_FILES = ('new-api/data', 'sub2api/data', 'sub2api/config.yaml', '9router/data', 'kiro-rs/config', 'ai-db/init-multi-db.sh')
BINDINGS = {
    'new-api': {'new-api/data': ('/data', False)},
    'sub2api': {'sub2api/data': ('/app/data', False), 'sub2api/config.yaml': ('/app/config.yaml', True)},
    '9router': {'9router/data': ('/app/data', False)},
    'kiro-rs': {'kiro-rs/config': ('/app/config', False)},
    'ai-db': {'ai-db/data': ('/var/lib/postgresql/data', False),
              'ai-db/init-multi-db.sh': ('/docker-entrypoint-initdb.d/init-multi-db.sh', True)},
    'ai-redis': {'ai-redis/data': ('/data', False)},
}
AI_ENV = {'NEWAPI_TOKEN', 'S2A_JWT_SECRET', 'S2A_TOTP_KEY', 'S2A_PORT', 'AI_DB_PASS', 'KIRO_API_KEY', 'KIRO_ADMIN_KEY',
          'INST_NEWAPI', 'INST_SUB2API', 'INST_PGSQL', 'INST_REDIS', 'INST_KIRO', 'INST_9ROUTER', 'LOC_SUB2API'}
AI_CREDENTIAL_ENV = {'NEWAPI_TOKEN', 'S2A_JWT_SECRET', 'S2A_TOTP_KEY', 'AI_DB_PASS', 'KIRO_API_KEY', 'KIRO_ADMIN_KEY'}
CONFIG_FILES = ('docker-compose.yml', '.env', 'ai-db/init-multi-db.sh')
CONFIG_MEMBERS = {'ai-config.tar.gz', 'ai-bind.tar.gz', 'compose.images.json', 'images.json'}
LOGICAL_DBS = ('newapi', 'sub2api')
PGDATA = '/var/lib/postgresql/data'
PROJECT = 'ai-stack'


class TargetError(Exception):
    """可安全显示的目标状态错误."""


class TargetEngine(Engine):
    def run(self, *args, stdin=None, timeout=30, check=True):
        env = {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': '/root', 'LC_ALL': 'C'}
        return subprocess.run([*DOCKER, *args], stdin=subprocess.DEVNULL if stdin is None else stdin,
                              stdout=subprocess.PIPE, stderr=self.log, check=check, timeout=timeout, env=env)


def require(value, reason):
    if not value:
        raise TargetError(reason)


def checksum(path):
    digest = hashlib.sha256()
    with path.open('rb') as file:
        for block in iter(lambda: file.read(MIB), b''):
            digest.update(block)
    return digest.hexdigest()


def private_bytes(path, limit):
    with private_file(path) as stream:
        data = stream.read(limit + 1)
        require(len(data) <= limit, '私有状态或授权文件超限')
        return data


def machine():
    return checksum(Path('/etc/machine-id'))


def publish_state(data, phase):
    data['phase'] = phase
    caddy.atomic_write(STATE, (json.dumps(data, indent=2) + '\n').encode())


def read_state():
    require(not STATE.is_symlink(), '迁移状态路径无效')
    return json.loads(private_bytes(STATE, 65536))


@contextmanager
def target_lock():
    import fcntl
    private_directory(BASE)
    fd = os.open(BASE / 'target-ai.lock', os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'r+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def transmission_seal(path):
    seal = private_bytes(path.with_name('artifact.tar.sha256'), 96)
    expected = re.fullmatch(rb'([0-9a-f]{64})  artifact\.tar\n', seal)
    require(expected is not None, '保全包传输摘要无效')
    require(checksum(path) == expected[1].decode(), '实际归档与传输摘要不符')


def copy_members(archive, entries, names, work):
    require(shutil.disk_usage(work).free > sum(entries[name].size for name in names) + 512 * MIB, '目标没有足够的归档恢复余量')
    for name in sorted(names):
        path = work / name
        path.parent.mkdir(exist_ok=True)
        with archive.extractfile(entries[name]) as stream, path.open('xb') as output:
            shutil.copyfileobj(stream, output, MIB)


def unpack_final(work):
    source = private_bytes(BASE / 'transport-client-final/source-machine', 65).decode().strip()
    target = machine()
    with open_archive(FINAL) as archive:
        original = FINAL.stat()
        transmission_seal(FINAL)
        digest = verify_final(FINAL, source, target, None)
        entries = members(archive)
        require(shutil.disk_usage(work).free > 2 * original.st_size + 512 * MIB, '目标没有足够的归档恢复余量')
        copy_members(archive, entries, set(entries) - {MANIFEST, 'scope.tsv'}, work)
        latest = FINAL.stat()
        require((original.st_dev, original.st_ino, original.st_size, original.st_mtime_ns, original.st_ctime_ns) ==
                (latest.st_dev, latest.st_ino, latest.st_size, latest.st_mtime_ns, latest.st_ctime_ns), '最终归档在读取时发生变化')
    return digest


def unpack_online(work):
    with open_archive(ONLINE) as archive:
        transmission_seal(ONLINE)
        entries = members(archive)
        raw, files = archive_manifest(archive, entries)
        metadata = json.loads(raw)
        require(metadata['kind'] == 'online-preservation' and metadata['cross_service_consistent'] is False
                and metadata['final_clash_metering'] is False and CONFIG_MEMBERS.issubset(files)
                and all(metadata['scope'][scope] == 'captured' for scope in ('ai-config', 'ai-bind')),
                '在线保全包缺少配置兼容性检查所需范围')
        verify_members(archive, entries, files, {MANIFEST})
        copy_members(archive, entries, CONFIG_MEMBERS, work)


def application_archive_filter(member, destination):
    """拒绝设备与链接, 保留恢复后容器按原用户/组访问所需的权限."""
    require(member.isreg() or member.isdir(), '业务归档含非普通文件或目录')
    filtered = archive_filter(member, destination)
    # 保留权限和目录的组继承/粘滞语义, 不保留文件 setuid/setgid 或目录 setuid.
    mode = member.mode & (0o3777 if member.isdir() else 0o777)
    return filtered.replace(mode=mode)


def nested(src, destination, required, descendants):
    """限制业务归档成员白名单, 复用仓库归档权限/路径过滤."""
    names = set()
    with tarfile.open(src, mode='r:gz') as archive:
        entries = archive.getmembers()
        total = sum(item.size for item in entries if item.isreg())
        require(shutil.disk_usage(destination).free > total + 512 * MIB, '业务文件恢复空间不足')
        for item in entries:
            name = PurePosixPath(item.name).as_posix()
            require(item.isreg() or item.isdir(), '业务目录存在链接、设备或其他特殊文件')
            require(name not in names and (name in required or descendants and any(name.startswith(root + '/') for root in required)),
                    '业务目录有额外或重复项目')
            names.add(name)
        require(set(required).issubset(names), '业务目录缺少必需项目')
        archive.extractall(destination, members=entries,
                           filter=application_archive_filter if descendants else archive_filter, numeric_owner=True)


def merged_env(source, target):
    values = {}
    assignment = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)=([^\r\n]*)')
    for line in source.decode('utf-8').splitlines():
        match = assignment.fullmatch(line)
        if match and match[1] in AI_ENV:
            require(match[1] not in values, '源 AI 配置包含重复字段')
            require(re.fullmatch(r'[A-Za-z0-9_./:+\-=]*', match[2]), '源 AI 配置使用未审核的环境值格式')
            values[match[1]] = match[2]
    existing = target.decode('utf-8').splitlines(keepends=True)
    removed = AI_CREDENTIAL_ENV | values.keys()
    result = ''.join(line for line in existing if line.partition('=')[0].strip() not in removed)
    if result and not result.endswith('\n'):
        result += '\n'
    return (result + ''.join(f'{name}={value}\n' for name, value in sorted(values.items()))).encode()


def compose(engine, work_file, env_file, *args, timeout=90):
    return engine.run('compose', '--project-directory', str(AI), '--env-file', str(env_file),
                      '-f', str(work_file), '-p', PROJECT, *args, timeout=timeout).stdout


def literal(value):
    if isinstance(value, str):
        return value.replace('$', '$$')
    if isinstance(value, list):
        return [literal(item) for item in value]
    if isinstance(value, dict):
        return {key: literal(item) for key, item in value.items()}
    return value


def validate_compose(document, images):
    services = document['services']
    require(set(services) == set(images) == set(SERVICES), '恢复 Compose 必须严格为六个 AI 服务')
    require(document.get('name', PROJECT) == PROJECT and set(document.get('networks', {})) == {PROJECT}
            and document['networks'][PROJECT]['name'] == PROJECT and not document['networks'][PROJECT].get('external')
            and document['networks'][PROJECT].get('driver', 'bridge') == 'bridge'
            and not any(document.get(key) for key in ('configs', 'secrets', 'volumes', 'include')), 'Compose 有未审核的共享资源')
    pg = services['ai-db']
    env = pg.get('environment', {})
    require(env.get('PGDATA', PGDATA) == PGDATA and env.get('POSTGRES_USER') == 'ai'
            and not any(pg.get(key) is not None for key in ('command', 'entrypoint', 'user', 'working_dir'))
            and not any(key in env for key in ('POSTGRES_INITDB_ARGS', 'POSTGRES_INITDB_WALDIR', 'POSTGRES_HOST_AUTH_METHOD',
                                               'POSTGRES_PASSWORD_FILE', 'POSTGRES_USER_FILE', 'POSTGRES_DB_FILE')),
            'PostgreSQL 使用未支持的 PGDATA、用户、初始化环境或启动入口, 隔离恢复与正式启动无法等价')
    for name, service in services.items():
        require(service['container_name'] == name and set(service['networks']) == {'ai-stack'}
                and not any(service.get(key) for key in ('privileged', 'network_mode', 'pid', 'ipc', 'devices', 'volumes_from',
                                                       'build', 'secrets', 'configs', 'cap_add', 'use_api_socket')),
                '恢复 Compose 含非预期容器名、网络或权限')
        mounts = service['volumes']
        require(all(volume['type'] == 'bind' for volume in mounts), '恢复 Compose 存在非 bind 挂载')
        mounted = {Path(volume['source']).relative_to(AI).as_posix(): (volume['target'], volume.get('read_only', False))
                   for volume in mounts}
        require(mounted == BINDINGS[name] and len(mounts) == len(mounted), '恢复 Compose 挂载不等同受管业务路径')
        bindings = service.get('ports', [])
        if name in PORTS:
            require(len(bindings) == 1 and str(bindings[0]['published']) == PORTS[name]
                    and bindings[0].get('protocol', 'tcp') == 'tcp', 'AI 应用目标端口与受管模式不同')
            bindings[0]['host_ip'] = '127.0.0.1'
        else:
            require(not bindings, '禁止发布数据库或缓存端口')
        service['image'] = images[name]
        service['pull_policy'] = 'never'
    return document


def no_unexpected_containers(engine, started=False):
    rows = engine.run('ps', '-a', '--format', '{{.Names}}').stdout.decode().splitlines()
    if not started:
        require(not set(rows) & set(SERVICES), '存在可能冲突的旧 AI 容器')
        return
    metadata = json.loads(engine.run('inspect', *SERVICES).stdout)
    for item in metadata:
        name = item['Name'].lstrip('/')
        host = item['HostConfig']
        bindings = host['PortBindings'] or {}
        endpoints = [(entry['HostIp'], entry['HostPort']) for group in bindings.values() for entry in group]
        require(item['State']['Running'] and item['Config']['Labels'].get('com.docker.compose.project') == 'ai-stack'
                and endpoints == ([('127.0.0.1', PORTS[name])] if name in PORTS else []),
                '恢复容器的运行状态、项目身份或回环绑定不符')
    return metadata


def check_retry_containers(engine, document):
    rows = engine.run('ps', '-a', '--format', '{{.Names}}').stdout.decode().splitlines()
    existing = sorted(set(rows) & set(SERVICES))
    if not existing:
        return
    for item in json.loads(engine.run('inspect', *existing).stdout):
        name = item['Name'].lstrip('/')
        labels = item['Config']['Labels'] or {}
        configured = document['services'][name]
        required = {(volume['source'], volume['target']) for volume in configured['volumes']}
        actual = {(mount['Source'], mount['Destination']) for mount in item['Mounts']}
        require(labels.get('com.docker.compose.project') == 'ai-stack' and labels.get('com.docker.compose.service') == name
                and item['Config']['Image'] == configured['image'] and actual == required,
                '恢复期间出现外部容器, 拒绝替换')


def check_target_network(engine, network):
    listed = engine.run('network', 'ls', '--no-trunc', '--format', '{{.ID}} {{.Name}}').stdout.decode().splitlines()
    identities = [identity for identity, name in (line.split() for line in listed) if name == PROJECT]
    require(len(identities) <= 1, '目标存在多个同名 ai-stack 网络')
    if not identities:
        return
    current = json.loads(engine.run('network', 'inspect', identities[0]).stdout)[0]
    labels = current.get('Labels') or {}
    endpoints = {item['Name'] for item in (current.get('Containers') or {}).values()}
    options = current.get('Options') or {}
    require(current['Driver'] == 'bridge' and current['Scope'] == 'local' and not current['Internal']
            and labels.get('com.docker.compose.project') == PROJECT and labels.get('com.docker.compose.network') == PROJECT
            and endpoints.issubset(SERVICES) and options == (network.get('driver_opts') or {})
            and all(options.get(key, 'nat') == 'nat' for key in ('com.docker.network.bridge.gateway_mode_ipv4',
                                                              'com.docker.network.bridge.gateway_mode_ipv6'))
            and not options.get('com.docker.network.bridge.trusted_host_interfaces'),
            '原目标 ai-stack 网络不等同正常 Compose 网络, 停止并保留原网络')


def check_pg_image(engine, image):
    config = json.loads(engine.run('image', 'inspect', '--format', '{{json .Config}}', image).stdout)
    env = dict(item.split('=', 1) for item in config['Env'])
    require(env.get('PG_MAJOR') == '16' and env.get('PGDATA') == PGDATA and not config.get('User')
            and config.get('Entrypoint') == ['docker-entrypoint.sh'] and config.get('Cmd') == ['postgres'],
            '已缓存 PostgreSQL 不是受支持的官方 16 启动及数据目录契约')


def pg_candidate(engine, work, service, image):
    env = service['environment']
    require(env['POSTGRES_USER'] == 'ai' and env['POSTGRES_PASSWORD'] and '\n' not in env['POSTGRES_PASSWORD'],
            'PostgreSQL 认证格式无法在隔离初始化中重用')
    env_path = work / 'pg.env'
    env_path.write_text('POSTGRES_USER=ai\nPOSTGRES_DB=postgres\nPOSTGRES_PASSWORD=' + env['POSTGRES_PASSWORD'] + '\n', encoding='utf-8')
    data = work / 'layout/ai-db/data'
    data.mkdir()
    name = 'howe-ai-target-pg-' + uuid.uuid4().hex
    identity = engine.run('create', '--name', name, '--pull', 'never', '--network', 'none', '--log-driver', 'none',
                              '--memory', '384m', '--cpus', '0.75', '--env-file', str(env_path),
                              '--mount', f'type=bind,source={data},target=/var/lib/postgresql/data',
                              image, '-c', 'shared_buffers=24MB', '-c', 'max_connections=12').stdout.decode().strip()
    require(re.fullmatch('[0-9a-f]{64}', identity), '隔离 PostgreSQL 容器识别失败')
    try:
        attached = json.loads(engine.run('inspect', identity).stdout)[0]
        require(attached['HostConfig']['NetworkMode'] == 'none' and not attached['HostConfig']['PortBindings']
                and [(mount['Type'], mount['Source'], mount['Destination']) for mount in attached['Mounts']]
                == [('bind', str(data), '/var/lib/postgresql/data')], '隔离 PostgreSQL mount 或网络不符合要求')
        engine.run('start', identity)
        engine.wait(identity, ('pg_isready', '-h', '127.0.0.1', '-U', 'ai', '-d', 'postgres'))
        for db in LOGICAL_DBS:
            sql(engine, identity, 'postgres', f'CREATE DATABASE {db} OWNER ai TEMPLATE template0')
            with (work / f'postgres/{db}.dump').open('rb') as dump:
                engine.run('exec', '-i', identity, 'pg_restore', '-U', 'ai', '-d', db, '--exit-on-error',
                           '--single-transaction', stdin=dump, timeout=900)
            require(sql(engine, identity, db, "SELECT to_regclass('public.users') IS NOT NULL") == 't'
                    and sql(engine, identity, db, 'SELECT count(*) FROM pg_index WHERE NOT indisvalid') == '0',
                    '隔离 PostgreSQL 业务表或索引验收失败')
        engine.run('stop', '--time', '30', identity, timeout=45)
    finally:
        engine.run('rm', '-fv', identity)
    env_path.unlink()


def target_configuration(engine):
    require(AI.resolve() == AI and AI.is_dir() and AI.stat().st_dev == AI.parent.stat().st_dev,
            '目标没有同文件系统的受管 AI 根目录')
    old_env, old_compose = AI / '.env', AI / 'docker-compose.yml'
    require(all(path.is_file() and not path.is_symlink() for path in (old_env, old_compose)), '目标共享环境或管理 Compose 缺失')
    current = set(compose(engine, old_compose, old_env, 'config', '--services').decode().splitlines())
    require(current.issubset(SERVICES), '目标 Compose 含非 AI 服务, 拒绝整份替换')
    return old_env, old_compose


def extract_configuration(work):
    raw = work / 'source-config'
    raw.mkdir()
    nested(work / 'ai-config.tar.gz', raw, CONFIG_FILES, False)
    layout = work / 'layout'
    layout.mkdir()
    nested(work / 'ai-bind.tar.gz', layout, APP_FILES, True)
    require(checksum(raw / 'ai-db/init-multi-db.sh') == checksum(layout / 'ai-db/init-multi-db.sh'), '两份数据库初始化脚本不一致')
    return raw, layout


def present(value):
    return isinstance(value, str) and bool(value.strip()) and '${' not in value


def jwt_in_config(path):
    # 只识别仓库生成的 yaml 块及单行标量; 无法识别的写法不能充当凭据证明.
    if not path.is_file():
        return False
    blocks = re.findall(r'(?m)^jwt:[ \t]*(?:#[^\r\n]*)?\r?\n((?:[ \t]+[^\r\n]*\r?\n|\r?\n)*)',
                        path.read_text(encoding='utf-8') + '\n')
    if len(blocks) != 1:
        return False
    matches = re.findall(r'''(?m)^[ \t]+secret:[ \t]*("[^"\r\n]*"|'[^'\r\n]*'|[^#\r\n]*?)[ \t]*(?:#[^\r\n]*)?$''', blocks[0])
    if len(matches) != 1:
        return False
    scalar = matches[0].strip()
    if scalar.startswith(('"', "'")) and len(scalar) > 1 and scalar[0] == scalar[-1]:
        return present(scalar[1:-1])
    return present(scalar) and scalar.lower() not in {'null', '~', 'true', 'false', 'yes', 'no'} and not scalar.startswith(('|', '>', '*', '&', '{', '['))


def authentication(document, layout):
    services = document['services']
    pg = services['ai-db'].get('environment', {})
    new = services['new-api'].get('environment', {})
    sub = services['sub2api'].get('environment', {})
    if present(sub.get('JWT_SECRET')):
        jwt_location, jwt_present = 'compose.sub2api.JWT_SECRET', True
    else:
        explicit = sub.get('CONFIG_FILE') or ''
        data = sub.get('DATA_DIR') or ''
        if explicit == '/app/config.yaml':
            jwt_location = 'bind.sub2api/config.yaml.jwt.secret'
            jwt_present = jwt_in_config(layout / 'sub2api/config.yaml')
        elif explicit == '/app/data/config.yaml' or not explicit and data in ('', '/app/data'):
            jwt_location = 'bind.sub2api/data/config.yaml.jwt.secret'
            config = layout / 'sub2api/data/config.yaml'
            if not explicit and not config.exists():
                jwt_location = 'bind.sub2api/config.yaml.jwt.secret'
                config = layout / 'sub2api/config.yaml'
            jwt_present = jwt_in_config(config)
        else:
            jwt_location, jwt_present = 'unsupported-config-location', False
    return {
        'postgres_password': ('compose.ai-db.POSTGRES_PASSWORD', present(pg.get('POSTGRES_PASSWORD'))),
        'newapi_session': ('compose.new-api.SESSION_SECRET', present(new.get('SESSION_SECRET'))),
        'sub2api_jwt': (jwt_location, jwt_present),
    }


def source_compose(engine, raw):
    # 先用源包自带环境解析, 宿主环境已在 TargetEngine 中隔离; 不给缺值填入目标旧凭据.
    document = json.loads(compose(engine, raw / 'docker-compose.yml', raw / '.env', 'config',
                                  '--no-env-resolution', '--format', 'json'))
    require(not any(service.get('env_file') for service in document['services'].values()),
            '源 Compose 另有未纳入保全的服务环境文件')
    return document


def validate_configuration(engine, work, old_env):
    raw, layout = extract_configuration(work)
    expanded = source_compose(engine, raw)
    require(all(found for _, found in authentication(expanded, layout).values()),
            '源运行配置缺少明确认证项, 可运行 diagnose-online-auth 确认位置')
    env_file = work / 'environment'
    env_file.write_bytes(merged_env((raw / '.env').read_bytes(), old_env.read_bytes()))
    images = json.loads((work / 'images.json').read_text())
    require(set(images) == set(SERVICES) and all(DIGEST.fullmatch(image) for image in images.values()), '运行镜像锁无效')
    override = json.loads((work / 'compose.images.json').read_text())
    require(override == {'services': {name: {'image': image, 'pull_policy': 'never'} for name, image in images.items()}}, '镜像锁两份记录不同')
    document = validate_compose(expanded, images)
    check_target_network(engine, document['networks'][PROJECT])
    check_pg_image(engine, images['ai-db'])
    compose_file = work / 'compose.json'
    compose_file.write_text(json.dumps(literal(document), indent=2) + '\n', encoding='utf-8')
    validated = json.loads(compose(engine, compose_file, env_file, 'config', '--format', 'json'))
    require(validated == document, '固定的目标 Compose 重读发生变化')
    return images, document


def preflight_online(engine):
    old_env, old_compose = target_configuration(engine)
    before = checksum(old_env), checksum(old_compose)
    with tempfile.TemporaryDirectory(prefix='.howe-ai-online-check-', dir=BASE) as temporary:
        work = Path(temporary)
        unpack_online(work)
        validate_configuration(engine, work, old_env)
    require((checksum(old_env), checksum(old_compose)) == before, '预检期间目标配置发生变化')


def diagnose_online_auth(engine):
    with tempfile.TemporaryDirectory(prefix='.howe-ai-online-auth-', dir=BASE) as temporary:
        work = Path(temporary)
        unpack_online(work)
        raw, layout = extract_configuration(work)
        found = authentication(source_compose(engine, raw), layout)
    for field, (location, exists) in found.items():
        print(f'{field} location={location} present={str(exists).lower()}')


def prepare(engine):
    if STATE.exists():
        state = read_state()
        if state['phase'] in ('prepared', 'installing', 'writes-possible', 'started'):
            if state['phase'] == 'prepared':
                verify_prepared(state)
            return state['manifest']
    no_unexpected_containers(engine)
    require(all(not (AI / name).exists() and not (AI / name).is_symlink() for name in DATA_DIRS), '目标遗留 AI 数据尚未清理')
    old_env, old_compose = target_configuration(engine)
    with tempfile.TemporaryDirectory(prefix='.howe-target-ai-', dir=AI.parent) as temporary:
        work = Path(temporary) / 'work'
        work.mkdir(mode=0o700)
        publish_state({}, 'verify-final-package')
        digest = unpack_final(work)
        data = {'manifest': digest, 'env_before': checksum(old_env), 'compose_before': checksum(old_compose)}
        candidate = AI.parent / ('.howe-ai-candidate-' + digest[:16])
        if candidate.exists():
            pending = json.loads(private_bytes(candidate / 'receipt.json', 16384))
            require(all(pending[key] == value for key, value in data.items()), '已保存候选与当前归档或目标基线不同')
            verify_prepared(pending)
            publish_state(pending, 'prepared')
            return digest
        publish_state(data, 'validate-compose')
        images, document = validate_configuration(engine, work, old_env)
        layout, env_file, compose_file = work / 'layout', work / 'environment', work / 'compose.json'
        (work / 'target.original.env').write_bytes(old_env.read_bytes())
        (work / 'target.original.compose').write_bytes(old_compose.read_bytes())
        for image in images.values():
            engine.run('image', 'inspect', image)
        publish_state(data, 'restore-isolated-postgres')
        pg_candidate(engine, work, document['services']['ai-db'], images['ai-db'])
        publish_state(data, 'verify-isolated-redis')
        rehearse_redis(engine, images['ai-redis'], work)
        redis = layout / 'ai-redis/data'
        redis.mkdir(parents=True)
        shutil.copyfile(work / 'redis.rdb', redis / 'dump.rdb')
        require(all(path.is_dir() for path in (layout / name for name in DATA_DIRS)), '候选目录不完整')
        require(not candidate.exists() and not candidate.is_symlink(), '候选目录已存在; 需审查独立候选')
        data.update(candidate=str(candidate), env_after=checksum(env_file), compose_after=checksum(compose_file),
                    mounts={name: (layout / name).stat().st_ino for name in DATA_DIRS})
        for item in ('ai-config.tar.gz', 'ai-bind.tar.gz', 'redis.rdb', 'compose.images.json', 'images.json'):
            (work / item).unlink()
        shutil.rmtree(work / 'source-config')
        shutil.rmtree(work / 'postgres')
        caddy.atomic_write(work / 'receipt.json', (json.dumps(data, indent=2) + '\n').encode())
        work.rename(candidate)
        caddy.sync_directory(AI.parent)
        publish_state(data, 'prepared')
        return digest


def verify_prepared(data):
    candidate = Path(data['candidate'])
    require(candidate.parent == AI.parent and candidate.name == '.howe-ai-candidate-' + data['manifest'][:16],
            '候选路径与回执不符')
    private_directory(candidate)
    require(set(data['mounts']) == set(DATA_DIRS) and all((candidate / 'layout' / name).is_dir()
            and not (candidate / 'layout' / name).is_symlink()
            and (candidate / 'layout' / name).stat().st_ino == inode for name, inode in data['mounts'].items())
            and checksum(candidate / 'environment') == data['env_after'] and checksum(candidate / 'compose.json') == data['compose_after'],
            '已隔离恢复的候选与回执不同')


def no_ai_proxy(value):
    if isinstance(value, dict):
        if value.get('handler') == 'reverse_proxy':
            require(not value.get('dynamic_upstreams'), '目标 Caddy 有未验证的动态上游')
            for upstream in value.get('upstreams', []):
                endpoint = upstream['dial']
                require('{' not in endpoint and not re.search(r':1300[0-3](?:$|[^0-9])', endpoint), '目标 Caddy 仍有 AI 公网路由')
        for nested_value in value.values():
            no_ai_proxy(nested_value)
    elif isinstance(value, list):
        for element in value:
            no_ai_proxy(element)


def check_fence(directory):
    proof = caddy.check(directory)
    documents = caddy.current_documents(directory)
    require(documents[4:6] == ('candidate', 'candidate'), '目标磁盘和运行时 Caddy 都须应用已审查的 AI 503 围栏')
    no_ai_proxy(documents[3]['candidate']['apps']['http']['servers'])
    return proof


def close_ingress(engine, directory, approval_path):
    # 先停驻在目标 503. 只适用于目标六容器均不存在时, 不接触共享代理路由.
    no_unexpected_containers(engine)
    status = approval_path.stat(follow_symlinks=False)
    require(stat.S_ISREG(status.st_mode) and status.st_uid == 0 and not status.st_mode & 0o077,
            '目标围栏批准文件必须是 root 私有普通文件')
    proof = caddy.check(directory)
    approval = json.loads(private_bytes(approval_path, 8192))
    require(approval['transaction_sha256'] == proof and approval.get('ai_only_closure_confirmed') is True
            and approval.get('independent_management_verified') is True, '缺少本次目标 AI 围栏明确批准')
    current = caddy.current_documents(directory)
    no_ai_proxy(current[3]['candidate']['apps']['http']['servers'])
    caddy.change(*current, 'candidate')
    return check_fence(directory)


def check_grant(engine, digest):
    transport = Path(__file__).with_name('migration_transport.sh')
    subprocess.run(['/bin/bash', str(transport), 'final', 'check-grant'], stdout=subprocess.DEVNULL, stderr=engine.log,
                   timeout=300, check=True,
                   env={'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': '/root', 'LC_ALL': 'C'})
    receipt = json.loads(private_bytes(BASE / 'incoming-final/source-write-release.json', 1024))
    require(receipt['final_manifest_sha256'] == digest and receipt['target_machine'] == machine(), '已取写权与本次候选不同')


def install(data):
    candidate = Path(data['candidate'])
    require(candidate.parent == AI.parent and candidate.name == '.howe-ai-candidate-' + data['manifest'][:16], '候选路径与回执不符')
    private_directory(candidate)
    replacements = (('compose.json', 'docker-compose.yml', 'target.original.compose', 'compose_before', 'compose_after'),
                    ('environment', '.env', 'target.original.env', 'env_before', 'env_after'))
    originals = BASE / ('target-ai-original-' + data['manifest'][:16])
    originals.mkdir(mode=0o700, exist_ok=True)
    private_directory(originals)
    for _, config, original, before, after in replacements:
        path = AI / config
        require(not path.is_symlink() and checksum(path) in {data[before], data[after]}, '目标环境或 Compose 发生外部漂移')
        saved = originals / config
        if not saved.exists():
            require(not saved.is_symlink() and checksum(candidate / original) == data[before], '原目标配置副本摘要偏离')
            caddy.atomic_write(saved, (candidate / original).read_bytes())
        require(not saved.is_symlink() and checksum(saved) == data[before], '独立保存的原目标配置摘要偏离')
    for directory, inode in data['mounts'].items():
        source = candidate / 'layout' / directory
        target = AI / directory
        if source.exists():
            require(not target.exists() and not target.is_symlink() and not source.is_symlink() and source.stat().st_ino == inode,
                    '服务目录发生并发变化')
            source.rename(target)
            caddy.sync_directory(AI)
            caddy.sync_directory(source.parent)
        else:
            require(target.is_dir() and not target.is_symlink() and target.stat().st_ino == inode, '服务目录恢复进度与回执不符')
    for artifact, config, _, before, after in replacements:
        path = AI / config
        current = checksum(path)
        require(current in {data[before], data[after]} and not path.is_symlink(), '目标环境或 Compose 发生外部漂移')
        if current != data[after]:
            replacement = candidate / artifact
            require(checksum(replacement) == data[after], '待发布目标配置摘要偏离')
            caddy.atomic_write(path, replacement.read_bytes())


def open_readiness():
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        for port in PORTS.values():
            try:
                with socket.create_connection(('127.0.0.1', int(port)), timeout=2):
                    pass
            except OSError:
                break
        else:
            return
        time.sleep(2)
    raise TargetError('四个 AI 应用端口未全部完成本机验收')


def start(engine, fence):
    data = read_state()
    require(data['phase'] in {'prepared', 'installing', 'writes-possible', 'started'}, '尚无验收通过的最终候选')
    check_grant(engine, data['manifest'])
    proof = check_fence(fence)
    require(data.get('target_fence', proof) == proof, '目标保护围栏与已开始的恢复不同')
    if data['phase'] == 'prepared':
        verify_prepared(data)
        no_unexpected_containers(engine)
        data['target_fence'] = proof
        publish_state(data, 'installing')
    if data['phase'] == 'installing':
        install(data)
        publish_state(data, 'writes-possible')
    else:
        require(checksum(AI / '.env') == data['env_after'] and checksum(AI / 'docker-compose.yml') == data['compose_after'],
                '稳定目录配置摘要已变化')
    document = json.loads(compose(engine, AI / 'docker-compose.yml', AI / '.env', 'config', '--format', 'json'))
    check_target_network(engine, document['networks'][PROJECT])
    check_retry_containers(engine, document)
    require(check_fence(fence) == proof, '启动前目标围栏发生变化')
    compose(engine, AI / 'docker-compose.yml', AI / '.env', 'up', '-d', '--pull', 'never', '--wait', '--wait-timeout', '600',
            *SERVICES, timeout=660)
    no_unexpected_containers(engine, started=True)
    open_readiness()
    require(check_fence(fence) == proof, '启动期间目标围栏发生变化')
    publish_state(data, 'started')
    candidate = Path(data['candidate'])
    if candidate.exists():
        private_directory(candidate)
        require(candidate.parent == AI.parent and candidate.name == '.howe-ai-candidate-' + data['manifest'][:16]
                and not any((candidate / 'layout').iterdir()), '目标候选仍含未发布服务数据')
        shutil.rmtree(candidate)


def local_http(port, path):
    connection = HTTPConnection('127.0.0.1', int(port), timeout=5)
    try:
        connection.request('GET', path, headers={'Connection': 'close'})
        response = connection.getresponse()
        try:
            return response.status, response.getheader('Location', '')
        finally:
            response.close()
    except (HTTPException, OSError):
        return None, ''
    finally:
        connection.close()


def local_redirect(location, port, path):
    try:
        target = urlsplit(location)
        return (target.path == path and not (target.query or target.fragment or target.username or target.password)
                and ((not target.scheme and not target.netloc)
                     or (target.scheme == 'http' and target.hostname == '127.0.0.1'
                         and target.port == int(port))))
    except ValueError:
        return False


def verify_live(engine):
    data = read_state()
    require(data['phase'] == 'started', '只允许验收已完成本地启动的目标')
    check_grant(engine, data['manifest'])
    require(checksum(AI / '.env') == data['env_after'] and checksum(AI / 'docker-compose.yml') == data['compose_after'],
            '目标运行配置已偏离迁移回执')
    document = json.loads(compose(engine, AI / 'docker-compose.yml', AI / '.env', 'config', '--format', 'json'))
    check_target_network(engine, document['networks'][PROJECT])
    check_retry_containers(engine, document)
    containers = no_unexpected_containers(engine, started=True)
    require({item['Name'].lstrip('/') for item in containers} == set(SERVICES),
            '运行容器与六个 AI 服务身份不一致')
    health = {item['Name'].lstrip('/'): item['State'].get('Health', {}).get('Status', 'not_configured')
              for item in containers}
    counts = {}
    for database in LOGICAL_DBS:
        query = "BEGIN READ ONLY; SET LOCAL statement_timeout='5s'; SELECT count(*) FROM public.users; COMMIT;"
        result = engine.run('exec', 'ai-db', 'psql', '-XqAt', '-v', 'ON_ERROR_STOP=1', '-U', 'ai',
                            '-d', database, '-c', query, timeout=10, check=False)
        count = result.stdout.strip()
        require(result.returncode == 0 and re.fullmatch(rb'[0-9]+', count),
                f'PostgreSQL {database} public.users 只读计数未通过')
        counts[database] = int(count)
    redis = engine.run('exec', 'ai-redis', 'redis-cli', '--raw', 'PING', timeout=10, check=False)
    redis_ok = redis.returncode == 0 and redis.stdout.strip() == b'PONG'
    http = {}
    for service, (normal_path, protected_path) in LIVE_PATHS.items():
        port = PORTS[service]
        status, location = local_http(port, normal_path)
        if service == 'kiro-rs' and status in HTTP_REDIRECTS and local_redirect(location, port, '/admin/'):
            status, _ = local_http(port, '/admin/')
        denied, location = local_http(port, protected_path)
        auth_ok = denied in (401, 403)
        if service == '9router' and denied in HTTP_REDIRECTS:
            auth_ok = local_redirect(location, port, '/login')
        http[service] = {'normal_status': status, 'normal_ok': status is not None and 200 <= status < 300,
                         'unauthenticated_status': denied, 'authentication_rejected': auth_ok}
    report = {
        'containers': {name: {'running': True, 'health': health[name]} for name in sorted(health)},
        'postgres_public_users_count': counts,
        'redis_ping': 'PONG' if redis_ok else 'failed',
        'loopback_http': http,
        'upstream_inference': 'not_checked',
        'sse': 'not_checked',
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    require(redis_ok and all(value in ('healthy', 'not_configured') for value in health.values())
            and all(row['normal_ok'] and row['authentication_rejected'] for row in http.values()),
            '目标本机验收未全部通过')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('preflight-online', 'diagnose-online-auth', 'prepare', 'start', 'status',
                                           'check-target-fenced', 'close-target-ingress', 'verify-live'))
    parser.add_argument('fence', nargs='?', type=Path)
    parser.add_argument('--approval', type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        require(os.geteuid() == 0, '目标 AI 恢复需要 root')
        if args.action in ('preflight-online', 'diagnose-online-auth'):
            private_directory(BASE)
            with tempfile.TemporaryFile(dir=BASE) as log:
                if args.action == 'diagnose-online-auth':
                    diagnose_online_auth(TargetEngine(log))
                    return
                preflight_online(TargetEngine(log))
            print('TARGET_AI_ONLINE_COMPATIBILITY_PASSED')
            return
        with target_lock():
            if args.action == 'status':
                result = read_state() if STATE.exists() else {'phase': 'not-prepared'}
                if result['phase'] == 'prepared':
                    verify_prepared(result)
                print('TARGET_AI_STATUS phase=' + result['phase'] + (' final_manifest_sha256=' + result['manifest']
                      if 'manifest' in result else ''))
                return
            if args.action == 'check-target-fenced':
                require(args.fence is not None, '需要目标 Caddy 围栏目录')
                print('TARGET_AI_FENCED transaction_sha256=' + check_fence(args.fence))
                return
            if args.action == 'verify-live':
                verify_live(TargetEngine(subprocess.DEVNULL))
                return
            with (BASE / 'target-ai-private.log').open('ab') as log:
                engine = TargetEngine(log)
                if args.action == 'prepare':
                    print('TARGET_AI_PREPARED final_manifest_sha256=' + prepare(engine))
                elif args.action == 'close-target-ingress':
                    require(args.fence is not None and args.approval is not None, '关闭目标 AI 入口须现场候选与显式批准')
                    print('TARGET_AI_FENCED transaction_sha256=' + close_ingress(engine, args.fence, args.approval))
                else:
                    require(args.fence is not None, '启动需要实际目标 Caddy 保护围栏')
                    start(engine, args.fence)
                    print('TARGET_AI_STARTED_LOCAL_ONLY')
    except TargetError as exc:
        sys.exit(f'TARGET_AI_FAILED: {exc}')
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, tarfile.TarError,
            caddy.FenceError, RehearsalError, RuntimeError) as exc:
        sys.exit(f'TARGET_AI_FAILED phase={args.action} type={type(exc).__name__}; 查询私有目标状态')


if __name__ == '__main__':
    main()
