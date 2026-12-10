#!/usr/bin/env python3
"""在源 nft 专表缺失时保全已持久化订阅用量，并隔离准备目标零起始的原始计数."""

import argparse
import base64
import binascii
from contextlib import contextmanager
from datetime import date
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

import yaml

LIVE = Path("/opt/ai-stack/clash")
LOCK = Path("/run/clash_subs.lock")
LIMIT = 1024 * 1024
COUNTER = re.compile(r"c-(?:in|out)-[1-9][0-9]{0,4}")


class MeterError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise MeterError(message)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def machine():
    return digest(Path("/etc/machine-id").read_bytes())


def command(*args):
    result = subprocess.run(args, capture_output=True, timeout=10)
    require(result.returncode == 0, f"{args[0]} 只读查询失败")
    return result.stdout


def private_bytes(path, limit, *, private=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        mask = 0o077 if private else 0o022
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                and not info.st_mode & mask and info.st_size <= limit, "账本不是 root 受管普通文件")
        data = stream.read(limit + 1)
        require(len(data) <= limit, "账本超出读取上限")
        return data


@contextmanager
def stats_lock(allow_missing=False):
    try:
        fd = os.open(LOCK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        require(allow_missing, "缺少既有统计锁，无法核验目标零起始")
        yield False
        require(not LOCK.exists() and not LOCK.is_symlink(), "快照期间新建了统计锁")
        return
    with os.fdopen(fd, "rb") as lock:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077,
                "现有统计锁不归 root 独占")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield True


def unit(name):
    result = command("systemctl", "show", name, "-p", "LoadState", "-p", "ActiveState", "-p", "UnitFileState")
    values = dict(line.split("=", 1) for line in result.decode().splitlines())
    require(values["LoadState"] in {"loaded", "not-found"}
            and values["ActiveState"] in {"active", "inactive", "failed"}, "systemd 单元处于无法核对的状态")
    return {"active_state": values["ActiveState"], "unit_file_state": values.get("UnitFileState", "")}


def assert_no_shared(base):
    path = base / "shared-meter.json"
    require(not path.exists() and not path.is_symlink(), "已配置共享计量，需要正式共享账本交接")
    for name in ("clash-shared.timer", "clash-shared.service"):
        state = unit(name)
        require(state["active_state"] == "inactive"
                and state["unit_file_state"] in {"", "disabled", "static"}, "仍有共享计量任务或启用配置")


def has_table():
    tables = json.loads(command("nft", "-j", "list", "tables"))["nftables"]
    return any(row.get("table", {}).get("family") == "inet" and row["table"].get("name") == "clash_subs"
               for row in tables)


def records(raw):
    document = yaml.safe_load(raw)
    rows = document["subscriptions"]
    require(isinstance(rows, list) and bool(rows), "订阅数据库为空或结构未知")
    seen, ports = set(), set()
    for row in rows:
        token, port = row["token"], row["port"]
        require(re.fullmatch(r"[0-9a-f]{32}", token) and token not in seen
                and type(port) is int and 1 <= port <= 65535 and port not in ports, "订阅身份或端口重复/无效")
        require(type(row.get("disabled")) is bool and "shared_quota" not in row,
                "订阅停用状态不可信或存在共享账本")
        usage = row["usage"]
        period, total = usage["period_bytes"], usage["total_bytes"]
        require(type(period) is int and type(total) is int and 0 <= period <= total, "持久用量无效")
        date.fromisoformat(str(usage["period_started"]))
        seen.add(token)
        ports.add(port)
    return document, {row["token"]: row for row in rows}


def historical_counters(raw):
    if raw is None:
        return {}
    values = yaml.safe_load(raw)["counters"]
    require(isinstance(values, dict) and all(COUNTER.fullmatch(name) and type(value) is int and value >= 0
                                            for name, value in values.items()), "旧 nft 计数旁账格式不可信")
    return values


def read_ledger(base):
    raw = private_bytes(base / "subs.yaml", LIMIT)
    document, subscriptions = records(raw)
    old_path = base / ".nft_state.yaml"
    if "port_meter" in document:
        samples = document["port_meter"]["baselines"]
        old = yaml.safe_dump({"counters": {name: row["bytes"] for name, row in samples.items()}}).encode()
    else:
        old = private_bytes(old_path, LIMIT) if old_path.exists() or old_path.is_symlink() else None
    previous = historical_counters(old)
    check = {
        "account_count": len(subscriptions),
        "enabled_count": sum(not row["disabled"] for row in subscriptions.values()),
        "persisted_total_bytes": sum(row["usage"]["total_bytes"] for row in subscriptions.values()),
        "persisted_period_bytes": sum(row["usage"]["period_bytes"] for row in subscriptions.values()),
        "historical_raw_counter_count": len(previous),
        "historical_raw_counter_sum": sum(previous.values()),
    }
    return raw, old, check


