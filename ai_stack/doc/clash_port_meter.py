"""从同一个 nft 快照结算普通订阅, 原子保存差分和基线, 再核对停用端口."""

from contextlib import contextmanager, ExitStack
from datetime import datetime, time as wall_time
import json
import os
from pathlib import Path
import subprocess
import time

import yaml

if __package__:
    from . import clash_subs as subs
else:
    import clash_subs as subs


@contextmanager
def ledger_lock(base, *, coordinate_nft=False):
    import fcntl
    with ExitStack() as resources:
        if coordinate_nft and Path(base) == Path("/opt/ai-stack/clash"):
            # 拓扑维护跨两次读表和一次内核提交持有此锁. 所有管理写入保持相同锁序.
            outer = os.open("/run/clash_subs.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            resources.callback(os.close, outer)
            fcntl.flock(outer, fcntl.LOCK_EX)
        directory = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        resources.callback(os.close, directory)
        fcntl.flock(directory, fcntl.LOCK_EX)
        yield


def nft_json(*arguments):
    output = subprocess.run(["nft", "-a", "-j", *arguments], capture_output=True, check=True, timeout=10)
    return json.loads(output.stdout)


def disabled_ports(data):
    sets = [r["set"] for r in data["nftables"] if r.get("set", {}).get("name") == "disabled_ports"]
    if len(sets) != 1 or sets[0]["type"] != "inet_service":
        raise ValueError("无法确认 disabled_ports 集合")
    result = set()
    for item in sets[0].get("elem", []):
        if isinstance(item, dict) and "elem" in item:
            item = item["elem"]["val"]
        if type(item) is int and 1 <= item <= 65535:
            result.add(item)
        elif isinstance(item, dict) and "range" in item:
            lo, hi = item["range"]
            if not (type(lo) is int and type(hi) is int and 1 <= lo <= hi <= 65535):
                raise ValueError("disabled_ports 范围无效")
            result.update(range(lo, hi + 1))
        else:
            raise ValueError("无法识别 disabled_ports 元素")
    return result


def has_guard(data, chain, field):
    entries = data["nftables"]
    definition = next((r["chain"] for r in entries if r.get("chain", {}).get("name") == chain), {})
    if definition.get("hook") != chain or definition.get("type") != "filter":
        raise ValueError(f"无法确认 {chain} 过滤链")
    first = next((r["rule"]["expr"] for r in entries if r.get("rule", {}).get("chain") == chain), [])
    if len(first) != 3:
        return False
    match = first[0].get("match", {})
    return (match.get("left") == {"payload": {"protocol": "tcp", "field": field}}
            and match.get("op") in ("==", "in") and match.get("right") == "@disabled_ports"
            and "counter" in first[1] and first[2] == {"drop": None})


def sync(data, desired, has_ports):
    current = disabled_ports(data)
    commands = []
    changed_chains = []
    for chain, field in (("input", "dport"), ("output", "sport")):
        if has_ports and not has_guard(data, chain, field):
            commands.append(f"insert rule inet clash_subs {chain} tcp {field} @disabled_ports counter drop")
            changed_chains.append((chain, field))
    for operation, ports in (("delete", current - desired), ("add", desired - current)):
        if ports:
            elements = ", ".join(str(port) for port in sorted(ports))
            commands.append(f"{operation} element inet clash_subs disabled_ports {{ {elements} }}")
    if commands:
        subprocess.run(["nft", "-f", "-"], input="\n".join(commands) + "\n", text=True,
                       capture_output=True, check=True, timeout=10)
    for chain, field in changed_chains:
        if not has_guard(nft_json("list", "chain", "inet", "clash_subs", chain), chain, field):
            raise ValueError(f"{chain} drop 规则回读不符")
    if disabled_ports(nft_json("list", "set", "inet", "clash_subs", "disabled_ports")) != desired:
        raise ValueError("disabled_ports 回读不符")


def read_document(base):
    path = Path(base, "subs.yaml")
    if path.is_symlink() or not path.is_file():
        raise ValueError("缺少受管订阅账本")
    try:
        document = subs.load_yaml(path)
    except yaml.YAMLError as exc:
        raise ValueError("订阅账本 YAML 无法解析") from exc
    if not isinstance(document, dict) or not isinstance(document.get("subscriptions"), list):
        raise ValueError("订阅账本缺少 subscriptions 列表")
    rows = document["subscriptions"]
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError("订阅账本包含无效订阅")
    # 已登记的旧订阅可以省略套餐参数. 使用原生成器的配置默认值, 保留已有账本.
    required = {"port", "reset_day", "traffic_gb", "usage"}
    if any(not required.issubset(row) for row in rows):
        try:
            defaults = subs.read_defaults(base)
            for index, row in enumerate(rows):
                if not required.issubset(row):
                    missing_usage = "usage" not in row
                    subs._normalize_sub(row, defaults, rows[:index])
                    if missing_usage:
                        row["usage"]["needs_calibration"] = True
        except (SystemExit, yaml.YAMLError, KeyError, TypeError) as exc:
            raise ValueError("旧订阅或套餐默认配置无法解析") from exc
    if "port_meter" not in document:
        old = Path(base, ".nft_state.yaml")
        if old.is_symlink():
            raise ValueError("旧计量基线不能是符号链接")
        try:
            legacy = subs.load_yaml(old) if old.exists() else {"counters": {}}
        except yaml.YAMLError as exc:
            raise ValueError("旧计量基线 YAML 无法解析") from exc
        if not isinstance(legacy, dict) or not isinstance(legacy.get("counters"), dict):
            raise ValueError("旧计量基线缺少 counters 映射")
        # 老版本只保存原始读数, 缺少代际证据. 首次采样保留能证明的最小增量.
        baselines = {key: {"bytes": value, "at": legacy.get("last_at")}
                     for key, value in legacy["counters"].items()}
        document["port_meter"] = {"baselines": baselines}
    if not isinstance(document["port_meter"], dict) or not isinstance(document["port_meter"].get("baselines"), dict):
        raise ValueError("订阅计量基线格式错误")
    return document


def account(document, data, now, boot_id, *, selected=None, reset=False):
    """计算候选账本. 已知跨期总量独立保存, 无法确定归属的部分留待校准."""
    items = data["nftables"]
    table = next((r["table"] for r in items if r.get("table", {}).get("name") == "clash_subs"), {})
    if type(table.get("handle")) is not int:
        raise ValueError("缺少 nft 表代际 handle")
    generation = [boot_id, table["handle"]]
    counters = {r["counter"]["name"]: r["counter"] for r in items if "counter" in r}
    meter = document["port_meter"]
    baselines = meter["baselines"]
    bookings = 0
    missing = []
    seen = set()
    for row in document["subscriptions"]:
        if selected is not None and row["name"] not in selected:
            continue
        if "shared_quota" in row:
            if selected is not None:
                raise ValueError("共享计量订阅须通过共享账本处理")
            continue
        port = int(row["port"])
        if not 1 <= port <= 65535 or port in seen:
            raise ValueError("订阅端口无效或重复")
        seen.add(port)
        usage = row["usage"]
        subs.remember_manual_state(row)
        start = subs.expected_period_start(now.date(), row["reset_day"]).isoformat()
        crossed = usage["period_started"] != start
        if crossed:
            usage.update(period_started=start, period_bytes=0)
        for direction in ("in", "out"):
            name = f"c-{direction}-{port}"
            if name not in counters:
                missing.append(name)
                usage["needs_calibration"] = True
                continue
            sample = counters[name]
            raw = sample["bytes"]
            if type(raw) is not int or raw < 0 or type(sample.get("handle")) is not int:
                raise ValueError(f"{name} 采样字节或 handle 无效")
            previous = baselines.get(name)
            identity = [*generation, sample["handle"]]
            if previous is not None and "owner" in previous and previous["owner"] != row["token"]:
                previous = None
            if previous is None:
                if reset:
                    raise ValueError(f"{name} 缺少有效的 nft 计量基线")
                delta = 0
                usage["needs_calibration"] = True
            else:
                old = previous["bytes"]
                if type(old) is not int or old < 0:
                    raise ValueError(f"{name} 基线字节无效")
                new_generation = "generation" in previous and previous["generation"] != identity
                if new_generation or raw < old:
                    delta = raw
                    usage["needs_calibration"] = True
                else:
                    delta = raw - old
                    if "generation" not in previous:
                        usage["needs_calibration"] = True
            bookings += delta
            usage["total_bytes"] += delta
            if delta:
                sample_at = previous.get("at")
                since = datetime.fromisoformat(sample_at.replace("Z", "+00:00")) if sample_at else None
                ambiguous = (since.astimezone().date().isoformat() < start if since else crossed)
                if ambiguous and now.date().isoformat() == start and now.time() == wall_time.min:
                    # 边界上的读数全属刚结束的账期.
                    pass
                elif ambiguous:
                    usage["unallocated_bytes"] = usage.get("unallocated_bytes", 0) + delta
                    usage["needs_calibration"] = True
                else:
                    usage["period_bytes"] += delta
                usage["last_at"] = now.isoformat()
            baselines[name] = {"bytes": raw, "generation": identity, "at": now.isoformat(), "owner": row["token"]}
        if reset:
            usage["period_bytes"] = 0
        subs.apply_disabled_state(row, now.date())
    if reset and missing:
        raise ValueError("计数缺失, 复位已取消: " + ", ".join(missing))
    if selected is None:
        active = {f"c-{d}-{p}" for p in seen for d in ("in", "out")}
        meter["baselines"] = {k: v for k, v in baselines.items() if k in active}
    return bookings, missing


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def save(base, document):
    subs.dump_ledger(Path(base, "subs.yaml"), document)


def settle(base, now):
    now = now.astimezone()
    with ledger_lock(base):
        start = time.monotonic()
        document = read_document(base)
        meter = document["port_meter"]
        try:
            data = nft_json("list", "table", "inet", "clash_subs")
            booked, missing = account(document, data, now, boot_id())
        except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
            # 只记录失败状态; 未完成的候选账本不能提交.
            original = read_document(base)
            original["port_meter"]["enforcement"] = "pending"
            save(base, original)
            raise RuntimeError(f"计量失败, 限额未生效: {exc}") from exc
        rows = [row for row in document["subscriptions"] if "shared_quota" not in row]
        desired = {int(row["port"]) for row in rows if row["disabled"]}
        meter.update(desired_ports=sorted(desired), enforcement="pending")
        counted = time.monotonic()
        save(base, document)
        committed = time.monotonic()
        try:
            sync(data, desired, bool(rows))
        except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"限额未生效: {exc}") from exc
        meter["enforcement"] = "applied"
        if not missing:
            meter["last_success"] = now.isoformat()
        save(base, document)
        if missing:
            raise ValueError("计数缺失, 已保留可核实部分: " + ", ".join(missing))
        return {"enforcement": "applied", "subscriptions": len(rows), "booked_bytes": booked,
                "needs_calibration": [r["port"] for r in rows if r["usage"].get("needs_calibration")],
                "account_ms": round(1000 * (counted - start), 2),
                "commit_ms": round(1000 * (committed - counted), 2),
                "sync_ms": round(1000 * (time.monotonic() - committed), 2)}
