#!/usr/bin/env python3
"""只升级项目已管理的 FRPS 二进制, 保留配置和 unit, 有客户端时不重启."""

import argparse
import fcntl
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import urllib.request

from migration_frps import (
    BINARY, CONFIG, UNIT, FRPError, atomic, candidate_shape, command, package_private,
    read_file, require, sha, status, target_state, wait_running,
)

BACKUPS = Path("/var/backups/howe-frps")
API = "https://api.github.com/repos/fatedier/frp/releases/latest"


def unpack_release(archive: bytes, version: str, arch: str, digest: str) -> bytes:
    """核对官方压缩包摘要, 只读取预期的单个普通文件."""
    require(digest == "sha256:" + sha(archive), "FRP 发布包摘要不匹配")
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as bundle:
            members = [m for m in bundle if m.name == f"frp_{version}_linux_{arch}/frps"]
            require(len(members) == 1 and members[0].isfile() and 0 < members[0].size <= 128 << 20,
                    "FRPS 二进制不唯一或文件无效")
            return bundle.extractfile(members[0]).read()
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise FRPError("FRP 压缩包损坏") from exc


def ensure_idle(pid: str) -> None:
    """检查实际占用连接的进程, 包括通过其他映射端口建立的连接."""
    require(re.fullmatch(r"[0-9]+", pid), "无法核对 FRPS 主进程")
    if pid == "0":
        return
    clients = command("FRPS 客户端查询", "ss", "-Htnp")
    require(f"pid={pid},".encode() not in clients, "FRPS 有在用连接, 暂缓重启")


def restart_and_verify(record: dict, expected: bytes) -> None:
    command("FRPS 重启", "systemctl", "restart", "frps.service")
    wait_running(record)
    pid = target_state()["MainPID"]
    require((Path("/proc") / pid / "exe").read_bytes() == expected, "FRPS 正在运行的程序与候选不同")


def replace_binary(candidate: bytes, previous: bytes, record: dict) -> None:
    atomic(BINARY, candidate, 0o755)
    try:
        restart_and_verify(record, candidate)
    except (FRPError, OSError, subprocess.SubprocessError) as exc:
        atomic(BINARY, previous, 0o755)
        restart_and_verify(record, previous)
        raise FRPError("FRPS 重启验收失败, 已恢复原版本并核验") from exc


def version(path: Path) -> str:
    value = command("FRPS 版本探测", str(path), "--version").decode().strip()
    require(re.fullmatch(r"\d+\.\d+\.\d+", value), "无法识别 FRPS 版本")
    return value


def download(current: str) -> bytes | None:
    with urllib.request.urlopen(API, timeout=20) as response:
        release = json.load(response)
    latest = release["tag_name"].removeprefix("v")
    require(not release["prerelease"] and not release["draft"] and re.fullmatch(r"\d+\.\d+\.\d+", latest),
            "上游未返回正式版")
    print(f"FRPS_CURRENT={current} LATEST={latest}", flush=True)
    if latest == current:
        return None
    require(tuple(map(int, latest.split("."))) > tuple(map(int, current.split("."))), "拒绝降级 FRPS")
    arch = {"x86_64": "amd64", "aarch64": "arm64"}[os.uname().machine]
    name = f"frp_{latest}_linux_{arch}.tar.gz"
    asset, = [x for x in release["assets"] if x["name"] == name]
    url = f"https://github.com/fatedier/frp/releases/download/v{latest}/{name}"
    require(asset["browser_download_url"] == url and 0 < asset["size"] <= 64 << 20, "FRP 发布包信息异常")
    with urllib.request.urlopen(url, timeout=75) as response:
        data = response.read(asset["size"] + 1)
    require(len(data) == asset["size"], "FRP 发布包长度异常")
    binary = unpack_release(data, latest, arch, asset["digest"])
    with tempfile.TemporaryDirectory(dir=BINARY.parent) as directory:
        path = Path(directory) / "frps"
        atomic(path, binary, 0o755)
        require(version(path) == latest, "FRPS 候选实际版本不符")
        command("新版 FRPS 校验现有配置", str(path), "verify", "-c", str(CONFIG))
    print("FRPS_CANDIDATE_OK DIGEST_OK CONFIG_OK", flush=True)
    return binary


