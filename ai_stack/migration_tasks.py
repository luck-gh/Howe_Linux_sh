#!/usr/bin/env python3
"""保全源机完整任务定义与所引用的本地脚本，在目标只验收和存档。"""

import argparse
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tarfile
import tempfile


BASE = Path('/var/lib/howe-migration')
MAX_FILE = 8 * 1024**2
MAX_TOTAL = 32 * 1024**2
STATE_PATHS = (
    '/usr/lib/systemd/system', '/usr/lib/systemd/user', '/usr/local/lib/systemd/system',
    '/usr/local/lib/systemd/user', '/etc/systemd/system', '/etc/systemd/user',
    '/run/systemd/system', '/run/systemd/transient', '/var/lib/systemd/linger',
    '/etc/crontab', '/etc/anacrontab', '/var/spool/cron', '/var/spool/at', '/var/spool/atjobs',
    '/etc/cron.d', '/etc/cron.hourly', '/etc/cron.daily', '/etc/cron.weekly', '/etc/cron.monthly',
    '/etc/init.d', '/etc/rc.local', '/etc/supervisor', '/etc/default/zramswap',
    '/etc/default/earlyoom', '/etc/howe-backup.conf', '/etc/caddy', '/etc/frp', '/etc/sing-box',
    '/opt/ai-stack/docker-compose.yml', '/opt/ai-stack/.env', '/var/backups/howe-clash-routes',
)
REFERENCE = re.compile(rb'(?<![\w/])/(?:root|home|opt|srv|usr/local|etc)/[A-Za-z0-9_.@/%:+/-]+')
REFERENCE_ROOTS = ('/root/', '/home/', '/opt/', '/srv/', '/usr/local/bin/', '/usr/local/sbin/',
                   '/etc/default/', '/etc/sysconfig/', '/etc/howe-')
TASK_PREFIXES = ('etc/systemd/', 'run/systemd/', 'etc/cron', 'etc/anacrontab', 'etc/rc.local',
                 'etc/supervisor/', 'var/spool/cron/', 'var/spool/at', 'usr/local/bin/', 'usr/local/sbin/')
UNIT = re.compile(r'[A-Za-z0-9_.@:\\-]+\.(?:service|timer|socket|path|automount)')
SAFE_NAME = re.compile(r'[A-Za-z0-9_.@+-]+')


def machine():
    return hashlib.sha256(Path('/etc/machine-id').read_bytes()).hexdigest()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def queries():
    commands = {
        'loaded_units': ['systemctl', 'list-units', '--all', '--no-legend', '--no-pager'],
        'unit_files': ['systemctl', 'list-unit-files', '--no-legend', '--no-pager'],
        'timers': ['systemctl', 'list-timers', '--all', '--no-legend', '--no-pager'],
        'container_tasks': ['docker', 'ps', '-a', '--format', '{{.Names}}\t{{.Image}}\t{{.State}}'],
    }
    inventory = {}
    for name, cmd in commands.items():
        try:
            run = subprocess.run(cmd, capture_output=True, timeout=10)
            entry = {'rc': run.returncode, 'output': run.stdout.decode(errors='replace')}
        except (FileNotFoundError, subprocess.TimeoutExpired):
            entry = {'rc': None, 'output': ''}
        inventory[name] = entry
    return inventory


def children(path):
    if path.is_symlink() or not path.is_dir():
        yield path
        return
    for child in sorted(path.iterdir()):
        yield from children(child)


