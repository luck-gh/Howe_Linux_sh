#!/usr/bin/env python3
"""仅发布分流源码、独立主机登记和现有订阅的 rules. 不重启、重载或修改计量."""
import argparse
from contextlib import contextmanager, ExitStack
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote

import yaml

from clash_pack_install import digest, verify_output


# 仓库和运行生成器分别审阅、分别提供. 其余线上实现只读核对，不整包同步.
CODE = ("ai_stack/clash_routes_menu.py", "ai_stack/clash_routes_release.py",
        "ai_stack/clash.sh", "ai_stack/main.sh", "ai_stack/lifecycle.sh", "ai_stack/migrate.sh",
        "ai_stack/clash_subscription_manage.py", "ai_stack/doc/clash_subs.py", "runtime/clash_subs.py")
PROTECTED = ("lib/urls.sh", "lib/public_ip.sh", "lib/menu.sh", "ai_stack/ai-stack-setup.sh",
             "ai_stack/clash_pack_install.py", "ai_stack/doc/clash_subs_stats.py",
             "ai_stack/doc/clash_subs_serve.py", "runtime/clash_subs_stats.py",
             "runtime/clash_subs_serve.py", "runtime/clash_host_meter.py", "runtime/clash_port_meter.py")
CONFIG = ("defaults.yaml", "subs.yaml", "template.yaml", "nodes.yaml")
HOST = "host"
MARKER = "routes-pending"


def require(valid, message):
    if not valid:
        raise ValueError(message)


def regular(path):
    require(path.resolve() == path and path.is_file(), "目标文件缺失或路径含有符号链接")
    return path


def sha(path):
    if not path.exists() and not path.is_symlink():
        return None
    return digest(regular(path))


def targets(args):
    result = {key: args.base / key.split("/")[1] if key.startswith("runtime/") else args.repository / key
              for key in CODE + PROTECTED}
    result[HOST] = args.base.with_name(args.base.name + ".ssh-ipv4.yaml")
    result.update({key: args.base / key for key in CONFIG})
    subscriptions = yaml.safe_load(regular(result["subs.yaml"]).read_bytes())["subscriptions"]
    for sub in subscriptions:
        token = sub["token"]
        require(re.fullmatch(r"[A-Za-z0-9_-]+", token), "订阅目录名无效")
        key = "output-" + hashlib.sha256(token.encode()).hexdigest()
        require(key not in result, "订阅目录重复")
        result[key] = regular(args.base / "output" / token / "clash.yaml")
    require(subscriptions, "没有已发布的订阅")
    return result


@contextmanager
def publication_lock(base):
    # 与现用计量和下载服务的快照阶段顺序一致. 不在持锁时进行 HTTPS 回读.
    lock = Path("/run/clash_subs.lock") if base == Path("/opt/ai-stack/clash") else base / ".stats.lock"
    with lock.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        directory = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            require(not (base / ".clash-publish").exists(), "请先恢复未完成的订阅发布")
            yield
        finally:
            os.close(directory)


def atomic(path, data, mode=0o600):
    """保留既有属主权限, 同步文件及目录项."""
    if data is None:
        path.unlink(missing_ok=True)
    else:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            scratch = Path(out.name)
            try:
                out.write(data)
                if path.exists():
                    meta = regular(path).stat()
                    os.fchown(out.fileno(), meta.st_uid, meta.st_gid)
                    mode = meta.st_mode & 0o777
                os.fchmod(out.fileno(), mode)
                out.flush()
                os.fsync(out.fileno())
                scratch.replace(path)
            finally:
                scratch.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def checked_run(cmd, message, timeout=40):
    result = subprocess.run(cmd, capture_output=True, timeout=timeout)
    require(result.returncode == 0, message)
    return result.stdout


def verify_address(args):
    # 与已经过 SSH 主机密钥校验的实际连接交叉核实. 不用 DNS 或出口 IP 猜入口.
    value = str(ipaddress.IPv4Address(sys.stdin.readline().strip()))
    connection = os.environ.get("SSH_CONNECTION", "").split()
    require(len(connection) == 4 and connection[2] == value, "实际 SSH 入口未匹配，NAT 须单独核验")
    script = '''source "$1/lib/urls.sh" && source "$1/lib/public_ip.sh" &&
refresh_current_ipv4 && printf '%s' "$VPS_IP"'''
    observed = checked_run(["bash", "-c", script, "discover", args.repository], "公网 IPv4 发现失败", 12)
    require(observed.decode() == value, "发现与已确认的 SSH 入口不同")
    return value


