#!/usr/bin/env python3
"""验收源端代理保全包, 只展开代理范围并生成私有切换交接文件."""

import argparse
from datetime import date
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile

import yaml

from backup_archive import archive_filter


BASE = Path("/var/lib/howe-migration")
SCOPES = {
    "clash": ("opt/ai-stack", ("clash",)),
    "singbox": ("etc", ("sing-box", "systemd/system/sing-box.service")),
    "caddy": ("", ("etc/caddy", "opt/ai-stack/caddy/Caddyfile", "var/lib/caddy")),
    "frps": ("etc", ("frp", "systemd/system/frps.service")),
}
DNS_NAME = re.compile(r"(?:\*\.)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}\.?")


class StageError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise StageError(message)


def digest(stream):
    checksum = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        checksum.update(chunk)
    return checksum.hexdigest()


def open_private(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stream = os.fdopen(fd, "rb")
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        stream.close()
        raise StageError("迁移输入须为当前操作者独占的常规文件")
    return stream


def selected_member(outer, members, name, metadata=None):
    member = members.get(name)
    require(member is not None and member.isfile(), "保全包缺少必需的常规文件")
    if metadata is not None:
        require(member.size == metadata["size"], "保全内容与签封大小不符")
        with outer.extractfile(member) as stream:
            require(digest(stream) == metadata["sha256"], "保全内容与签封摘要不符")
    return member


def read_owned_json(outer, member):
    require(member.size <= 16 * 1024 * 1024, "保全元数据超过读取上限")
    with outer.extractfile(member) as stream:
        return json.load(stream)


def inside(path, prefixes):
    return any(path == prefix or prefix in path.parents for prefix in prefixes)


def extract_scope(outer, member, target, prefixes):
    prefixes = tuple(PurePosixPath(prefix) for prefix in prefixes)

    def filter_scope(item, destination):
        filtered = archive_filter(item, destination)
        path = PurePosixPath(filtered.name)
        require(inside(path, prefixes), "代理归档包含超出 scope 的路径")
        if filtered.issym() or filtered.islnk():
            ancestor = path.parent if filtered.issym() else PurePosixPath()
            link = ((target / ancestor / filtered.linkname).resolve()).relative_to(target)
            require(inside(PurePosixPath(link.as_posix()), prefixes), "代理归档链接越出 scope")
        return filtered

    target.mkdir(parents=True, exist_ok=True)
    with outer.extractfile(member) as stream, tarfile.open(fileobj=stream, mode="r:gz") as archive:
        entries = archive.getmembers()
        require(sum(item.size for item in entries if item.isfile()) <= shutil.disk_usage(target).free,
                "隔离目录剩余空间不足以展开代理归档")
        archive.extractall(target, entries, filter=filter_scope)


def run_openssl(*args):
    result = subprocess.run(["openssl", *map(str, args)], check=False, capture_output=True, timeout=15)
    require(result.returncode == 0, "归档中的 TLS 证书、私钥或域名核验失败")
    return result.stdout


def certificate_check(root, tls, strict_names):
    def staged_path(value):
        name = PurePosixPath(value)
        require(name.is_absolute() and ".." not in name.parts, "TLS 文件路径无效")
        path = root.joinpath(*name.parts[1:]).resolve()
        allowed = (root / "etc/sing-box", root / "var/lib/caddy")
        require(inside(path, allowed) and path.is_file(), "归档缺少证书或私钥文件")
        return path

    cert = staged_path(tls["certificate_path"])
    key = staged_path(tls["key_path"])
    run_openssl("x509", "-in", cert, "-noout", "-checkend", 0)
    expected = run_openssl("x509", "-in", cert, "-noout", "-pubkey")
    actual = run_openssl("pkey", "-in", key, "-passin", "pass:", "-pubout")
    require(expected == actual, "归档中的 TLS 证书与私钥不匹配")
    for hostname in strict_names:
        run_openssl("verify", "-untrusted", cert, "-verify_hostname", hostname, cert)


def read_yaml(path):
    with path.open(encoding="utf-8") as stream:
        return yaml.safe_load(stream)


def check_clash(root):
    base = root / "opt/ai-stack/clash"
    subscriptions = read_yaml(base / "subs.yaml")["subscriptions"]
    nodes = read_yaml(base / "nodes.yaml")["nodes"]
    config = json.loads((root / "etc/sing-box/config.json").read_text(encoding="utf-8"))
    anytls = [item for item in config["inbounds"] if item["type"] == "anytls"]
    inbounds = {item["listen_port"]: item for item in anytls}
    require(subscriptions and nodes and len(subscriptions) == len(anytls) == len(inbounds),
            "订阅册、节点池或 AnyTLS 入站数量不一致")
    strict_names = {node["sni"] for node in nodes if node.get("skip_cert_verify") is False}
    require(all(DNS_NAME.fullmatch(hostname) for hostname in strict_names), "严格 TLS 域名无效")
    require(len(strict_names) <= 1, "严格 TLS 节点未使用同一证书域名")

    tokens, ports, tls_sets, extra_hosts = set(), set(), set(), set()
    for sub in subscriptions:
        token, port = sub["token"], sub["port"]
        require(isinstance(token, str) and re.fullmatch(r"[0-9a-f]{32}", token) and token not in tokens,
                "订阅令牌格式异常或重复")
        require(type(port) is int and port in inbounds and port not in ports, "订阅端口未唯一关联 AnyTLS")
        tokens.add(token)
        ports.add(port)
        inbound = inbounds[port]
        require(isinstance(sub["password"], str) and bool(sub["password"]) and
                any(user["name"] == sub["name"] and user["password"] == sub["password"]
                    for user in inbound["users"]), "AnyTLS 认证与订阅登记不一致")
        tls = inbound["tls"]
        require(tls["enabled"] is True and (not strict_names or tls["server_name"] in strict_names),
                "AnyTLS 入站的 TLS 身份与节点池不一致")
        tls_sets.add((tls["certificate_path"], tls["key_path"]))
        usage = sub["usage"]
        period, total = usage["period_bytes"], usage["total_bytes"]
        require(type(period) is int and type(total) is int and 0 <= period <= total, "订阅持久计量值无效")
        date.fromisoformat(str(usage["period_started"]))
        rendered = read_yaml(base / "output" / token / "clash.yaml")
        require(isinstance(rendered["proxies"], list) and isinstance(rendered["proxy-groups"], list),
                "订阅令牌对应产物无法解析")
        if not sub["disabled"] and date.fromisoformat(str(sub["expire"])) >= date.today():
            require(any(proxy.get("type") == "anytls" and proxy.get("port") == port
                        and proxy.get("password") == sub["password"] for proxy in rendered["proxies"]),
                    "启用订阅产物与服务端认证不一致")
        if "extra_vps_node" in sub:
            server = sub["extra_vps_node"]["server"].lower().rstrip(".")
            if DNS_NAME.fullmatch(server):
                extra_hosts.add(server)
    for cert, key in tls_sets:
        certificate_check(root, {"certificate_path": cert, "key_path": key}, strict_names)

    baseline = base / ".nft_state.yaml"
    if baseline.is_file():
        counters = read_yaml(baseline)["counters"]
        require(isinstance(counters, dict) and all(re.fullmatch(r"c-(?:in|out)-[0-9]+", name)
                and type(value) is int and value >= 0 for name, value in counters.items()),
                "归档中的 nft 计量基线无效")
    hosts = {node["server"].lower().rstrip(".") for node in nodes if DNS_NAME.fullmatch(node["server"].lower())}
    return ports, baseline.is_file(), hosts, extra_hosts


def check_frps(root, anytls_ports):
    # 核对项目生成的固定 FRPS TOML 契约, 不加载自定义配置或监听端口.
    text = (root / "etc/frp/frps.toml").read_text(encoding="utf-8")
    port = re.search(r"(?m)^bindPort\s*=\s*([0-9]+)[ \t]*$", text)
    auth = re.search(r"(?ms)^\[auth\][ \t]*\n(.*?)(?=^\[|\Z)", text)
    require(port and 1 <= int(port[1]) <= 65535 and auth and
            re.search(r'(?m)^method\s*=\s*"token"[ \t]*$', auth[1]) and
            re.search(r'(?m)^token\s*=\s*"[^"\r\n]+"[ \t]*$', auth[1]), "FRPS 端口或令牌认证配置无效")
    require(int(port[1]) not in anytls_ports, "FRPS 与 AnyTLS 的 TCP 监听端口冲突")


def caddy_hosts(config):
    hosts, subscriptions = set(), set()

    def collect(routes, inherited=()):
        for route in routes:
            names = {host.lower().rstrip(".") for match in route.get("match", [])
                     for host in match.get("host", []) if DNS_NAME.fullmatch(host.lower())}
            hosts.update(names)
            for handler in route.get("handle", []):
                if handler["handler"] == "reverse_proxy" and any(
                    upstream.get("dial") == "127.0.0.1:13888" for upstream in handler.get("upstreams", [])
                ):
                    subscriptions.update(names or inherited)
                collect(handler.get("routes", []), names or inherited)

    servers = config["apps"]["http"]["servers"]
    for server in servers.values():
        collect(server.get("routes", []))
    require(bool(hosts), "Caddy 生效配置中缺少可识别的站点域名")
    require(bool(subscriptions), "Caddy 生效配置中缺少可识别的订阅入口")
    return subscriptions, hosts - subscriptions


def stage(artifact, destination):
    require(not destination.exists() and not destination.is_symlink(), "代理候选目录已存在")
    parent = destination.parent.resolve(strict=True)
    destination = parent / destination.name
    with open_private(artifact.with_name(artifact.name + ".sha256")) as stream:
        seal = re.fullmatch(rb"([0-9a-f]{64})  artifact\.tar\n", stream.read(256))
    require(seal is not None, "传输摘要格式无效")
    with open_private(artifact) as archive_stream:
        require(digest(archive_stream).encode("ascii") == seal[1], "传输归档摘要不匹配")
        archive_stream.seek(0)
        with tarfile.open(fileobj=archive_stream, mode="r:") as outer:
            members = {}
            for member in outer.getmembers():
                name = PurePosixPath(member.name).as_posix()
                require(name not in members, "保全归档存在重复路径")
                members[name] = member
            manifest = read_owned_json(outer, selected_member(outer, members, "preservation.json"))
            require(manifest["format"] == 1 and manifest["kind"] == "online-preservation" and
                    manifest["final_clash_metering"] is False, "保全包格式或计量边界无效")
            scopes, files = manifest["scope"], manifest["files"]
            require(scopes["frps"] in {"captured", "not-present"}, "FRPS 保全状态不明")
            with tempfile.TemporaryDirectory(prefix=".proxy-candidate-", dir=parent) as staging:
                candidate = Path(staging) / "candidate"
                candidate.mkdir(mode=0o700)
                root = candidate / "root"
                root.mkdir(mode=0o700)
                for scope, (prefix, limits) in SCOPES.items():
                    if scope == "frps" and scopes[scope] == "not-present":
                        continue
                    require(scopes[scope] == "captured", "必需代理范围未纳入保全")
                    name = scope + ".tar.gz"
                    extract_scope(outer, selected_member(outer, members, name, files[name]), root / prefix, limits)
                require((root / "etc/caddy/Caddyfile").is_file(), "归档缺少可读取的 Caddyfile")
                live_name = "caddy-live.json"
                config = read_owned_json(outer, selected_member(outer, members, live_name, files[live_name]))
                subscription_sites, sites = caddy_hosts(config)
                ports, metering, nodes, extra_hosts = check_clash(root)
                if scopes["frps"] == "captured":
                    check_frps(root, ports)
                handoff = [
                    "DNS 待核记录（当前来源为经过签封的源端配置，须在服务商控制台核对用途和代理状态）",
                    "归档摘要：" + seal[1].decode("ascii"),
                    "Clash 节点（核对 DNS-only 的 A/AAAA）",
                    *sorted(nodes),
                    "订阅额外节点（核对目的主机、SNI 和固定证书指纹，避免迁移后重复指向目标）",
                    *sorted(extra_hosts),
                    "订阅站点（保留原 URL，核对 DNS/CDN 回源及覆盖规则）",
                    *sorted(subscription_sites),
                    "其他 Caddy 站点（逐条确认用途、CNAME 和回源覆盖；仅变更已授权记录）",
                    *sorted(sites),
                    "",
                    f"订阅数：{len(ports)}；nft 基线：{'已捕获' if metering else '未捕获'}；FRPS：{scopes['frps']}",
                    "用量属于源端在线副本。切换前需结算源端尾数并隔离目标机旧 nft 计数。",
                    "从大陆客户端使用原订阅 URL 刷新并验证节点名称、组内引用、真实出口与订阅余额。",
                    "若部署 FRPS，核对所有 FRPC 的连接地址和鉴权。全程保留两端独立管理与自动回退。",
                ]
                with open(candidate / "handoff.txt", "x", encoding="utf-8", opener=private_create) as stream:
                    stream.write("\n".join(handoff) + "\n")
                require(not destination.exists() and not destination.is_symlink(), "代理候选目录已存在")
                candidate.rename(destination)


def private_create(path, flags):
    return os.open(path, flags, 0o600)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact", type=Path, default=BASE / "incoming/artifact.tar")
    parser.add_argument("--destination", type=Path, default=BASE / "proxy-candidate")
    args = parser.parse_args()
    try:
        stage(args.artifact, args.destination)
    except StageError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, tarfile.TarError,
            yaml.YAMLError, subprocess.TimeoutExpired):
        parser.exit(1, "代理保全包的文件或配置结构核验失败\n")
    print("PROXY_STAGE_VERIFIED_OFFLINE_PRIVATE_HANDOFF_READY")


if __name__ == "__main__":
    main()
