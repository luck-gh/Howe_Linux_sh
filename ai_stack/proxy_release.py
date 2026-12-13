#!/usr/bin/env python3
"""为大妈的 sing-box 与 Caddy 准备升级, 一次仅试运行一个服务."""

import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import select
import shutil
import socket
import ssl
import subprocess
import tempfile
import time

import proxy_packages as packages
from proxy_packages import PackageError, command


BASE = Path("/var/lib/howe-proxy-release")
UNITS = Path("/etc/systemd/system")
SOURCE = Path(__file__).resolve().parent
SCRIPTS = ("proxy_release.py", "proxy_packages.py")
BINARIES = {"sing-box": packages.SING_BOX, "caddy": packages.CADDY}
CONFIGS = {"sing-box": Path("/etc/sing-box/config.json"), "caddy": Path("/etc/caddy/Caddyfile")}
ACTIVE = ("armed", "applying", "trial")
WINDOW_SECONDS = 600
ACTION_SECONDS = 420
STOP_SECONDS = 15


def require(ok, reason):
    if not ok:
        raise PackageError(reason)


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def install_source(previous=None):
    """初装仅新增管理脚本, 修订只允许替换摘要匹配的代理入口."""
    root = Path.home() / "Howe_Linux_sh" / "ai_stack"
    require(root.resolve(strict=True) == root, "管理目录路径不符")
    if previous is not None:
        name = "proxy_release.py"
        dst = root / name
        require(re.fullmatch(r"[a-f0-9]{64}", previous), "旧版摘要无效")
        require(digest(root / "proxy_packages.py") == digest(SOURCE / "proxy_packages.py"),
                "软件包模块与测试基线不符")
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            staged = Path(tmp) / name
            shutil.copyfile(SOURCE / name, staged)
            require(not dst.is_symlink() and digest(dst) == previous, "服务器入口已改变, 停止替换")
            staged.chmod(dst.stat().st_mode & 0o777)
            staged.replace(dst)
        require(digest(dst) == digest(SOURCE / name), "管理入口回读不符")
        print("PROXY_SCRIPT_VERIFIED")
        return
    names = (*SCRIPTS, "frps_release.py")
    for name in names:
        dst = root / name
        require(not dst.is_symlink() and (not dst.exists() or digest(dst) == digest(SOURCE / name)),
                f"{name} 已存在且不同, 拒绝覆盖")
    for name in names:
        dst = root / name
        if not dst.exists():
            with tempfile.NamedTemporaryFile(dir=root) as file:
                file.write((SOURCE / name).read_bytes())
                file.flush()
                os.link(file.name, dst)
        require(digest(dst) == digest(SOURCE / name), f"{name} 回读不符")
    print("SCRIPTS_VERIFIED=3")


def running(name):
    pid = int(command(f"{name} 查询服务进程", "systemctl", "show", "-p", "MainPID", "--value", name))
    require(pid > 0 and (Path("/proc") / str(pid) / "exe").samefile(BINARIES[name]),
            f"{name} 进程与安装路径不一致")
    command(f"{name} 核对服务状态", "systemctl", "is-active", name)
    version = command(f"{name} 查询版本", BINARIES[name], "version")
    prefix = rb"sing-box version " if name == "sing-box" else rb"v"
    match = re.match(prefix + rb"(\d+\.\d+\.\d+)(?:\s|$)", version)
    require(match, f"无法识别 {name} 版本")
    return match[1].decode(), pid


def observe(name):
    return [*running(name), digest(BINARIES[name]), str(CONFIGS[name].resolve(strict=True)),
            digest(CONFIGS[name])]


def baseline():
    return {name: observe(name) for name in BINARIES}


def route_hosts(routes):
    for route in routes:
        for matcher in route.get("match", []):
            yield from matcher.get("host", [])
        for handler in route.get("handle", []):
            yield from route_hosts(handler.get("routes", []))