def source_snapshot(export):
    with stats_lock(allow_missing=True) as locked:
        identity = machine()
        assert_no_shared(LIVE)
        present = has_table()
        if export:
            require(not present, "源 nft 表存在；必须先走正常最终结算，禁止使用缺表保全入口")
        raw, old, check = read_ledger(LIVE)
        ordinary = unit("clash-subs-stats.timer")
        reader = unit("clash-subs-serve.service")
        assert_no_shared(LIVE)
        require(has_table() == present and private_bytes(LIVE / "subs.yaml", LIMIT) == raw
                and unit("clash-subs-stats.timer") == ordinary and unit("clash-subs-serve.service") == reader
                and machine() == identity,
                "源 nft 或订阅在快照期间变化")
        _, repeated, _ = read_ledger(LIVE)
        require(repeated == old, "源旧计数旁账在快照期间变化")
        record = {
            "format": 1,
            "kind": "source-meter-read-only",
            "source_machine": identity,
            "captured_at_epoch": int(time.time()),
            "nft_table": "present" if present else "absent",
            "shared_meter": "absent",
            "stats_lock": "held" if locked else "absent_double_read",
            "stats_timer": ordinary,
            "subscription_server": reader,
            "source_tail_bytes": None,
            "final_clash_metering": False,
            **check,
        }
        if export:
            record["subs_sha256"] = digest(raw)
            record["subs_b64"] = base64.b64encode(raw).decode()
            record["historical_nft_state_b64"] = base64.b64encode(old).decode() if old is not None else None
    print(json.dumps(record, sort_keys=True))


def settings(row):
    return {key: value for key, value in row.items() if key not in {"usage", "disabled", "extra_vps_node"}}


def merge(candidate, source, target_exit):
    before, target_rows = records(candidate)
    _, source_rows = records(source)
    require(target_rows.keys() == source_rows.keys(), "备选订阅身份已变化，须重跑隔离预备")
    for token, target in target_rows.items():
        fresh = source_rows[token]
        require(settings(fresh) == settings(target), "源订阅配置已变化，不能仅替换计量")
        expected_extra = fresh.get("extra_vps_node")
        if expected_extra is not None and ipaddress.ip_address(expected_extra["exit_ip"]) == target_exit:
            expected_extra = None
        require(expected_extra == target.get("extra_vps_node"), "备选辅助节点与已核对的大妈出口不匹配")
        previous, latest = target["usage"], fresh["usage"]
        old_period = date.fromisoformat(str(previous["period_started"]))
        new_period = date.fromisoformat(str(latest["period_started"]))
        require(latest["total_bytes"] >= previous["total_bytes"] and new_period >= old_period
                and (new_period > old_period or latest["period_bytes"] >= previous["period_bytes"]),
                "新鲜源账本相对已观察账本倒退")
        target["usage"] = latest
        target["disabled"] = fresh["disabled"]
    before.pop("port_meter", None)  # 目标使用已验证的零起始计数, 不能携入源内核代际.
    return before, target_rows


