"""按已盘点的容器身份释放目标端旧 AI 空间, 保留迁移工作目录、源镜像和代理栈."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

from migration_images import SERVICES


BASE = Path('/opt/ai-stack')
WORK = Path('/var/lib/howe-migration')
BACKUPS = Path('/var/backups/howe')
STATE = WORK / 'target-cleanup-plan.json'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def command(*args):
    return subprocess.check_output(args, text=True).strip()


def safe_dir(path):
    require(path.resolve(strict=True) == path and path.is_dir() and not path.is_mount(),
            '目录是挂载点、链接或路径不符: ' + str(path))
    mountinfo = Path('/proc/self/mountinfo').read_text().splitlines()
    require(not any(row.split()[4].startswith(str(path) + '/') for row in mountinfo),
            '目录下另有挂载: ' + str(path))


def old_points():
    safe_dir(BACKUPS)
    result = []
    for entry in sorted(BACKUPS.iterdir()):
        if not re.fullmatch(r'\d{8}-\d{6}(?:\.pre-migrate\.\d+)?', entry.name):
            continue
        safe_dir(entry)
        names = {child.name for child in entry.iterdir()}
        if not {'manifest.json', 'migration.json', 'migrate-manifest.json'} <= names:
            continue
        if not all(stat.S_ISREG(child.lstat().st_mode) for child in entry.iterdir()):
            continue
        result.append(entry.name)
    return result


def containers():
    ids = command('docker', 'ps', '-aq', '--no-trunc').splitlines()
    return json.loads(command('docker', 'inspect', *ids)) if ids else []


def memory():
    return int(re.search(r'^MemAvailable:\s+(\d+)', Path('/proc/meminfo').read_text(), re.M)[1]) * 1024


def check_mounts(all_containers, paths, old_ids):
    for container in all_containers:
        if container['Id'] in old_ids:
            continue
        for mount in container['Mounts']:
            src = Path(mount['Source']).resolve()
            require(not any(src == path or path in src.parents or src in path.parents for path in paths),
                    '其他容器引用旧数据, 停止清理')


def plan():
    safe_dir(BASE)
    safe_dir(WORK)
    require((WORK / 'incoming/artifact.tar').is_file() and (WORK / 'incoming/artifact.tar.sha256').is_file(),
            '缺少已接收的瓦工保全包')
    locks = json.loads((WORK / 'release/image-lock.json').read_text())
    require(set(locks) == set(SERVICES), '目标源镜像清单不全')
    keep = {command('docker', 'image', 'inspect', '--format', '{{.Id}}', ref) for ref in locks.values()}
    all_containers = containers()
    selected = {c['Name'][1:]: c for c in all_containers if c['Name'][1:] in SERVICES}
    require(set(selected) == set(SERVICES), '未识别全部旧容器, 须核对目标状态')
    for name, c in selected.items():
        labels = c['Config']['Labels'] or {}
        require(labels.get('com.docker.compose.service') == name and
                labels.get('com.docker.compose.project.working_dir') == str(BASE),
                '旧 Compose 项目与管理根目录不符')
        safe_dir(BASE / name)
        binds = [Path(m['Source']) for m in c['Mounts'] if m['Type'] == 'bind']
        require(binds and all(p.is_relative_to(BASE / name) for p in binds), '存在规格外业务挂载')
    check_mounts(all_containers, [BASE / name for name in SERVICES], {c['Id'] for c in selected.values()})
    return {'old': {n: selected[n]['Id'] for n in SERVICES},
        'directories': {n: [(BASE / n).stat().st_dev, (BASE / n).stat().st_ino] for n in SERVICES},
        'old_images': sorted(
        {c['Image'] for c in selected.values()} - keep), 'backups': old_points(),
        'before_free': shutil.disk_usage(BASE).free, 'before_mem_available': memory()}


def clean(data):
    locks = json.loads((WORK / 'release/image-lock.json').read_text())
    keep = {command('docker', 'image', 'inspect', '--format', '{{.Id}}', ref) for ref in locks.values()}
    active = containers()
    ids = {c['Id'] for c in active}
    check_mounts(active, [BASE / name for name in SERVICES], set(data['old'].values()))
    for name in ('new-api', 'sub2api', '9router', 'kiro-rs', 'ai-redis', 'ai-db'):
        ident = data['old'][name]
        if ident in ids:
            require(command('docker', 'inspect', '--format', '{{.Name}}', ident) == '/' + name,
                    '旧容器身份发生变化')
            command('docker', 'stop', '--time', '60', ident)
            command('docker', 'rm', ident)
            print('removed_container=' + name, flush=True)
    check_mounts(containers(), [BASE / name for name in SERVICES], set())
    for name in SERVICES:
        path = BASE / name
        if path.exists():
            safe_dir(path)
            require([path.stat().st_dev, path.stat().st_ino] == data['directories'][name],
                    '业务目录已替换, 不允许继续清理')
            shutil.rmtree(path)
            print('removed_old_data=' + name, flush=True)
    for name in data['backups']:
        path = BACKUPS / name
        if path.exists():
            require(name in old_points(), '旧备份点身份发生变化')
            for child in path.iterdir():
                child.unlink()
            path.rmdir()
            print('removed_old_point=' + name, flush=True)
    in_use = {c['Image'] for c in containers()}
    for ident in data['old_images']:
        require(ident not in keep, '禁止删除源端预下载镜像')
        if ident in in_use:
            continue
        images = command('docker', 'image', 'ls', '--quiet', '--no-trunc').splitlines()
        if ident in images:
            # 一个 tag 的删除可连带清除同镜像的 digest 引用. 只按已记录的完整旧 ID 清理.
            require(not any(c['Image'] == ident for c in containers()), '旧镜像有新容器引用')
            command('docker', 'image', 'rm', '--force', ident)
            print('removed_old_image=' + ident[7:19], flush=True)
    for ref in locks.values():
        command('docker', 'image', 'inspect', '--format', '{{.Id}}', ref)
    print('source_images_verified=6', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['inspect', 'clean'])
    args = parser.parse_args()
    os.umask(0o077)
    with (WORK / 'target-cleanup.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (WORK / 'target-cleanup.complete').exists():
            print('cleanup=already_complete')
            return
        data = json.loads(STATE.read_text()) if STATE.exists() else plan()
        if args.action == 'inspect':
            print('old_containers=%d separate_old_images=%d old_migration_points=%d' %
                  (len(data['old']), len(data['old_images']), len(data['backups'])))
        else:
            if not STATE.exists():
                tmp = STATE.with_suffix('.tmp')
                tmp.write_text(json.dumps(data))
                tmp.replace(STATE)
            clean(data)
            (WORK / 'target-cleanup.complete').touch(exist_ok=False)
        print('free_before=%d free_now=%d mem_available_before=%d mem_available_now=%d' %
              (data['before_free'], shutil.disk_usage(BASE).free, data['before_mem_available'], memory()))


if __name__ == '__main__':
    main()