def endpoints(name):
    """只接受项目管理的本机监听形式, 不通过公网 DNS 查找探测地址."""
    config = CONFIGS[name]
    found = set()
    try:
        if name == "sing-box":
            for item in json.loads(config.read_bytes())["inbounds"]:
                if item["type"] == "anytls":
                    tls = item["tls"]
                    require(tls["enabled"] is True, "sing-box AnyTLS 未启用 TLS")
                    found.add((item["listen"], item["listen_port"], tls["server_name"]))
        else:
            content = config.read_text(encoding="utf-8")
            require(not re.search(r"(?m)^\s*import\s", content) and "{$" not in content,
                    "caddy 无法固定外部引用的配置范围")
            adapted = command("caddy 解析站点", BINARIES[name], "adapt", "--adapter", "caddyfile",
                              "--config", config, cwd=config.parent)
            servers = json.loads(adapted)["apps"]["http"]["servers"]
            for server in servers.values():
                for binding in server["listen"]:
                    address, port = binding.rsplit(":", 1)
                    if port == "80" and not server.get("tls_connection_policies"):
                        continue
                    hosts = set(route_hosts(server["routes"]))
                    require(hosts, "caddy HTTPS 监听缺少可核对的域名")
                    for host in hosts:
                        found.add((address.strip("[]") or "*", int(port), host))
        require(found, f"{name} 未找到受管 TLS 入口")
        for address, port, host in found:
            require(address in ("*", "::", "0.0.0.0", "127.0.0.1", "::1")
                    and type(port) is int and 0 < port <= 65535
                    and re.fullmatch(r"(?:[a-zA-Z0-9-]+\.)+[a-zA-Z][a-zA-Z0-9-]*", host),
                    f"{name} 监听地址、端口或域名不在受管范围")
        return sorted(found)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise PackageError(f"{name} 无法解析完整的 TLS 入口") from None


def check_tls(context, address, port, host):
    with socket.create_connection((address, port), timeout=3) as conn:
        with context.wrap_socket(conn, server_hostname=host):
            pass


def probe(name, pid, targets):
    """先核对所有监听的归属, 再逐个域名严格校验证书."""
    owners = {}
    ports = {port for _, port, _ in targets}
    for row in command(f"{name} 查询 TCP 监听", "ss", "-H", "-lntp").decode().splitlines():
        fields = row.split(maxsplit=5)
        require(len(fields) >= 5, f"{name} 无法识别 TCP 监听记录")
        address, _, port = fields[3].rpartition(":")
        require(port.isdecimal(), f"{name} 无法识别 TCP 监听端口")
        if int(port) not in ports:
            continue
        pids = set(re.findall(r"pid=(\d+)", fields[5])) if len(fields) == 6 else set()
        require(pids == {str(pid)}, f"{name} 端口 {port} 归属不符")
        owners.setdefault(int(port), set()).add(address.strip("[]"))
    context = ssl.create_default_context()
    for index, (address, port, host) in enumerate(targets, 1):
        bound = owners.get(port, set())
        # Linux ss 将双栈通配套接字显示为 *, Caddy 的 :443 也允许单栈通配.
        if address == "*":
            matched = bound & {"*", "0.0.0.0"}
        else:
            matched = bound & ({address, "*"} if address == "::" else {address})
        require(matched, f"{name} 端口 {port} 监听缺失或地址不符")
        local = "::1" if address in ("::", "::1") else "127.0.0.1"
        label = f"{name} 入口 {index} 端口 {port}"
        try:
            check_tls(context, local, port, host)
        except ssl.SSLCertVerificationError as exc:
            raise PackageError(f"{label} 证书验证失败 (代码 {exc.verify_code})") from None
        except OSError as exc:
            raise PackageError(f"{label} 本机 TLS 握手失败 ({type(exc).__name__})") from None


