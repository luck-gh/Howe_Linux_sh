#!/usr/bin/env python3
"""只读核验已批准导入的独占 AI 主机及其 Caddy 原生 ACME 三件套."""

import argparse
from datetime import datetime, timezone
from itertools import islice
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import shlex
import subprocess
import tarfile
import tempfile
from urllib.parse import urlsplit

import migration_caddyfile as caddy
from migration_ai_public_prepare import BRAND_BODY, normalized_groups, plan, source_routes
from migration_ai_routes import AI, HOST, matches
from migration_delta import manifest, members, verify
from migration_lease import TARGET_GRANT, check_target, durable_publish, private_bytes
from migration_rehearse import RehearsalError, copy_digest, fingerprint, private_file


STORAGE = Path("/var/lib/caddy/.local/share/caddy")
CACHE_PREFIX = (STORAGE / "certificates").relative_to("/").parts
ACME = {
    "acme-v02.api.letsencrypt.org-directory": "https://acme-v02.api.letsencrypt.org/directory",
    "acme.zerossl.com-v2-dv90": "https://acme.zerossl.com/v2/DV90",
}
PEM = re.compile(rb"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+?-----END CERTIFICATE-----\s*")
CERT_LIMIT = 128 * 1024


class CertificateBlock(Exception):
    """仅传递可公开的阻塞原因."""


def cert_require(value, reason):
    if not value:
        raise CertificateBlock(reason)


def options(fence, preview, archive):
    transaction = caddy.check(fence)
    record = json.loads(caddy.bounded_read(fence / "transaction.json"))
    caddy.require(record["machine"] == caddy.sha(Path("/etc/machine-id").read_bytes()), "围栏不属于本机")
    target = json.loads(caddy.bounded_read(fence / "candidate.json"))
    document = json.loads(private_bytes(preview, 16384))
    caddy.require(document["format"] == 1 and document["kind"] == "ai-public-prepare-only"
                  and document["target_fence_transaction_sha256"] == transaction, "预览与本机围栏不符")
    upstreams = {service: dial for dial, service in AI.items()}
    hosts = {row["service"]: (row["host"], upstreams[row["service"]]) for row in document["reports"]}
    caddy.require(set(hosts) == set(upstreams) and len(document["reports"]) == len(AI)
                  and all(HOST.fullmatch(host) for host, _ in hosts.values()), "预览缺少准确 AI 主机")
    source, digest, source_servers, source_original = source_routes(archive)
    caddy.require(document["source_online_artifact_sha256"] == digest, "预览与在线保全包不符")
    expected = plan(target, hosts, source, None, source_servers, source_original)
    caddy.require(document["proposed_routes"] == expected["proposed_routes"]
                  and document["target_https_server_sha256"] == expected["target_https_server_sha256"],
                  "预览拟新增路由与独立复核不同")
    approved = {"preview_exclusive_host", "preview_brand_only_shared_host"}
    allowed = {row["host"]: hosts[row["service"]][1] for row in expected["reports"] if row["status"] in approved}
    caddy.require(bool(allowed), "没有可核准的独占 AI 主机")
    blocked = {row["host"]: row["status"] for row in expected["reports"] if row["status"] not in approved}
    brands = {row["host"] for row in expected["reports"] if row["status"] == "preview_brand_only_shared_host"}
    return allowed, blocked, target, brands


def archive_bundles(archive_path, hosts):
    seal = private_bytes(archive_path.with_name(archive_path.name + ".sha256"), 256)
    with private_file(archive_path) as stream:
        before = fingerprint(stream)
        file_digest = copy_digest(stream)
        caddy.require(seal == f"{file_digest}  {archive_path.name}\n".encode(), "在线保全包传输摘要不符")
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode="r:") as outer:
            files = members(outer)
            raw, data = manifest(outer, files)
            caddy.require(json.loads(raw)["scope"].get("caddy") == "captured", "在线保全包无 Caddy 证书范围")
            name = "caddy.tar.gz"
            verify(outer, {name: files[name]}, {name: data[name]}, set())
            found = {host: {} for host in hosts}
            with outer.extractfile(files[name]) as compressed, tarfile.open(fileobj=compressed, mode="r|gz") as inner:
                for member in inner:
                    parts = PurePosixPath(member.name).parts
                    if len(parts) != len(CACHE_PREFIX) + 3 or parts[:len(CACHE_PREFIX)] != CACHE_PREFIX:
                        continue
                    issuer, host, name = parts[-3:]
                    if host not in hosts or name not in {f"{host}.{ext}" for ext in ("crt", "key", "json")}:
                        continue
                    bucket = found[host].setdefault(issuer, {})
                    ext = name.rpartition(".")[2]
                    caddy.require(member.isreg() and 0 < member.size <= CERT_LIMIT and ext not in bucket,
                                  "目标证书成员重复或不是普通文件")
                    with inner.extractfile(member) as stream_member:
                        bucket[ext] = stream_member.read()
        caddy.require(fingerprint(stream) == before, "读取证书期间在线保全包变化")
    return found


