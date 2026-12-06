#!/usr/bin/env python3
"""独立验包、迁移和恢复项目管理的 FRPS 服务."""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
import tempfile
import time

from migration_proxy_stage import StageError, digest, open_private, selected_member


BASE = Path("/var/lib/howe-migration")
CONFIG = Path("/etc/frp/frps.toml")
UNIT = Path("/etc/systemd/system/frps.service")
BINARY = Path("/usr/local/bin/frps")
SERVICES = Path(__file__).resolve().with_name("services.sh")
MACHINE = Path("/etc/machine-id")
UNIT_FILE = "units/frps.service"
LIMIT = 2 * 1024 * 1024


class FRPError(RuntimeError):
    pass


def require(value, message):
    if not value:
        raise FRPError(message)


def read_file(path):
    require(not path.is_symlink(), "FRPS 文件经过符号链接")
    if path.exists():
        require(path.is_file() and path.stat().st_size <= LIMIT, "FRPS 配置文件类型或大小无效")
        return path.read_bytes()
    return None


def atomic(path, body, mode=0o600):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".frps-") as temporary:
        temporary.write(body)
        temporary.flush()
        os.fchmod(temporary.fileno(), mode)
        replacement = path.parent / (Path(temporary.name).name + ".next")
        os.link(temporary.name, replacement)
        os.replace(replacement, path)


def sha(body):
    return None if body is None else hashlib.sha256(body).hexdigest()


def command(label, *argv):
    result = subprocess.run(argv, capture_output=True, check=False, timeout=35, env=dict(os.environ, LC_ALL="C"))
    require(result.returncode == 0, label + "失败，未回显工具输出")
    return result.stdout


def bounded(archive, member):
    require(member.size <= LIMIT, "FRPS 归档成员大小超限")
    with archive.extractfile(member) as stream:
        return stream.read()


def source_files(artifact):
    with open_private(artifact.with_name(artifact.name + ".sha256")) as receipt:
        seal = re.fullmatch(rb"([0-9a-f]{64})  artifact\.tar\n", receipt.read(256))
    require(seal, "FRPS 源保全包传输回执无效")
    with open_private(artifact) as stream:
        require(digest(stream).encode() == seal[1], "FRPS 源保全包摘要不符")
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode="r:") as outer:
            members = {}
            for member in outer:
                name = PurePosixPath(member.name).as_posix()
                require(name not in members, "保全包存在重复成员")
                members[name] = member
            manifest = json.loads(bounded(outer, selected_member(outer, members, "preservation.json")))
            require(manifest["format"] == 1 and manifest["kind"] == "online-preservation"
                    and manifest["scope"]["frps"] == "captured", "源端没有已完成的 FRPS 保全")
            files = manifest["files"]
            unit = bounded(outer, selected_member(outer, members, UNIT_FILE, files[UNIT_FILE]))
            configs = bounded(outer, selected_member(outer, members, "frps.tar.gz", files["frps.tar.gz"]))
    with tarfile.open(fileobj=io.BytesIO(configs), mode="r:gz") as nested:
        accepted = {"frp", "frp/frps.toml", "systemd/system/frps.service"}
        entries = nested.getmembers()
        require(len(entries) == len({item.name for item in entries}) and all(
            item.name in accepted and (item.isdir() if item.name == "frp" else item.isfile()) for item in entries
        ), "FRPS scope 存在额外文件、链接或未知配置")
        config = bounded(nested, nested.getmember("frp/frps.toml"))
        if "systemd/system/frps.service" in {item.name for item in entries}:
            archived = bounded(nested, nested.getmember("systemd/system/frps.service"))
            require(unit.strip().split(b"\n", 1)[-1].strip() == archived.strip() or unit.strip() == archived.strip(),
                    "源端实际 FRPS unit 与备份单元不一致")
    return config, unit