def watch_process(name, pid, seconds):
    """由内核通知主进程退出, 不轮询日志或流量."""
    fd = os.pidfd_open(pid)
    try:
        guard = select.poll()
        guard.register(fd, select.POLLIN)
        require(not guard.poll(seconds * 1000), f"{name} 观察期间进程退出")
    finally:
        os.close(fd)


def health(name, targets, expected, config, *, pid=None, watch=False):
    """只在维护时检查. 观察前后应为同一进程、配置及全部入口."""
    require(targets, f"{name} 缺少待检查的入口")
    for delay in ((0, 30) if watch else (0,)):
        if delay:
            watch_process(name, pid, delay)
        version, current = running(name)
        require(version == expected, f"{name} 运行版本不符")
        require(pid is None or current == pid, f"{name} 观察期间进程已更换")
        pid = current
        path = CONFIGS[name]
        require([str(path.resolve(strict=True)), digest(path)] == config, f"{name} 配置已变化")
        probe(name, pid, targets)
        require(running(name) == (expected, pid), f"{name} 检查期间进程已更换")
        require([str(path.resolve(strict=True)), digest(path)] == config, f"{name} 检查期间配置已变化")
    return pid


def inspect(name):
    before = observe(name)
    files = definitions(name)
    targets = endpoints(name)
    health(name, targets, before[0], before[3:], pid=before[1], watch=True)
    require(observe(name) == before and definitions(name) == files, f"{name} 检查期间基线已变化")
    print(json.dumps(dict(service=name, version=before[0], pid=before[1],
                          listeners=len({(address, port) for address, port, _ in targets}),
                          tls_verified=len(targets), unit_files=len(files), observed_seconds=30)), flush=True)


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_file(path):
    with path.open("rb") as file:
        os.fsync(file.fileno())


def save(state):
    tmp = BASE / "current.next"
    tmp.write_text(json.dumps(state))
    sync_file(tmp)
    os.replace(tmp, BASE / "current.json")
    sync_dir(BASE)


def read_state():
    file = BASE / "current.json"
    if not file.exists():
        return {"phase": "idle", "id": None, "target": {}}
    state = json.loads(file.read_text())
    require(re.fullmatch(r"[0-9a-f]{16}", state["id"]), "事务记录损坏")
    return state


def unit(state):
    return "howe-proxy-rollback-" + state["id"]


def write_units(state, directory, due):
    ident = state["id"]
    service = directory / (unit(state) + ".service")
    timer = directory / (unit(state) + ".timer")
    service.write_text(
        "[Unit]\nDescription=Howe proxy rollback\nStartLimitIntervalSec=15min\nStartLimitBurst=3\n"
        "[Service]\nType=oneshot\nRestart=on-failure\nRestartSec=30s\nTimeoutStartSec=12min\n"
        f"ExecStart=/usr/bin/python3 -B {BASE / ident}/proxy_release.py rollback --id {ident}\n"
        "[Install]\nWantedBy=multi-user.target\n")
    timer.write_text(
        f"[Timer]\nOnCalendar={due:%Y-%m-%d %H:%M:%S} UTC\nPersistent=yes\nAccuracySec=1s\n"
        "[Install]\nWantedBy=timers.target\n")
    command("回退单元预检", "systemd-analyze", "verify", service, timer)
    return service, timer


def intact(state):
    point = BASE / state["id"]
    return all((point / name).is_file() and digest(point / name) == expected
               for name, expected in state["files"].items())