def run(action: str, prepared: str | None = None) -> None:
    config, unit = read_file(CONFIG), read_file(UNIT)
    record = {"port": candidate_shape(config, unit),
              "files": {"frps.toml": sha(config), "frps.service": sha(unit)}}
    require(not BINARY.is_symlink() and BINARY.is_file(), "FRPS 二进制路径不符合预期")
    if action != "rollback":
        status(record)
        current = version(BINARY)
    if action == "status":
        print(f"FRPS_VERSION={current} ACTIVE LISTEN_OK PID_MATCH")
        return

    previous = BINARY.read_bytes()
    if action in ("update", "rollback"):
        require(prepared and re.fullmatch(r"prepared-[a-f0-9]{12}", prepared), "请先 prepare 并指定 --prepared")
        point = BACKUPS / prepared
        package_private(point)
        saved = json.loads(read_file(point / "record.json"))
        old_path, new_path = point / "frps.old", point / "frps.new"
        require(all(path.is_file() and not path.is_symlink() for path in (old_path, new_path)),
                "准备点缺少软件包或文件类型异常")
        old, new = old_path.read_bytes(), new_path.read_bytes()
        require(saved == dict(record, before=sha(old), after=sha(new))
                and prepared == "prepared-" + saved["after"][:12]
                and read_file(point / "frps.toml") == config and read_file(point / "frps.service") == unit,
                "预备点或 FRPS 运行基线已改变")
        if action == "rollback":
            require(previous in (old, new), "当前 FRPS 二进制不属于指定恢复点")
            command("旧版 FRPS 校验现有配置", str(old_path), "verify", "-c", str(CONFIG))
        else:
            require(previous == old, "当前 FRPS 二进制与升级基线不同")
            command("FRPS 候选配置复验", str(new_path), "verify", "-c", str(CONFIG))
            candidate = new
    else:
        candidate = download(current)
        if candidate is None:
            return
    require(not BINARY.is_symlink() and BINARY.read_bytes() == previous,
            "核验期间 FRPS 二进制发生变化")
    if action == "rollback":
        require(read_file(CONFIG) == config and read_file(UNIT) == unit, "核验期间 FRPS 配置发生变化")
        ensure_idle(target_state()["MainPID"])
        if previous != old:
            atomic(BINARY, old, 0o755)
        # 即便旧版未能启动, 也保留恢复后的旧版文件供下一次重试.
        restart_and_verify(record, old)
        print(f"FRPS_VERSION={version(BINARY)} ACTIVE LISTEN_OK PID_MATCH")
        return
    status(record)
    if action == "prepare":
        with tempfile.TemporaryDirectory(dir=BACKUPS) as temporary:
            stage = Path(temporary)
            atomic(stage / "frps.old", previous, 0o700)
            atomic(stage / "frps.new", candidate, 0o700)
            atomic(stage / "frps.toml", config)
            atomic(stage / "frps.service", unit)
            command("FRPS 回退配置校验", str(stage / "frps.old"), "verify", "-c", str(stage / "frps.toml"))
            saved = dict(record, before=sha(previous), after=sha(candidate))
            atomic(stage / "record.json", json.dumps(saved).encode())
            point = BACKUPS / ("prepared-" + sha(candidate)[:12])
            if point.exists():
                package_private(point)
                for file in stage.iterdir():
                    require(file.read_bytes() == (point / file.name).read_bytes(), "既有 FRPS 预备点与当前状态不同")
            else:
                stage.rename(point)
        print(f"FRPS_PREPARED={point.name} RUNNING={current} NO_RESTART")
        return
    ensure_idle(target_state()["MainPID"])
    if action == "check":
        print("FRPS_CHECK_OK DIGEST_OK CONFIG_OK IDLE")
        return
    replace_binary(candidate, previous, record)
    print(f"FRPS_VERSION={version(BINARY)} ACTIVE LISTEN_OK PID_MATCH")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "check", "prepare", "update", "rollback"))
    parser.add_argument("--prepared")
    args = parser.parse_args()
    try:
        if args.action in ("prepare", "update", "rollback"):
            BACKUPS.mkdir(mode=0o700, exist_ok=True)
            package_private(BACKUPS)
            with (BACKUPS / "operation.lock").open("ab") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                run(args.action, args.prepared)
        else:
            run(args.action)
    except FRPError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"FRPS 操作异常 ({type(exc).__name__}), 请复核运行状态及回退点\n")
