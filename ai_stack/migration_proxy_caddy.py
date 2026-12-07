#!/usr/bin/env python3
"""验证、预演及限定发布目标的原 Clash 节点和订阅 HTTPS 站点."""

import argparse
from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile

import migration_caddyfile as caddy
from migration_ai_public import (
    ACME, CERT_LIMIT, CertificateBlock, adapted_addition, inspect_certificates, install_cache,
    require_same_cache, storage_account, verify_bundle,
)
from migration_ai_public_prepare import host_routes, normalized_groups, original_blocks, original_caddyfile, proxy_ports
from migration_ai_routes import HOST, possible, walk
from migration_delta import manifest, members, verify
from migration_lease import durable_publish, private_bytes
from migration_rehearse import RehearsalError, copy_digest, fingerprint, private_file


LE = "acme-v02.api.letsencrypt.org-directory"
NODE_BODY = "  respond 404\n"
SUB_BODY = "  handle_path /sub/* {\n    reverse_proxy 127.0.0.1:13888\n  }\n  respond 404\n"
TX_FILES = ("Caddyfile.before", "Caddyfile.after", "before.json", "after.json", "restore.sh")
RECOVERY_MODULES = ("migration_proxy_caddy.py", "migration_caddyfile.py", "migration_ai_public.py",
                    "migration_ai_public_prepare.py", "migration_ai_routes.py", "migration_delta.py",
                    "migration_lease.py", "migration_rehearse.py", "migration_images.py")
EXTENSIONS = ("crt", "key", "json")
STABLE_BOOT = ("entity", "unit_argv", "uid", "gid", "mode")
PROTECTION = ("independent_management_verified", "backup_line_verified", "client_config_saved",
              "recovery_instructions_delivered", "certificate_reuse_and_renewal_reviewed")


def ledgerless_source(archive_path):
    """从传输摘要绑定的三项源证据提取站点与严格 TLS 身份."""
    caddy.private_directory(archive_path.parent)
    receipt = private_bytes(archive_path.with_name(archive_path.name + ".sha256"), 256)
    with private_file(archive_path) as stream:
        initial = fingerprint(stream)
        checksum = copy_digest(stream)
        caddy.require(receipt == f"{checksum}  {archive_path.name}\n".encode(), "源传输归档摘要不符")
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode="r:") as archive:
            files = members(archive)
            raw, metadata = manifest(archive, files)
            meta = json.loads(raw)
            scope = meta["scope"]
            caddy.require(meta["kind"] == "online-preservation" and all(
                scope.get(item) == "captured" for item in ("caddy-live", "caddy", "singbox")),
                "源归档缺少已保全的 Caddy 或 sing-box 证据")
            selected = ("caddy-live.json", "singbox.tar.gz")
            verify(archive, {name: files[name] for name in selected},
                   {name: metadata[name] for name in selected}, set())
            caddy.require(files["caddy-live.json"].size <= caddy.MAX_CONFIG, "源运行配置体量过大")
            with archive.extractfile(files["caddy-live.json"]) as content:
                effective = json.load(content)["apps"]["http"]["servers"]
            original = original_caddyfile(archive, files, metadata, scope)
            caddy.require(bool(original), "签封源 Caddyfile 缺失")
            sing_box = []
            with archive.extractfile(files["singbox.tar.gz"]) as raw_box, tarfile.open(fileobj=raw_box, mode="r|gz") as box:
                for member in box:
                    if PurePosixPath(member.name).as_posix() == "sing-box/config.json":
                        caddy.require(member.isfile() and 0 < member.size <= caddy.MAX_CONFIG, "源 sing-box 配置成员无效")
                        with box.extractfile(member) as config:
                            sing_box.append(json.load(config))
            caddy.require(len(sing_box) == 1, "源 sing-box 配置实体缺失或重复")
        caddy.require(fingerprint(stream) == initial, "读取期间源归档发生变化")
    return effective, original, sing_box[0], checksum