def approved_sources(args, paths):
    expected = json.loads(regular(args.baseline).read_text())
    installed = {key: sha(paths[key]) for key in CODE + PROTECTED + (HOST,)}
    require(installed == expected["installed"], "已审阅的线上脚本或主机登记发生变化")
    candidates = {key: regular(args.source / key) for key in CODE}
    require({key: digest(p) for key, p in candidates.items()} == expected["candidates"],
            "发布文件与已审阅候选不符")
    require(digest(regular(args.core)) == expected["core"], "Mihomo 校验器已变化")
    for key, path in candidates.items():
        if key.endswith(".py"):
            compile(path.read_bytes(), key, "exec")
        else:
            checked_run(["bash", "-n", path], "菜单或安装脚本语法检查失败")
    return candidates


def subscription_host(tpl):
    """按 DNS 中的完整站点核对已登记直连规则, 下载时始终使用完整主机名."""
    rules = tpl["rules"]
    hosts = []
    for host, servers in tpl["dns"]["nameserver-policy"].items():
        if servers != ["system"] or not re.fullmatch(r"[a-zA-Z0-9.-]+", host):
            continue
        domain = host.partition(".")[2]
        if f"DOMAIN,{host},DIRECT" in rules or (
                "." in domain and f"DOMAIN-SUFFIX,{domain},DIRECT" in rules):
            hosts.append(host)
    require(len(hosts) == 1, "原订阅站点不唯一")
    return hosts[0]


def set_direct_domain(path, domain):
    """只改候选模板中用户指定且与订阅站点匹配的一条规则, 保留注释和 DNS."""
    raw = path.read_bytes()
    tpl = yaml.safe_load(raw)
    host = subscription_host(tpl)
    require(host.partition(".")[2] == domain and "." in domain
            and all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", part)
                    for part in domain.split(".")), "直连主域与原订阅站点不匹配")
    old, new = f"DOMAIN,{host},DIRECT", f"DOMAIN-SUFFIX,{domain},DIRECT"
    rules = tpl["rules"]
    related = [r for r in rules if r.startswith((f"DOMAIN,{host},", f"DOMAIN-SUFFIX,{domain},"))]
    if related == [new]:
        return
    require(related == [old] and raw.count(old.encode()) == 1, "原订阅直连规则缺失、重复或有手工例外")
    rules[rules.index(old)] = new
    candidate = raw.replace(old.encode(), new.encode())
    require(yaml.safe_load(candidate) == tpl, "模板存在预期外改动")
    path.write_bytes(candidate)


def staged_files(args, paths, source, work, address):
    """在私有目录验证旧产物的来源, 再用新入口生成候选并复验幂等性."""
    stage = work / "clash"
    stage.mkdir(mode=0o700)
    for key in CONFIG:
        shutil.copyfile(regular(paths[key]), stage / key)
    host = stage.with_name("clash.ssh-ipv4.yaml")
    if paths[HOST].exists():
        shutil.copyfile(regular(paths[HOST]), host)
    outputs = {key: stage / path.relative_to(args.base) for key, path in paths.items()
               if key.startswith("output-")}
    for key, test in outputs.items():
        test.parent.mkdir(parents=True)
        shutil.copyfile(paths[key], test)
    ledger = yaml.safe_load((stage / "subs.yaml").read_bytes())
    settings = yaml.safe_load((stage / "defaults.yaml").read_bytes())["defaults"]
    for row in [settings, *ledger["subscriptions"]]:
        legacy = row.get("static_service_packs")
        require(legacy is None or legacy == ["ai", "ip"], "有未确认的旧版静态分流，请先核对")
    runner = [sys.executable, "-B", paths["runtime/clash_subs.py"], "--base", stage]
    checked_run([*runner, "pack-routes", "--apply"], "旧版分流基线复算失败")
    for key, test in outputs.items():
        require(yaml.safe_load(paths[key].read_bytes())["rules"] == yaml.safe_load(test.read_bytes())["rules"],
                "现有订阅含模板外修改，请先核对差异")
        shutil.copyfile(paths[key], test)
    if args.direct_domain is not None:
        set_direct_domain(stage / "template.yaml", args.direct_domain)
    runner[2] = source["runtime/clash_subs.py"]
    checked_run([*runner, "ssh-direct", "--observed", address, "--confirm", address], "候选主机登记或生成失败")
    snapshot = {key: digest(test) for key, test in outputs.items()}
    checked_run([*runner, "pack-routes", "--apply"], "候选重复生成失败")
    require(snapshot == {key: digest(test) for key, test in outputs.items()}, "重复发布不一致")
    counts = [verify_output(paths[k], test, args.core, args.core_dir, True) for k, test in outputs.items()]
    print(f"CHECKED={len(counts)} STATIC={sum(r[0] for r in counts)} EXTERNAL={sum(r[1] for r in counts)} "
          f"CHANGED={sum(r[2] for r in counts)} MIHOMO=OK REPEAT=OK")
    return {HOST: host, "template.yaml": stage / "template.yaml", **source, **outputs}