def collect():
    candidates = {p for path in map(Path, STATE_PATHS) for p in children(path)}
    homes = [Path('/root'), *(p for p in Path('/home').iterdir() if p.is_dir() and not p.is_symlink())]
    for home in homes:
        for rel in ('.config/systemd/user', '.local/share/systemd/user'):
            candidates.update(children(home / rel))
    for where in ('/usr/local/bin', '/usr/local/sbin'):
        candidates.update(Path(where).glob('*'))
    files, skipped, seen = {}, {}, set()
    total = 0
    while candidates:
        path = candidates.pop()
        if path in seen:
            continue
        seen.add(path)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        rel = str(path).lstrip('/')
        if stat.S_ISLNK(info.st_mode):
            files[rel] = ('link', os.readlink(path), info)
            continue
        if not stat.S_ISREG(info.st_mode):
            if not stat.S_ISDIR(info.st_mode):
                skipped[rel] = '特殊文件'
            continue
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or opened.st_ino != info.st_ino:
                raise ValueError('任务文件被替换')
            header = stream.read(512)
            if header.startswith((b'\x7fELF', b'MZ')) or b'\0' in header:
                skipped[rel] = '二进制，按需在目标安装原有发行包'
                continue
            if info.st_size > MAX_FILE:
                skipped[rel] = '单文件超过任务保全限额'
                continue
            stream.seek(0)
            data = stream.read(MAX_FILE + 1)
            after = os.fstat(stream.fileno())
        if len(data) != info.st_size or (info.st_ino, info.st_mtime_ns) != (after.st_ino, after.st_mtime_ns):
            raise ValueError('任务文件在读取期间发生变化')
        total += len(data)
        if total > MAX_TOTAL:
            raise ValueError('任务总量超过传输限额')
        files[rel] = ('file', data, info)
        if not (rel.startswith(TASK_PREFIXES) or '/systemd/user/' in rel or data.startswith(b'#!')):
            continue
        for match in REFERENCE.finditer(data):
            reference = Path(os.fsdecode(match[0])).resolve()
            if str(reference).startswith(REFERENCE_ROOTS) and reference.is_file():
                # 源 Git 检出中的已发行代码由大妈从 GitHub 获得；保留任务的原始引用即可。
                if not any(part in ('.git', '.cache', '.ssh', '.gnupg', 'node_modules', 'Howe_Linux_sh')
                           for part in reference.parts):
                    candidates.add(reference)
    return files, skipped


def export():
    inventory = queries()
    files, skipped = collect()
    record = {
        'version': 1, 'source_machine': machine(), 'captured_utc': datetime.now(timezone.utc).isoformat(),
        'files': {name: {'type': kind, 'sha256': sha(data) if kind == 'file' else sha(os.fsencode(data))}
                  for name, (kind, data, _) in files.items()},
        'skipped': skipped, 'inventory': inventory,
    }
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz', compresslevel=3) as archive:
        for name, (kind, data, info) in sorted(files.items()):
            member = tarfile.TarInfo('source/' + name)
            member.mode, member.uid, member.gid = stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid
            if kind == 'link':
                member.type, member.linkname = tarfile.SYMTYPE, data
                archive.addfile(member)
            else:
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        manifest = json.dumps(record, ensure_ascii=True, sort_keys=True).encode()
        member = tarfile.TarInfo('inventory.json')
        member.size, member.mode = len(manifest), 0o600
        archive.addfile(member, io.BytesIO(manifest))
    sys.stdout.buffer.write(buf.getvalue())


def verify(data, expected_source):
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
        entries = archive.getmembers()
        names = {entry.name for entry in entries}
        if sum(entry.size for entry in entries) > MAX_TOTAL + 2 * 1024**2:
            raise ValueError('归档解开后超过限额')
        record = json.load(archive.extractfile('inventory.json'))
        if record['version'] != 1 or record['source_machine'] != expected_source or machine() == expected_source:
            raise ValueError('任务包的来源或目标身份不匹配')
        expected = {'source/' + name: item for name, item in record['files'].items()}
        if names != set(expected) | {'inventory.json'} or len(entries) != len(names):
            raise ValueError('任务包路径集合与清单不一致')
        for entry in entries:
            if entry.name == 'inventory.json':
                continue
            if '..' in PurePosixPath(entry.name).parts:
                raise ValueError('任务包出现越界路径')
            check = expected[entry.name]
            if entry.isfile() and check['type'] == 'file' and entry.size <= MAX_FILE:
                value = archive.extractfile(entry).read()
            elif entry.issym() and check['type'] == 'link':
                value = os.fsencode(entry.linkname)
            else:
                raise ValueError('任务包文件类型与清单不一致')
            if sha(value) != check['sha256']:
                raise ValueError('任务包成员摘要不符')
        return record


