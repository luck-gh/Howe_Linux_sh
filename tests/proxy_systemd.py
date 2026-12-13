"""仅用 python3 -B tests/proxy_systemd.py run 显式运行的 Linux root 隔离实验.

真实 systemd 调度升级、限时终止和快照回退. 服务、包与配置均为实验文件,
不探测生产 TLS, 不重启机器. 开机路径通过独立启动已启用的恢复单元验证.
"""

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time


OLD, NEW = "1.0.0", "1.1.0"
WINDOW, ACTION, STOP = 18, 7, 2
UNITS = Path("/etc/systemd/system")
CASES = ("unconfirmed", "accept", "fault", "disconnect", "hang", "boot")
EXPIRES = ("unconfirmed", "disconnect", "hang")
DEFINITION = "[Service]\nExecStart=/usr/bin/true\n"


def check(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def configure(release):
    """入口副本和快照各自加载同目录的实验模块, 只开放本次事务的系统命令."""
    root = release.SOURCE.parent
    check(re.fullmatch(r"/var/lib/howe-proxy-lab-[a-z0-9_]+", str(root))
          and root.stat().st_uid == 0 and not root.stat().st_mode & 0o077, "实验目录不安全")
    case = (root / "case").read_text()
    check(case in CASES, "实验场景无效")
    release.BASE = root
    release.SCRIPTS += ("proxy_systemd.py",)
    release.WINDOW_SECONDS, release.ACTION_SECONDS, release.STOP_SECONDS = WINDOW, ACTION, STOP
    release.BINARIES = {name: root / name for name in ("sing-box", "caddy")}
    release.CONFIGS = {name: root / (name + ".conf") for name in release.BINARIES}
    release.packages.SING_BOX, release.packages.CADDY = root / "sing-box", root / "caddy"
    release.running = lambda name: (release.BINARIES[name].read_text(), 123)
    release.endpoints = lambda name: []
    real_command = release.command

    def definitions(name):
        path = root / (name + ".service")
        return [(path, path.read_bytes())]

    def stage(point, current, target):
        (point / "sing-box.old").write_text(current["sing-box"])
        (point / "sing-box.new").write_text(target["sing-box"])

    def verify(point, current, target):
        for role, versions in (("old", current), ("new", target)):
            check((point / ("sing-box." + role)).read_text() == versions["sing-box"], "模拟包不符")

    def health(name, targets, expected, config, *, pid=None, watch=False):
        release.require(release.running(name)[0] == expected, "实验版本错误")
        release.require(release.digest(release.CONFIGS[name]) == config[1], "实验配置错误")
        if expected == NEW and watch and case in ("fault", "disconnect", "hang"):
            release.CONFIGS[name].write_text("changed")
            if case == "fault":
                raise release.PackageError("模拟候选故障")
            if case == "disconnect":
                os._exit(85)
            # 留下收到 SIGTERM 的证据, 继续占锁直到 systemd 强制终止.
            signal.signal(signal.SIGTERM, lambda *_: (root / "term").touch())
            time.sleep(WINDOW + 5)
            raise RuntimeError("卡死任务未被限时终止")
        return 123

    def command(label, *args, **kwargs):
        if args[:2] == ("systemd-analyze", "verify") or args == ("sync", "-f", UNITS):
            return real_command(label, *args, **kwargs)
        state = release.read_state()
        ident = state["id"]
        if args == ("systemctl", "restart", "sing-box.service"):
            # 单独打开同一锁文件, 确认写入期间持有排他锁.
            with (root / "operation.lock").open("rb") as lock:
                try:
                    release.fcntl.flock(lock, release.fcntl.LOCK_EX | release.fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    raise RuntimeError("实验替换未持锁")
            version = release.running("sing-box")[0]
            source = release.SOURCE.name
            task = "rollback" if source == ident else "trial"
            check(f"howe-proxy-{task}-{ident}.service" in Path("/proc/self/cgroup").read_text(),
                  "替换未在预期的 systemd 单元内执行")
            with (root / "events").open("a") as events:
                print(json.dumps([version, source, time.time()]), file=events)
            return b""
        allowed = {release.unit(state) + suffix for suffix in (".service", ".timer")}
        if args == ("systemctl", "daemon-reload") or (
                args[0] == "systemctl" and args[1] in ("enable", "disable", "is-enabled", "is-active", "show")
                and any(arg in allowed for arg in args)
                and all(arg in allowed or arg.startswith("-") or arg == "NextElapseUSecRealtime"
                        for arg in args[2:])):
            return real_command(label, *args, **kwargs)
        raise RuntimeError(f"实验禁止调用 {label}")

    release.definitions, release.health = definitions, health
    release.packages.stage, release.packages.verify = stage, verify
    release.command = release.packages.command = command


def invoke(*cmd, timeout=12, success=True):
    result = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout,
                            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"})
    missing = (cmd[:2] == ("systemctl", "show") and result.returncode == 4
               and result.stdout.strip() in ("inactive", "not-found"))
    check((result.returncode == 0 or missing) == success, f"{cmd} 返回 {result.returncode}: {result.stderr.strip()}")
    return result.stdout.strip()


def entry_copy(root):
    source = Path(__file__).resolve().parents[1] / "ai_stack"
    dest = root / "source"
    dest.mkdir()
    text = (source / "proxy_release.py").read_text()
    anchor = 'if __name__ == "__main__":\n    main()'
    check(text.count(anchor) == 1, "升级入口结构改变")
    script = dest / "proxy_release.py"
    script.write_text(text.replace(anchor, 'if __name__ == "__main__":\n'
                                   "    import sys, proxy_systemd\n"
                                   "    proxy_systemd.configure(sys.modules[__name__])\n"
                                   "    main()"))
    shutil.copyfile(source / "proxy_packages.py", dest / "proxy_packages.py")
    shutil.copyfile(__file__, dest / "proxy_systemd.py")
    for name in ("sing-box", "caddy"):
        (root / name).write_text(OLD)
        (root / (name + ".conf")).write_text("original")
        (root / (name + ".service")).write_text(DEFINITION)
    return script


def active(name):
    return invoke("systemctl", "show", name, "-p", "ActiveState", "--value")


def cleanup(names, paths, stamp):
    """仅清理试运行前逐一确认不存在的专属单元、链接和持久化时间戳."""
    for name in names:
        if active(name) not in ("inactive", "failed"):
            invoke("systemctl", "stop", name)
        if active(name) == "failed":
            invoke("systemctl", "reset-failed", name)
    if any(os.path.lexists(path) for path in paths):
        for path in paths:
            path.unlink(missing_ok=True)
        invoke("systemctl", "daemon-reload")
    stamp.unlink(missing_ok=True)
    check(not any(os.path.lexists(path) for path in (*paths, stamp))
          and all(active(name) == "inactive" for name in names), "实验残留系统任务")


def exercise(root, case):
    (root / "case").write_text(case)
    entry = entry_copy(root)
    cli = ("/usr/bin/python3", "-B", entry)
    invoke(*cli, "prepare", "--sing-box", NEW, "--caddy", OLD)

    def state():
        return json.loads((root / "current.json").read_text())

    ident = state()["id"]
    check(re.fullmatch("[0-9a-f]{16}", ident), "实验事务标识无效")
    point = root / ident
    (point / "timer-probe").touch()
    trial = f"howe-proxy-trial-{ident}.service"
    timer = f"howe-proxy-rollback-{ident}.timer"
    service = f"howe-proxy-rollback-{ident}.service"
    names = (trial, timer, service)
    paths = (UNITS / timer, UNITS / service, UNITS / "timers.target.wants" / timer,
             UNITS / "multi-user.target.wants" / service)
    stamp = Path("/var/lib/systemd/timers") / ("stamp-" + timer)
    check(not any(os.path.lexists(path) for path in (*paths, stamp))
          and all(invoke("systemctl", "show", name, "-p", "LoadState", "--value") == "not-found"
                  for name in names), "实验单元重名")
    try:
        invoke(*cli, "trial", "--id", ident, "--service", "sing-box", "--backup-verified",
               timeout=WINDOW + 5, success=case in ("unconfirmed", "accept", "boot"))
        before = state()
        deadline = before["deadline"]
        if case != "fault":
            phase = "trial" if case in ("unconfirmed", "accept", "boot") else "applying"
            check(before["phase"] == phase and (root / "sing-box").read_text() == NEW,
                  "未保留预期的候选状态")
            check(active(timer) == "active" and all(path.exists() for path in paths), "恢复任务未启用")
            check(f"{point}/proxy_release.py rollback --id {ident}" in (UNITS / service).read_text(),
                  "回退没有指向独立预备点")
        if case == "accept":
            invoke(*cli, "accept", "--id", ident, "--client-verified")
        elif case == "boot":
            invoke("systemctl", "stop", timer)
            (root / "sing-box.conf").write_text("changed")
            (root / "sing-box.service").write_text(DEFINITION + "# changed\n")
            invoke("systemctl", "start", service)
        elif case in EXPIRES:
            if case == "hang":
                check((root / "term").exists(), "未收到限时终止信号")
            check(active(trial) == "inactive" and time.time() < deadline, "升级任务未在到期前退出")
            # 移除发起入口, 确保单元仅依赖快照.
            entry.unlink()
            print(f"WAIT {case} phase={before['phase']} deadline={deadline}", flush=True)
            end = time.monotonic() + WINDOW + 10
            while state()["phase"] != "rolled_back" or active(service) != "inactive":
                check(time.monotonic() < end, "等待独立回退超时")
                time.sleep(0.25)

        expected = "accepted" if case == "accept" else "rolled_back"
        check(state()["phase"] == expected and not any(os.path.lexists(p) for p in paths),
              "终态或单元清理不符")
        events = (root / "events").read_text()
        rows = [json.loads(line) for line in events.splitlines()]
        sequence = [[NEW, "source"]]
        if case != "accept":
            sequence.append([OLD, "source" if case == "fault" else ident])
            check((rows[-1][2] >= deadline) == (case in EXPIRES), "回退时机错误")
        check([row[:2] for row in rows] == sequence, "版本切换顺序或快照来源不符")
        invoke("/usr/bin/python3", "-B", point / "proxy_release.py", "rollback", "--id", ident)
        check(state()["phase"] == expected and (root / "events").read_text() == events
              and (root / "sing-box").read_text() == sequence[-1][0]
              and (root / "sing-box.service").read_text() == DEFINITION
              and (root / "sing-box.conf").read_text() == "original", "重复回退或恢复内容不符")
    finally:
        cleanup(names, paths, stamp)


def run():
    check(sys.platform == "linux" and os.geteuid() == 0 and Path("/run/systemd/system").is_dir(),
          "需要 root 和已启动的 systemd")
    os.umask(0o077)

    def interrupt(signum, frame):
        raise SystemExit(128 + signum)

    for number in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(number, interrupt)
    for case in CASES:
        start = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="howe-proxy-lab-", dir="/var/lib") as directory:
            print(f"START {case} {directory}", flush=True)
            exercise(Path(directory), case)
        check(not os.path.lexists(directory), "实验目录未清理")
        print(f"PASS {case} cleanup=ok elapsed={time.monotonic() - start:.1f}s", flush=True)


if __name__ == "__main__":
    if sys.argv[1:] != ["run"]:
        raise SystemExit("仅限显式执行 python3 -B tests/proxy_systemd.py run")
    run()