def backup_files(paths, candidates, root):
    backup = Path(tempfile.mkdtemp(prefix="routes-before-", dir=root))
    record = {}
    for index, (key, target) in enumerate(paths.items()):
        before = sha(target)
        after = digest(candidates[key]) if key in candidates else before
        if before is not None:
            atomic(backup / str(index), target.read_bytes())
        record[key] = {"index": index, "before": before, "after": after}
        if key.startswith("output-"):
            record[key]["rules"] = rule_digest(yaml.safe_load(candidates[key].read_bytes()))
    atomic(backup / "manifest.json", json.dumps(record, indent=2).encode())
    require(load_backup(backup, paths) == record, "备份回读失败")
    return backup, record


def load_backup(backup, paths):
    require(backup.resolve() == backup and backup.is_dir() and not backup.stat().st_mode & 0o077,
            "备份目录权限或路径不正确")
    record = json.loads(regular(backup / "manifest.json").read_text())
    require(set(record) == set(paths), "订阅清单已变化，无法恢复旧快照")
    for item in record.values():
        require(type(item["index"]) is int and sha(backup / str(item["index"])) == item["before"],
                "备份文件校验失败")
    return record


def write_batch(paths, data, root, backup):
    marker = root / MARKER
    atomic(marker, backup.name.encode())
    try:
        with ExitStack() as undo:
            for key, content in data.items():
                path = paths[key]
                old = regular(path).read_bytes() if path.exists() else None
                undo.callback(atomic, path, old)
                atomic(path, content, 0o644 if key in CODE else 0o600)
                require((regular(path).read_bytes() == content if content is not None else not path.exists()),
                        "替换后回读失败")
            undo.pop_all()
    finally:
        # 中断或撤销失败时保留标记，后续发布不得覆盖上次回退点.
        if sys.exc_info()[0] is None:
            marker.unlink()


def prepare(args):
    paths = targets(args)
    root = args.backups
    require(not (root / MARKER).exists(), "上次分流发布未完成，先按标记恢复")
    source = approved_sources(args, paths)
    address = verify_address(args)
    current = {k: sha(v) for k, v in paths.items()}
    with tempfile.TemporaryDirectory(prefix="routes-check-", dir=root) as tmp:
        candidates = staged_files(args, paths, source, Path(tmp), address)
        changed = {k: file for k, file in candidates.items() if current[k] != digest(file)}
        if args.action == "check" or not changed:
            print("PUBLISHED=0")
            return
        require(approved_sources(args, paths) == source, "候选目录变化")
        backup, record = backup_files(paths, candidates, root)
        print(f"BACKUP={backup.name} BACKUP_VERIFIED={len(record)}", flush=True)
        require(current == {k: sha(v) for k, v in paths.items()}, "发布期间源文件变化")
        data = {k: f.read_bytes() for k, f in changed.items()}
        require(all(hashlib.sha256(content).hexdigest() == record[k]["after"] for k, content in data.items()),
                "备份期间候选发生变化")
        write_batch(paths, data, root, backup)
        print(f"PUBLISHED={len(changed)} OUTPUTS={sum(k.startswith('output-') for k in changed)}")


def restore(args):
    """只撤销分流. 账本、节点及其用量信息可能已更新, 永不覆盖这些字段."""
    paths = targets(args)
    name = args.backup
    require(re.fullmatch(r"routes-before-[a-z0-9_]+", name), "无效回退点")
    root = args.backups
    backup = root / name
    record = load_backup(backup, paths)
    marker = root / MARKER
    require(not marker.exists() or regular(marker).read_text() == name, "存在其他未完成的事务")
    data = {}
    for key, item in record.items():
        if item["before"] == item["after"]:
            continue
        path = paths[key]
        current = sha(path)
        if current == item["before"]:
            continue
        old = (backup / str(item["index"])).read_bytes() if item["before"] else None
        if key.startswith("output-"):
            # 在线刷新后可能已换账单标签. 只还原旧规则, 还原前检查未发布新策略.
            doc = yaml.safe_load(path.read_bytes())
            previous = yaml.safe_load(old)["rules"]
            if doc["rules"] == previous:
                continue
            require(rule_digest(doc) == item["rules"], "已有新的分流策略，请先审阅再回退")
            doc["rules"] = previous
            old = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=4096).encode()
            require(yaml.safe_load(old) == doc, "还原候选回读失败")
        else:
            require(current == item["after"], "脚本或地址已另行修改，拒绝过期回退")
        data[key] = old
    print(f"RESTORE_CHECKED={len(record)} CHANGES={len(data)}")
    if args.action == "restore":
        write_batch(paths, data, root, backup)
        print("RESTORED=OK")


