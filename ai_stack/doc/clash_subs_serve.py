#!/usr/bin/env python3
"""在原订阅 HTTP 服务中串行生成 YAML, 请求直接读取已发布文件."""
import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import yaml

if __package__:
    from . import clash_subs
    from .clash_host_meter import LEDGER as HOST_LEDGER
else:
    import clash_subs
    from clash_host_meter import LEDGER as HOST_LEDGER


DEFAULT_BASE = "/opt/ai-stack/clash"
DEFAULT_CLASH_SUBS = "/opt/ai-stack/clash/clash_subs.py"
DEFAULT_STATS_LOCK = "/run/clash_subs.lock"
DEBOUNCE_SECONDS = 5
SCHEDULE_POLL_SECONDS = 60
RENDER_TIMEOUT_SECONDS = 600
CONFIG_FILES = ("defaults.yaml", "nodes.yaml", "template.yaml")
CACHE_FILES = (clash_subs.IP_GEO_CACHE_FILE, clash_subs.IP_QUALITY_CACHE_FILE,
               clash_subs.EXIT_IP_TRACK_FILE)


@contextmanager
def publication_locks(base, stats_lock):
    """与计量和配置写入使用相同锁顺序, 仅保护快照和发布."""
    import fcntl

    lock_fd = os.open(stats_lock, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        directory = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            yield
        finally:
            os.close(directory)
    finally:
        os.close(lock_fd)


def cache_paths(base):
    """列出生成器需要的持久缓存, 跳过临时文件."""
    return sorted([base / name for name in CACHE_FILES if (base / name).is_file()]
                  + list((base / clash_subs.EXTERNAL_CACHE_DIR).glob("*.yaml")))


def file_revision(path):
    metadata = path.stat()
    return (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns)


def config_revision(subscriptions):
    # 字节变化不阻止发布. 计量导致启停变化时须重新生成候选.
    settings = []
    for sub in subscriptions:
        config = {key: value for key, value in sub.items() if key != "usage"}
        clash_subs.remember_manual_state(config)
        settings.append(config)
    return settings


def input_revisions(base, generator, outputs):
    """对比配置、布局依据和缓存, 排除持续入账的两个账本."""
    paths = [base / name for name in CONFIG_FILES] + [generator]
    paths.extend(path for path in outputs if path.is_file())
    paths.extend(cache_paths(base))
    return {path: file_revision(path) for path in paths}


def publish_files(work, candidates):
    """用原子替换发布完成的候选, 发布失败时恢复已替换文件."""
    prepared = []
    for index, (candidate, dest) in enumerate(candidates):
        dest.parent.mkdir(parents=True, exist_ok=True)
        backup = None
        if dest.exists():
            metadata = dest.stat()
            backup = work / f"{index}.previous"
            os.link(dest, backup)
            if hasattr(os, "chown"):
                os.chown(candidate, metadata.st_uid, metadata.st_gid)
            os.chmod(candidate, metadata.st_mode)
        prepared.append((candidate, dest, backup))

    replaced = []
    try:
        for candidate, dest, backup in prepared:
            os.replace(candidate, dest)
            replaced.append((dest, backup))
    except OSError:
        for dest, backup in reversed(replaced):
            if backup is None:
                dest.unlink()
            else:
                os.replace(backup, dest)
        raise


def refresh_subscriptions(base, generator, stats_lock, force=False):
    """逐份生成私有候选, 并在配置仍为同一版时发布."""
    with tempfile.TemporaryDirectory(prefix=".render-", dir=base) as directory:
        work = Path(directory)
        with publication_locks(base, stats_lock):
            subscriptions = clash_subs.read_subs(base)
            if not subscriptions:
                return 0
            outputs = [Path(clash_subs.output_path(base, sub)) for sub in subscriptions]
            if len(set(outputs)) != len(outputs):
                raise ValueError("多个订阅指向同一份客户端配置")
            revision = input_revisions(base, generator, outputs)
            settings = config_revision(subscriptions)
            # 写账本使用原子替换. 持锁复制它们, 避免候选读取到不同轮次.
            shutil.copyfile(base / "subs.yaml", work / "subs.yaml")
            if (base / HOST_LEDGER).is_file():
                shutil.copyfile(base / HOST_LEDGER, work / HOST_LEDGER)
            for source in revision:
                if source != generator:
                    candidate = work / source.relative_to(base)
                    candidate.parent.mkdir(parents=True, exist_ok=True)
                    # 这些文件的写入使用原子替换, 共享 inode 避免持锁复制大缓存.
                    os.link(source, candidate)

        command = ["nice", "-n", "10", sys.executable, str(generator), "--base", str(work),
                   "render", "--all"]
        if force:
            command.append("--refresh-quality")
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=RENDER_TIMEOUT_SECONDS)

        candidates = [(work / dest.relative_to(base), dest) for dest in outputs]
        if any(not candidate.is_file() or candidate.stat().st_size == 0
               or file_revision(candidate) == revision.get(dest) for candidate, dest in candidates):
            raise ValueError("生成器没有生成全部订阅文件")
        # 先发布外购正文. 进程中断时, 旧 ETag 配新正文会在下次拉取时恢复.
        for candidate in sorted(cache_paths(work), key=lambda path: path.name.endswith(".meta.yaml")):
            dest = base / candidate.relative_to(work)
            if file_revision(candidate) != revision.get(dest):
                candidates.append((candidate, dest))

        with publication_locks(base, stats_lock):
            if (settings != config_revision(clash_subs.read_subs(base))
                    or revision != input_revisions(base, generator, outputs)):
                return None
            publish_files(work, candidates)
        return len(outputs)