def candidate_shape(config, unit):
    contents = config.decode()
    # 项目 FRPS 只生成 bindPort、token 认证和日志字段; 额外监听或 include 需单独迁移审查.
    allowed = {"": {"bindPort"}, "auth": {"method", "token"}, "log": {"to", "level", "maxDays"}}
    sections = {"": {}}
    current = ""
    for line in contents.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line in ("[auth]", "[log]"):
            current = line[1:-1]
            require(current not in sections, "FRPS TOML 存在重复配置")
            sections[current] = {}
        else:
            match = re.fullmatch(r"([a-zA-Z]+)\s*=\s*(.+)", line)
            require(match and match[1] in allowed[current] and match[1] not in sections[current],
                    "FRPS 候选含未审查的设置或附加监听")
            sections[current][match[1]] = match[2]
    port = sections[""]["bindPort"]
    require(port.isascii() and port.isdigit() and 1 <= int(port) <= 65535 and
            sections["auth"]["method"] == '"token"' and re.fullmatch(r'"[^"\r\n]+"', sections["auth"]["token"]),
            "FRPS 端口或认证设置不符")
    require(sections["log"]["to"] == '"/var/log/frps.log"', "FRPS 日志路径偏离项目管理路径")
    text = unit.decode()
    headers = [line for line in text.splitlines() if line.startswith("# /")]
    require(not headers or headers == [f"# {UNIT}"], "源端实际 FRPS unit 包含自定义路径或 drop-in")
    sections = {}
    section = ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line in ("[Unit]", "[Service]", "[Install]"):
            require(line not in sections, "FRPS unit 存在重复节")
            section = line
            sections[section] = []
        else:
            require(bool(section) and not line.endswith("\\"), "FRPS unit 存在未审查的续行或语句")
            if not (section == "[Unit]" and line.startswith("Description=")):
                sections[section].append(line)
    expected = {
        "[Unit]": {"After=network-online.target", "Wants=network-online.target"},
        "[Service]": {"Type=simple", f"ExecStart={BINARY} -c {CONFIG}", "Restart=on-failure",
                      "RestartSec=5s", "LimitNOFILE=1048576"},
        "[Install]": {"WantedBy=multi-user.target"},
    }
    require(set(sections) == set(expected) and all(set(sections[section]) == values and
            len(sections[section]) == len(values) for section, values in expected.items()),
            "FRPS unit 执行路径或设置偏离项目契约")
    return int(port)


def target_state():
    fields = "LoadState,ActiveState,UnitFileState,FragmentPath,DropInPaths,MainPID"
    values = command("目标 FRPS 单元查询", "systemctl", "show", "--all", "--property=" + fields, "frps.service")
    state = dict(line.split("=", 1) for line in values.decode().splitlines())
    require(state["LoadState"] in ("loaded", "not-found") and not state["DropInPaths"] and
            state["FragmentPath"] in ("", str(UNIT)) and state["ActiveState"] in ("active", "inactive", "failed") and
            state["UnitFileState"] in ("", "enabled", "disabled"), "目标 FRPS 使用未审查的单元或活动状态")
    return state


def listener(port, allowed_pid, required=False):
    raw = command("目标 TCP 监听查询", "ss", "-H", "-lntp")
    matching = [line.split(maxsplit=5) for line in raw.decode().splitlines()
                if line.split()[3].rsplit(":", 1)[1] == str(port)]
    for fields in matching:
        owners = re.findall(r'\("([^"]+)",pid=([0-9]+),', fields[5]) if len(fields) == 6 else []
        require(owners and all(name == "frps" and pid == allowed_pid for name, pid in owners),
                "目标 FRPS 端口被其他进程占用")
    require(not required or bool(matching), "FRPS 未监听候选控制端口")


def package_private(path):
    require(not path.is_symlink() and path.is_dir() and path.stat().st_uid == os.geteuid()
            and not path.stat().st_mode & 0o077, "FRPS 迁移目录必须由操作用户独占")


def check(artifact, package):
    package_private(package.parent)
    require(not package.exists() and not package.is_symlink(), "FRPS 迁移目录已存在")
    config, unit = source_files(artifact)
    port = candidate_shape(config, unit)
    require(BINARY.is_file() and not BINARY.is_symlink() and os.access(BINARY, os.X_OK),
            "目标缺少项目路径的 FRPS 二进制")
    version = command("目标 FRPS 版本查询", str(BINARY), "--version").decode().strip()
    require(re.fullmatch(r"v?[0-9]+\.[0-9]+\.[0-9]+", version), "无法确认目标 FRPS 版本")
    state = target_state()
    listener(port, state["MainPID"])
    with tempfile.TemporaryDirectory(dir=package.parent, prefix=".frps-stage-") as temp:
        candidate = Path(temp) / "candidate"
        candidate.mkdir(mode=0o700)
        atomic(candidate / "frps.toml", config)
        atomic(candidate / "frps.service", unit)
        command("目标 FRPS 原生兼容检查", str(BINARY), "verify", "-c", str(candidate / "frps.toml"))
        old_config, old_unit = read_file(CONFIG), read_file(UNIT)
        for name, value in (("before.toml", old_config), ("before.service", old_unit)):
            if value is not None:
                atomic(candidate / name, value)
        record = {"machine": sha(MACHINE.read_bytes()), "version": version, "port": port,
                  "files": {"frps.toml": sha(config), "frps.service": sha(unit),
                            "before.toml": sha(old_config), "before.service": sha(old_unit)},
                  "before_active": state["ActiveState"] == "active", "before_enabled": state["UnitFileState"] == "enabled"}
        atomic(candidate / "manifest.json", json.dumps(record).encode())
        candidate.rename(package)