def rule_digest(doc):
    return hashlib.sha256(json.dumps(doc["rules"], ensure_ascii=True).encode()).hexdigest()


def subscription_hosts(base, caddy):
    # 迁移后 .env 主域和原订阅可能不同. 只允许原模板中的直连主机且与 Caddy 站点交叉匹配.
    tpl = yaml.safe_load(regular(base / "template.yaml").read_bytes())
    hosts = [subscription_host(tpl)]
    # 同一实例可继续提供迁移前原域名和当前管理域名. 不跟随任何 HTTP 重定向.
    env = regular(base.parent / ".env").read_text()
    fields = {}
    for line in env.splitlines():
        key, _, value = line.partition("=")
        if key in ("DOMAIN", "PREFIX_VPS"):
            fields[key] = value.strip("'\"")
    require("DOMAIN" in fields and fields["DOMAIN"], "订阅主域名设置缺失")
    current = (fields.get("PREFIX_VPS") or "vps") + "." + fields["DOMAIN"]
    if current not in hosts:
        hosts.append(current)
    config = caddy.read_text()
    for host in hosts:
        require(re.fullmatch(r"[a-zA-Z0-9.-]+", host), "订阅主机字段格式无效")
        site = re.search(r"^" + re.escape(host) + r"\s*\{(.*?)^\}", config, re.M | re.S)
        require(site and "/sub/" in site[1] and "127.0.0.1:13888" in site[1], "订阅站点与 Caddy 配置不符")
    return hosts


def get_subscription(host, row, origin):
    context = ssl.create_default_context()
    client = http.client.HTTPSConnection(host, context=context, timeout=20)
    try:
        if origin:
            # 显式源站核对仍然验证站点证书与 SNI, 不把它计作公网成功.
            with socket.create_connection(("127.0.0.1", 443), timeout=20) as sock:
                client.sock = context.wrap_socket(sock, server_hostname=host)
        path = "/sub/" + quote(row["token"], safe="") + "/" + quote(row["name"], safe="") + ".yaml"
        client.request("GET", path, headers={"Cache-Control": "no-cache", "Accept-Encoding": "identity"})
        response = client.getresponse()
        require(response.status == 200, f"HTTPS 返回 {response.status}")
        info = response.getheader("Subscription-Userinfo", "")
        require("upload=" in info and "download=" in info and "total=" in info
                and response.getheader("Profile-Update-Interval"), "订阅计量或更新头缺失")
        return response.read(8 * 1024 * 1024)
    finally:
        client.close()