def openssl(*args, data, fds=()):
    tool = subprocess.run(["/usr/bin/openssl", *args], input=data, capture_output=True, timeout=10, pass_fds=fds)
    cert_require(tool.returncode == 0, "leaf_chain_key_validation_failed")
    return tool.stdout


def verify_bundle(host, issuer, files):
    cert_require(issuer in ACME, "unsupported_acme_issuer")
    cert_require(set(files) == {"crt", "key", "json"}, "incomplete_certificate_key_metadata")
    try:
        record = json.loads(files["json"])
        issuer_data = record.get("issuer_data")
        cert_require(record.get("sans") == [host] and isinstance(issuer_data, dict)
                     and issuer_data.get("ca") == ACME[issuer]
                     and isinstance(issuer_data.get("url"), str)
                     and issuer_data["url"].startswith("https://" + urlsplit(ACME[issuer]).hostname + "/"),
                     "acme_metadata_host_or_issuer_mismatch")
    except (ValueError, AttributeError):
        raise CertificateBlock("malformed_acme_metadata") from None
    blocks = PEM.findall(files["crt"].strip() + b"\n")
    cert_require(len(blocks) >= 2 and b"".join(blocks).strip() == files["crt"].strip(), "missing_or_malformed_chain")
    leaf, chain = blocks[0], b"".join(blocks[1:])
    san = openssl("x509", "-noout", "-ext", "subjectAltName", data=leaf).decode().splitlines()
    cert_require(" ".join(san[1:]).strip() == "DNS:" + host, "leaf_is_not_single_exact_host")
    fd = os.memfd_create("howe-public-chain", os.MFD_CLOEXEC)
    with os.fdopen(fd, "w+b") as chain_file:
        chain_file.write(chain)
        chain_file.flush()
        chain_file.seek(0)
        openssl("verify", "-purpose", "sslserver", "-verify_hostname", host, "-untrusted",
                f"/proc/self/fd/{fd}", "/dev/stdin", data=leaf, fds=(fd,))
    public = openssl("x509", "-noout", "-pubkey", data=leaf)
    key_public = openssl("pkey", "-passin", "pass:", "-pubout", data=files["key"])
    cert_require(public == key_public, "leaf_private_key_mismatch")
    return leaf


def inspect_certificates(archive, allowed):
    found = archive_bundles(archive, allowed)
    reports, bundles = {}, {}
    for host, candidates in found.items():
        valid, reasons = [], []
        for issuer, files in sorted(candidates.items()):
            try:
                verify_bundle(host, issuer, files)
                valid.append((issuer, files))
            except CertificateBlock as exc:
                reasons.append(str(exc))
        if len(valid) == 1:
            reports[host] = {"archive_certificate": "verified", "issuer": valid[0][0]}
            bundles[host] = valid[0]
        else:
            blocker = "ambiguous_multiple_valid_issuers" if valid else (
                ",".join(sorted(set(reasons))) if reasons else "exact_host_acme_cache_absent")
            reports[host] = {"archive_certificate": "blocked", "blocker": blocker}
    return reports, bundles


