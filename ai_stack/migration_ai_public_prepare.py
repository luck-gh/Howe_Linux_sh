#!/usr/bin/env python3
"""准备保留源域名的目标 AI-only 路由片段. 不调用 Caddy 管理 API."""

import argparse
from collections import Counter
import hashlib
from itertools import islice
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tarfile
import tempfile

import migration_caddyfile as fence
from migration_ai_routes import AI, HOST, possible, routes_report, walk
from migration_delta import manifest, members, verify
from migration_lease import durable_publish, private_bytes
from migration_rehearse import RehearsalError, copy_digest, fingerprint, private_file


BRAND_ROOT = Path("/opt/ai-stack/caddy/static")
BRAND_NAMES = ("AAPI_LOGO.ico", "favicon.ico", "logo.png")
BRAND_BODY = """  handle_path /brand/* {
    root * /opt/ai-stack/caddy/static
    file_server
  }
  handle {
    reverse_proxy 127.0.0.1:13000
  }
"""
BRAND_LOG = """  log {
    output file /var/log/caddy/new-api.log {
      roll_size 10mb
      roll_keep 3
    }
  }
"""


def original_caddyfile(archive, files, metadata, scope):
    locations = (
        ("caddy-generated", "caddy-generated.tar.gz", "caddy/Caddyfile"),
        ("caddy", "caddy.tar.gz", "opt/ai-stack/caddy/Caddyfile"),
    )
    for key, name, entity in locations:
        if scope.get(key) != "captured" or name not in files:
            continue
        verify(archive, {name: files[name]}, {name: metadata[name]}, set())
        found = []
        with archive.extractfile(files[name]) as stream, tarfile.open(fileobj=stream, mode="r|gz") as inner:
            for member in inner:
                if PurePosixPath(member.name).as_posix() == entity:
                    fence.require(member.isfile() and 0 < member.size <= fence.MAX_CONFIG,
                                  "源 Caddyfile 实体成员无效")
                    found.append(inner.extractfile(member).read())
        fence.require(len(found) <= 1, "源 Caddyfile 实体重复")
        if found:
            return found[0].decode("utf-8")
    return None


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
            original = original_caddyfile(archive, files, data, meta["scope"])
        fence.require(fingerprint(stream) == before, "读取期间在线基线发生变化")
    return routes_report(servers, False), match[1].decode(), servers, original


def original_blocks(original, host):
    if original is None:
        return []
    return re.findall(r"(?m)^" + re.escape(host) + r"[ \t]+\{[ \t]*\r?\n([\s\S]*?)^\}[ \t]*\r?$", original)


