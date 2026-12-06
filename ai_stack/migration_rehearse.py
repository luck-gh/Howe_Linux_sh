"""用在线保全包演练数据库恢复. 只创建无网络、无主机挂载的临时容器."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

from migration_images import DIGEST, SERVICES


DATABASES = {'newapi': ('users', 'tokens', 'channels', 'logs'),
             'sub2api': ('users', 'accounts', 'groups', 'api_keys', 'usage_logs')}
PAYLOAD = {'images.json', 'redis.rdb', *(f'postgres/{name}.dump' for name in DATABASES)}
DOCKER = ('docker', '--host', 'unix:///var/run/docker.sock')
MIB = 1024**2


class RehearsalError(Exception):
    """可安全显示的演练校验失败."""


def require(condition, message):
    if not condition:
        raise RehearsalError(message)


def private_directory(path):
    status = path.stat()
    require(path.is_absolute() and path.resolve() == path and path.is_dir()
            and status.st_uid == 0 and status.st_mode & 0o777 == 0o700,
            '工作目录必须是规范路径且由 root 独占 (0700)')


@contextmanager
def private_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        status = os.fstat(stream.fileno())
        require((status.st_mode & 0o170000) == 0o100000 and status.st_uid == 0
                and status.st_mode & 0o077 == 0, '保全包或摘要不是 root 私有普通文件')
        yield stream


def copy_digest(stream, destination=None):
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b''):
        digest.update(block)
        if destination is not None:
            destination.write(block)
    return digest.hexdigest()


def fingerprint(stream):
    status = os.fstat(stream.fileno())
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns


def extract_payload(archive, work):
    """只验证并提取本次演练所需素材, 拒绝任意归档路径、链接及重复成员."""
    members = {}
    for member in archive:
        name = PurePosixPath(member.name)
        require(not name.is_absolute() and '..' not in name.parts and '\\' not in member.name
                and (member.isreg() or member.isdir()) and name.as_posix() not in members,
                '保全包存在不安全或重复的归档成员')
        members[name.as_posix()] = member
    manifest = members['preservation.json']
    require(manifest.isreg() and 0 < manifest.size <= 256 * 1024, '保全清单大小无效')
    with archive.extractfile(manifest) as stream:
        data = json.load(stream)
    require(data['format'] == 1 and data['kind'] == 'online-preservation'
            and data['cross_service_consistent'] is False and data['final_clash_metering'] is False,
            '只接受标明时间边界的在线保全包')
    require(all(data['scope'][scope] == 'captured' for scope in ('ai-config', 'postgres', 'redis')),
            '在线保全包缺少数据库或镜像范围')
    total = 0
    for name in sorted(PAYLOAD):
        member = members[name]
        record = data['files'][name]
        require(member.isreg() and member.size == record['size'] and member.size > 0
                and re.fullmatch(r'[0-9a-f]{64}', record['sha256']), '数据库素材大小或摘要无效')
        total += member.size
    require(members['images.json'].size <= 8192 and shutil.disk_usage(work).free > total + 256 * MIB,
            '演练目录空间不足或镜像锁文件超限')
    for name in sorted(PAYLOAD):
        output = work / name
        output.parent.mkdir(exist_ok=True)
        with archive.extractfile(members[name]) as source, output.open('xb') as destination:
            require(copy_digest(source, destination) == data['files'][name]['sha256'], '数据库素材摘要不匹配')
    images = json.loads((work / 'images.json').read_text(encoding='utf-8'))
    require(set(images) == set(SERVICES) and all(DIGEST.fullmatch(image) for image in images.values()),
            '六服务镜像锁无效')
    return images


def verify(artifact, work):
    private_directory(artifact.parent)
    sidecar = artifact.with_name(artifact.name + '.sha256')
    with private_file(sidecar) as stream:
        match = re.fullmatch(rb'([0-9a-f]{64})  ' + re.escape(os.fsencode(artifact.name)) + rb'\n', stream.read(256))
    require(match is not None, '传输摘要格式无效')
    with private_file(artifact) as stream:
        original = fingerprint(stream)
        digest = copy_digest(stream)
        require(digest == match[1].decode('ascii'), '传输摘要不匹配')
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode='r:') as archive:
            images = extract_payload(archive, work)
        require(fingerprint(stream) == original, '校验期间保全包发生变化')
        return digest, images


class Engine:
    def __init__(self, log):
        self.log = log

    def run(self, *args, stdin=None, timeout=30, check=True):
        return subprocess.run([*DOCKER, *args], stdin=subprocess.DEVNULL if stdin is None else stdin,
                              stdout=subprocess.PIPE, stderr=self.log, check=check, timeout=timeout)

    @contextmanager
    def container(self, kind, image, options, command):
        name = f'howe-rehearse-{kind}-{uuid.uuid4().hex}'
        created = self.run('create', '--name', name, '--label', 'howe-purpose=offline-restore-rehearsal',
                           '--pull', 'never', '--network', 'none', '--log-driver', 'none',
                           '--cpus', '0.75', '--memory', '384m', '--memory-swap', '384m',
                           '--pids-limit', '128', '--security-opt', 'no-new-privileges=true',
                           *options, image, *command)
        identifier = created.stdout.decode('ascii').strip()
        require(re.fullmatch(r'[0-9a-f]{64}', identifier), '临时容器标识无效')
        try:
            result = self.run('inspect', identifier)
            config = json.loads(result.stdout)[0]
            host = config['HostConfig']
            require(host['NetworkMode'] == 'none' and not host['PortBindings'] and not host['PublishAllPorts']
                    and not host['Binds'] and not host['Privileged']
                    and all(mount['Type'] == 'volume' for mount in config['Mounts']),
                    '临时容器的隔离条件未满足')
            self.run('start', identifier)
            yield identifier
        finally:
            self.run('rm', '-fv', identifier)

    def wait(self, container, command):
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            result = self.run('exec', container, *command, timeout=5, check=False)
            if result.returncode == 0:
                return result.stdout
            state = self.run('inspect', '--format', '{{.State.Status}}', container).stdout.strip()
            require(state == b'running', '隔离容器提前退出')
            time.sleep(1)
        raise RehearsalError('隔离数据库未在期限内就绪')


def sql(engine, container, db, statement):
    return engine.run('exec', container, 'psql', '-X', '-U', 'ai', '-d', db, '-v', 'ON_ERROR_STOP=1',
                      '-Atc', statement, timeout=90).stdout.decode('ascii').strip()


def rehearse_postgres(engine, image, work):
    # trust 仅存在于临时无网络容器内, 生产数据库凭据不传入 Docker 或日志.
    options = ('-e', 'POSTGRES_USER=ai', '-e', 'POSTGRES_DB=postgres', '-e', 'POSTGRES_HOST_AUTH_METHOD=trust')
    command = ('postgres', '-c', 'shared_buffers=24MB', '-c', 'max_connections=12')
    result = {}
    with engine.container('pg', image, options, command) as container:
        engine.wait(container, ('pg_isready', '-h', '127.0.0.1', '-U', 'ai', '-d', 'postgres'))
        for db, expected in DATABASES.items():
            sql(engine, container, 'postgres', f'CREATE DATABASE {db} OWNER ai TEMPLATE template0')
            with (work / f'postgres/{db}.dump').open('rb') as dump:
                engine.run('exec', '-i', container, 'pg_restore', '-U', 'ai', '-d', db,
                           '--exit-on-error', '--single-transaction', stdin=dump, timeout=900)
            n_tables = int(sql(engine, container, db,
                               "SELECT count(*) FROM pg_tables WHERE schemaname NOT IN ('pg_catalog','information_schema')"))
            invalid = int(sql(engine, container, db, 'SELECT count(*) FROM pg_index WHERE NOT indisvalid'))
            require(n_tables > 0 and invalid == 0, '恢复后没有业务表或发现无效索引')
            tables = {}
            for table in expected:
                exists = sql(engine, container, db, f"SELECT to_regclass('public.{table}') IS NOT NULL") == 't'
                if exists:
                    tables[table] = int(sql(engine, container, db, f'SELECT count(*) FROM public.{table}'))
            require('users' in tables, '恢复后缺少预期业务表 users')
            result[db] = {'tables': n_tables, 'invalid_indexes': invalid, 'known_table_rows': tables,
                          'missing_optional_tables': sorted(set(expected) - tables.keys())}
    return result


def rehearse_redis(engine, image, work):
    command = ('sh', '-ec', 'while [ ! -f /data/dump.rdb ]; do sleep 1; done; '
               'exec redis-server --dir /data --dbfilename dump.rdb --save "" --appendonly no')
    with engine.container('redis', image, (), command) as container:
        with (work / 'redis.rdb').open('rb') as snapshot:
            engine.run('exec', '-i', container, 'sh', '-ec',
                       'umask 077; cat > /data/.incoming.rdb; redis-check-rdb /data/.incoming.rdb >&2; '
                       'mv /data/.incoming.rdb /data/dump.rdb', stdin=snapshot, timeout=300)
        require(engine.wait(container, ('redis-cli', 'PING')).strip() == b'PONG', '隔离 Redis 未通过 PING')
        info = engine.run('exec', container, 'redis-cli', 'INFO', 'keyspace').stdout.decode('ascii')
        return {'keys_by_db': {int(db): int(keys) for db, keys in re.findall(r'^db(\d+):keys=(\d+),', info, re.M)},
                'rdb_checked_and_loaded': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('artifact', type=Path)
    parser.add_argument('receipt', type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    def stop(_signum, _frame):
        raise RehearsalError('隔离演练已中断')
    signal.signal(signal.SIGTERM, stop)
    phase = 'preflight'
    try:
        require(os.geteuid() == 0, '要求 root')
        private_directory(args.receipt.parent)
        require(not args.receipt.exists() and not args.receipt.is_symlink(), '演练回执路径已存在')
        with tempfile.TemporaryDirectory(prefix='.howe-rehearse-', dir=args.receipt.parent) as temporary:
            work = Path(temporary)
            phase = 'verify-package'
            artifact_digest, images = verify(args.artifact, work)
            with (work / 'diagnostic.log').open('ab') as log:
                engine = Engine(log)
                phase = 'check-resources'
                docker_root = Path(engine.run('info', '--format', '{{.DockerRootDir}}').stdout.decode().strip())
                dumps = sum((work / f'postgres/{db}.dump').stat().st_size for db in DATABASES)
                redis_bytes = (work / 'redis.rdb').stat().st_size
                require(shutil.disk_usage(docker_root).free > 6 * dumps + 3 * redis_bytes + 512 * MIB,
                        'Docker 数据盘无法覆盖演练恢复余量')
                for service in ('ai-db', 'ai-redis'):
                    engine.run('image', 'inspect', images[service])
                phase = 'restore-postgres'
                postgres = rehearse_postgres(engine, images['ai-db'], work)
                phase = 'restore-redis'
                redis = rehearse_redis(engine, images['ai-redis'], work)
            phase = 'publish-receipt'
            receipt = {'format': 1, 'kind': 'offline-database-rehearsal', 'artifact_sha256': artifact_digest,
                       'cross_service_consistent': False, 'production_ready': False,
                       'postgres': postgres, 'redis': redis}
            candidate = work / 'receipt.json'
            candidate.write_text(json.dumps(receipt, indent=2) + '\n', encoding='utf-8')
            os.link(candidate, args.receipt)
        print('OFFLINE_DATABASE_REHEARSAL_PASSED')
    except RehearsalError as exc:
        sys.exit(f'OFFLINE_DATABASE_REHEARSAL_FAILED phase={phase}: {exc}')
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, tarfile.TarError, KeyboardInterrupt):
        sys.exit(f'OFFLINE_DATABASE_REHEARSAL_FAILED phase={phase}')


if __name__ == '__main__':
    main()