def prepare(state, target):
    require(state["phase"] not in ACTIVE, "已有未验收试运行")
    before = baseline()
    current = {name: values[0] for name, values in before.items()}
    packages.check_versions(current, target)
    for name in current:
        require(tuple(map(int, target[name].split("."))) >= tuple(map(int, current[name].split("."))),
                f"{name} 不允许降级")
    if (state["phase"] == "prepared" and state["baseline"] == before and state["target"] == target
            and intact(state) and all(digest(SOURCE / n) == state["files"][n] for n in SCRIPTS)
            and all(not definition_changes(state, n) for n in CONFIGS)):
        packages.verify(BASE / state["id"], current, target)
        return state
    state = dict(phase="prepared", id=secrets.token_hex(8), target=target, baseline=before)
    with tempfile.TemporaryDirectory(dir=BASE) as tmp:
        point = Path(tmp)
        packages.stage(point, current, target)
        packages.verify(point, current, target)
        for name, config in CONFIGS.items():
            shutil.copyfile(config, point / (name + ".config"))
            require(digest(point / (name + ".config")) == before[name][4], "配置快照不一致")
        for name in SCRIPTS:
            shutil.copyfile(SOURCE / name, point / name)
        state["units"] = {name: save_definitions(point, name) for name in CONFIGS}
        write_units(state, point, datetime.now(timezone.utc) + timedelta(seconds=WINDOW_SECONDS))
        require(before == baseline(), "准备期间进程、配置或二进制发生变化")
        state["files"] = {path.name: digest(path) for path in point.iterdir()}
        for path in point.iterdir():
            sync_file(path)
        sync_dir(point)
        point.rename(BASE / state["id"])
    save(state)
    return state


def rehearse(state):
    """仅让独立的 systemd 短时任务写标记, 不安装回退单元或执行服务操作."""
    require(state["phase"] == "prepared" and intact(state), "没有完整的预备点")
    point = BASE / state["id"]
    marker = point / "timer-probe"
    require(not marker.exists(), "本事务已经完成定时演练")
    command("启动独立标记演练", "systemd-run", "--quiet", "--collect",
            "--unit=howe-proxy-probe-" + state["id"], "--on-active=8s",
            "--timer-property=AccuracySec=1s", "/usr/bin/touch", marker)


def protection(state):
    timer = unit(state) + ".timer"
    command("核对开机恢复", "systemctl", "is-enabled", unit(state) + ".service")
    command("核对回退计时器", "systemctl", "is-enabled", timer)
    command("核对回退计时器", "systemctl", "is-active", timer)
    next_time = command("读取回退触发点", "systemctl", "show", timer, "-p",
                        "NextElapseUSecRealtime", "--value", "--timestamp=unix").strip()
    require(next_time == f"@{state['deadline']}".encode() and time.time() < state["deadline"],
            "回退触发时间与事务期限不符或已到期")


def arm(state):
    due = datetime.now(timezone.utc) + timedelta(seconds=WINDOW_SECONDS)
    for suffix in (".timer", ".service"):
        require(not os.path.lexists(UNITS / (unit(state) + suffix)), "回退单元重名")
    state.update(phase="armed", deadline=int(due.timestamp()))
    save(state)
    timer = unit(state) + ".timer"
    try:
        write_units(state, UNITS, due)
        command("装载回退计时器", "systemctl", "daemon-reload")
        command("启用开机恢复", "systemctl", "enable", unit(state) + ".service")
        command("启用回退计时器", "systemctl", "enable", "--now", timer)
        command("持久化回退单元及开机链接", "sync", "-f", UNITS)
        protection(state)
    except (OSError, PackageError):
        finish(state, "prepared")
        raise


def finish(state, phase):
    state["phase"] = phase
    save(state)
    cleanup(state)


def cleanup(state):
    timer = unit(state) + ".timer"
    if (UNITS / timer).exists():
        command("解除已结束的回退计时器", "systemctl", "disable", "--now", timer)
    service = unit(state) + ".service"
    if (UNITS / service).exists():
        command("解除已结束的开机恢复", "systemctl", "disable", service)
    for suffix in (".timer", ".service"):
        (UNITS / (unit(state) + suffix)).unlink(missing_ok=True)
    sync_dir(UNITS)
    command("移除已结束的回退单元", "systemctl", "daemon-reload")


