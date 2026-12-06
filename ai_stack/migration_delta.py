#!/usr/bin/env python3
"""按 SHA-256 比较保全包成员, 只传发生变化的成员."""

import argparse
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tarfile
import tempfile


MANIFEST = "preservation.json"
BASELINE_ID = "baseline.sha256"
SHA256 = re.compile(r"[0-9a-f]{64}")
METADATA_LIMIT = 16 * 1024 * 1024


def checked(condition, message):
    if not condition:
        raise ValueError(message)


@contextmanager
def open_archive(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        initial = os.fstat(stream.fileno())
        checked(stat.S_ISREG(initial.st_mode) and initial.st_uid == os.geteuid()
                and not initial.st_mode & 0o077, "归档须是当前操作用户独占的常规文件")
        with tarfile.open(fileobj=stream, mode="r:") as archive:
            yield archive
        final = os.fstat(stream.fileno())
        checked((initial.st_size, initial.st_mtime_ns, initial.st_ctime_ns)
                == (final.st_size, final.st_mtime_ns, final.st_ctime_ns), "读取期间归档发生变化")


def members(archive):
    files = {}
    seen = set()
    for member in archive:
        name = member.name.removeprefix("./")
        path = PurePosixPath(name)
        checked(name and name == path.as_posix() and not path.is_absolute()
                and ".." not in path.parts and "\\" not in name, "归档成员路径不符合规范")
        checked(name not in seen, "归档存在重复成员")
        seen.add(name)
        if member.isdir():
            continue
        checked(member.isfile() and bool(path.parts), "外层归档只允许常规文件及目录")
        files[name] = member
    return files


def manifest(archive, files):
    checked(MANIFEST in files, "缺少保全元数据")
    member = files[MANIFEST]
    checked(member.size <= METADATA_LIMIT, "保全元数据超过读取上限")
    with archive.extractfile(member) as stream:
        raw = stream.read()
    data = json.loads(raw)
    checked(isinstance(data, dict) and data.get("format") == 1
            and isinstance(data.get("files"), dict), "保全元数据格式未知")
    entries = data["files"]
    checked(all(name not in {MANIFEST, BASELINE_ID} and isinstance(meta, dict)
                and isinstance(meta.get("sha256"), str) and SHA256.fullmatch(meta["sha256"])
                and type(meta.get("size")) is int and meta["size"] >= 0
                for name, meta in entries.items()), "保全文件元数据无效")
    return raw, entries


def verify(archive, files, expected, metadata_names):
    checked(set(files) == expected.keys() | metadata_names, "归档内容与清单不一致")
    for name, entry in expected.items():
        member = files[name]
        checked(member.size == entry["size"], "归档成员大小与清单不一致")
        with archive.extractfile(member) as stream:
            digest = hashlib.sha256()
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        checked(digest.hexdigest() == entry["sha256"], "归档成员摘要与清单不一致")


def changes(baseline, final):
    return {name: entry for name, entry in final.items() if baseline.get(name) != entry}


@contextmanager
def publish(path):
    parent = path.parent
    info = parent.stat()
    checked(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700
            and parent.absolute() == parent.resolve(), "输出目录须为当前操作用户的规范私有目录")
    with tempfile.NamedTemporaryFile(dir=parent, prefix=".migration-delta.") as temp:
        # 先生成并验证完毕, 再独占发布, 保留任何已存在的输出文件.
        yield temp
        temp.flush()
        os.link(temp.name, path)


def copy_file(source, member, output, name):
    record = tarfile.TarInfo(name)
    record.size = member.size
    record.mode = 0o600
    with source.extractfile(member) as stream:
        output.addfile(record, stream)


def write_baseline_id(output, raw):
    data = hashlib.sha256(raw).hexdigest().encode() + b"\n"
    record = tarfile.TarInfo(BASELINE_ID)
    record.size = len(data)
    record.mode = 0o600
    output.addfile(record, io.BytesIO(data))


def compare(baseline_path, final_path, delta_path):
    if delta_path is None:
        with open_archive(baseline_path) as baseline, open_archive(final_path) as final:
            return comparison(baseline, final)
    with publish(delta_path) as temp:
        with open_archive(baseline_path) as baseline, open_archive(final_path) as final:
            with tarfile.open(fileobj=temp, mode="w:") as output:
                return comparison(baseline, final, output)


def comparison(baseline, final, output=None):
    baseline_files = members(baseline)
    final_files = members(final)
    base_raw, base_data = manifest(baseline, baseline_files)
    _, final_data = manifest(final, final_files)
    verify(baseline, baseline_files, base_data, {MANIFEST})
    verify(final, final_files, final_data, {MANIFEST})
    changed = changes(base_data, final_data)
    if output is not None:
        write_baseline_id(output, base_raw)
        for name in (MANIFEST, *sorted(changed)):
            copy_file(final, final_files[name], output, name)
    return {
        "changed_members": len(changed),
        "removed_members": len(base_data.keys() - final_data.keys()),
        "changed_bytes": sum(item["size"] for item in changed.values()),
        "final_payload_bytes": sum(item["size"] for item in final_data.values()),
    }


def assemble(baseline_path, delta_path, final_path):
    with publish(final_path) as temp:
        with open_archive(baseline_path) as baseline, open_archive(delta_path) as delta:
            base_files, delta_files, _, final_data, changed = verified_delta(baseline, delta)
            required = sum(item["size"] + 2048 for item in final_data.values()) + METADATA_LIMIT + 10240
            checked(shutil.disk_usage(final_path.parent).free > required, "目标盘不足以安全重组完整归档")
            with tarfile.open(fileobj=temp, mode="w:") as output:
                copy_file(delta, delta_files[MANIFEST], output, MANIFEST)
                for name in sorted(final_data):
                    if name in changed:
                        copy_file(delta, delta_files[name], output, name)
                    else:
                        copy_file(baseline, base_files[name], output, name)


def verified_delta(baseline, delta):
    base_files = members(baseline)
    delta_files = members(delta)
    base_raw, base_data = manifest(baseline, base_files)
    final_raw, final_data = manifest(delta, delta_files)
    changed = changes(base_data, final_data)
    verify(baseline, base_files, base_data, {MANIFEST})
    verify(delta, delta_files, changed, {MANIFEST, BASELINE_ID})
    member = delta_files[BASELINE_ID]
    checked(member.size == 65, "差量基线标识长度无效")
    with delta.extractfile(member) as stream:
        checked(stream.read() == hashlib.sha256(base_raw).hexdigest().encode() + b"\n",
                "差量基线标识与本机基线不一致")
    return base_files, delta_files, final_raw, final_data, changed


def final_identity(raw, source, target):
    data = json.loads(raw)
    checked(data.get("kind") == "final-ai-cutover" and data.get("cross_service_consistent") is True
            and data.get("final_clash_metering") is False, "归档不是 AI 停写后的最终包")
    checked(SHA256.fullmatch(source) and SHA256.fullmatch(target) and source != target
            and data.get("source_machine") == source and data.get("target_machine") == target,
            "最终归档源/目标主机身份与登记不一致")
    checked(data.get("scope") == {name: "captured" for name in ("ai-config", "ai-bind", "postgres", "redis")}
            and data["files"].keys() == {"images.json", "compose.images.json", "ai-config.tar.gz",
                                        "ai-bind.tar.gz", "scope.tsv", "redis.rdb",
                                        "postgres/newapi.dump", "postgres/sub2api.dump"},
            "最终 AI 归档范围不完整或含额外内容")
    return hashlib.sha256(raw).hexdigest()


def verify_final(path, source, target, baseline):
    with open_archive(path) as archive:
        if baseline is None:
            files = members(archive)
            raw, entries = manifest(archive, files)
            verify(archive, files, entries, {MANIFEST})
        else:
            with open_archive(baseline) as base:
                _, _, raw, _, _ = verified_delta(base, archive)
        return final_identity(raw, source, target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="action", required=True)
    for action in ("plan", "create", "assemble"):
        command = subcommands.add_parser(action)
        command.add_argument("baseline", type=Path)
        command.add_argument("delta" if action == "assemble" else "final", type=Path)
        if action != "plan":
            command.add_argument("output", type=Path)
    command = subcommands.add_parser("verify-final")
    command.add_argument("archive", type=Path)
    command.add_argument("source")
    command.add_argument("target")
    command.add_argument("--baseline", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "assemble":
            assemble(args.baseline, args.delta, args.output)
        elif args.action == "verify-final":
            print(verify_final(args.archive, args.source, args.target, args.baseline))
        else:
            print(json.dumps(compare(args.baseline, args.final, getattr(args, "output", None))))
    except (ValueError, OSError, tarfile.TarError) as exc:
        parser.exit(1, f"差量归档失败: {exc}\n")


if __name__ == "__main__":
    main()