def target_stage(package, proxy_local, expected_source, not_before, output):
    from doc.clash_subs import cmd_nft_config
    incoming = json.loads(private_bytes(package, 4 * LIMIT, private=True))
    captured = incoming["captured_at_epoch"]
    require(re.fullmatch(r"[0-9a-f]{64}", expected_source) and expected_source != machine()
            and incoming["source_machine"] == expected_source and incoming["format"] == 1
            and incoming["kind"] == "source-meter-read-only"
            and incoming["stats_lock"] in {"held", "absent_double_read"}
            and type(captured) is int and not_before <= captured <= int(time.time())
            and incoming["nft_table"] == incoming["shared_meter"] == "absent"
            and incoming["source_tail_bytes"] is None and incoming["final_clash_metering"] is False,
            "导出身份、捕获时间或缺表证据不满足本次暂行准备")
    raw = base64.b64decode(incoming["subs_b64"], validate=True)
    require(len(raw) <= LIMIT and digest(raw) == incoming["subs_sha256"], "源订阅账本摘要不一致")
    old_b64 = incoming["historical_nft_state_b64"]
    old = base64.b64decode(old_b64, validate=True) if old_b64 is not None else None
    require(old is None or len(old) <= LIMIT, "旧计数旁账超限")
    old_counters = historical_counters(old)
    local = json.loads(private_bytes(proxy_local / "local-check.json", LIMIT, private=True))
    require(local["format"] == 1 and local["final_clash_metering"] is False, "需要已检查的隔离候选")
    base = proxy_local / "root/opt/ai-stack/clash"
    target = ipaddress.ip_address(local["target_exit"])
    require(target.is_global, "隔离候选缺少可核验的大妈出口")
    document, rows = merge(private_bytes(base / "subs.yaml", LIMIT), raw, target)
    attributed = [row["usage"] for row in rows.values()]
    require(len(rows) == incoming["account_count"]
            and sum(row["total_bytes"] for row in attributed) == incoming["persisted_total_bytes"]
            and sum(row["period_bytes"] for row in attributed) == incoming["persisted_period_bytes"]
            and len(old_counters) == incoming["historical_raw_counter_count"]
            and sum(old_counters.values()) == incoming["historical_raw_counter_sum"],
            "汇总证据与源账本或旧原始计数不一致")
    info = output.parent.stat()
    require(output.parent.is_absolute() and output.parent.resolve() == output.parent
            and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o700
            and not output.exists() and not output.is_symlink(), "输出必须是新建的规范 root 私有目录")
    values = {f"c-{direction}-{item['port']}": 0 for item in rows.values() for direction in ("in", "out")}
    disabled = sorted(row["port"] for row in rows.values() if row["disabled"])
    with tempfile.TemporaryDirectory(prefix=".proxy-meter-", dir=output.parent) as temporary:
        stage = Path(temporary) / "seed"
        stage.mkdir(mode=0o700)
        subs = yaml.safe_dump(document, allow_unicode=True, sort_keys=False).encode()
        state = yaml.safe_dump({"counters": values, "last_at": None}, sort_keys=True).encode()
        (stage / "subs.yaml").write_bytes(subs)
        (stage / ".nft_state.yaml").write_bytes(state)
        from types import SimpleNamespace
        from contextlib import redirect_stdout
        with (stage / "clash-subs.nft").open("x") as stream, redirect_stdout(stream):
            require(cmd_nft_config(SimpleNamespace(base=str(stage))) == 0, "生成目标计量规则失败")
        receipt = {key: incoming[key] for key in (
            "source_machine", "captured_at_epoch", "persisted_total_bytes", "persisted_period_bytes",
            "historical_raw_counter_count", "historical_raw_counter_sum", "source_tail_bytes", "final_clash_metering")}
        receipt.update(format=1, kind="target-meter-provisional-zero", target_machine=machine(),
                       source_subs_sha256=digest(raw), subs_sha256=digest(subs), nft_state_sha256=digest(state),
                       counter_names=sorted(values), disabled_ports=disabled, account_count=len(rows))
        (stage / "meter.json").write_text(json.dumps(receipt, sort_keys=True) + "\n")
        os.rename(stage, output)
    print("PROXY_METER_PROVISIONAL_STAGE_READY_NO_SOURCE_TAIL")


def ports_from_set(value):
    if type(value) is int:
        require(1 <= value <= 65535, "nft 停用端口异常")
        return {value}
    require(isinstance(value, dict), "不支持的 nft 停用端口元素")
    if set(value) == {"elem"} and set(value["elem"]) == {"val"}:
        return ports_from_set(value["elem"]["val"])
    if set(value) == {"range"}:
        start, end = value["range"]
        require(type(start) is int and type(end) is int and 1 <= start <= end <= 65535, "nft 停用端口区间异常")
        return set(range(start, end + 1))
    raise MeterError("不支持的 nft 停用端口元素")