def wait_running(name, expected):
    """Type=simple 在 exec 前即可返回, 等待进程实际切换并稳定."""
    deadline = time.monotonic() + 12
    while True:
        try:
            version, pid = running(name)
            require(version == expected, "运行版本与预期不同")
            time.sleep(0.5)
            require(running(name) == (expected, pid), "新进程尚未稳定")
            return
        except (PackageError, FileNotFoundError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)


def definitions(name):
    """只读取目标服务的主单元和专用 drop-in, 排除共享配置及跨服务链接."""
    unit_name = name + ".service"
    roots = (UNITS, Path("/usr/lib/systemd/system"), Path("/lib/systemd/system"))
    raw = command(f"{name} 查询服务定义", "systemctl", "show", "--all",
                  "--property=FragmentPath,DropInPaths", unit_name)
    try:
        fields = dict(line.split("=", 1) for line in raw.decode().splitlines())
        paths = [Path(fields["FragmentPath"]), *map(Path, fields["DropInPaths"].split())]
    except (KeyError, ValueError):
        raise PackageError(f"{name} 服务定义列表无效") from None
    entries, seen = [], set()
    for index, path in enumerate(paths):
        require(path.is_absolute() and path.is_file(), f"{name} 服务定义缺失或路径无效")
        target = path.resolve(strict=True)
        for candidate in (path, target):
            if index == 0:
                allowed = candidate.name == unit_name and candidate.parent in roots
            else:
                allowed = (candidate.suffix == ".conf" and candidate.parent.name == unit_name + ".d"
                           and candidate.parent.parent in roots)
            require(allowed, f"{name} 服务定义超出受管范围")
        require(target not in seen, f"{name} 服务定义重复")
        seen.add(target)
        entries.append((path, target.read_bytes()))
    return entries


def file_record(path):
    target = path.resolve(strict=True)
    info = target.stat()
    return dict(path=str(path), target=str(target), uid=info.st_uid, gid=info.st_gid,
                mode=info.st_mode & 0o777)


def save_private(path, data):
    with path.open("xb") as file:
        os.fchmod(file.fileno(), 0o600)
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
    sync_dir(path.parent)


def save_definitions(point, name):
    records = []
    for index, (path, data) in enumerate(definitions(name)):
        save_private(point / f"{name}.unit.{index}", data)
        records.append(file_record(path))
    return records


def sealed_data(state, filename):
    path = BASE / state["id"] / filename
    require(not path.is_symlink() and path.is_file(), "回退文件缺失或类型异常")
    data = path.read_bytes()
    require(hashlib.sha256(data).hexdigest() == state["files"].get(filename), "回退文件校验不符")
    return data


def definition_changes(state, name):
    """先核对完整清单及所有快照, 避免只还原部分文件后才发现路径漂移."""
    current, records = definitions(name), state["units"][name]
    require(len(current) == len(records), f"{name} 服务定义数量已变")
    changes = []
    for index, ((path, data), saved) in enumerate(zip(current, records)):
        live = file_record(path)
        require(live["path"] == saved["path"] and live["target"] == saved["target"],
                f"{name} 服务定义指向已变")
        original = sealed_data(state, f"{name}.unit.{index}")
        if live != saved or data != original:
            changes.append((saved, original))
    return changes


def verify_definitions(state, name):
    require(not definition_changes(state, name), f"{name} 服务定义已变化")


def restore_file(point, record, data):
    """仅替换已核对的实际文件, 保留符号链接及差异副本."""
    target = Path(record["target"])
    save_private(point / ("changed-" + secrets.token_hex(8)), target.read_bytes())
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        replacement = Path(tmp) / target.name
        with replacement.open("xb") as file:
            file.write(data)
            file.flush()
            os.fchown(file.fileno(), record["uid"], record["gid"])
            os.fchmod(file.fileno(), record["mode"])
            os.fsync(file.fileno())
        require(Path(record["path"]).resolve(strict=True) == target, "恢复期间文件指向已变")
        replacement.replace(target)
    sync_dir(target.parent)


