#!/usr/bin/env python3
"""准备保留源域名的目标 AI-only 路由片段. 不调用 Caddy 管理 API."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile

import migration_caddyfile as fence
from migration_ai_routes import AI, HOST, possible, routes_report, walk
from migration_delta import manifest, members, verify
from migration_lease import durable_publish, private_bytes
from migration_rehearse import RehearsalError, copy_digest, fingerprint, private_file


def load_hosts(path):
    rows = json.loads(private_bytes(path, 8192))
    fence.require(isinstance(rows, dict) and set(rows) == {"routes"} and len(rows["routes"]) == 4,
                  "清单必须给出四个源 AI 主机")
    result = {}
    for row in rows["routes"]:
        service, host, upstream = (row[key] for key in ("service", "host", "upstream"))
        fence.require(set(row) == {"service", "host", "upstream"} and host == host.lower()
                      and HOST.fullmatch(host) and AI.get(upstream) == service and service not in result,
                      "AI 主机或回环上游不符合清单")
        result[service] = (host, upstream)
    fence.require(len({host for host, _ in result.values()}) == 4, "四个源主机名必须互异")
    return result


def source_routes(artifact):
    fence.private_directory(artifact.parent)
    sidecar = private_bytes(artifact.with_name(artifact.name + ".sha256"), 256)
    match = re.fullmatch(rb"([0-9a-f]{64})  " + re.escape(os.fsencode(artifact.name)) + rb"\n", sidecar)
    fence.require(match is not None, "在线基线传输摘要格式无效")
    with private_file(artifact) as stream:
        before = fingerprint(stream)
        fence.require(copy_digest(stream) == match[1].decode(), "在线基线传输摘要不符")
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode="r:") as archive:
            files = members(archive)
            raw, data = manifest(archive, files)
            meta = json.loads(raw)
            fence.require(meta.get("kind") == "online-preservation"
                          and meta["scope"].get("caddy-live") == "captured", "在线基线缺少有效 Caddy 配置")
            name = "caddy-live.json"
            verify(archive, {name: files[name]}, {name: data[name]}, set())
            fence.require(files[name].size <= fence.MAX_CONFIG, "在线 Caddy 配置过大")
            with archive.extractfile(files[name]) as config:
                servers = json.load(config)["apps"]["http"]["servers"]
        fence.require(fingerprint(stream) == before, "读取期间在线基线发生变化")
    return routes_report(servers, False), match[1].decode()


def read_openssl(*args, stdin=None):
    result = subprocess.run(["openssl", *args], input=stdin, capture_output=True, timeout=10)
    fence.require(result.returncode == 0, "指定证书链或私钥离线验证未通过")
    return result.stdout


def certificate(directory, host):
    if directory is None:
        return "absent"
    paths = [directory / f"{host}.{suffix}.pem" for suffix in ("leaf", "chain", "key")]
    present = [path.exists() or path.is_symlink() for path in paths]
    if not any(present):
        return "absent"
    fence.require(all(present), "已提供的证书证明不完整")
    leaf, chain, key = paths
    for path in paths:
        with private_file(path) as stream:
            fence.require(0 < os.fstat(stream.fileno()).st_size <= 128 * 1024, "证书证明文件大小无效")
    san = read_openssl("x509", "-in", str(leaf), "-noout", "-ext", "subjectAltName").decode()
    fence.require(host in re.findall(r"DNS:([^\s,]+)", san), "叶证书缺少源 AI 主机的精确 SAN")
    read_openssl("verify", "-purpose", "sslserver", "-verify_hostname", host, "-untrusted", str(chain), str(leaf))
    leaf_public = read_openssl("x509", "-in", str(leaf), "-noout", "-pubkey")
    key_public = read_openssl("pkey", "-in", str(key), "-passin", "pass:", "-pubout")
    fence.require(leaf_public == key_public, "证书与现有私钥不匹配")
    return "verified"


def plan(target, hosts, source, cert_directory):
    servers = target["apps"]["http"]["servers"]
    anchors = [name for name, server in servers.items()
               if any(listener.rpartition(":")[2] == "443" for listener in server.get("listen", []))]
    fence.require(len(anchors) == 1, "目标无法唯一确定现有 HTTPS 入口")
    target_routes = [route for server in servers.values() for route in walk(server.get("routes", []))]
    if any(server.get("errors") for server in servers.values()):
        target_routes.append(("unknown", (), (), True))
    reports = []
    proposed = []
    for service, (host, dial) in hosts.items():
        matching = [row for row in source if row["service"] == service]
        fence.require(matching and all(row["host"] == host for row in matching), "上传主机与源已封路由不一致")
        cert = certificate(cert_directory, host)
        report = {"service": service, "host": host, "certificate": cert, "whole_host_dns": False}
        if any(possible(groups, host) for _, groups, _, _ in target_routes):
            report["status"] = "blocked_target_host_overlap"
        elif any(row["whole_host_cutover"] != "no_other_route_detected_in_config" for row in matching):
            report["status"] = "blocked_shared_or_unknown_source_host"
        elif any(row["path_match_groups"] not in ([], [["/*"]]) for row in matching):
            report["status"] = "blocked_source_path_review"
        else:
            report["status"] = "preview_exclusive_host"
            proposed.append({
                "match": [{"host": [host]}],
                "handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": dial}]}],
                "terminal": True,
            })
        reports.append(report)
    return {"target_https_server_sha256": hashlib.sha256(anchors[0].encode()).hexdigest(),
            "reports": reports, "proposed_routes": proposed}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target_fence", type=Path)
    parser.add_argument("source_online_artifact", type=Path)
    parser.add_argument("hosts", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--certificate-directory", type=Path,
                        help="可选的既有私有证书证明目录，文件名为 HOST.{leaf,chain,key}.pem")
    args = parser.parse_args()
    try:
        fence.require(os.geteuid() == 0, "准备入口需要 root")
        fence.private_directory(args.output.parent)
        if args.certificate_directory is not None:
            fence.private_directory(args.certificate_directory)
        target_digest = fence.check(args.target_fence)
        transaction = json.loads(fence.bounded_read(args.target_fence / "transaction.json"))
        fence.require(transaction.get("machine") == fence.sha(Path("/etc/machine-id").read_bytes()),
                      "目标围栏不属于当前机器")
        target_config = json.loads(fence.bounded_read(args.target_fence / "candidate.json"))
        hosts = load_hosts(args.hosts)
        source, source_digest = source_routes(args.source_online_artifact)
        output = {"format": 1, "kind": "ai-public-prepare-only", "target_fence_transaction_sha256": target_digest,
                  "source_online_artifact_sha256": source_digest,
                  "certificate_absent_means": "no_offline_matching_leaf_chain_and_key_proof_supplied",
                  **plan(target_config, hosts, source, args.certificate_directory)}
        durable_publish(args.output, (json.dumps(output, ensure_ascii=False, indent=2) + "\n").encode())
    except (ValueError, OSError, TypeError, KeyError, AttributeError, subprocess.SubprocessError,
            tarfile.TarError, fence.FenceError, RehearsalError):
        parser.exit(1, "AI 公网入口候选准备失败：检查私有输入、归档、围栏及证书证明\n")
    print("AI_PUBLIC_PREVIEW_PREPARED_ONLY")


if __name__ == "__main__":
    main()
