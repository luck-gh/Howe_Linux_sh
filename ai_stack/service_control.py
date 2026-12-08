#!/usr/bin/env python3
"""AI 服务栈的只读状态与人工启停记录。"""

import argparse
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import time


DIFY = Path('/opt/dify/docker')
COMPOSE_FILES = ('compose.yaml', 'compose.yml', 'docker-compose.yaml', 'docker-compose.yml')
PROTECTED = {'caddy', 'sing-box'}
ACTIONS = ('start', 'stop', 'restart')


class ControlError(ValueError):
    pass


@dataclass(frozen=True)
class Service:
    key: str
    name: str
    kind: str
    target: str

    @classmethod
    def parse(cls, spec):
        parts = spec.split('|')
        if len(parts) != 4:
            raise argparse.ArgumentTypeError('服务注册表格式错误')
        service = cls(*parts)
        if (not re.fullmatch(r'[A-Z][A-Z0-9_]*', service.key) or not service.name
                or service.kind not in ('docker', 'systemd')
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', service.target)):
            raise argparse.ArgumentTypeError('服务注册表包含无效服务')
        return service


@dataclass(frozen=True)
class Status:
    installation: str
    actual: str


def query(args, *, directory=None):
    return subprocess.run(args, cwd=directory, text=True, capture_output=True, timeout=6,
                          env={**os.environ, 'LC_ALL': 'C'})


def image_ref(value):
    if value.startswith('sha256:'):
        return value
    name, at, digest = value.partition('@')
    slash, colon = name.rfind('/'), name.rfind(':')
    tag = name[colon + 1:] if colon > slash else 'latest'
    name = name[:colon] if colon > slash else name
    first, sep, rest = name.partition('/')
    if first in ('docker.io', 'index.docker.io'):
        name = rest
    elif sep and ('.' in first or ':' in first or first == 'localhost'):
        return name + ('@' + digest if at else ':' + tag)
    if '/' not in name:
        name = 'library/' + name
    return 'docker.io/' + name + ('@' + digest if at else ':' + tag)


def local_images():
    result = query(['docker', 'image', 'ls', '--all', '--digests', '--no-trunc',
                    '--format', '{{.Repository}}|{{.Tag}}|{{.Digest}}|{{.ID}}'])
    result.check_returncode()
    images = set()
    for line in result.stdout.splitlines():
        repo, tag, digest, identity = line.split('|')
        if repo != '<none>' and tag != '<none>':
            images.add(image_ref(repo + ':' + tag))
        if repo != '<none>' and digest != '<none>':
            images.add(image_ref(repo + '@' + digest))
        images.add(identity)
    return images


def project(base):
    if not any((base / name).is_file() for name in COMPOSE_FILES):
        return {}, {}
    config = query(['docker', 'compose', 'config', '--format', 'json'], directory=base)
    config.check_returncode()
    services = json.loads(config.stdout)['services']
    current = query(['docker', 'compose', 'ps', '--all', '--format', '{{.Service}}|{{.State}}'], directory=base)
    current.check_returncode()
    states = defaultdict(list)
    for line in current.stdout.splitlines():
        name, state = line.split('|')
        states[name].append(state)
    return services, states


def native_status(name):
    result = query(['systemctl', 'show', name + '.service', '-p', 'LoadState', '-p', 'ActiveState'])
    fields = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    if fields.get('LoadState') == 'not-found':
        return Status('downloaded' if shutil.which(name) else 'absent', 'missing')
    result.check_returncode()
    if fields['LoadState'] != 'loaded':
        return Status('installed', 'unavailable')
    states = {'active': 'running', 'inactive': 'stopped', 'failed': 'failed',
              'activating': 'changing', 'deactivating': 'changing', 'reloading': 'changing'}
    return Status('installed', states[fields['ActiveState']])


def docker_status(service, spec, containers, images):
    dify = service.key == 'DIFY'
    selected = 'nginx' if dify else service.target
    found = containers.get(selected, [])
    if dify and selected not in spec and not found:
        return Status('absent', 'missing')
    if found or dify and any(containers.values()):
        if found and all(value == 'running' for value in found):
            return Status('installed', 'running')
        if any(value in ('running', 'restarting', 'removing') for value in found):
            return Status('installed', 'changing')
        if 'paused' in found:
            return Status('installed', 'paused')
        if found and not set(found) <= {'created', 'exited', 'dead'}:
            return Status('installed', 'unknown')
        if dify and any(state == 'running' for name, states in containers.items() if name in spec
                        for state in states):
            return Status('installed', 'partial')
        return Status('installed', 'stopped')
    if selected not in spec:
        return Status('absent', 'missing')
    inputs = spec.values() if dify else (spec[selected],)
    needed = [entry.get('image') for entry in inputs]
    if images is None:
        return Status('unknown', 'missing')
    cached = all(ref and image_ref(ref) in images for ref in needed)
    return Status('downloaded' if cached else 'not-downloaded', 'missing')


QUERY_ERRORS = (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError)


def observe(base, services):
    projects = {}
    images = None
    docker = [service for service in services if service.kind == 'docker']
    for service in docker:
        directory = DIFY if service.key == 'DIFY' else base
        if directory not in projects:
            try:
                projects[directory] = project(directory)
            except QUERY_ERRORS:
                projects[directory] = None
    if any(spec and any(name not in containers for name in spec)
           for spec, containers in (item for item in projects.values() if item is not None)):
        try:
            images = local_images()
        except QUERY_ERRORS:
            pass  # 仅镜像状态未知，已知容器和原生服务仍可展示。
    result = {}
    for service in services:
        try:
            if service.kind == 'systemd':
                status = native_status(service.target)
            else:
                found = projects[DIFY if service.key == 'DIFY' else base]
                status = docker_status(service, *found, images) if found is not None else Status('unknown', 'unknown')
        except QUERY_ERRORS:
            status = Status('unknown', 'unknown')
        result[service.key] = status
    return result


def allowed(service, status):
    if status.installation == 'downloaded' and service.kind == 'docker':
        return ('start',)
    if status.installation != 'installed' or status.actual not in ('running', 'stopped', 'failed', 'partial'):
        return ()
    if service.kind == 'systemd' and service.target in PROTECTED:
        return ('start',)
    return ACTIONS if status.actual == 'running' else ('start', 'stop')


@contextmanager
def journal(base, *, writable=False):
    path = base / 'service-control.sqlite3'
    if not writable and not path.exists():
        yield None
        return
    with closing(sqlite3.connect(path if writable else path.as_uri() + '?mode=ro', uri=not writable)) as db:
        if writable:
            db.execute('''CREATE TABLE IF NOT EXISTS operations (
                id INTEGER PRIMARY KEY, service TEXT NOT NULL, time TEXT NOT NULL,
                action TEXT NOT NULL, result TEXT NOT NULL, before TEXT NOT NULL, after TEXT
            )''')
        yield db


def latest(db, service):
    if db is None:
        return '-', '-', '-', '-'
    result = db.execute('SELECT time, action, result FROM operations WHERE service=? ORDER BY id DESC LIMIT 1',
                        (service.key,)).fetchone()
    successful = db.execute('SELECT action FROM operations WHERE service=? AND result=? ORDER BY id DESC LIMIT 1',
                            (service.key, 'done')).fetchone()
    expected = ('stopped' if successful[0] == 'stop' else 'running') if successful else '-'
    return expected, *(result or ('-', '-', '-'))


def snapshot(base, services):
    statuses = observe(base, services)
    with journal(base) as db:
        for service in services:
            status = statuses[service.key]
            wanted, stamp, action, outcome = latest(db, service)
            print('|'.join((service.key, status.installation, status.actual, wanted, stamp, action, outcome,
                            ','.join(allowed(service, status)) or '-')))


def history(base, service):
    with journal(base) as db:
        if db is None:
            return
        for stamp, action, result, before, after in db.execute(
                'SELECT time, action, result, before, after FROM operations WHERE service=? ORDER BY id DESC LIMIT 10',
                (service.key,)):
            print('|'.join((stamp, action, result, before, after or '-')))


def command(base, service, status, action):
    if service.kind == 'systemd':
        return ['systemctl', action, service.target + '.service'], None
    directory, names = (DIFY, []) if service.key == 'DIFY' else (base, [service.target])
    if action == 'start' and (status.actual == 'missing' or service.key == 'DIFY'):
        options = [] if service.key == 'DIFY' else ['--no-deps']
        return ['docker', 'compose', 'up', '-d', '--pull', 'never', '--no-build', '--no-recreate', *options, *names], directory
    options = ['--no-deps'] if action == 'restart' and names else []
    return ['docker', 'compose', action, *options, *names], directory


def control(base, service, action):
    base.mkdir(parents=True, exist_ok=True)
    fd = os.open(base / '.service-control.lock', os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ControlError('另一项服务操作尚未结束') from exc
        before = observe(base, [service])[service.key]
        if action not in allowed(service, before):
            raise ControlError('当前服务状态或代理保护条件不允许此操作')
        with journal(base, writable=True) as db:
            stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
            with db:
                attempt = db.execute('INSERT INTO operations(service,time,action,result,before) VALUES (?,?,?,?,?)',
                                     (service.key, stamp, action, 'pending', before.actual)).lastrowid
            args, directory = command(base, service, before, action)
            exit_status = 0
            try:
                exit_status = subprocess.run(args, cwd=directory, check=False, timeout=90).returncode
            except (OSError, subprocess.TimeoutExpired):
                exit_status = 1
            expected = ('stopped', 'failed') if action == 'stop' else ('running',)
            after = observe(base, [service])[service.key].actual
            deadline = time.monotonic() + 6
            while not exit_status and after == 'changing' and time.monotonic() < deadline:
                time.sleep(0.5)
                after = observe(base, [service])[service.key].actual
            outcome = 'done' if not exit_status and after in expected else 'failed'
            if after in ('unknown', 'changing'):
                outcome = 'pending'
            with db:
                db.execute('UPDATE operations SET result=?,after=? WHERE id=?', (outcome, after, attempt))
            if outcome != 'done':
                raise ControlError('命令失败或实际状态尚未确认，已记录本次操作')


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', type=Path, required=True)
    commands = parser.add_subparsers(dest='mode', required=True)
    listing = commands.add_parser('snapshot')
    listing.add_argument('services', type=Service.parse, nargs='+')
    recent = commands.add_parser('history')
    recent.add_argument('service', type=Service.parse)
    act = commands.add_parser('control')
    act.add_argument('action', choices=ACTIONS)
    act.add_argument('service', type=Service.parse)
    args = parser.parse_args()
    base = args.base.resolve()
    try:
        if args.mode == 'snapshot':
            snapshot(base, args.services)
        elif args.mode == 'history':
            history(base, args.service)
        else:
            control(base, args.service, args.action)
    except (ControlError, sqlite3.Error, OSError) as exc:
        parser.exit(1, f'服务管理失败：{exc}\n')


if __name__ == '__main__':
    main()