@contextmanager
def transaction(package):
    package_private(package)
    fd = os.open(package / "operation.lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDONLY, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        record = json.loads(read_file(package / "manifest.json"))
        require(record["machine"] == sha(MACHINE.read_bytes()), "FRPS 回退点属于另一台主机")
        for name in ("frps.toml", "frps.service", "before.toml", "before.service"):
            require(sha(read_file(package / name)) == record["files"][name], "FRPS 候选或回退点摘要不符")
        yield record
    finally:
        os.close(fd)


def live_matches(record, candidate=True):
    names = ("frps.toml", "frps.service") if candidate else ("before.toml", "before.service")
    return all(sha(read_file(path)) == record["files"][name] for path, name in zip((CONFIG, UNIT), names))


def rollback(package, record):
    require(all(sha(read_file(path)) in (record["files"][new], record["files"][old])
                for path, new, old in ((CONFIG, "frps.toml", "before.toml"), (UNIT, "frps.service", "before.service"))),
            "FRPS 文件已被其他操作修改，拒绝覆盖")
    command("目标 FRPS 单元回退查询", "systemctl", "daemon-reload")
    if target_state()["LoadState"] == "loaded":
        command("停止本次目标 FRPS", "systemctl", "stop", "frps")
        command("撤销本次目标 FRPS 启用", "systemctl", "disable", "frps")
    for path, name, mode in ((CONFIG, "before.toml", 0o600), (UNIT, "before.service", 0o644)):
        saved = read_file(package / name)
        if saved is None:
            path.unlink(missing_ok=True)
        else:
            atomic(path, saved, mode)
    command("恢复目标单元定义", "systemctl", "daemon-reload")
    if record["before_enabled"]:
        command("恢复原 FRPS 启用状态", "systemctl", "enable", "frps")
    if record["before_active"]:
        command("恢复原 FRPS 运行", "systemctl", "start", "frps")
    require(live_matches(record, candidate=False), "原 FRPS 配置未恢复")
    atomic(package / "phase", b"restored")


def status(record):
    require(live_matches(record), "目标当前 FRPS 配置与封存候选不符")
    state = target_state()
    require(state["ActiveState"] == "active" and int(state["MainPID"]) > 0, "目标 FRPS 未运行")
    actual = (Path("/proc") / state["MainPID"] / "exe").resolve(strict=True)
    require(actual.samefile(BINARY), "目标 FRPS 运行二进制与审阅路径不符")
    listener(record["port"], state["MainPID"], required=True)


def wait_running(record):
    deadline = time.monotonic() + 12
    while True:
        try:
            status(record)
            return
        except (FRPError, FileNotFoundError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.4)


def apply(package, record):
    require(read_file(package / "phase") is None and live_matches(record, candidate=False), "目标 FRPS 回退基线已变化")
    state = target_state()
    require((state["ActiveState"] == "active") == record["before_active"] and
            (state["UnitFileState"] == "enabled") == record["before_enabled"], "目标 FRPS 活动状态已变化")
    require(command("目标 FRPS 版本复核", str(BINARY), "--version").decode().strip() == record["version"],
            "目标 FRPS 版本已变化")
    listener(record["port"], state["MainPID"])
    atomic(package / "phase", b"applying")
    try:
        CONFIG.parent.mkdir(parents=True, exist_ok=True)
        atomic(CONFIG, read_file(package / "frps.toml"))
        atomic(UNIT, read_file(package / "frps.service"), 0o644)
        command("项目 FRPS 独立管理入口", "bash", "-c",
                'source "$1" && activate_frp_server restart', "frps", str(SERVICES))
        wait_running(record)
    except (FRPError, OSError, subprocess.SubprocessError):
        rollback(package, record)
        raise FRPError("FRPS 部署未通过，目标已按回退点恢复") from None
    atomic(package / "phase", b"active")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "apply", "status", "restore"))
    parser.add_argument("--artifact", type=Path, default=BASE / "incoming/artifact.tar")
    parser.add_argument("--package", type=Path, default=BASE / "frps-migration")
    args = parser.parse_args()
    try:
        if args.action == "check":
            check(args.artifact, args.package)
        else:
            with transaction(args.package) as record:
                if args.action == "apply":
                    apply(args.package, record)
                elif args.action == "status":
                    status(record)
                else:
                    require(read_file(args.package / "phase") in (b"applying", b"active"), "FRPS 没有需要恢复的变更")
                    rollback(args.package, record)
    except (FRPError, StageError) as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.SubprocessError):
        parser.exit(1, "目标 FRPS 操作失败，按私有回退点核对状态\n")
    print("FRPS_" + args.action.upper() + "_OK")


if __name__ == "__main__":
    main()
