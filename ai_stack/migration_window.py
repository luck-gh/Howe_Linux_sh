#!/usr/bin/env python3
"""校验商家临时数据访问窗口, 在源端限制一次最终传输."""

import argparse
import json
import os
from pathlib import Path
import stat
import subprocess
import time

from migration_delta import SHA256, checked
from migration_lease import BASE, durable_publish, machine, private_bytes


OUT = BASE / "outgoing-final"
POLICY = OUT / ".emergency-window.json"
ATTEMPT = OUT / ".emergency-final-attempt.json"
KIND = "verified-emergency-window"
FIELDS = {
    "format", "input_kind", "source_machine", "target_machine", "merchant_evidence",
    "temporary_access_until_epoch", "verified_at_epoch", "baseline_sha256", "baseline_bytes",
    "baseline_elapsed_ms", "baseline_target_verified", "max_final_wire_bytes",
    "approved_single_attempt", "independent_source_recovery_verified", "ai_ingress_paths_verified",
}


def validate(data, target, deadline):
    now = int(time.time())
    checked(isinstance(data, dict) and set(data) == FIELDS and data["format"] == 1
            and data["input_kind"] == KIND, "应急窗口证据字段不完整")
    checked(data["source_machine"] == machine() and data["target_machine"] == target
            and SHA256.fullmatch(target) and target != data["source_machine"],
            "应急窗口未绑定已登记源和目标")
    checked(data["merchant_evidence"] == "provider-grace-feature-user-reported-window"
            and all(data[name] is True for name in (
        "baseline_target_verified", "approved_single_attempt", "independent_source_recovery_verified",
        "ai_ingress_paths_verified")), "缺少用户报告的临时开放、已测直传、独立恢复、入口核对或单次传输授权")
    checked(all(type(data[name]) is int and data[name] > 0 for name in (
        "temporary_access_until_epoch", "verified_at_epoch", "baseline_bytes",
        "baseline_elapsed_ms", "max_final_wire_bytes")), "应急窗口时间或实测字节数无效")
    checked(now - 3600 <= data["verified_at_epoch"] <= now < deadline <= data["temporary_access_until_epoch"],
            "应急窗口证据过期或最终截止超出商家临时放行")
    checked(isinstance(data["baseline_sha256"], str) and SHA256.fullmatch(data["baseline_sha256"]),
            "在线基线校验摘要无效")


def check_baseline(data):
    archive = BASE / "outgoing/artifact.tar"
    info = archive.lstat()
    checked(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) in (0o400, 0o600), "已传在线基线文件不可核对")
    seal = private_bytes(archive.parent / ".transport-seal", 512).decode().splitlines()
    _, digest, size = seal[0].split()[:3]
    facts = subprocess.check_output(["stat", "-Lc", "%d:%i:%s:%y:%z", archive], text=True).rstrip("\n")
    checked(len(seal) == 2 and seal[1] == facts and digest == data["baseline_sha256"]
            and int(size) == data["baseline_bytes"] == info.st_size, "基线实测与已封源文件不一致")


def prepare(path, target, deadline):
    data = json.loads(private_bytes(path, 16384))
    validate(data, target, deadline)
    check_baseline(data)
    if POLICY.exists() or POLICY.is_symlink():
        checked(json.loads(private_bytes(POLICY, 16384)) == data, "应急窗口证据与已登记授权不同")
    else:
        durable_publish(POLICY, (json.dumps(data, sort_keys=True) + "\n").encode())
    print(KIND)


def limit(deadline, size, reserve, digest):
    data = json.loads(private_bytes(POLICY, 16384))
    target = private_bytes(OUT / ".target-machine", 65).decode().strip()
    validate(data, target, deadline)
    checked(0 < size <= data["max_final_wire_bytes"], "最终传输包超过用户批准的实际归档字节上限")
    elapsed_ms = (size * data["baseline_elapsed_ms"] + data["baseline_bytes"] - 1) // data["baseline_bytes"]
    checked(time.time() + elapsed_ms / 1000 < deadline, "按基线实测速率已无足够窗口传输最终包")
    checked(not ATTEMPT.exists() and not ATTEMPT.is_symlink(), "应急最终传输的单次机会已用完")
    if reserve:
        checked(isinstance(digest, str) and SHA256.fullmatch(digest), "最终传输封存摘要无效")
        record = {"deadline_epoch": deadline, "wire_bytes": size, "wire_sha256": digest}
        durable_publish(ATTEMPT, (json.dumps(record, sort_keys=True) + "\n").encode())


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    command = sub.add_parser("prepare")
    command.add_argument("readiness", type=Path)
    command.add_argument("target")
    command.add_argument("deadline", type=int)
    for name in ("check-wire", "reserve-wire"):
        command = sub.add_parser(name)
        command.add_argument("deadline", type=int)
        command.add_argument("size", type=int)
        if name == "reserve-wire":
            command.add_argument("digest")
    args = parser.parse_args()
    try:
        checked(os.geteuid() == 0, "迁移临时放行校验要求 root")
        if args.action == "prepare":
            prepare(args.readiness, args.target, args.deadline)
        else:
            limit(args.deadline, args.size, args.action == "reserve-wire", getattr(args, "digest", None))
    except (ValueError, OSError, subprocess.SubprocessError, IndexError) as exc:
        parser.exit(1, f"迁移临时窗口前置检查失败: {exc}\n")


if __name__ == "__main__":
    main()