class RefreshWorker:
    """由订阅服务持有一个 worker, 合并进行中的客户端刷新请求."""

    def __init__(self, base, generator, stats_lock):
        self.base = Path(base).resolve()
        self.generator = Path(generator).resolve()
        self.stats_lock = stats_lock
        self.condition = threading.Condition()
        self.pending = False
        self.running = False
        self.stopping = False
        self.completed = float("-inf")
        self.startup_due = time.monotonic() + 120
        self.last_interval = None
        self.daily_stamp = self.base / ".render-daily"

    def request(self):
        with self.condition:
            if not self.running and time.monotonic() - self.completed >= DEBOUNCE_SECONDS:
                self.pending = True
                self.condition.notify()

    def stop(self):
        with self.condition:
            self.stopping = True
            self.condition.notify()

    def due(self, defaults):
        """返回计划是否到期、下一次检查等待和本次日历时刻."""
        mode = defaults["refresh_mode"]
        if mode == "off":
            return False, SCHEDULE_POLL_SECONDS, None
        if mode == "interval":
            minutes = int(defaults["stats_refresh_minutes"])
            if minutes <= 0:
                raise ValueError("间隔刷新必须设置正数分钟")
            deadline = self.startup_due if self.last_interval is None else self.last_interval + minutes * 60
            wait = deadline - time.monotonic()
            return wait <= 0, min(SCHEDULE_POLL_SECONDS, wait), None
        if mode != "daily":
            raise ValueError("未知自动刷新模式")
        now = datetime.now()
        clock = datetime.strptime(str(defaults["daily_refresh_time"]), "%H:%M").time()
        due = datetime.combine(now.date(), clock)
        if due > now:
            due -= timedelta(days=1)
        try:
            last = self.daily_stamp.stat().st_mtime
        except FileNotFoundError:
            last = 0
        wait = (due + timedelta(days=1)).timestamp() - now.timestamp()
        return last < due.timestamp(), min(SCHEDULE_POLL_SECONDS, wait), due

    def record_schedule(self, daily_due):
        if daily_due is None:
            self.last_interval = time.monotonic()
        else:
            self.daily_stamp.touch(mode=0o600)

    def run(self):
        while True:
            try:
                defaults = clash_subs.read_defaults(self.base)
                scheduled, wait, daily_due = self.due(defaults)
            except (OSError, ValueError, SystemExit, yaml.YAMLError):
                print("[serve] 刷新配置读取失败", file=sys.stderr)
                with self.condition:
                    if self.stopping:
                        return
                    self.condition.wait(SCHEDULE_POLL_SECONDS)
                continue

            with self.condition:
                if self.stopping:
                    return
                if not (self.pending or scheduled):
                    self.condition.wait(wait)
                    continue
                self.pending = False
                self.running = True

            try:
                if scheduled:
                    # 记录已触发计划. 失败后客户端仍可以按需重试.
                    self.record_schedule(daily_due)
                scheduled_force = str(defaults["refresh_force_recheck"]).lower() == "true"
                force = scheduled and scheduled_force
                count = refresh_subscriptions(self.base, self.generator, self.stats_lock, force)
                if count is None:
                    print("[serve] 发布前配置已变化, 本轮候选未发布", file=sys.stderr)
                else:
                    print(f"[serve] refresh published {count} subscription(s)", file=sys.stderr)
                    # 运行中若到达无需额外强制检测的计划, 本轮也算该计划已执行.
                    became_due, _, daily_due = self.due(defaults)
                    if became_due and (force or not scheduled_force):
                        self.record_schedule(daily_due)
            except subprocess.CalledProcessError as exc:
                print(f"[serve] 订阅生成失败 (退出码 {exc.returncode})", file=sys.stderr)
            except subprocess.TimeoutExpired:
                print("[serve] 订阅生成超时", file=sys.stderr)
            except OSError as exc:
                print(f"[serve] 订阅刷新或发布失败 (系统错误码 {exc.errno})", file=sys.stderr)
            except (ValueError, SystemExit, yaml.YAMLError):
                print("[serve] 订阅刷新或发布失败", file=sys.stderr)
            finally:
                with self.condition:
                    self.running = False
                    self.completed = time.monotonic()
                    self.condition.notify_all()