def check_table(items, names, disabled, *, output_guard=False):
    tables = [row["table"] for row in items if "table" in row]
    require(len(tables) == 1 and tables[0]["family"] == "inet" and tables[0]["name"] == "clash_subs",
            "目标 nft 专表标识不符")
    counters = [row["counter"] for row in items if "counter" in row]
    require(len(counters) == len(names) and {row["name"] for row in counters} == set(names)
            and all(type(row["bytes"]) is int and type(row["packets"]) is int
                    and row["bytes"] == row["packets"] == 0 for row in counters), "目标原始 nft 计数器不是全部新鲜的零")
    sets = [row["set"] for row in items if row.get("set", {}).get("name") == "disabled_ports"]
    require(len(sets) == 1 and sets[0].get("type") == "inet_service", "目标停用端口集合不可确认")
    actual = set.union(set(), *(ports_from_set(row) for row in sets[0].get("elem", [])))
    require(actual == set(disabled), "目标停用端口与保全账本不一致")
    rules = [row["rule"] for row in items if "rule" in row]
    def counted_rule(chain, field, port, name):
        return {"chain": chain, "expr": [
            {"match": {"op": "==", "left": {"payload": {"protocol": "tcp", "field": field}}, "right": port}},
            {"counter": name},
        ]}
    projected = [{"chain": row["chain"], "expr": row["expr"]} for row in rules]
    expected = []
    for direction, chain, field in (("in", "input", "dport"), ("out", "output", "sport")):
        if chain == "input" or output_guard:
            guard = next((r for r in projected if r["chain"] == chain), {})
            expr = guard.get("expr", [])
            require(len(expr) == 3, f"缺少先执行的 {chain} 停用端口规则")
            condition = expr[0].get("match", {})
            counter = expr[1].get("counter", {})
            require(condition.get("op") in {"==", "in"} and condition.get("right") == "@disabled_ports"
                    and condition.get("left") == {"payload": {"protocol": "tcp", "field": field}}
                    and isinstance(counter, dict) and all(type(counter.get(k)) is int and counter[k] >= 0
                                                          for k in ("packets", "bytes"))
                    and expr[2] == {"drop": None}, f"缺少核准的 {chain} 停用端口 drop")
            expected.append(guard)
        selected = sorted((int(name.rpartition("-")[2]), name) for name in names if name.startswith(f"c-{direction}-"))
        expected.extend(counted_rule(chain, field, port, name) for port, name in selected)
    require(projected == expected, "目标 nft 实际端口计数或停用 drop 规则与生成配置不同")
    chains = {row["chain"]["name"]: row["chain"] for row in items if "chain" in row}
    require(set(chains) == {"input", "output"}
            and all(chain["hook"] == name and chain["type"] == "filter" and chain["prio"] == 0 and chain["policy"] == "accept"
                    for name, chain in chains.items()), "目标 nft 计量链未挂到预期内核 hook")


def target_check(stage):
    receipt = json.loads(private_bytes(stage / "meter.json", 16384, private=True))
    require(receipt["format"] == 1 and receipt["kind"] in
            {"target-meter-provisional-zero", "target-meter-recovered-zero"}
            and receipt["target_machine"] == machine() and receipt["final_clash_metering"] is False,
            "临时计量回执不属于本机或格式未知")
    with stats_lock():
        assert_no_shared(LIVE)
        for name in ("clash-subs-stats.timer", "clash-subs-stats.service"):
            require(unit(name)["active_state"] == "inactive", "目标计量任务已经运行，无法验收初始零计数")
        for name, field in (("subs.yaml", "subs_sha256"), (".nft_state.yaml", "nft_state_sha256")):
            require(digest(private_bytes(LIVE / name, LIMIT)) == receipt[field], "目标账本或起始旁账未匹配候选")
        snap = json.loads(command("nft", "-j", "list", "table", "inet", "clash_subs"))
        rules_path = stage / ("meter.nft" if (stage / "meter.nft").exists() else "clash-subs.nft")
        rules = private_bytes(rules_path, LIMIT, private=True)
        check_table(snap["nftables"], receipt["counter_names"], receipt["disabled_ports"],
                    output_guard=b"tcp sport @disabled_ports counter drop" in rules)
    if receipt["kind"] == "target-meter-recovered-zero":
        print("PROXY_METER_INITIAL_ZERO_VERIFIED_RETAINED_LEDGER")
    else:
        print("PROXY_METER_INITIAL_ZERO_VERIFIED_SOURCE_TAIL_UNKNOWN")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("source-status")
    sub.add_parser("source-export")
    stage = sub.add_parser("target-stage")
    stage.add_argument("package", type=Path)
    stage.add_argument("proxy_local", type=Path)
    stage.add_argument("source_sha256")
    stage.add_argument("not_before_epoch", type=int)
    stage.add_argument("output", type=Path)
    check = sub.add_parser("target-check")
    check.add_argument("stage", type=Path)
    args = parser.parse_args()
    try:
        require(os.geteuid() == 0, "计量交接要求 root")
        if args.action.startswith("source-"):
            source_snapshot(args.action == "source-export")
        elif args.action == "target-stage":
            target_stage(args.package, args.proxy_local, args.source_sha256, args.not_before_epoch, args.output)
        else:
            target_check(args.stage)
    except MeterError as exc:
        parser.exit(1, f"临时计量核对失败：{exc}\n")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError, yaml.YAMLError, binascii.Error):
        parser.exit(1, "临时计量未通过：检查现有统计锁、服务、签封账本和 nft JSON\n")


if __name__ == "__main__":
    main()