def json_sha(value):
    return caddy.sha(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def proposed_text(allowed, brands, bundles=None):
    blocks = []
    for host, dial in sorted(allowed.items()):
        body = BRAND_BODY if host in brands else f"    reverse_proxy {dial}\n"
        if bundles:
            ca = ACME[bundles[host][0]]
            body = f"    tls {{\n        issuer acme {{\n            dir {ca}\n        }}\n    }}\n" + body
        blocks.append(f"\n{host} {{\n{body}}}\n")
    return "".join(blocks).encode()


def normalize_route_groups(routes):
    groups = {}

    def visit(node):
        if isinstance(node, list):
            return [visit(item) for item in node]
        if isinstance(node, dict):
            return {key: (groups.setdefault(value, len(groups)) if key == "group" and "handle" in node else visit(value))
                    for key, value in node.items()}
        return node

    return visit(routes)


def remove_allowed_metadata(before, after, server, bundles):
    hosts = set(bundles)
    original = before["apps"]["http"]["servers"][server]
    updated = after["apps"]["http"]["servers"][server]
    old_logs, new_logs = original.get("logs", {}), updated.get("logs", {})
    if new_logs.get("skip_hosts") != old_logs.get("skip_hosts"):
        expected = sorted([*old_logs.get("skip_hosts", []), *hosts])
        caddy.require(new_logs.get("skip_hosts") == expected, "访问日志跳过列表不是原列表加本次四 AI 主机")
        if "skip_hosts" in old_logs:
            new_logs["skip_hosts"] = old_logs["skip_hosts"]
        else:
            del new_logs["skip_hosts"]
    old_tls = before["apps"].get("tls", {})
    new_tls = after["apps"].get("tls", {})
    old_automation, new_automation = old_tls.get("automation", {}), new_tls.get("automation", {})
    old = old_automation.get("policies", [])
    new = new_automation.get("policies", [])
    emails = {issuer.get("email") for policy in old for issuer in policy.get("issuers", [])}
    keep, seen = [], set()
    for policy in new:
        if policy in old:
            keep.append(policy)
            continue
        subjects = policy.get("subjects", [])
        issuers = policy.get("issuers", [])
        caddy.require(set(policy) == {"subjects", "issuers"} and subjects and len(set(subjects)) == len(subjects)
                      and all(host in hosts and host not in seen for host in subjects)
                      and len(issuers) == 1, "新增 TLS 策略缺少独立精确主机范围")
        issuer = issuers[0]
        caddy.require(set(issuer) <= {"module", "ca", "email"} and issuer.get("module") == "acme"
                      and issuer.get("email") in emails | {None}
                      and all(issuer.get("ca") == ACME[bundles[host][0]] for host in subjects),
                      "新增 TLS 策略与各主机证书的 ACME 签发方不一致")
        seen.update(subjects)
    caddy.require(keep == old and seen == hosts, "未能保留原 TLS 策略并只新增核准站点的策略")
    if "policies" in old_automation:
        new_automation["policies"] = old
    else:
        del new_automation["policies"]
    if not new_automation and "automation" not in old_tls:
        del new_tls["automation"]
    if not new_tls and "tls" not in before["apps"]:
        del after["apps"]["tls"]


def adapted_addition(before, after, fragment, diagnose=False, bundles=None):
    """剔除独立适配的精确新增 routes 后，原来每个字段及顺序均须相同."""
    isolated = fragment["apps"]["http"]["servers"]
    caddy.require(len(isolated) == 1, "隔离适配未生成唯一 AI HTTPS server")
    additions = next(iter(isolated.values()))["routes"]
    original = before["apps"]["http"]["servers"]
    updated = after["apps"]["http"]["servers"]
    caddy.require(set(original) == set(updated), "候选变更了 HTTP server 集合")
    target = [name for name, server in original.items()
              if any(listener.rpartition(":")[2] == "443" for listener in server.get("listen", []))]
    caddy.require(len(target) == 1, "候选无法绑定唯一目标 HTTPS server")
    routes = updated[target[0]]["routes"]
    for route in additions:
        expected = normalized_groups(route, "public-addition")
        matches = [index for index, candidate in enumerate(routes)
                   if normalized_groups(candidate, "public-addition") == expected]
        caddy.require(len(matches) == 1, "候选未精确生成隔离预览路由")
        routes.pop(matches[0])
    if bundles and not diagnose:
        remove_allowed_metadata(before, after, target[0], bundles)
        original_routes = original[target[0]]["routes"]
        caddy.require(normalize_route_groups(original_routes) == normalize_route_groups(routes),
                      "原路由内容、顺序或互斥分组关系改变")
        updated[target[0]]["routes"] = original_routes
    if diagnose:
        differences = list(islice(caddy.diagnostics(before, after), 41))
        for difference in differences[:40]:
            print(difference)
        if len(differences) > 40:
            print("AI_PUBLIC_ADAPT_DIFF_TRUNCATED")
        print("AI_PUBLIC_ADAPT_DIFF" if differences else "AI_PUBLIC_ADAPT_MATCH")
    else:
        caddy.require(after == before, "候选修改了原路由、目标 503、TLS 或非 AI 配置")


def storage_account(boot, configuration, bundles):
    account = pwd.getpwnam("caddy")
    proc = Path("/proc") / str(boot["pid"])
    status = (proc / "status").read_text()
    values = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
    environment = dict(item.split(b"=", 1) for item in (proc / "environ").read_bytes().split(b"\0") if b"=" in item)
    caddy.require(int(values["Uid"].split()[1]) == account.pw_uid
                  and int(values["Gid"].split()[1]) == account.pw_gid
                  and environment.get(b"HOME") == b"/var/lib/caddy"
                  and environment.get(b"XDG_DATA_HOME") in (None, b"", b"/var/lib/caddy/.local/share")
                  and not configuration.get("storage"), "无法证实标准 Caddy 持久存储")
    policies = configuration.get("apps", {}).get("tls", {}).get("automation", {}).get("policies", [])
    https_servers = [server for server in configuration["apps"]["http"]["servers"].values()
                     if any(listener.rpartition(":")[2] == "443" for listener in server.get("listen", []))]
    caddy.require(len(https_servers) == 1, "目标自动 HTTPS 入口不唯一")
    auto = https_servers[0].get("automatic_https", {})
    skips = auto.get("skip", []) + auto.get("skip_certificates", [])
    caddy.require(not (auto.get("disable") or auto.get("disable_certificates")
                       or any(matches(pattern, host) for pattern in skips for host in bundles)),
                  "目标自动 HTTPS 的证书保养未确认")
    for host, (issuer, _) in bundles.items():
        policy = next((policy for policy in policies if not policy.get("subjects")
                       or any(matches(pattern, host) for pattern in policy["subjects"])), {})
        caddy.require(not (set(policy) - {"subjects", "issuers"}), "新主机的 TLS 自动化策略需要人工核对")
        issuers = policy.get("issuers")
        if issuers:
            caddy.require(any(item.get("module") == "acme" and item.get("ca") == ACME[issuer]
                              for item in issuers), "目标自动化签发方不能使用已封存证书")
    root = STORAGE / "certificates"
    caddy.require(root.resolve(strict=True) == root and root.is_dir() and root.stat().st_uid == account.pw_uid,
                  "Caddy 证书根目录、真实路径或归属异常")
    return account, root


def require_same_cache(directory, host, files):
    facts = directory.lstat()
    caddy.require(directory.is_dir() and not directory.is_symlink() and not facts.st_mode & 0o022,
                  "目标同域缓存路径非法")
    caddy.require({path.name for path in directory.iterdir()} == {f"{host}.{ext}" for ext in files},
                  "目标同域缓存已有未核对内容")
    for ext, content in files.items():
        path = directory / f"{host}.{ext}"
        values = path.lstat()
        caddy.require(path.is_file() and not path.is_symlink() and values.st_nlink == 1
                      and values.st_uid == facts.st_uid and not values.st_mode & 0o022
                      and (ext != "key" or not values.st_mode & 0o077)
                      and caddy.bounded_read(path) == content, "拒绝覆盖目标同域缓存")


def install_cache(root, account, bundles):
    for host, (issuer, files) in sorted(bundles.items()):
        parent = root / issuer
        if not parent.exists():
            parent.mkdir(mode=0o700)
            os.chown(parent, account.pw_uid, account.pw_gid)
            caddy.sync_directory(root)
        caddy.require(not parent.is_symlink() and parent.is_dir() and parent.stat().st_uid == account.pw_uid
                      and not parent.stat().st_mode & 0o022, "Caddy 签发方缓存路径不安全")
        directory = parent / host
        if not (directory.exists() or directory.is_symlink()):
            with tempfile.TemporaryDirectory(prefix=".howe-ai-cert-", dir=parent) as pending_name:
                pending = Path(pending_name)
                os.chown(pending, account.pw_uid, account.pw_gid)
                for ext, content in files.items():
                    caddy.atomic_write(pending / f"{host}.{ext}", content, 0o600, (account.pw_uid, account.pw_gid))
                caddy.cmd("/usr/bin/mv", "-nT", "--", str(pending), str(directory))
                caddy.sync_directory(parent)
        caddy.require(directory.lstat().st_uid == account.pw_uid, "目标单域缓存所有者异常")
        require_same_cache(directory, host, files)


def prepare_documents(directory, fence, preview, archive, diagnose=False):
    allowed, _, before, brands = options(fence, preview, archive)
    _, bundles = inspect_certificates(archive, allowed)
    caddy.require(set(bundles) == set(allowed), "存在证书阻塞；请运行 check-certs")
    entity, boot, files, configs, disk, runtime, etag = caddy.current_documents(fence)
    caddy.require(disk == runtime == "candidate" and configs["candidate"] == before, "目标磁盘和运行时 503 围栏不一致")
    account, cache = storage_account(boot, before, bundles)
    addition = proposed_text(allowed, brands, bundles)
    candidate = files["candidate"] + addition
    with tempfile.TemporaryDirectory(prefix=".howe-ai-public-", dir=directory) as name:
        output = Path(name)
        (output / "fragment").write_bytes(addition)
        (output / "candidate").write_bytes(candidate)
        adapted = caddy.adapt_candidate(output / "candidate", entity)
        adapted_addition(before, json.loads(json.dumps(adapted)),
                         caddy.adapt_candidate(output / "fragment", entity), diagnose=diagnose, bundles=bundles)
    caddy.require(caddy.boot_state() == boot and caddy.live() == (before, etag), "预演期间配置或 ETag 发生改变")
    return entity, boot, files["candidate"], before, etag, candidate, adapted, account, cache, bundles


def fingerprint_transaction(documents):
    _, boot, before_file, before, etag, after_file, after, _, _, bundles = documents
    certificate_set = {host: {"issuer": issuer, "files": {ext: caddy.sha(blob) for ext, blob in files.items()}}
                       for host, (issuer, files) in bundles.items()}
    return {"boot": boot, "etag": etag, "before_file": caddy.sha(before_file), "before": json_sha(before),
            "after_file": caddy.sha(after_file), "after": json_sha(after), "certificate_set": certificate_set}


def preview_routes(directory, fence, preview, archive):
    caddy.require(not directory.exists() and not directory.is_symlink(), "预演事务目录已存在")
    with tempfile.TemporaryDirectory(prefix=".howe-ai-public-check-", dir=directory.parent) as temporary:
        documents = prepare_documents(Path(temporary), fence, preview, archive)
    directory.mkdir(mode=0o700)
    record = {"format": 1, "fence": str(fence), "preview": str(preview), "archive": str(archive),
              "preview_sha256": caddy.sha(private_bytes(preview, 16384)),
              **fingerprint_transaction(documents)}
    data = (json.dumps(record, sort_keys=True) + "\n").encode()
    durable_publish(directory / "transaction.json", data)
    restore = f"#!/bin/sh\nexec /usr/bin/python3 -B {shlex.quote(str(Path(__file__).resolve()))} restore {shlex.quote(str(directory))}\n"
    caddy.atomic_write(directory / "restore.sh", restore.encode(), 0o700)
    print("AI_PUBLIC_PREVIEW_TRANSACTION_SHA256=" + caddy.sha(data))


def recovery_unit(directory, unit, end):
    tool = str(Path(__file__).resolve())
    caddy.require(re.fullmatch(r"/[A-Za-z0-9_./-]+", tool), "独立恢复命令脚本路径未核准")
    service = ("[Unit]\nDescription=Restore pre-public AI routes\nAfter=caddy.service\nStartLimitIntervalSec=0\n"
               f"[Service]\nType=oneshot\nExecStart=/usr/bin/python3 -B {tool} restore-auto {directory}\n"
               "UMask=0077\nRestart=on-failure\nRestartSec=15s\nTimeoutStartSec=180\n")
    timestamp = datetime.fromtimestamp(end, timezone.utc)
    timer = ("[Unit]\nDescription=Restore pre-public AI routes at deadline\n"
             f"[Timer]\nOnCalendar={timestamp:%Y-%m-%d %H:%M:%S} UTC\nPersistent=true\nAccuracySec=1s\n"
             "[Install]\nWantedBy=timers.target\n")
    for suffix, body in (("service", service), ("timer", timer)):
        durable_publish(Path("/etc/systemd/system") / f"{unit}.{suffix}", body.encode())
    caddy.cmd("/usr/bin/systemctl", "daemon-reload")
    caddy.cmd("/usr/bin/systemctl", "enable", "--now", unit + ".timer")
    caddy.require(caddy.cmd("/usr/bin/systemctl", "is-active", unit + ".timer") == "active"
                  and caddy.cmd("/usr/bin/systemctl", "is-enabled", unit + ".timer") == "enabled",
                  "独立跨重启回退计时器未就绪")
    caddy.sync_directory(Path("/etc/systemd/system/timers.target.wants"))


def apply_routes(directory, record, approval_file, transaction):
    approval = json.loads(private_bytes(approval_file, 8192))
    caddy.require(approval["transaction_sha256"] == transaction and all(approval.get(item) is True for item in (
        "independent_management_verified", "backup_line_verified", "client_config_saved",
        "recovery_instructions_delivered", "certificate_reuse_and_renewal_reviewed")),
        "缺少绑定本次预演的独立通道、回退和证书批准")
    end = approval["rollback_epoch"]
    caddy.require(type(end) is int and 60 <= end - datetime.now(timezone.utc).timestamp() <= 86400,
                  "回退时限须在未来 60 秒到 24 小时内")
    state_path = directory / "state.json"
    caddy.require(not state_path.exists() and not state_path.is_symlink(), "预演事务已运行")
    target = json.loads(private_bytes(caddy.BASE / "target-ai-state.json", 65536))
    grant = json.loads(check_target(TARGET_GRANT))
    caddy.require(target["phase"] == "started" and target["manifest"] == grant["final_manifest_sha256"],
                  "目标 AI 尚未在现有写权下完成本机启动")
    caddy.require(caddy.sha(private_bytes(Path(record["preview"]), 16384)) == record["preview_sha256"],
                  "已核准的 AI 路由预览文件发生变化")
    documents = prepare_documents(directory, *(Path(record[key]) for key in ("fence", "preview", "archive")))
    caddy.require(all(record[key] == value for key, value in fingerprint_transaction(documents).items()),
                  "实际配置或 ETag 已偏离已审查的预演")
    entity, boot, before_file, before, etag, after_file, after, user, cache, bundles = documents
    unit = "howe-ai-public-recovery-" + transaction[:16]
    state = {"phase": "arming", "unit": unit, "rollback_epoch": end}
    durable_publish(state_path, (json.dumps(state) + "\n").encode())
    recovery_unit(directory, unit, end)
    try:
        install_cache(cache, user, bundles)
        caddy.require(datetime.now(timezone.utc).timestamp() < end and caddy.boot_state() == boot
                      and caddy.live() == (before, etag), "应用前现场或 ETag 已改变")
        caddy.change(entity, boot, {"before": before_file, "after": after_file}, {"before": before, "after": after},
                     "before", "before", etag, "after")
    except (OSError, ValueError, subprocess.SubprocessError, caddy.FenceError):
        finish(directory, record, "restore")
        raise
    state["phase"] = "applied"
    caddy.atomic_write(state_path, (json.dumps(state) + "\n").encode())
    print("AI_PUBLIC_ROUTES_APPLIED_AWAIT_EXTERNAL_ACCEPTANCE")


def current_public(record):
    fence = Path(record["fence"])
    caddy.check(fence)
    boot = caddy.boot_state()
    caddy.require(all(boot[name] == record["boot"][name] for name in ("entity", "unit_argv", "uid", "gid", "mode")),
                  "Caddy 启动配置的入口或所有权已改变")
    before_file = caddy.bounded_read(fence / "Caddyfile.candidate")
    before = json.loads(caddy.bounded_read(fence / "candidate.json"))
    caddy.require(caddy.sha(before_file) == record["before_file"] and json_sha(before) == record["before"],
                  "原目标 503 恢复点摘要已变")
    live_file = caddy.bounded_read(caddy.BOOT_FILE)
    live, etag = caddy.live()
    disk = next((stage for stage in ("before", "after") if record[stage + "_file"] == caddy.sha(live_file)), None)
    running = next((stage for stage in ("before", "after") if record[stage] == json_sha(live)), None)
    caddy.require(disk and running and json_sha(caddy.adapt(caddy.BOOT_FILE)) == record[disk],
                  "共享 Caddy 有外部漂移，拒绝覆盖")
    return boot, before_file, before, live_file, live, etag, disk, running


def finish(directory, record, action, approval=None):
    path = directory / "state.json"
    state = json.loads(private_bytes(path, 8192))
    if action == "restore-auto" and state["phase"] in ("accepted", "restored"):
        return
    boot, before_file, before, live_file, live, etag, disk, running = current_public(record)
    if action == "accept":
        caddy.require(approval is not None, "缺少用户公网验收凭据")
        confirmation = json.loads(private_bytes(approval, 8192))
        # 独立客户端通过四个原域名核对 Cloudflare 动态响应。旧路由已由签封配置读回逐项复核。
        observed = confirmation.get("public_http", {})
        caddy.require(confirmation["transaction_sha256"] == caddy.sha(private_bytes(directory / "transaction.json", 16384))
                      and set(observed) == set(record["certificate_set"]) and all(
                          row == {"status": 200, "cloudflare_edge": True, "uncached": True} for row in observed.values())
                      and state["phase"] == "applied" and disk == running == "after",
                      "缺少四个原 AI 域名的公网验收, 或磁盘与生效配置已偏离签封候选")
        state["phase"] = "accepted"
        caddy.atomic_write(path, (json.dumps(state) + "\n").encode())
        caddy.cmd("/usr/bin/systemctl", "disable", "--now", state["unit"] + ".timer")
        return
    caddy.change(Path(boot["entity"]), boot, {"before": before_file, "after": live_file},
                 {"before": before, "after": live}, disk, running, etag, "before")
    state["phase"] = "restored"
    caddy.atomic_write(path, (json.dumps(state) + "\n").encode())
    print("AI_PUBLIC_ROUTES_RESTORED_TARGET_503")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("check-certs", "diagnose", "preview"):
        command = sub.add_parser(action)
        command.add_argument("target_fence", type=Path)
        command.add_argument("preview", type=Path)
        command.add_argument("source_online_artifact", type=Path)
        if action == "preview":
            command.add_argument("directory", type=Path)
    for action in ("apply", "restore", "restore-auto", "accept"):
        command = sub.add_parser(action)
        command.add_argument("directory", type=Path)
        if action in ("apply", "accept"):
            command.add_argument("--approval", required=True, type=Path)
    args = parser.parse_args()
    try:
        caddy.require(os.geteuid() == 0, "证书核对需要 root")
        if args.action == "check-certs":
            allowed, blocked, _, brands = options(args.target_fence, args.preview, args.source_online_artifact)
            report, _ = inspect_certificates(args.source_online_artifact, allowed)
            print(json.dumps({"certificates": report, "excluded_hosts": blocked, "brand_hosts": sorted(brands),
                              "cloudflare_origin_switch": "requires_separate_current_dns_and_origin_verification"},
                             ensure_ascii=False, indent=2))
            return
        if args.action == "diagnose":
            caddy.private_directory(caddy.BASE)
            prepare_documents(caddy.BASE, args.target_fence, args.preview, args.source_online_artifact, diagnose=True)
            return
        with caddy.source_lock(args.directory):
            if args.action == "preview":
                preview_routes(args.directory, args.target_fence, args.preview, args.source_online_artifact)
                return
            caddy.private_directory(args.directory)
            transaction = private_bytes(args.directory / "transaction.json", 16384)
            record = json.loads(transaction)
            caddy.require(record["format"] == 1, "未知公网预演事务")
            if args.action == "apply":
                apply_routes(args.directory, record, args.approval, caddy.sha(transaction))
            else:
                finish(args.directory, record, args.action, getattr(args, "approval", None))
    except CertificateBlock as exc:
        parser.exit(1, f"AI 证书复核阻塞：{exc}\n")
    except caddy.FenceError as exc:
        parser.exit(1, f"AI 公网事务阻塞：{exc}\n")
    except (ValueError, OSError, TypeError, KeyError, AttributeError, subprocess.SubprocessError,
            tarfile.TarError, RehearsalError):
        parser.exit(1, "AI 公网事务失败：检查预览、已验收基线、围栏、ETag 和证书前置条件\n")


if __name__ == "__main__":
    main()