def rule_target(doc, value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        address = None
    for line in doc["rules"]:
        kind, match, *rest = line.split(",")
        if kind in ("MATCH", "GEOIP", "RULE-SET", "GEOSITE"):
            break
        if address is None:
            if ((kind == "DOMAIN" and value == match)
                    or (kind == "DOMAIN-SUFFIX" and (value == match or value.endswith("." + match)))
                    or (kind == "DOMAIN-KEYWORD" and match in value)):
                return rest[0]
        elif kind in ("IP-CIDR", "IP-CIDR6") and address in ipaddress.ip_network(match, strict=False):
            return rest[0]
    return "模板"


def verify_downloads(args):
    # 先读每份原 URL, 再等待常规后台刷新重新发布. 不调用同步服务菜单.
    base = args.base
    hosts = subscription_hosts(base, args.caddy)
    if not args.all_sites:
        hosts = hosts[:1]
    print("VERIFY_VIA=" + ("ORIGIN" if args.origin else "PUBLIC"))
    paths = targets(args)
    entries = yaml.safe_load(paths["subs.yaml"].read_bytes())["subscriptions"]
    outputs = [regular(base / "output" / row["token"] / "clash.yaml") for row in entries]
    initial = [path.stat().st_mtime_ns for path in outputs]
    if args.wait_refresh:
        get_subscription(hosts[0], entries[0], args.origin)
        until = time.monotonic() + args.wait_refresh
        while any(path.stat().st_mtime_ns == start for path, start in zip(outputs, initial)):
            require(time.monotonic() < until, "等待后台刷新超时，不能把旧快照当成验证成功")
            time.sleep(1)
        print("BACKGROUND_RENDER=OK")
    saved = None
    if args.backup:
        require(re.fullmatch(r"routes-before-[a-z0-9_]+", args.backup), "无效回退点")
        saved = load_backup(args.backups / args.backup, paths)
    for i, (row, path) in enumerate(zip(entries, outputs), 1):
        for host in hosts:
            before = path.read_bytes()
            body = get_subscription(host, row, args.origin)
            require(body in (before, path.read_bytes()), f"第 {i} 份 HTTPS 响应与发布内容不同")
        doc = yaml.safe_load(body)
        if saved:
            require(rule_digest(doc) == saved["output-" + hashlib.sha256(row["token"].encode()).hexdigest()]["rules"],
                    "刷新后的规则与发布快照不同")
            state = yaml.safe_load(regular(paths[HOST]).read_bytes())
            require(doc["rules"][0] == f"IP-CIDR,{state['address']}/32,DIRECT,no-resolve", "管理规则不在首位")
        groups = {g["name"] for g in doc["proxy-groups"]}
        allowed = groups | {p["name"] for p in doc["proxies"]} | {"REJECT", "DIRECT"}
        require(all(m in allowed for g in doc["proxy-groups"] for m in g.get("proxies", [])), "节点引用无效")
        summary = []
        for sample in ("youtube.com", "api.telegram.org", "91.108.5.1", "2001:b28:f23d::1",
                       "x.com", "facebook.com", "instagram.com", "api.openai.com", "api.ipify.org",
                       "t.me", "eastmoneyfutures.com", "dfcfw.com", "todesk.com", "sunlogin.oray.com",
                       hosts[0].partition(".")[2], hosts[0]):
            route = rule_target(doc, sample)
            summary.append(route if route in ("静态IP", "高速", "VPS 节点", "DIRECT", "模板", "代理") else "其他")
        print(f"SUB={i} SITES={len(hosts)} EXACT_HTTPS=OK HEADERS=OK GROUPS={len(groups)} RULES={len(doc['rules'])} "
              f"STATIC={int('静态IP' in groups)} ROUTES={','.join(summary)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=Path("/opt/ai-stack/clash"))
    parser.add_argument("--repository", type=Path, default=Path.home() / "Howe_Linux_sh")
    parser.add_argument("--backups", type=Path, default=Path("/var/backups/howe-clash-routes"))
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("check", "publish"):
        cmd = actions.add_parser(name, help="从标准输入接收已核实的 SSH IPv4")
        cmd.add_argument("--direct-domain", help="将指定自有主域写入直连规则, 订阅和 DNS 仍用原主机")
        for option in ("source", "baseline", "core", "core-dir"):
            cmd.add_argument("--" + option, type=Path, required=True)
    for name in ("check-restore", "restore"):
        actions.add_parser(name).add_argument("backup")
    verify = actions.add_parser("verify")
    verify.add_argument("--backup")
    verify.add_argument("--all-sites", action="store_true", help="同时核对当前主域的订阅站点")
    verify.add_argument("--origin", action="store_true", help="仅经本机 Caddy 验证源站 TLS 和响应")
    verify.add_argument("--wait-refresh", type=int, default=0, metavar="SECONDS")
    verify.add_argument("--caddy", type=Path, default=Path("/etc/caddy/Caddyfile"))
    args = parser.parse_args()
    os.umask(0o077)
    args.base = args.base.resolve(strict=True)
    args.repository = args.repository.resolve(strict=True)
    if args.action == "verify":
        verify_downloads(args)
        return
    args.backups.mkdir(mode=0o700, parents=True, exist_ok=True)
    with publication_lock(args.base):
        if args.action in ("check", "publish"):
            prepare(args)
        else:
            restore(args)


if __name__ == "__main__":
    try:
        main()
    except (OSError, http.client.HTTPException, subprocess.SubprocessError, UnicodeError,
            yaml.YAMLError, SyntaxError, json.JSONDecodeError) as exc:
        sys.exit(f"分流操作未完成 ({type(exc).__name__})，请检查输入、连接和备份")
    except ValueError as exc:
        sys.exit(str(exc))