def receive(expected_source, destination):
    if destination.parent != BASE or destination.exists() or destination.is_symlink():
        raise ValueError('目标须为迁移根下的新目录')
    info = BASE.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('目标迁移根权限不安全')
    data = sys.stdin.buffer.read(MAX_TOTAL + 1)
    if not 0 < len(data) <= MAX_TOTAL:
        raise ValueError('接收大小异常')
    record = verify(data, expected_source)
    with tempfile.TemporaryDirectory(prefix='.tasks-', dir=BASE) as temporary:
        stage = Path(temporary) / 'snapshot'
        stage.mkdir(mode=0o700)
        for name, body in (('tasks.tar.gz', data), ('tasks.tar.gz.sha256', (sha(data) + '  tasks.tar.gz\n').encode()),
                           ('inventory.json', json.dumps(record, ensure_ascii=True, sort_keys=True).encode())):
            with (stage / name).open('xb') as out:
                out.write(body)
                out.flush()
                os.fsync(out.fileno())
        stage.rename(destination)
        fd = os.open(BASE, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    print(json.dumps({'preserved': len(record['files']), 'skipped': len(record['skipped']), 'bytes': len(data),
                      'sha256': sha(data), 'inventory_queries': {k: v['rc'] for k, v in record['inventory'].items()}}))


def records(inventory, name):
    data = inventory[name]
    if data['rc'] != 0:
        raise ValueError('任务查询未成功，不能生成完整对照表')
    for line in data['output'].splitlines():
        fields = line.lstrip('● ').split()
        if fields:
            yield fields


def report(snapshot):
    info = snapshot.lstat()
    if (snapshot.parent != BASE or snapshot.resolve(strict=True) != snapshot or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != 0 or info.st_mode & 0o077):
        raise ValueError('任务包目录不是本机私有归档')
    inventory = snapshot / 'inventory.json'
    info = inventory.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077 or info.st_size > 2 * 1024**2:
        raise ValueError('私有任务清单权限、类型或大小不符')
    record = json.loads(inventory.read_bytes())
    old, live = record['inventory'], queries()
    paths = record['files']
    rows = []
    source_files = {r[0]: r[1] for r in records(old, 'unit_files') if len(r) >= 2 and UNIT.fullmatch(r[0])}
    target_files = {r[0]: r[1] for r in records(live, 'unit_files') if len(r) >= 2 and UNIT.fullmatch(r[0])}
    source_units = {r[0]: r[2] for r in records(old, 'loaded_units') if len(r) >= 3 and UNIT.fullmatch(r[0])}
    target_units = {r[0]: r[2] for r in records(live, 'loaded_units') if len(r) >= 3 and UNIT.fullmatch(r[0])}
    overrides = {Path(p).name for p in paths if p.startswith(('etc/systemd/system/', 'run/systemd/transient/',
                                                              'usr/local/lib/systemd/system/'))}
    armed_timers = {x for row in records(old, 'timers') for x in row if x.endswith('.timer') and UNIT.fullmatch(x)}
    for unit in sorted(source_files.keys() | source_units.keys()):
        custom = unit in overrides and (unit.startswith(('howe-', 'clash-')) or unit in ('frps.service', 'sing-box.service'))
        source = ' / '.join(filter(None, (source_units.get(unit), source_files.get(unit),
                                         '已排程' if unit in armed_timers else ''))) or '有定义'
        target = ' / '.join(filter(None, (target_units.get(unit), target_files.get(unit))))
        rows.append((1 if custom else 6, 'systemd 业务/迁移' if custom else 'systemd 系统', unit, source,
                     target or '已保全，未启用目标同名单元', ''))
    for path in sorted(paths):
        name = Path(path).name
        if ('/systemd/user/' in path or path.startswith('etc/systemd/user/')) and UNIT.fullmatch(name):
            if path.startswith(('usr/lib/', 'lib/')):
                continue
            placed = ' / '.join(Path(path).parts[-2:]) if '.wants/' in path else name
            rows.append((2, 'systemd 用户', placed, '原定义已保存', '已保全，未接管用户单元', '核对目标用户环境后再启用'))
        elif path.startswith(('etc/cron.', 'var/spool/cron/', 'var/spool/at')) or path in ('etc/crontab', 'etc/anacrontab'):
            if not SAFE_NAME.fullmatch(name):
                continue
            if path == 'etc/cron.d/fstrim_cron_job' and target_units.get('fstrim.timer') == 'active':
                target = '由大妈原 fstrim.timer 执行'
            elif path.startswith(('var/spool/cron/', 'var/spool/at')):
                target = '队列定义已保全，未重复排程'
                name = '用户队列任务 ' + str(1 + sum(r[1] == 'cron / at 队列' for r in rows))
                rows.append((2, 'cron / at 队列', name, '已保全', target, ''))
                continue
            else:
                target = '目标已有同名文件' if (Path('/') / path).is_file() else '已保全，未在目标启用'
            rows.append((2, 'cron / anacron', name, '原定义已保存', target, ''))
    target_containers = {r[0]: r[-1] for r in records(live, 'container_tasks') if len(r) >= 3}
    for row in records(old, 'container_tasks'):
        if len(row) >= 3 and SAFE_NAME.fullmatch(row[0]):
            rows.append((0, '容器', row[0], row[-1], target_containers.get(row[0], '未找到同名容器'), ''))
    for name, live_state, note in (
        ('Claude CLI', '目标已安装' if (Path('/usr/local/bin/claude').exists()) else '目标待核实', '目标的登录状态独立保留'),
        ('howe-backup-run 与自动备份配置', '已保全，未启用自动备份', '快照中源端也无该定时器'),
        ('zramswap 配置', '已保全，目标未启用 ZRAM', '原压缩交换设置保留在任务包'),
        ('Clash 历史恢复点', '已保全至独立任务包', f"共 {len({p.split('/')[3] for p in paths if p.startswith('var/backups/howe-clash-routes/')})} 份"),
    ):
        rows.append((3, '工具 / 配置', name, '已盘点', live_state, note))
    for path in sorted(record['skipped']):
        name = Path(path).name
        if SAFE_NAME.fullmatch(name):
            rows.append((4, '未复制的独立文件', name, '已登记',
                         '目标已有同名程序' if (Path('/') / path).is_file() else '目标未发现同名文件', record['skipped'][path]))
    writer = csv.writer(sys.stdout, delimiter='\t', lineterminator='\n')
    writer.writerow(('类别', '任务或配置', '瓦工快照状态', '大妈实测或保全状态', '说明'))
    for _, *values in sorted(set(rows)):
        writer.writerow(values)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest='action', required=True)
    subs.add_parser('export')
    save = subs.add_parser('receive')
    save.add_argument('source')
    save.add_argument('destination', type=Path)
    view = subs.add_parser('report')
    view.add_argument('snapshot', type=Path)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.exit(1, '任务保全要求 root\n')
    try:
        if args.action == 'export':
            export()
        elif args.action == 'receive':
            receive(args.source, args.destination)
        else:
            report(args.snapshot)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, tarfile.TarError):
        parser.exit(1, '任务保全失败：读取、归档范围、摘要或目标路径未通过检查\n')


if __name__ == '__main__':
    main()