def restore_definitions(state, name):
    point = BASE / state["id"]
    pending = point / (name + ".reload-pending")
    changes = definition_changes(state, name)
    if not changes and not pending.exists():
        return False
    # 文件已经替换但 systemd 尚未读入时, 重试仍须执行 daemon-reload.
    if not pending.exists():
        save_private(pending, b"")
    for saved, data in changes:
        restore_file(point, saved, data)
    command(f"{name} 重新读取服务定义", "systemctl", "daemon-reload")
    verify_definitions(state, name)
    pending.unlink()
    sync_dir(point)
    return True


def restored(state):
    """上一次已恢复原程序但未写入终态时, 核实后避免再次重启."""
    name = state["service"]
    before = state["baseline"][name]
    try:
        live = observe(name)
    except (PackageError, FileNotFoundError):
        return False
    if live[0] != before[0] or live[2:5] != before[2:5]:
        return False
    if name == "caddy":
        status = command("核对 Caddy 安装状态", "dpkg-query", "-W", "--showformat=${Status} ${Version}", name)
        return status.strip() == f"install ok installed {before[0]}".encode()
    return True


def install(state, role):
    name = state["service"]
    point = BASE / state["id"]
    expected = state["baseline"][name][0] if role == "old" else state["target"][name]
    if name == "sing-box":
        binary = BINARIES[name]
        with tempfile.TemporaryDirectory(dir=binary.parent) as tmp:
            staged = Path(tmp) / name
            shutil.copyfile(point / ("sing-box." + role), staged)
            staged.chmod(0o755)
            sync_file(staged)
            staged.replace(binary)
            sync_dir(binary.parent)
        command("重启 sing-box", "systemctl", "restart", "sing-box.service")
    else:
        # 由已核验的发行包维护脚本执行 try-restart, 保留现有 Caddyfile.
        command("安装 Caddy 软件包", "dpkg", "--force-confold", "--install", point / f"caddy.{role}.deb")
        pid = int(command("查询 Caddy 进程", "systemctl", "show", "-p", "MainPID", "--value", "caddy"))
        if pid == 0 or not (Path("/proc") / str(pid) / "exe").samefile(BINARIES[name]):
            command("启动已安装的 Caddy", "systemctl", "restart", "caddy.service")
    wait_running(name, expected)
    require(digest(CONFIGS[name]) == state["baseline"][name][4], "服务配置已变化, 需独立核对")
    if role == "old":
        require(digest(BINARIES[name]) == state["baseline"][name][2], "回退二进制与原版本不符")


def rollback(state):
    if state["phase"] not in ACTIVE:
        if state["id"] and any((UNITS / (unit(state) + ext)).exists() for ext in (".timer", ".service")):
            cleanup(state)
        return
    if state["phase"] != "armed":
        name = state["service"]
        file = "sing-box.old" if name == "sing-box" else "caddy.old.deb"
        require(digest(BASE / state["id"] / file) == state["files"][file], "回退文件校验不符")
        before = state["baseline"][name]
        # 先退出可确认阶段. 恢复文件后即使中断, 也不能接受部分回退的版本.
        state["phase"] = "applying"
        if digest(CONFIGS[name]) != before[4] or definition_changes(state, name):
            try:
                state["reload_pid"] = running(name)[1]
            except (PackageError, FileNotFoundError):
                # 服务未运行时, 后续恢复安装将负责启动.
                state["reload_pid"] = None
        save(state)
        restore_config(state, name)
        restore_definitions(state, name)
        if not restored(state):
            install(state, "old")
        elif state.get("reload_pid") and running(name)[1] == state["reload_pid"]:
            command(f"{name} 重新加载旧配置", "systemctl", "restart", name + ".service")
            wait_running(name, before[0])
        verify_definitions(state, name)
        health(name, state["endpoints"], before[0], before[3:], watch=True)
    finish(state, "rolled_back")


