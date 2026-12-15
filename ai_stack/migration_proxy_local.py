#!/usr/bin/env python3
"""只在私有目录生成和检查目标代理候选."""

import argparse
from datetime import date
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile

import yaml

from migration_proxy_prepare import PrepareError, private, sha256, verify
from migration_proxy_stage import StageError, caddy_hosts, check_clash, check_frps, inside


BASE = Path("/var/lib/howe-migration")
HOST_CLASH = Path("/opt/ai-stack/clash")
GENERATOR = Path(__file__).with_name("doc") / "clash_subs.py"


class LocalError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise LocalError(message)


def command(label, *argv, cwd, timeout=20):
    result = subprocess.run(argv, cwd=cwd, capture_output=True, check=False, timeout=timeout)
    require(result.returncode == 0, label + "失败；未回显候选配置或工具输出")
    return result.stdout


def generator(*arguments, base, timeout=30):
    return command("仓库 Clash 生成器", sys.executable, "-B", str(GENERATOR),
                   "--base", str(base), *arguments, cwd=base, timeout=timeout)


def read_yaml(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def rewrite_extra(base, target_exit):
    path = base / "subs.yaml"
    data = read_yaml(path)
    retired = 0
    for sub in data["subscriptions"]:
        if "extra_vps_node" in sub:
            extra = sub["extra_vps_node"]
            require("exit_ip" in extra, "额外节点缺少已验证出口，无法判定是否重复指向目标")
            if ipaddress.ip_address(extra["exit_ip"]) == target_exit:
                del sub["extra_vps_node"]
                retired += 1
    with path.open("w", encoding="utf-8") as stream:
        yaml.safe_dump(data, stream, allow_unicode=True, sort_keys=False)
    return retired


def subscription_check(base, target_exit):
    from doc.clash_subs import _is_exit_ip_show_enabled, read_defaults
    from doc.clash_subs_serve import build_userinfo, load_sub_by_token

    names = {item["server"] for item in read_yaml(base / "nodes.yaml")["nodes"]}
    defs = read_defaults(base)
    visible_ip = _is_exit_ip_show_enabled(defs, "self")
    for sub in read_yaml(base / "subs.yaml")["subscriptions"]:
        selected = load_sub_by_token(base, sub["token"])
        require(selected == sub and build_userinfo(selected), "订阅服务本地令牌或计量响应不一致")
        require(load_sub_by_token(base, sub["token"] + "-invalid") is None, "订阅服务未拒绝无效令牌")
        config = read_yaml(base / "output" / sub["token"] / "clash.yaml")
        group = [item for item in config["proxy-groups"] if item["name"] == "VPS 节点"]
        require(len(group) == 1, "订阅产物缺少唯一 VPS 节点组")
        if date.fromisoformat(str(sub["expire"])) >= date.today():
            own = [item for item in config["proxies"] if item.get("server") in names and
                   item.get("type") == "anytls" and item.get("password") == sub["password"] and
                   item.get("port") == sub["port"] and item.get("name", "").startswith("[自建]") and
                   not item["name"].startswith(("[自建] 剩余流量:", "[自建] 距离下次重置:", "[自建] 套餐到期:"))]
            require(len(own) == len(names) and all(item["name"] in group[0]["proxies"] for item in own),
                    "本机生成的节点或 VPS 节点组引用不完整")
            if visible_ip:
                require(all(item["name"].endswith(f"({target_exit})") for item in own),
                        "节点命名没有使用本机直连实测出口")


def check_singbox(root, scratch):
    config = json.loads((root / "etc/sing-box/config.json").read_text(encoding="utf-8"))
    # 语法/链接检查只访问候选证书及临时日志, 不打开生产日志.
    config["log"]["output"] = str(scratch / "sing-box.log")
    for item in config["inbounds"]:
        if item["type"] == "anytls":
            for key in ("certificate_path", "key_path"):
                parts = PurePosixPath(item["tls"][key]).parts
                path = root.joinpath(*parts[1:]).resolve(strict=True)
                require(inside(path, (root / "etc/sing-box", root / "var/lib/caddy")),
                        "sing-box TLS 路径越出隔离证书目录")
                item["tls"][key] = str(path)
    temporary = scratch / "sing-box.check.json"
    temporary.write_text(json.dumps(config), encoding="utf-8")
    command("sing-box 原生配置检查", "sing-box", "check", "-c", str(temporary), cwd=scratch)


def check_caddy(root, scratch):
    config = (root / "etc/caddy/Caddyfile").resolve(strict=True)
    require(inside(config, (root / "etc/caddy", root / "opt/ai-stack/caddy")), "Caddyfile 路径越界")
    content = config.read_text(encoding="utf-8")
    require(not re.search(r"(?m)^\s*import\s", content) and "{$" not in content,
            "候选 Caddyfile 包含尚未隔离核对的 import 或环境替换")
    effective = command("Caddyfile 适配检查", "caddy", "adapt", "--adapter", "caddyfile",
                        "--config", str(config), cwd=scratch)
    return caddy_hosts(json.loads(effective))


def listener_check(ports, frps_config, scratch):
    wanted = {port: "sing-box" for port in ports}
    wanted[13888] = "python3"
    if frps_config.is_file():
        match = re.search(r"(?m)^bindPort\s*=\s*([0-9]+)[ \t]*$", frps_config.read_text(encoding="utf-8"))
        wanted[int(match[1])] = "frps"
    raw = command("目标 TCP 监听查询", "ss", "-H", "-lntp", cwd=scratch)
    for row in raw.decode().splitlines():
        fields = row.split(maxsplit=5)
        port = int(fields[3].rsplit(":", 1)[1])
        if port in wanted:
            owners = re.findall(r'\("([^"]+)",pid=([0-9]+),', fields[5]) if len(fields) == 6 else []
            require(owners and all(name == wanted[port] for name, _ in owners),
                    "目标代理候选端口被其他进程占用")
            if port == 13888:
                service = command("目标订阅服务 PID 查询", "systemctl", "show", "clash-subs-serve.service",
                                  "--property=MainPID", "--value", cwd=scratch).decode().strip()
                require(all(pid == service for _, pid in owners), "订阅端口被独立 Python 进程占用")


def check_local(stage, recovery, output):
    private(stage, directory=True)
    private(stage / "handoff.txt")
    manifest = verify(recovery)
    source_handoff = sha256(stage / "handoff.txt")
    require(manifest["candidate_handoff_sha256"] == source_handoff, "目标恢复包与代理 staging 不匹配")
    require(not output.exists() and not output.is_symlink(), "本地代理候选目录已存在")
    parent = output.parent.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix=".proxy-local-", dir=parent) as temporary:
        scratch = Path(temporary)
        candidate = scratch / "candidate"
        candidate.mkdir(mode=0o700)
        root = candidate / "root"
        shutil.copytree(stage / "root", root, symlinks=True)
        base = root / "opt/ai-stack/clash"
        ports, _, _, _ = check_clash(root)
        require(13888 not in ports, "AnyTLS 与订阅服务端口冲突")
        frps = root / "etc/frp/frps.toml"
        if frps.is_file():
            check_frps(root, ports | {13888})
            command("FRPS 原生配置检查", "frps", "verify", "-c", str(frps), cwd=scratch)
        listener_check(ports, frps, scratch)
        check_singbox(root, scratch)
        source_subscriptions, _ = check_caddy(root, scratch)

        # 沿用正式生成器的直连探测, 未获公网地址就不发布待验收候选.
        from doc.clash_subs import _probe_self_exit_ip
        value, _ = _probe_self_exit_ip(base=base, prefer_cache=False)
        require(bool(value), "目标机无法直接测得公网出口")
        target_exit = ipaddress.ip_address(value)
        require(target_exit.is_global, "目标实测出口不是公网地址")
        retired = rewrite_extra(base, target_exit)
        # 入口只取目标机的独立登记, 不继承归档里源机的信息.
        from doc.clash_subs import ssh_path, read_ssh_address
        read_ssh_address(HOST_CLASH, str(target_exit))
        local_input = Path(ssh_path(base))
        with local_input.open("xb") as stream:
            stream.write(Path(ssh_path(HOST_CLASH)).read_bytes())
        generator("render", "--all", "--refresh-quality", "--observed", str(target_exit),
                  base=base, timeout=300)
        input_digest = sha256(local_input)
        local_input.unlink()
        subscription_check(base, target_exit)
        rule_file = scratch / "clash-subs.nft"
        rule_file.write_bytes(generator("nft-config", base=base))
        command("隔离 nft 配置检查", "unshare", "--net", "--", "nft", "--check",
                "--file", str(rule_file), cwd=scratch)
        shutil.copyfile(rule_file, candidate / "clash-subs.nft")
        shutil.copyfile(stage / "handoff.txt", candidate / "handoff.txt")
        with (candidate / "local-check.json").open("x", encoding="utf-8") as stream:
            json.dump({
                "format": 1, "candidate_handoff_sha256": source_handoff,
                "target_recovery_sha256": sha256(recovery / "manifest.json"),
                "ssh_input_sha256": input_digest,
                "target_exit": str(target_exit), "retired_self_references": retired,
                "subscription_sites": len(source_subscriptions), "final_clash_metering": False,
            }, stream, ensure_ascii=False, indent=2)
        for path in candidate.iterdir():
            if path.is_file():
                path.chmod(0o600)
        candidate.rename(parent / output.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path, default=BASE / "proxy-candidate")
    parser.add_argument("--recovery", type=Path, default=BASE / "proxy-recovery")
    parser.add_argument("--output", type=Path, default=BASE / "proxy-local")
    args = parser.parse_args()
    try:
        check_local(args.stage, args.recovery, args.output)
    except (LocalError, StageError, PrepareError) as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, yaml.YAMLError, subprocess.TimeoutExpired, SystemExit):
        parser.exit(1, "目标代理候选未通过本机校验，生产配置未写入\n")
    print("PROXY_LOCAL_CHECK_OK_AWAITING_FINAL_METERING_AND_EXTERNAL_ACCEPTANCE")


if __name__ == "__main__":
    main()