def brand_file_matches(original, host):
    blocks = original_blocks(original, host)
    if len(blocks) != 1:
        return False
    lines = [line.strip() for line in blocks[0].splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if lines and re.fullmatch(r"tls [^\s{}@]+@[^\s{}@]+", lines[0]):
        lines.pop(0)
    return lines == [line.strip() for line in (BRAND_BODY + BRAND_LOG).splitlines()]


def host_routes(servers, host):
    rows = []
    for server in servers.values():
        if server.get("errors"):
            rows.append(server["errors"])
        for route in server.get("routes", ()):
            for matcher in route.get("match") or ({},):
                names = matcher.get("host")
                if not names or possible((tuple(name.lower() for name in names),), host):
                    rows.append(route)
                    break
    return rows


def proxy_ports(node):
    if isinstance(node, dict):
        if node.get("handler") == "reverse_proxy":
            yield from (upstream.get("dial", "").rpartition(":")[2] for upstream in node.get("upstreams", ()))
        for value in node.values():
            yield from proxy_ports(value)
    elif isinstance(node, list):
        for value in node:
            yield from proxy_ports(value)


def normalized_groups(route, prefix):
    groups = {}
    def normalize(node):
        if isinstance(node, list):
            return [normalize(item) for item in node]
        if isinstance(node, dict):
            return {key: (groups.setdefault(value, f"{prefix}-{len(groups)}") if key == "group" else normalize(value))
                    for key, value in node.items()}
        return node
    return normalize(route)


def native_brand_route(host):
    entity = fence.BOOT_FILE.resolve(strict=True)
    fence.require(entity in fence.BOOT_ENTITIES and stat.S_ISREG(fence.secure_entity(entity).st_mode),
                  "Caddy 启动入口不是项目确认的常规文件")
    with tempfile.TemporaryDirectory(prefix="howe-brand-adapt-") as temporary:
        fixture = Path(temporary) / "Caddyfile"
        fixture.write_text(f"{host} {{\n{BRAND_BODY}}}\n", encoding="utf-8")
        # file_server 会在 hide 中加入适配入口名；与源原生入口保持同路径，保留 hide 精确比较。
        servers = fence.adapt_candidate(fixture, entity)["apps"]["http"]["servers"]
    routes = host_routes(servers, host)
    fence.require(len(routes) == 1, "原生 Caddy 品牌样板未产生唯一站点")
    return routes[0]


def source_scope(service, host, routes, servers, original):
    matching = [route for route in routes if route["service"] == service]
    if not matching or any(row["host"] != host for row in matching):
        return "blocked_source_identity", None
    relevant = host_routes(servers, host)
    if "13888" in set(proxy_ports(relevant)):
        return "blocked_shared_subscription", None
    if all(row["whole_host_cutover"] == "no_other_route_detected_in_config" for row in matching):
        if any(row["path_match_groups"] not in ([], [["/*"]]) for row in matching):
            return "blocked_source_path_review", None
        return "preview_exclusive_host", None
    if service != "New-API" or len(relevant) != 1 or not brand_file_matches(original, host):
        return "blocked_shared_or_unknown_source_host", None
    expected = native_brand_route(host)
    if normalized_groups(relevant[0], "howe-ai-brand") != normalized_groups(expected, "howe-ai-brand"):
        return "blocked_shared_or_unknown_source_host", None
    return "preview_brand_only_shared_host", normalized_groups(expected, "howe-ai-brand")


def diagnose_brand(host, servers, original):
    directives_public = {"tls", "handle", "handle_path", "route", "root", "file_server", "reverse_proxy",
                         "redir", "respond", "rewrite", "uri", "header", "encode", "log", "output",
                         "roll_size", "roll_keep", "import", "try_files", "handle_errors", "basic_auth"}
    handlers_public = {"subroute", "rewrite", "vars", "file_server", "reverse_proxy", "static_response",
                       "headers", "encode", "log_append", "authentication", "invoke", "request_body"}
    exact = original_blocks(original, host)
    blocks = []
    if original is not None:
        host_token = re.compile(r"(?:https?://)?" + re.escape(host) + r"(?::[0-9]+)?/?", re.IGNORECASE)
        for header, block in re.findall(r"(?m)^([^#{}\r\n \t][^{}\r\n]*?)\s*\{[ \t]*\r?\n([\s\S]*?)^\}[ \t]*\r?$", original):
            if any(host_token.fullmatch(name) for name in re.split(r"[\s,]+", header.strip())):
                blocks.append(block)
    tokens = [line.split() for block in blocks for line in block.splitlines() if line.strip()
              and not line.lstrip().startswith(("#", "}"))]
    directives = Counter(row[0] if row[0] in directives_public else "other" for row in tokens)
    covered = host_routes(servers, host)
    scopes = Counter()
    handlers = Counter()
    roots = Counter()

    def walk_scope(branches, host_scope="unscoped", path_scope="all_paths", other_matcher=False):
        for route in branches:
            for matcher in route.get("match") or ({},):
                host_names = tuple(value.lower() for value in matcher.get("host", ()))
                if host_names and not possible((host_names,), host):
                    continue
                matched_host = ("exact_host" if len(host_names) == 1 and host_names[0] == host else
                                "shared_host_match") if host_names else host_scope
                paths = matcher.get("path", ())
                matched_path = path_scope
                if paths and path_scope != "brand_only":
                    matched_path = ("brand_only" if paths == ["/brand/*"] else
                                    "brand_with_other_paths" if "/brand/*" in paths else "filtered_paths")
                extra = other_matcher or bool(matcher.keys() - {"host", "path"})
                scopes[matched_host, matched_path, extra] += 1
                for handler in route.get("handle", ()):
                    kind = handler.get("handler")
                    if kind == "subroute":
                        walk_scope(handler.get("routes", ()), matched_host, matched_path, extra)
                        if handler.get("errors"):
                            handlers["error_routes", matched_path, "none"] += 1
                        continue
                    public_kind = kind if kind in handlers_public else "other"
                    upstream = "none"
                    if kind == "vars" and "root" in handler:
                        root = "brand_static_root" if handler["root"] == str(BRAND_ROOT) else "other_root"
                        roots[matched_path, root] += 1
                    if public_kind == "reverse_proxy":
                        ports = set(proxy_ports(handler))
                        upstream = ("New-API" if ports == {"13000"} else "subscription_13888" if ports == {"13888"} else
                                    "includes_subscription_13888" if "13888" in ports else "other")
                    handlers[public_kind, matched_path, upstream] += 1
                if route.get("routes"):
                    handlers["error_routes", matched_path, "none"] += 1
    walk_scope(covered)
    result = {
        "original": {
            "signed_caddyfile_available": original is not None, "exact_host_block_count": len(exact),
            "matching_host_block_count": len(blocks),
            "generated_brand_template_match": brand_file_matches(original, host),
            "brand_path_present": any("/brand/*" in row[1:] for row in tokens),
            "brand_root_matches": any(row == ["root", "*", str(BRAND_ROOT)] for row in tokens),
            "subscription_13888_present": any(row[0] == "reverse_proxy" and
                                             any(value.endswith(":13888") for value in row[1:]) for row in tokens),
            "directive_types": dict(directives),
        },
        "effective": {
            "relevant_top_route_count": len(covered),
            "subscription_13888_present": "13888" in set(proxy_ports(covered)),
            "scope_counts": [{"host_scope": host_kind, "path_scope": path_kind, "other_matcher": extra, "count": count}
                             for (host_kind, path_kind, extra), count in sorted(scopes.items())],
            "handlers": [{"handler": kind, "path_scope": scope, "upstream_class": upstream, "count": count}
                         for (kind, scope, upstream), count in sorted(handlers.items())],
            "roots": [{"path_scope": scope, "root_class": root, "count": count}
                      for (scope, root), count in sorted(roots.items())],
        },
    }
    if len(covered) == 1:
        try:
            expected = normalized_groups(native_brand_route(host), "brand")
        except (OSError, ValueError, KeyError, TypeError, fence.FenceError, subprocess.SubprocessError):
            result["native_template"] = {"available": False}
        else:
            actual = normalized_groups(covered[0], "brand")
            result["native_template"] = {"available": True, "matches": expected == actual,
                                         "redacted_differences": list(islice(fence.diagnostics(expected, actual), 16))}
    return result


def brand_digests(root, repo=False):
    if not root.exists() and not root.is_symlink():
        return {"file_count": 0, "unexpected_count": 0, "unsupported_count": 0, "file_sha256": [],
                "manifest_sha256": hashlib.sha256(b"[]").hexdigest()}
    fence.require(root.is_absolute() and root.resolve(strict=True) == root, "品牌资源目录不允许经过链接")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        entries = set(os.listdir(fd))
        results = []
        unsupported = 0
        for name in BRAND_NAMES:
            if name not in entries:
                continue
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= 8 * 1024**2:
                unsupported += 1
                continue
            source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            with os.fdopen(source, "rb") as stream:
                opened = os.fstat(stream.fileno())
                fence.require((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) ==
                              (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns),
                              "读取前品牌资源身份变化")
                signature = b"\x89PNG\r\n\x1a\n" if name.endswith(".png") else b"\0\0\x01\0"
                header = stream.read(len(signature))
                if header != signature:
                    unsupported += 1
                    continue
                data = header + stream.read(8 * 1024**2 + 1 - len(header))
                after = os.fstat(stream.fileno())
                fence.require(len(data) == info.st_size and
                              (after.st_size, after.st_mtime_ns, after.st_ctime_ns) ==
                              (info.st_size, info.st_mtime_ns, info.st_ctime_ns),
                              "读取期间品牌资源变化")
            results.append((name, hashlib.sha256(data).hexdigest()))
    finally:
        os.close(fd)
    return {"file_count": len(results), "unexpected_count": 0 if repo else len(entries - set(BRAND_NAMES)),
            "unsupported_count": unsupported, "file_sha256": [checksum for _, checksum in results],
            "manifest_sha256": hashlib.sha256(json.dumps(results, separators=(",", ":")).encode()).hexdigest()}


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


def plan(target, hosts, source, cert_directory, source_servers, source_original):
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
        classification, brand = source_scope(service, host, source, source_servers, source_original)
        report["source_classification"] = classification
        if any(possible(groups, host) for _, groups, _, _ in target_routes):
            report["status"] = "blocked_target_host_overlap"
        elif classification == "preview_brand_only_shared_host":
            report["status"] = classification
            report["brand_assets"] = "compare_source_target_manifests_before_cutover"
            proposed.append(brand)
        elif classification == "preview_exclusive_host":
            report["status"] = classification
            proposed.append({
                "match": [{"host": [host]}],
                "handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": dial}]}],
                "terminal": True,
            })
        else:
            report["status"] = classification
        reports.append(report)
    return {"target_https_server_sha256": hashlib.sha256(anchors[0].encode()).hexdigest(),
            "reports": reports, "proposed_routes": proposed}