def restore_config(state, name):
    """只恢复本次试运行的配置内容, 保留原符号链接并留存差异文件."""
    original, expected = state["baseline"][name][3:5]
    record = file_record(CONFIGS[name])
    require(record["target"] == original, "配置指向已变, 拒绝跨路径覆盖")
    if digest(CONFIGS[name]) == expected:
        return False
    filename = name + ".config"
    require(state["files"].get(filename) == expected, "配置快照校验不符")
    restore_file(BASE / state["id"], record, sealed_data(state, filename))
    return True


def recover(state, failure):
    """直接报告两次检查的结果, 不把外部异常中的配置或网络数据写入日志."""
    name = state["service"]
    reason = str(failure) if isinstance(failure, PackageError) else type(failure).__name__
    state["failure"] = reason
    try:
        rollback(state)
    except (PackageError, OSError, ValueError) as exc:
        detail = str(exc) if isinstance(exc, PackageError) else type(exc).__name__
        raise PackageError(f"{name} {reason}, 回退或复验失败 ({detail})") from None
    raise PackageError(f"{name} {reason}, 已回退且旧版复验通过") from None


def trial(state, name):
    require(state["phase"] == "prepared" and intact(state), "需要完整预备点")
    point = BASE / state["id"]
    require((point / "timer-probe").is_file(), "独立定时演练尚未通过")
    require(all(digest(SOURCE / n) == state["files"][n] for n in SCRIPTS), "管理脚本已有变化")
    current = {service: data[0] for service, data in state["baseline"].items()}
    require(current[name] != state["target"][name], "所选服务已是预期版本")
    packages.verify(point, current, state["target"])
    require(baseline() == state["baseline"], "服务基线变化, 请重新准备")
    verify_definitions(state, name)
    before = state["baseline"][name]
    state["endpoints"] = endpoints(name)
    health(name, state["endpoints"], before[0], before[3:], pid=before[1])
    state["service"] = name
    arm(state)
    try:
        require(intact(state), "启动保护后恢复文件校验失败")
        verify_definitions(state, name)
        require(observe(name) == before, "变更前服务基线已变化")
        protection(state)
    except (PackageError, OSError, ValueError):
        finish(state, "prepared")
        raise
    state["phase"] = "applying"
    save(state)
    try:
        install(state, "new")
        state["trial_pid"] = health(name, state["endpoints"], state["target"][name],
                                    before[3:], watch=True)
        protection(state)
    except (PackageError, OSError, ValueError) as exc:
        recover(state, exc)
    state["phase"] = "trial"
    save(state)


def accept(state):
    require(state["phase"] == "trial", "当前没有可确认的试运行")
    name = state["service"]
    try:
        protection(state)
        health(name, state["endpoints"], state["target"][name],
               state["baseline"][name][3:], pid=state["trial_pid"])
        require(time.time() < state["deadline"], "回退期限已到")
    except (PackageError, OSError, ValueError) as exc:
        recover(state, exc)
    finish(state, "accepted")


def report(state):
    live, errors = {}, []
    for name in BINARIES:
        try:
            live[name] = observe(name)
        except (PackageError, OSError, ValueError):
            errors.append(name)
    ident = state["id"]
    probe = bool(ident and (BASE / ident / "timer-probe").is_file())
    ready = probe and state["phase"] in (*ACTIVE, "prepared") and intact(state)
    if state["phase"] in ACTIVE:
        try:
            protection(state)
        except PackageError:
            ready = False
    if state["phase"] == "prepared":
        ready = ready and live == state["baseline"]
    print(json.dumps(dict(
        id=ident, phase=state["phase"], versions={k: v[0] for k, v in live.items()},
        pids={k: v[1] for k, v in live.items()}, target=state["target"], rollback_ready=ready,
        probe_complete=probe, unhealthy=errors,
        deadline=state.get("deadline") if state["phase"] in ACTIVE else None,
        failure=state.get("failure"),
        rollback_unit_installed=bool(ident and (UNITS / (unit(state) + ".timer")).exists()),
        recovery_unit_installed=bool(ident and (UNITS / (unit(state) + ".service")).exists()),
    )))