def original_site(original, host, role):
    blocks = original_blocks(original, host)
    if len(blocks) != 1:
        return False
    lines = [line.strip() for line in blocks[0].splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if role == "node":
        expected = ["tls {", f"issuer acme {ACME[LE]}", "}", "respond 404"]
    else:
        if lines and re.fullmatch(r"tls [^\s{}@]+@[^\s{}@]+", lines[0]):
            lines.pop(0)
        expected = [line.strip() for line in SUB_BODY.splitlines()]
    return lines == expected


def source_roles(servers, original, sing_box):
    inbounds = [item for item in sing_box["inbounds"] if item["type"] == "anytls"]
    names = {item["tls"]["server_name"] for item in inbounds}
    caddy.require(len(names) == 1 and all(item["tls"]["enabled"] is True for item in inbounds),
                  "原 AnyTLS 未使用统一严格 TLS 身份")
    node = next(iter(names))
    caddy.require(bool(HOST.fullmatch(node)) and node == node.lower(), "原节点 TLS 身份不是规范的完整域名")
    expected = f"/var/lib/caddy/.local/share/caddy/certificates/{LE}/{node}/{node}"
    caddy.require(all(item["tls"]["certificate_path"] == expected + ".crt" and
                      item["tls"]["key_path"] == expected + ".key" for item in inbounds),
                  "原 AnyTLS 未绑定既有 Caddy 原生节点证书")
    subscriptions = set()
    for server in servers.values():
        for route in server.get("routes", ()):
            if "13888" not in set(proxy_ports(route)):
                continue
            match = route.get("match") or []
            if len(match) == 1 and set(match[0]) == {"host"} and len(match[0]["host"]) == 1:
                host = match[0]["host"][0]
                if host == host.lower() and HOST.fullmatch(host) and original_site(original, host, "subscription"):
                    subscriptions.add(host)
    caddy.require(len(subscriptions) == 1, "源订阅精确站点或路径不明确")
    subscription = next(iter(subscriptions))
    caddy.require(subscription != node and original_site(original, node, "node"),
                  "源节点和订阅必须是独立、受管的准确站点")
    roles = {"node": node, "subscription": subscription}
    for host in roles.values():
        caddy.require(len(host_routes(servers, host)) == 1, "源代理站点存在生效配置中的同域共享")
    return roles


def site_fragment(roles, bundles):
    blocks = []
    for role, host in roles.items():
        ca = ACME[bundles[host][0]]
        body = NODE_BODY if role == "node" else SUB_BODY
        blocks.append(f"\n{host} {{\n  tls {{\n    issuer acme {{\n      dir {ca}\n    }}\n  }}\n{body}}}\n")
    return "".join(blocks).encode()


def certificate_evidence(archive):
    servers, original, sing_box, digest = ledgerless_source(archive)
    roles = source_roles(servers, original, sing_box)
    reports, bundles = inspect_certificates(archive, roles.values())
    result = {role: reports[host] for role, host in roles.items()}
    if roles["node"] in bundles and bundles[roles["node"]][0] != LE:
        result["node"] = {"archive_certificate": "blocked", "blocker": "unexpected_node_issuer"}
        del bundles[roles["node"]]
    return servers, roles, digest, result, bundles


def protected_cache(cache, account, bundles):
    for host, (issuer, files) in bundles.items():
        parent = cache / issuer
        if parent.exists() or parent.is_symlink():
            caddy.require(not parent.is_symlink() and parent.is_dir() and parent.stat().st_uid == account.pw_uid
                          and not parent.stat().st_mode & 0o022, "目标签发方缓存目录不安全")
        destination = parent / host
        if destination.exists() or destination.is_symlink():
            caddy.require(destination.lstat().st_uid == account.pw_uid, "目标单域缓存所有者不匹配")
            require_same_cache(destination, host, files)


def existing_cache_bundles(cache, account, issuers):
    bundles = {}
    for host, issuer in issuers.items():
        caddy.require(bool(HOST.fullmatch(host)) and issuer in ACME, "已核对的证书域名或签发方异常")
        directory = cache / issuer / host
        caddy.require(directory.resolve(strict=True) == directory and directory.is_dir(),
                      "目标单域证书不是标准缓存目录")
        files = {ext: caddy.bounded_read(directory / f"{host}.{ext}") for ext in EXTENSIONS}
        protected_cache(cache, account, {host: (issuer, files)})
        verify_bundle(host, issuer, files)
        bundles[host] = (issuer, files)
    return bundles


def split_merged_policies(before, comparison, bundles):
    """Caddy 可把相同 issuer 的精确 subjects 合并。仅在比较副本中拆分已证明的新增项。"""
    old = before["apps"].get("tls", {}).get("automation", {}).get("policies", [])
    updated = comparison["apps"].get("tls", {}).get("automation", {})
    additions = set(bundles)
    split = []
    for policy in updated.get("policies", []):
        names = policy.get("subjects", [])
        added = [host for host in names if host in additions]
        remaining = [host for host in names if host not in additions]
        if added and remaining:
            original = {**policy, "subjects": remaining}
            caddy.require(original in old and set(policy) == {"subjects", "issuers"},
                          "合并的 TLS 策略改变了原有属性、精确主机或默认覆盖")
            split.extend((original, {"subjects": added, "issuers": policy["issuers"]}))
        else:
            split.append(policy)
    if "policies" in updated:
        updated["policies"] = split


def documents(archive, scratch, destination_bundles=None):
    if destination_bundles is None:
        source, roles, archive_sha, _, bundles = certificate_evidence(archive)
    else:
        source, original, sing_box, archive_sha = ledgerless_source(archive)
        roles = source_roles(source, original, sing_box)
        bundles = destination_bundles
    caddy.require(set(bundles) == set(roles.values()), "原节点或订阅证书不可提前复用；请运行 check-certs")
    boot = caddy.boot_state()
    entity = Path(boot["entity"])
    before_file = caddy.bounded_read(caddy.BOOT_FILE)
    before, etag = caddy.live()
    caddy.require(caddy.adapt(caddy.BOOT_FILE) == before, "目标持久 Caddyfile 与生效 JSON 不一致")
    target = before["apps"]["http"]["servers"]
    existing = [row for server in target.values() for row in walk(server.get("routes", ())) if row]
    caddy.require(not any(server.get("errors") for server in target.values()) and
                  not any(possible(row[1], host) for row in existing for host in roles.values()) and
                  not any(host_routes(target, host) for host in roles.values()),
                  "目标已有可能匹配原节点或订阅域名的生效配置")
    account, cache = storage_account(boot, before, bundles)
    protected_cache(cache, account, bundles)
    fragment = site_fragment(roles, bundles)
    fragment_path = scratch / "fragment"
    fragment_path.write_bytes(fragment)
    fragment_json = caddy.adapt_candidate(fragment_path, entity)
    caddy.require(len(fragment_json["apps"]["http"]["servers"]) == 1, "隔离代理站点不是唯一 HTTPS server")
    for host in roles.values():
        expected = host_routes(fragment_json["apps"]["http"]["servers"], host)
        actual = host_routes(source, host)
        caddy.require(len(expected) == len(actual) == 1 and
                      normalized_groups(expected[0], "proxy") == normalized_groups(actual[0], "proxy"),
                      "源生效代理站点与项目生成模板不一致")
    after_file = before_file + fragment
    candidate = scratch / "candidate"
    candidate.write_bytes(after_file)
    after = caddy.adapt_candidate(candidate, entity)
    comparison = json.loads(json.dumps(after))
    split_merged_policies(before, comparison, bundles)
    adapted_addition(before, comparison, fragment_json, bundles=bundles)
    storage_account(boot, after, bundles)
    caddy.require(caddy.boot_state() == boot and caddy.bounded_read(caddy.BOOT_FILE) == before_file and
                  caddy.live() == (before, etag), "预演期间目标 Caddy 配置发生变化")
    return boot, before_file, before, etag, after_file, after, account, cache, bundles, roles, archive_sha


def digest_documents(data):
    boot, before_file, before, etag, after_file, after, _, _, bundles, roles, archive_sha = data
    return {
        "machine": caddy.sha(Path("/etc/machine-id").read_bytes()), "boot": boot, "etag": etag,
        "source_artifact_sha256": archive_sha, "roles": roles,
        "before_file": caddy.sha(before_file), "after_file": caddy.sha(after_file),
        "before": json_digest(before), "after": json_digest(after),
        "certificates": {host: {"issuer": issuer, "files": {suffix: caddy.sha(blob) for suffix, blob in files.items()}}
                         for host, (issuer, files) in bundles.items()},
    }


def json_digest(value):
    return caddy.sha(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def preview(archive, directory, destination_bundles=None):
    caddy.private_directory(directory.parent)
    caddy.require(not directory.exists() and not directory.is_symlink(), "代理事务目录已存在")
    with tempfile.TemporaryDirectory(prefix=".proxy-caddy-", dir=directory.parent) as temporary:
        scratch = Path(temporary)
        data = documents(archive, scratch, destination_bundles)
        record = {"format": 1, "kind": "target-proxy-caddy", "archive": str(archive), **digest_documents(data)}
        _, before_file, before, _, after_file, after, *_ = data
        bundles, roles = data[8:10]
        package = scratch / "transaction"
        package.mkdir(mode=0o700)
        tool = directory / "migration_proxy_caddy.py"
        restore = f"#!/bin/sh\nexec /usr/bin/python3 -B {shlex.quote(str(tool))} restore {shlex.quote(str(directory))}\n"
        payloads = dict(zip(TX_FILES, (before_file, after_file, json.dumps(before).encode(),
                                      json.dumps(after).encode(), restore.encode())))
        payloads.update({name: Path(__file__).with_name(name).read_bytes() for name in RECOVERY_MODULES})
        payloads.update({f"{role}.{suffix}": bundles[host][1][suffix]
                         for role, host in roles.items() for suffix in EXTENSIONS})
        record["files"] = {name: caddy.sha(body) for name, body in payloads.items()}
        for name, body in payloads.items():
            durable_publish(package / name, body)
        packed = (json.dumps(record, sort_keys=True) + "\n").encode()
        durable_publish(package / "transaction.json", packed)
        package.rename(directory)
        caddy.sync_directory(directory.parent)
    return caddy.sha(packed)


def read_package(directory):
    caddy.private_directory(directory)
    transaction = private_bytes(directory / "transaction.json", 16384)
    record = json.loads(transaction)
    names = {*TX_FILES, *RECOVERY_MODULES, *(f"{role}.{suffix}" for role in ("node", "subscription")
                                          for suffix in EXTENSIONS)}
    caddy.require(record["format"] == 1 and record["kind"] == "target-proxy-caddy" and
                  record["machine"] == caddy.sha(Path("/etc/machine-id").read_bytes()) and
                  set(record["files"]) == names, "代理 Caddy 事务类型、机器或恢复文件集合不匹配")
    payloads = {}
    for name, checksum in record["files"].items():
        payloads[name] = private_bytes(directory / name, caddy.MAX_CONFIG)
        caddy.require(caddy.sha(payloads[name]) == checksum, "代理 Caddy 恢复包文件摘要不匹配")
    return record, caddy.sha(transaction), payloads


def current(record, payloads):
    boot = caddy.boot_state()
    caddy.require(all(boot[name] == record["boot"][name] for name in STABLE_BOOT), "目标 Caddy 启动路径或权限漂移")
    files = {side: payloads[f"Caddyfile.{side}"] for side in ("before", "after")}
    configs = {side: json.loads(payloads[f"{side}.json"]) for side in ("before", "after")}
    caddy.require(all(record[side + "_file"] == caddy.sha(files[side]) and
                      record[side] == json_digest(configs[side]) for side in files), "目标恢复快照摘要不匹配")
    disk_file = caddy.bounded_read(caddy.BOOT_FILE)
    live, etag = caddy.live()
    disk = next((side for side, body in files.items() if body == disk_file), None)
    running = next((side for side, config in configs.items() if config == live), None)
    caddy.require(disk and running and caddy.adapt(caddy.BOOT_FILE) == configs[disk],
                  "目标共享 Caddy 有外部漂移，拒绝覆盖")
    return Path(boot["entity"]), boot, files, configs, disk, running, etag


def bundles_from_package(record, payloads):
    bundles = {}
    roles = record["roles"]
    caddy.require(set(roles) == {"node", "subscription"} and len(set(roles.values())) == 2 and
                  set(roles.values()) == set(record["certificates"]), "代理证书覆盖范围不匹配")
    for role, host in roles.items():
        certificate = record["certificates"][host]
        issuer = certificate["issuer"]
        caddy.require(bool(HOST.fullmatch(host)) and (role != "node" or issuer == LE),
                      "目标代理证书名称或签发方不匹配")
        files = {suffix: payloads[f"{role}.{suffix}"] for suffix in EXTENSIONS}
        caddy.require(all(0 < len(body) <= CERT_LIMIT and caddy.sha(body) == certificate["files"][suffix]
                          for suffix, body in files.items()), "代理证书文件摘要不匹配")
        verify_bundle(host, issuer, files)
        bundles[host] = (issuer, files)
    return bundles


def approval(path, transaction):
    proof = json.loads(private_bytes(path, 8192))
    caddy.require(proof.get("transaction_sha256") == transaction and
                  all(proof.get(field) is True for field in PROTECTION),
                  "缺少绑定本次代理事务的独立通道、客户端配置、回退和证书批准")
    return proof


def cache_check(directory, record, transaction, payloads, install=False):
    observed = current(record, payloads)
    caddy.require(observed[4:6] == ("before", "before") and observed[1] == record["boot"] and
                  observed[6] == record["etag"], "目标 Caddy 已偏离批准的缓存准备基线")
    bundles = bundles_from_package(record, payloads)
    account, root = storage_account(observed[1], observed[3]["before"], bundles)
    protected_cache(root, account, bundles)
    if install:
        install_cache(root, account, bundles)
    for host, (issuer, files) in bundles.items():
        require_same_cache(root / issuer / host, host, files)
    if install:
        caddy.require(current(record, payloads) == observed, "缓存准备期间目标 Caddy 发生变化")
        receipt = directory / "cache-ready.json"
        encoded = (json.dumps({"transaction_sha256": transaction, "verified": True}) + "\n").encode()
        if receipt.exists() or receipt.is_symlink():
            caddy.require(private_bytes(receipt, 1024) == encoded, "现有缓存验收记录与本次事务不符")
        else:
            durable_publish(receipt, encoded)
    print("PROXY_CADDY_CACHE_VERIFIED transaction_sha256=" + transaction)


def check_runtime(proof):
    runtime = proof.get("runtime_transaction_sha256")
    caddy.require(isinstance(runtime, str) and re.fullmatch(r"[0-9a-f]{64}", runtime)
                  and proof.get("target_runtime_verified") is True, "缺少目标代理运行验证及对应事务摘要")
    package = Path(proof["runtime_package"])
    caddy.require(package.parent == caddy.BASE, "目标代理运行包必须是本机私有迁移目录下的子目录")
    caddy.private_directory(package)
    service_tool = Path(__file__).resolve().with_name("migration_proxy_runtime.py")
    result = caddy.cmd("/usr/bin/python3", "-B", str(service_tool), "status", str(package))
    caddy.require(result == "TARGET_PROXY_RUNTIME_ACTIVE transaction_sha256=" + runtime,
                  "目标代理运行状态与批准摘要不符")
    # 请求不存在的令牌，读取现用本机订阅服务的鉴权边界，不触发用量刷新。
    connection = http.client.HTTPConnection("127.0.0.1", 13888, timeout=5)
    try:
        connection.request("GET", "/howe-migration-invalid-token/clash.yaml")
        caddy.require(connection.getresponse().status == 404, "本机订阅服务没有拒绝无效令牌")
    except (OSError, http.client.HTTPException) as exc:
        raise caddy.FenceError("目标本机订阅服务不可核对") from exc
    finally:
        connection.close()
    return runtime


def arm(directory, unit, end):
    tool = directory / "migration_proxy_caddy.py"
    timestamp = datetime.fromtimestamp(end, timezone.utc)
    service = ("[Unit]\nDescription=Restore pre-migration Clash Caddy routes\nAfter=caddy.service\n"
               "StartLimitIntervalSec=0\n[Service]\nType=oneshot\n"
               f"ExecStart=/usr/bin/python3 -B {tool} restore-auto {directory}\n"
               "UMask=0077\nRestart=on-failure\nRestartSec=15s\nTimeoutStartSec=180\n")
    timer = ("[Unit]\nDescription=Clash Caddy migration restore deadline\n[Timer]\n"
             f"OnCalendar={timestamp:%Y-%m-%d %H:%M:%S} UTC\nPersistent=true\nAccuracySec=1s\n"
             "[Install]\nWantedBy=timers.target\n")
    for suffix, body in (("service", service), ("timer", timer)):
        durable_publish(caddy.SYSTEMD_PATH / f"{unit}.{suffix}", body.encode())
    caddy.cmd("/usr/bin/systemctl", "daemon-reload")
    caddy.cmd("/usr/bin/systemctl", "enable", "--now", unit + ".timer")
    caddy.require(caddy.cmd("/usr/bin/systemctl", "is-active", unit + ".timer") == "active" and
                  caddy.cmd("/usr/bin/systemctl", "is-enabled", unit + ".timer") == "enabled",
                  "代理 Caddy 独立持久恢复计时器未就绪")
    caddy.sync_directory(caddy.SYSTEMD_PATH / "timers.target.wants")
    caddy.sync_directory(caddy.SYSTEMD_PATH)


def cutover_ready(directory, transaction, state):
    # 两只计时器读取同一个原子写入的运行状态，不分别推测 DNS 或公网健康。
    runtime = Path(state["runtime_package"])
    caddy.require(runtime.parent == caddy.BASE and runtime.resolve(strict=True) == runtime,
                  "订阅回退对应的运行事务路径异常")
    caddy.private_directory(runtime)
    paired = json.loads(private_bytes(runtime / "state.json", 8192))
    caddy.require(paired["transaction"] == state["runtime_transaction_sha256"]
                  and paired["caddy_package"] == str(directory) and paired["caddy_transaction"] == transaction,
                  "两项保护没有绑定同一发布")
    return paired["phase"] in ("active", "accepted") and paired.get("cutover_ready") is True


def restore(directory, record, transaction, payloads, automatic=False):
    state = json.loads(private_bytes(directory / "state.json", 8192))
    caddy.require(state["transaction_sha256"] == transaction, "代理 Caddy 恢复状态与事务摘要不符")
    if automatic and state["phase"] in ("accepted", "restored"):
        return
    if automatic and state["phase"] == "applied" and cutover_ready(directory, transaction, state):
        print("PROXY_CADDY_RETAINED_AWAITING_CLIENT_ACCEPTANCE")
        return
    caddy.require(state["phase"] in ("arming", "applying", "applied", "accepted", "restored"),
                  "没有可恢复的代理 Caddy 状态")
    observed = current(record, payloads)
    caddy.change(*observed, "before")
    caddy.state_write(directory, state, "restored")
    print("PROXY_CADDY_RESTORED_TARGET_ROUTES")


def apply(directory, record, transaction, payloads, proof):
    end = proof["rollback_epoch"]
    caddy.require(type(end) is int and 60 <= end - datetime.now(timezone.utc).timestamp() <= 86400,
                  "代理 Caddy 恢复期限须在未来 60 秒至 24 小时")
    state_path = directory / "state.json"
    caddy.require(not state_path.exists() and not state_path.is_symlink(), "代理 Caddy 事务已运行")
    runtime = check_runtime(proof)
    runtime_package = Path(proof["runtime_package"])
    receipt = json.loads(private_bytes(directory / "cache-ready.json", 1024))
    caddy.require(receipt == {"transaction_sha256": transaction, "verified": True}, "代理证书准备回执不匹配")
    cache_check(directory, record, transaction, payloads)
    before = current(record, payloads)
    unit = "howe-proxy-caddy-recovery-" + transaction[:16]
    state = {"phase": "arming", "unit": unit, "rollback_epoch": end,
             "runtime_package": str(runtime_package), "runtime_transaction_sha256": runtime,
             "transaction_sha256": transaction}
    durable_publish(state_path, (json.dumps(state) + "\n").encode())
    arm(directory, unit, end)
    try:
        caddy.require(datetime.now(timezone.utc).timestamp() < end and current(record, payloads) == before,
                      "加载前目标共享 Caddy 或恢复期限发生变化")
        caddy.state_write(directory, state, "applying")
        caddy.change(*before, "after")
        caddy.require(current(record, payloads)[4:6] == ("after", "after"), "正式订阅路由加载后核验失败")
        caddy.state_write(directory, state, "applied")
        result = caddy.cmd("/usr/bin/python3", "-B", str(runtime_package / "tools/migration_proxy_runtime.py"),
                           "mark-cutover-ready", str(runtime_package), "--caddy-package", str(directory),
                           "--caddy-sha256", transaction, timeout=40)
        caddy.require(result == "TARGET_PROXY_CUTOVER_READY", "正式线路交接状态未封存")
    except (OSError, ValueError, subprocess.SubprocessError, caddy.FenceError):
        restore(directory, record, transaction, payloads)
        raise
    print("PROXY_CADDY_APPLIED_AWAITING_DNS_AND_CLIENT_ACCEPTANCE")


def accept(directory, record, transaction, payloads, approval_file):
    proof = json.loads(private_bytes(approval_file, 8192))
    state = json.loads(private_bytes(directory / "state.json", 8192))
    caddy.require(proof.get("transaction_sha256") == transaction == state["transaction_sha256"] and
                  proof.get("runtime_transaction_sha256") == state["runtime_transaction_sha256"] and
                  all(proof.get(item) is True for item in (
                      "mainland_anytls_verified", "original_subscription_verified", "billing_headers_verified",
                      "cloudflare_dns_verified", "existing_ai_routes_verified")) and
                  (state["phase"] == "accepted" or (state["phase"] == "applied" and
                   cutover_ready(directory, transaction, state))) and
                  current(record, payloads)[4:6] == ("after", "after"),
                  "代理公网、订阅、用量或现有 AI 验收尚未完整")
    caddy.state_write(directory, state, "accepted")
    caddy.cmd("/usr/bin/systemctl", "disable", "--now", state["unit"] + ".timer")
    print("PROXY_CADDY_ACCEPTED")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("check-certs", "preview"):
        command = sub.add_parser(action)
        command.add_argument("archive", type=Path)
        if action == "preview":
            command.add_argument("directory", type=Path)
    for action in ("install-cache", "check-cache", "apply", "restore", "restore-auto", "accept"):
        command = sub.add_parser(action)
        command.add_argument("directory", type=Path)
        if action in ("install-cache", "apply", "accept"):
            command.add_argument("--approval", required=True, type=Path)
    args = parser.parse_args()
    try:
        caddy.require(os.geteuid() == 0, "目标代理 Caddy 检查要求 root")
        if args.action == "check-certs":
            _, _, _, report, bundles = certificate_evidence(args.archive)
            print(json.dumps(report, sort_keys=True))
            return 0 if len(bundles) == 2 else 1
        with caddy.source_lock(args.directory):
            if args.action == "preview":
                print("PROXY_CADDY_PREVIEW_SHA256=" + preview(args.archive, args.directory))
                return 0
            record, transaction, payloads = read_package(args.directory)
            if args.action in ("install-cache", "check-cache"):
                if args.action == "install-cache":
                    approval(args.approval, transaction)
                cache_check(args.directory, record, transaction, payloads, args.action == "install-cache")
            elif args.action == "apply":
                apply(args.directory, record, transaction, payloads, approval(args.approval, transaction))
            elif args.action == "accept":
                accept(args.directory, record, transaction, payloads, args.approval)
            else:
                restore(args.directory, record, transaction, payloads, args.action == "restore-auto")
    except (CertificateBlock, caddy.FenceError) as exc:
        parser.exit(1, f"目标代理 Caddy 事务阻塞：{exc}\n")
    except (ValueError, OSError, TypeError, KeyError, AttributeError, subprocess.SubprocessError,
            tarfile.TarError, RehearsalError):
        parser.exit(1, "目标代理 Caddy 事务失败：核对签封归档、目标现场与预演输入\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