def main():
    os.umask(0o077)
    if sys.argv[1:2] == ["--brand-digests"]:
        parser = argparse.ArgumentParser(description="只读核对固定品牌资源目录")
        parser.add_argument("--brand-digests", choices=("active", "repo"), required=True)
        args = parser.parse_args()
        try:
            repo = args.brand_digests == "repo"
            root = Path(__file__).resolve().with_name("doc") if repo else BRAND_ROOT
            print(json.dumps(brand_digests(root, repo), sort_keys=True))
        except (ValueError, OSError, fence.FenceError):
            parser.exit(1, "品牌资源摘要核对失败\n")
        return
    if sys.argv[1:2] in (["--classify-source-brand"], ["--diagnose-source-brand"]):
        parser = argparse.ArgumentParser(description="从签封源包只输出 AI 同域分类")
        modes = parser.add_mutually_exclusive_group(required=True)
        modes.add_argument("--classify-source-brand", type=Path)
        modes.add_argument("--diagnose-source-brand", type=Path)
        parser.add_argument("hosts", type=Path)
        args = parser.parse_args()
        try:
            hosts = load_hosts(args.hosts)
            routes, _, servers, original = source_routes(args.classify_source_brand or args.diagnose_source_brand)
            if args.diagnose_source_brand:
                print(json.dumps(diagnose_brand(hosts["New-API"][0], servers, original), ensure_ascii=False, indent=2))
            else:
                for service, (host, _) in hosts.items():
                    classification, _ = source_scope(service, host, routes, servers, original)
                    print(f"{service} {classification}")
        except (ValueError, OSError, TypeError, KeyError, AttributeError, subprocess.SubprocessError,
                tarfile.TarError, fence.FenceError, RehearsalError):
            parser.exit(1, "签封源 AI 同域分类未通过\n")
        return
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
        source, source_digest, source_servers, source_original = source_routes(args.source_online_artifact)
        output = {"format": 1, "kind": "ai-public-prepare-only", "target_fence_transaction_sha256": target_digest,
                  "source_online_artifact_sha256": source_digest,
                  "certificate_absent_means": "no_offline_matching_leaf_chain_and_key_proof_supplied",
                  **plan(target_config, hosts, source, args.certificate_directory, source_servers, source_original)}
        durable_publish(args.output, (json.dumps(output, ensure_ascii=False, indent=2) + "\n").encode())
    except (ValueError, OSError, TypeError, KeyError, AttributeError, subprocess.SubprocessError,
            tarfile.TarError, fence.FenceError, RehearsalError):
        parser.exit(1, "AI 公网入口候选准备失败：检查私有输入、归档、围栏及证书证明\n")
    print("AI_PUBLIC_PREVIEW_PREPARED_ONLY")


if __name__ == "__main__":
    main()
