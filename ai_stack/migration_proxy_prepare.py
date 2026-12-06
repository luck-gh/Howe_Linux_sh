#!/usr/bin/env python3
"""生成目标代理保护包, 以及独立的只读校验和隔离恢复入口."""

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import shutil
import stat
import subprocess
import tarfile
import tempfile

from backup_archive import archive_filter


BASE = Path("/var/lib/howe-migration")
UNITS = (
    "caddy.service", "sing-box.service", "frps.service",
    "clash-subs-serve.service", "clash-subs-stats.service", "clash-subs-stats.timer",
    "clash-shared.service", "clash-shared.timer",
)
FILES = (
    "opt/ai-stack/clash", "etc/sing-box", "etc/frp", "etc/caddy", "opt/ai-stack/caddy",
    "var/lib/caddy/.local/share/caddy/certificates",
    "var/lib/caddy/.config/caddy/autosave.json",
) + tuple(path for unit in UNITS for path in (
    f"etc/systemd/system/{unit}", f"etc/systemd/system/{unit}.d",
))
PACKAGE_FILES = (
    "proxy-files.tar.gz", "target-state.json", "restore.sh",
    "migration_proxy_prepare.py", "backup_archive.py",
)


class PrepareError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise PrepareError(message)


def sha256(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def private(path, directory=False):
    info = path.lstat()
    valid_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    require(valid_type and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            "需要当前操作者独占的迁移文件或目录")


def write_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
        stream.write("\n")


def command(*args):
    return subprocess.run(args, check=False, capture_output=True, timeout=15,
                          env=dict(os.environ, LC_ALL="C"))


def read_live_caddy():
    connection = http.client.HTTPConnection("127.0.0.1", 2019, timeout=10)
    try:
        connection.request("GET", "/config/")
        response = connection.getresponse()
        etag = response.getheader("ETag")
        require(response.status == 200 and bool(etag), "目标 Caddy 未返回可核对的根配置和 ETag")
        limit = 4 * 1024 * 1024
        raw = response.read(limit + 1)
        require(0 < len(raw) <= limit, "目标 Caddy 生效配置大小无效")
        return {"config": json.loads(raw), "etag": etag}
    except (OSError, http.client.HTTPException, ValueError):
        raise PrepareError("无法读取目标 Caddy 生效基线") from None
    finally:
        connection.close()


def observe():
    units = {}
    properties = ("LoadState", "ActiveState", "UnitFileState", "FragmentPath", "DropInPaths")
    flags = ("--property=" + ",".join(properties),)
    for unit in UNITS:
        status = command("systemctl", "show", "--all", *flags, unit)
        facts = dict(line.split("=", 1) for line in status.stdout.decode().splitlines() if "=" in line)
        require(all(prop in facts for prop in properties), "无法读取目标机 systemd 状态")
        require(status.returncode == 0 or facts["LoadState"] == "not-found", "目标机 systemd 查询失败")
        require(facts["ActiveState"] not in {"activating", "deactivating", "reloading"},
                "目标代理服务正在切换状态")
        if facts["LoadState"] != "not-found":
            contents = command("systemctl", "cat", "--no-pager", unit)
            require(contents.returncode == 0, "无法读取目标代理服务实际单元")
            facts["definitions"] = contents.stdout.decode()
        units[unit] = facts

    tables = command("nft", "-j", "list", "tables")
    require(tables.returncode == 0, "无法判定目标 Clash 专用 nft 表是否存在")
    has_table = any(row.get("table", {}).get("family") == "inet" and
                    row["table"].get("name") == "clash_subs" for row in json.loads(tables.stdout)["nftables"])
    nft = None
    if has_table:
        snapshot = command("nft", "-j", "list", "table", "inet", "clash_subs")
        require(snapshot.returncode == 0, "无法读取目标 Clash 专用 nft 表和计量")
        nft = json.loads(snapshot.stdout)
        require(any(row.get("table", {}).get("name") == "clash_subs" for row in nft["nftables"]),
                "目标 Clash nft 快照不完整")
    caddy = None
    if units["caddy.service"]["ActiveState"] == "active":
        caddy = read_live_caddy()
    return {"units": units, "nft": nft, "caddy": caddy}


def within(name):
    return any(name == prefix or name.startswith(prefix + "/") for prefix in FILES)


def archive_entry(item):
    if item.issym() or item.islnk():
        if item.linkname.startswith("/"):
            require(item.issym() and within(item.linkname[1:]), "目标代理链接指向保全范围外的绝对路径")
            item.linkname = posixpath.relpath(item.linkname[1:], posixpath.dirname(item.name))
        base = posixpath.dirname(item.name) if item.issym() else ""
        require(within(posixpath.normpath(posixpath.join(base, item.linkname))),
                "目标代理链接指向保全范围外")
    else:
        require(item.isfile() or item.isdir(), "目标代理范围包含特殊文件")
    return item


def snapshot_files(root, archive_path):
    present = []
    with tarfile.open(archive_path, "x:gz") as archive:
        for name in FILES:
            path = root / name
            if path.exists() or path.is_symlink():
                require(path.parent.resolve().is_relative_to(root), "目标代理文件父目录越界")
                archive.add(path, arcname=name, filter=archive_entry)
                present.append(name)
    return present


def checked_member(item, destination):
    require(within(PurePosixPath(item.name).as_posix()), "目标恢复包成员越出代理范围")
    return archive_filter(archive_entry(item), destination)


def restore_directory(package, directory):
    with tarfile.open(package / "proxy-files.tar.gz", "r:gz") as archive:
        entries = archive.getmembers()
        require(sum(item.size for item in entries if item.isfile()) <= shutil.disk_usage(directory).free,
                "隔离恢复目录空间不足")
        archive.extractall(directory, entries, filter=checked_member)


def verify(package, machine_id=Path("/etc/machine-id")):
    private(package, directory=True)
    private(package / "manifest.json")
    manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
    require(manifest["format"] == 1 and set(manifest["files"]) == set(PACKAGE_FILES),
            "目标代理恢复包格式无效")
    require(manifest["machine_sha256"] == sha256(machine_id), "恢复包属于另一台主机")
    for name, expected in manifest["files"].items():
        private(package / name)
        require(sha256(package / name) == expected, "目标代理恢复包摘要不匹配")
    with tarfile.open(package / "proxy-files.tar.gz", "r:gz") as archive:
        for member in archive.getmembers():
            # 使用隔离根预检路径和成员类型, 不写宿主业务目录.
            checked_member(member, str(package / "unpack"))
    return manifest


def prepare(candidate, package, *, host_root=Path("/"), inspect=observe):
    private(candidate, directory=True)
    private(candidate / "handoff.txt")
    require(not package.exists() and not package.is_symlink(), "目标代理恢复目录已存在")
    parent = package.parent.resolve(strict=True)
    host_root = host_root.resolve()
    with tempfile.TemporaryDirectory(prefix=".proxy-recovery-", dir=parent) as temporary:
        staging = Path(temporary) / "recovery"
        staging.mkdir(mode=0o700)
        lock = host_root / "run/clash_subs.lock"
        if lock.is_file():
            with lock.open("rb") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                observed = inspect()
                present = snapshot_files(host_root, staging / "proxy-files.tar.gz")
        else:
            observed = inspect()
            present = snapshot_files(host_root, staging / "proxy-files.tar.gz")
        write_json(staging / "target-state.json", {
            **observed, "files_present": present, "preserved_at": datetime.now(timezone.utc).isoformat(),
            "tail_metering_final": False,
        })
        for name in ("migration_proxy_prepare.py", "backup_archive.py"):
            shutil.copyfile(Path(__file__).with_name(name), staging / name)
        (staging / "restore.sh").write_text(
            '#!/usr/bin/env bash\nset -uo pipefail\n'
            'recovery=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd) || exit 1\n'
            'exec python3 -B "$recovery/migration_proxy_prepare.py" "${1:-check}" "$recovery" "${@:2}"\n',
            encoding="utf-8",
        )
        for name in PACKAGE_FILES:
            (staging / name).chmod(0o700 if name == "restore.sh" else 0o600)
        write_json(staging / "manifest.json", {
            "format": 1, "machine_sha256": sha256(host_root / "etc/machine-id"),
            "candidate_handoff_sha256": sha256(candidate / "handoff.txt"),
            "files": {name: sha256(staging / name) for name in PACKAGE_FILES},
        })
        (staging / "manifest.json").chmod(0o600)
        verify(staging, host_root / "etc/machine-id")
        output = parent / package.name
        require(not output.exists() and not output.is_symlink(), "目标代理恢复目录已存在")
        staging.rename(output)


def preview(package, destination):
    verify(package)
    require(not destination.exists() and not destination.is_symlink(), "隔离恢复目录已存在")
    parent = destination.parent.resolve(strict=True)
    require(parent.is_relative_to(package.resolve()), "预览只能写入恢复包私有目录")
    with tempfile.TemporaryDirectory(prefix=".restore-preview-", dir=parent) as temporary:
        out = Path(temporary) / "preview"
        out.mkdir(mode=0o700)
        restore_directory(package, out)
        out.rename(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="command", required=True)
    setup = actions.add_parser("prepare")
    setup.add_argument("--candidate", type=Path, default=BASE / "proxy-candidate")
    setup.add_argument("--package", type=Path, default=BASE / "proxy-recovery")
    actions.add_parser("check").add_argument("package", type=Path)
    copy = actions.add_parser("preview")
    copy.add_argument("package", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepare(args.candidate, args.package)
            print("PROXY_TARGET_RECOVERY_PREPARED_PRIVATE")
        elif args.command == "check":
            verify(args.package)
            print("PROXY_TARGET_RECOVERY_CHECK_OK")
        else:
            preview(args.package, args.package / "preview")
            print("PROXY_TARGET_RESTORED_TO_PRIVATE_PREVIEW")
    except PrepareError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.TimeoutExpired):
        parser.exit(1, "目标代理保全或检查失败，生产配置未写入\n")


if __name__ == "__main__":
    main()