def launch(args):
    """由服务器持有试运行进程树和执行期限, SSH 只等待结果, 不持有事务锁."""
    require(re.fullmatch(r"[0-9a-f]{16}", args.id), "事务标识无效")
    name = "howe-proxy-trial-" + args.id
    result = subprocess.run([
        "systemd-run", "--wait", "--collect", "--quiet", "--unit=" + name, "--service-type=exec",
        f"--property=RuntimeMaxSec={ACTION_SECONDS}s", f"--property=TimeoutStopSec={STOP_SECONDS}s",
        "--property=KillMode=control-group", "/usr/bin/python3", "-B", SOURCE / "proxy_release.py",
        "_trial", "--id", args.id, "--service", args.service, "--backup-verified",
    ], check=False)
    state = read_state()
    report(state)
    if result.returncode:
        raise PackageError(f"{args.service} 试运行失败, 请核对事务状态和 {name}.service 日志")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    ops = parser.add_subparsers(dest="action", required=True)
    ops.add_parser("install-source").add_argument("--previous-sha256")
    ops.add_parser("status")
    ops.add_parser("health").add_argument("--service", choices=tuple(BINARIES))
    prep = ops.add_parser("prepare")
    prep.add_argument("--sing-box", required=True)
    prep.add_argument("--caddy", required=True)
    ops.add_parser("rehearse")
    ops.add_parser("rollback").add_argument("--id")
    for action in ("trial", "_trial"):
        start = ops.add_parser(action)
        start.add_argument("--id", required=True)
        start.add_argument("--service", required=True, choices=tuple(BINARIES))
        start.add_argument("--backup-verified", required=True, action="store_true",
                           help="已实测独立管理与备用线路, 备份客户端, 核对恢复入口并提前告知用户")
    confirm = ops.add_parser("accept")
    confirm.add_argument("--id", required=True)
    confirm.add_argument("--client-verified", required=True, action="store_true",
                         help="用户已从实际客户端验收原订阅、节点、境外网页和静态出口")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action == "install-source":
            return install_source(args.previous_sha256)
        if args.action == "status":
            return report(read_state())
        if args.action == "trial":
            return launch(args)
        if args.action == "_trial":
            require(f"/howe-proxy-trial-{args.id}.service" in Path("/proc/self/cgroup").read_text(),
                    "试运行必须由受限时保护的服务器任务启动")
        if args.action == "health":
            for name in ((args.service,) if args.service else BINARIES):
                inspect(name)
            return
        BASE.mkdir(mode=0o700, exist_ok=True)
        require(not BASE.is_symlink() and BASE.stat().st_uid == os.geteuid()
                and not BASE.stat().st_mode & 0o077, "代理事务目录须由执行用户独占")
        with (BASE / "operation.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = read_state()
            if args.action == "rollback" and args.id and state["id"] != args.id:
                return
            if args.action in ("_trial", "accept"):
                require(state["id"] == args.id, "事务标识不符")
            if args.action == "prepare":
                state = prepare(state, {"sing-box": args.sing_box, "caddy": args.caddy})
            elif args.action == "_trial":
                trial(state, args.service)
            else:
                {"rehearse": rehearse, "rollback": rollback, "accept": accept}[args.action](state)
            report(state)
    except PackageError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, KeyError, ValueError) as exc:
        parser.exit(1, f"代理事务读写或校验异常 ({type(exc).__name__}), 请复核状态\n")


if __name__ == "__main__":
    main()