def load_sub_by_token(base, token):
    for s in clash_subs.read_subs(base):
        if s.get("token") == token:
            return s
    return None


def expire_unix(expire_str):
    if not expire_str:
        return 0
    d = datetime.strptime(str(expire_str), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(d.timestamp())


def build_userinfo(sub):
    total = int(sub.get("traffic_gb", 0)) * 1024 * 1024 * 1024
    used = int((sub.get("usage") or {}).get("period_bytes") or 0)
    exp = expire_unix(sub.get("expire"))
    return f"upload=0; download={used}; total={total}; expire={exp}"


class Handler(BaseHTTPRequestHandler):
    server_version = "ClashSubsServe/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[serve] %s - %s\n" % (self.address_string(), fmt % args))

    def _send_text(self, status, body, extra_headers=None):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_HEAD(self):
        self._serve(head_only=True)

    def do_GET(self):
        self._serve(head_only=False)

    def _serve(self, head_only):
        path = urlsplit(self.path).path
        # caddy 经 handle_path /sub/* 已剥掉前缀；此处兼容剥与不剥两种
        rel = path[len("/sub/"):] if path.startswith("/sub/") else path.lstrip("/")
        rel = rel.rstrip("/")
        # 支持两种形式：<token>  或  <token>/clash.yaml（老 URL 兼容）
        if "/" in rel:
            parts = rel.split("/", 1)
            if len(parts) != 2 or not parts[1].endswith(".yaml"):
                self._send_text(404, "not found\n")
                return
            token = parts[0]
        else:
            token = rel
        if not token or "/" in token or ".." in token:
            self._send_text(404, "not found\n")
            return

        # 只接受已登记的 token. 余额头沿用本次读取的账本.
        try:
            sub = load_sub_by_token(self.server.worker.base, token)
            if sub:
                userinfo = build_userinfo(sub)
                interval = int(sub.get("update_interval_hours", 24))
                out_path = clash_subs.output_path(self.server.worker.base, sub)
        except (OSError, ValueError, SystemExit, yaml.YAMLError):
            self._send_text(503, "subscription state unavailable\n")
            return
        if sub is None:
            self._send_text(404, "subscription not found\n")
            return

        # 请求直接使用最近一次完整发布的 YAML, 生成在线程内完成.
        self.server.worker.request()
        try:
            f = open(out_path, "rb")
        except FileNotFoundError:
            self._send_text(404, "rendered file missing\n",
                            extra_headers={"Subscription-Userinfo": userinfo})
            return

        with f:
            # 对已打开的 inode 取大小, 避免原子替换正好落在两次系统调用之间.
            st = os.fstat(f.fileno())
            self.send_response(200)
            self.send_header("Content-Type", "application/yaml; charset=utf-8")
            self.send_header("Content-Length", str(st.st_size))
            self.send_header("Subscription-Userinfo", userinfo)
            self.send_header("Profile-Update-Interval", str(interval))
            self.send_header(
                "Content-Disposition",
                f'attachment; filename=VPS_{sub["name"]}.yaml',
            )
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if not head_only:
                shutil.copyfileobj(f, self.wfile, length=64 * 1024)


def main():
    p = argparse.ArgumentParser(description="Clash 订阅按需刷新 HTTP 服务")
    p.add_argument("--base", default=DEFAULT_BASE)
    p.add_argument("--clash-subs", default=DEFAULT_CLASH_SUBS, dest="clash_subs_py")
    p.add_argument("--stats-lock", default=DEFAULT_STATS_LOCK)
    p.add_argument("--listen", default="127.0.0.1")
    p.add_argument("--port", type=int, default=13888)
    args = p.parse_args()

    worker = RefreshWorker(args.base, args.clash_subs_py, args.stats_lock)
    with ThreadingHTTPServer((args.listen, args.port), Handler) as httpd:
        httpd.worker = worker
        threading.Thread(target=worker.run, name="subscription-render", daemon=True).start()
        sys.stderr.write(f"[serve] listening on {args.listen}:{args.port} base={args.base}\n")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            worker.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
