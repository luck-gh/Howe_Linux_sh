#!/usr/bin/env python3
"""源写权单次移交与目标只读验收. 调用者负责鉴权与源端互斥锁."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tarfile
import tempfile
import time
import uuid

from migration_delta import SHA256, checked, verify_final


BASE = Path("/var/lib/howe-migration")
SOURCE_GRANT = BASE / "write-release.json"
TARGET_GRANT = BASE / "incoming-final/source-write-release.json"
FINAL = BASE / "incoming-final/artifact.tar"
RESTORE_RECEIPT = BASE / "outgoing-final/.target-restored.sha256"
TARGET_RESTORE_STATE = BASE / "target-ai-state.json"
FIELDS = {"format", "release_id", "source_machine", "target_machine", "final_manifest_sha256"}


def machine():
    return hashlib.sha256(Path("/etc/machine-id").read_bytes()).hexdigest()


def private_bytes(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        checked(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) in (0o400, 0o600)
                and info.st_size <= limit, "写权记录或登记文件不可验证")
        return stream.read(limit + 1)


def durable_publish(path, record):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".release.") as temp:
        temp.write(record)
        temp.flush()
        os.fsync(temp.fileno())
        os.link(temp.name, path)
    sync_directory(path.parent)


def sync_directory(directory):
    fd = os.open(directory, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def budget(end):
    remaining = end - int(time.time())
    checked(remaining > 0, "写权交接超过截止时间")
    return remaining


def stopped(end):
    for name in ("new-api", "sub2api", "9router", "kiro-rs", "ai-redis"):
        result = subprocess.check_output(
            ["docker", "inspect", "--format", "{{.State.Running}}", name], timeout=budget(end))
        checked(result.strip() == b"false", "源 AI 或 Redis 仍在运行")
    result = subprocess.check_output(
        ["docker", "exec", "ai-db", "psql", "-U", "ai", "-d", "postgres", "-tAc",
         "SELECT (SELECT count(*) FROM pg_stat_activity WHERE backend_type IN "
         "('client backend','logical replication worker') AND pid<>pg_backend_pid()) "
         "+ (SELECT count(*) FROM pg_prepared_xacts);"], timeout=budget(end))
    checked(result.strip() == b"0", "源 PostgreSQL 仍有其他客户端或待决事务")


def release(fence, end, module_dir):
    artifact = BASE / "outgoing-final/artifact.tar"
    seal = private_bytes(artifact.parent / ".transport-seal", 512).decode().splitlines()
    version, _, _, mode, sealed_manifest = seal[0].split()
    checked(int(version) == end and mode in ("full", "delta"), "最终封包期限或类型无效")
    before = subprocess.check_output(["stat", "-Lc", "%d:%i:%s:%y:%z", artifact], text=True).rstrip("\n")
    checked(len(seal) == 2 and before == seal[1], "最终包与封存快照不一致")
    source = machine()
    target = private_bytes(artifact.parent / ".target-machine", 65).decode().strip()
    baseline = BASE / "outgoing/artifact.tar" if mode == "delta" else None
    manifest_digest = verify_final(artifact, source, target, baseline)
    received = private_bytes(RESTORE_RECEIPT, 65)
    checked(sealed_manifest == manifest_digest and received == manifest_digest.encode() + b"\n",
            "目标回报的最终清单与源不同")
    subprocess.run(["python3", "-B", str(module_dir / "migration_caddyfile.py"), "check-fenced", str(fence)],
                   check=True, timeout=budget(end), stdout=subprocess.DEVNULL)
    stopped(end)
    after = subprocess.check_output(["stat", "-Lc", "%d:%i:%s:%y:%z", artifact], text=True).rstrip("\n")
    checked(before == after, "最终包在写权审查期间变化")
    budget(end)
    record = {
        "format": 1,
        "release_id": uuid.uuid4().hex,
        "source_machine": source,
        "target_machine": target,
        "final_manifest_sha256": manifest_digest,
    }
    durable_publish(SOURCE_GRANT, (json.dumps(record, sort_keys=True) + "\n").encode())
    print("SOURCE_WRITE_RELEASED")


def check_target(grant):
    raw = private_bytes(grant, 1024)
    record = json.loads(raw)
    source = private_bytes(BASE / "transport-client-final/source-machine", 65).decode().strip()
    target = machine()
    checked(isinstance(record, dict) and set(record) == FIELDS and record["format"] == 1
            and isinstance(record["release_id"], str)
            and re.fullmatch(r"[0-9a-f]{32}", record["release_id"])
            and record["source_machine"] == source and record["target_machine"] == target,
            "写权授权与已登记源/目标不符")
    digest = verify_final(FINAL, source, target, None)
    checked(digest == record["final_manifest_sha256"], "写权授权未绑定已验收的最终归档")
    return raw


def check_restored():
    state = json.loads(private_bytes(TARGET_RESTORE_STATE, 8192))
    checked(isinstance(state, dict) and state.get("phase") == "prepared",
            "目标候选尚未完成隔离恢复和数据库验证")
    source = private_bytes(BASE / "transport-client-final/source-machine", 65).decode().strip()
    digest = verify_final(FINAL, source, machine(), None)
    checked(state.get("manifest") == digest, "目标恢复回执未绑定已验收的最终归档")
    print(digest)


def report_source_grant(status_only):
    if status_only and not SOURCE_GRANT.exists() and not SOURCE_GRANT.is_symlink():
        print("WAIT")
        return
    raw = private_bytes(SOURCE_GRANT, 1024)
    # 发布进程可能在 link 后的 fsync 被截止. 对外交付前再保证目录项持久化.
    sync_directory(SOURCE_GRANT.parent)
    if status_only:
        print("READY")
    else:
        import sys
        sys.stdout.buffer.write(raw)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    grant = sub.add_parser("release")
    grant.add_argument("fence", type=Path)
    grant.add_argument("deadline", type=int)
    grant.add_argument("module_dir", type=Path)
    receipt = sub.add_parser("record-restored")
    receipt.add_argument("manifest_sha256")
    accept = sub.add_parser("accept")
    accept.add_argument("staged_grant", type=Path)
    sub.add_parser("check-target")
    sub.add_parser("check-restored")
    source_report = sub.add_parser("source-grant")
    source_report.add_argument("operation", choices=("status", "send"))
    args = parser.parse_args()
    try:
        checked(os.geteuid() == 0, "写权交接要求 root")
        if args.action == "release":
            fd = os.open(BASE / "source-cutover.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                checked(not SOURCE_GRANT.exists() and not SOURCE_GRANT.is_symlink(),
                        "源写权已交出, 不能再次授予")
                release(args.fence, args.deadline, args.module_dir)
        elif args.action == "record-restored":
            checked(SHA256.fullmatch(args.manifest_sha256), "目标回报摘要无效")
            data = args.manifest_sha256.encode() + b"\n"
            if RESTORE_RECEIPT.exists() or RESTORE_RECEIPT.is_symlink():
                checked(private_bytes(RESTORE_RECEIPT, 65) == data, "已登记不同的目标恢复回报")
            else:
                durable_publish(RESTORE_RECEIPT, data)
            print("RECORDED")
        elif args.action == "accept":
            raw = check_target(args.staged_grant)
            if TARGET_GRANT.exists():
                checked(raw == private_bytes(TARGET_GRANT, 1024), "目标已有不同的写权授权")
            else:
                durable_publish(TARGET_GRANT, raw)
            print("TARGET_WRITE_GRANT_ACCEPTED")
        elif args.action == "check-target":
            check_target(TARGET_GRANT)
            print("TARGET_WRITE_GRANT_VERIFIED")
        elif args.action == "check-restored":
            check_restored()
        else:
            report_source_grant(args.operation == "status")
    except (ValueError, OSError, subprocess.SubprocessError, IndexError, tarfile.TarError) as exc:
        parser.exit(1, f"写权交接失败: {exc}\n")


if __name__ == "__main__":
    main()
