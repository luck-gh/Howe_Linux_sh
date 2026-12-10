#!/usr/bin/env python3
"""独立记录 eth0 整机流量, 以同一时刻的服务商面板用量校准."""

import argparse
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import tempfile
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


LEDGER = "host-usage.json"
INTERFACE = Path("/sys/class/net/eth0")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
BOOT_STAT = Path("/proc/stat")
UNITS = {"GB": 10**9, "GiB": 2**30, "TB": 10**12, "TiB": 2**40}


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("时间必须包含时区偏移")
    return value.astimezone(timezone.utc)


def _timestamp(value: str) -> datetime:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return _utc(datetime.fromisoformat(value))


def _count(value: int) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("字节计数必须为非负整数")
    return value


def _read_sample(now: datetime) -> dict:
    """读取同一网卡的 RX/TX 及用于识别重启和网卡变化的标识."""
    device = INTERFACE.resolve(strict=True)
    index = int((device / "ifindex").read_text(encoding="ascii"))
    address = (device / "address").read_text(encoding="ascii").strip()
    rx = _count(int((device / "statistics/rx_bytes").read_text(encoding="ascii")))
    tx = _count(int((device / "statistics/tx_bytes").read_text(encoding="ascii")))
    if (index <= 0 or not address or index != int((device / "ifindex").read_text(encoding="ascii"))
            or device != INTERFACE.resolve(strict=True)
            or address != (device / "address").read_text(encoding="ascii").strip()):
        raise ValueError("读取 eth0 计数期间网卡标识无效或发生变化")
    boot_id = str(UUID(BOOT_ID.read_text(encoding="ascii").strip()))
    with BOOT_STAT.open(encoding="ascii") as stream:
        for line in stream:
            if line.startswith("btime "):
                boot_at = datetime.fromtimestamp(int(line.split()[1]), timezone.utc)
                break
        else:
            raise ValueError("/proc/stat 缺少 btime")
    return {"sampled_at": now.isoformat(), "boot_id": boot_id, "boot_at": boot_at.isoformat(),
            "interface": "eth0", "ifindex": index, "identity": f"{device}:{address}",
            "rx_bytes": rx, "tx_bytes": tx}


@contextmanager
def _writer(base: Path):
    """序列化定时采集、计划补采和面板校准三种写入."""
    import fcntl

    fd = os.open(base / ".host-usage.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _sync_directory(base: Path) -> None:
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(base: Path, record: dict) -> None:
    fd, name = tempfile.mkstemp(dir=base, prefix=".host-usage-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(record, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, base / LEDGER)
        _sync_directory(base)
    finally:
        Path(name).unlink(missing_ok=True)


def _account(reason: str | None, panel: dict | None = None) -> dict:
    return {"panel": panel, "known_rx_bytes": 0, "known_tx_bytes": 0, "calibration_required": reason}


def _read(base: Path) -> dict:
    try:
        with (base / LEDGER).open(encoding="utf-8") as stream:
            record = json.load(stream)
        if record["version"] != 1:
            raise ValueError("账本版本无效")
        return record
    except FileNotFoundError:
        return {"version": 1, "sample": None, "period": None, "previous_period": None, "plan": None,
                "account": _account("panel_baseline_missing"), "unallocated_rx_bytes": 0,
                "unallocated_tx_bytes": 0}
    except (TypeError, KeyError, ValueError) as exc:
        raise ValueError(f"无法读取整机账本 {base / LEDGER}: {exc}") from exc


def _delta(previous: dict, sample: dict) -> tuple[int, int, str | None]:
    if previous["boot_id"] != sample["boot_id"]:
        return sample["rx_bytes"], sample["tx_bytes"], "host_rebooted"
    if (previous["ifindex"], previous["identity"]) != (sample["ifindex"], sample["identity"]):
        # eth0 可能被重命名自一个原已存在的接口, 旧累计不能归入当前采样间隔.
        return 0, 0, "interface_changed"
    rx = sample["rx_bytes"] - previous["rx_bytes"]
    tx = sample["tx_bytes"] - previous["tx_bytes"]
    if rx < 0 or tx < 0:
        # 回退的一侧只能计入复位后的已知字节; 另一侧的差值仍是下界.
        return (sample["rx_bytes"] if rx < 0 else rx,
                sample["tx_bytes"] if tx < 0 else tx, "counter_reset")
    return rx, tx, None


def _credit(account: dict, rx: int, tx: int, gap: str | None) -> None:
    account["known_rx_bytes"] += rx
    account["known_tx_bytes"] += tx
    if gap:
        account["calibration_required"] = gap


def _estimate_deadline(reset_date: date) -> datetime:
    """只知道日期时, 在最早进入该日期的民用时区午夜停用估算."""
    earliest_zone = timezone(timedelta(hours=14))
    return datetime.combine(reset_date, time.min, earliest_zone).astimezone(timezone.utc)


def _allocate(record: dict, previous: dict, sample: dict, now: datetime) -> None:
    rx, tx, gap = _delta(previous, sample)
    period = record["period"]
    if period is None:
        record["unallocated_rx_bytes"] += rx
        record["unallocated_tx_bytes"] += tx
        return

    account = record["account"]
    estimate_date = period.get("estimate_reset_date")
    if estimate_date and now >= _estimate_deadline(date.fromisoformat(estimate_date)):
        # 服务商重置时刻未知, 跨过保护时点之后不再向旧账期归集.
        record["unallocated_rx_bytes"] += rx
        record["unallocated_tx_bytes"] += tx
        account["calibration_required"] = "reset_time_unconfirmed"
        return
    boundary = _timestamp(period["end"]) if period["end"] else None
    if boundary is None or now < boundary:
        _credit(account, rx, tx, gap)
        return

    record["previous_period"] = {"period": period, "account": account, "plan": record["plan"],
                                 "last_sample_at": previous["sampled_at"]}
    record["period"] = {"start": period["end"], "end": None, "timezone": period["timezone"]}
    record["account"] = _account("next_reset_unconfirmed")
    if now == boundary:
        _credit(account, rx, tx, gap)
        record["previous_period"]["last_sample_at"] = sample["sampled_at"]
    else:
        account["calibration_required"] = "missed_reset_boundary"
        if gap == "host_rebooted" and _timestamp(sample["boot_at"]) >= boundary:
            # 开机晚于重置, 新内核的字节确定属于重置后.
            _credit(record["account"], rx, tx, gap)
        else:
            # 两次采样之间发生重置, 总差量可知, 不能分配给任一账期.
            record["unallocated_rx_bytes"] += rx
            record["unallocated_tx_bytes"] += tx


def _view(record: dict, now: datetime) -> dict:
    account = record["account"]
    panel = account["panel"]
    plan = record["plan"]
    period = record["period"]
    reason = account["calibration_required"]
    if period:
        estimate_date = period.get("estimate_reset_date")
        if estimate_date and now >= _estimate_deadline(date.fromisoformat(estimate_date)):
            reason = "reset_time_unconfirmed"
        elif period["end"] and now >= _timestamp(period["end"]):
            reason = "reset_due"

    known_used = None
    if panel:
        rx, tx = account["known_rx_bytes"], account["known_tx_bytes"]
        if plan["direction"] == "both":
            known_used = panel["used_bytes"] + rx + tx
        else:
            known_used = max(panel["used_rx_bytes"] + rx, panel["used_tx_bytes"] + tx)
    used = known_used if reason is None else None
    return {**record, "sampled_at": record["sample"]["sampled_at"] if record["sample"] else None,
            "calibration_required": reason, "known_used_bytes": known_used, "used_bytes": used,
            "remaining_bytes": max(plan["quota_bytes"] - used, 0) if used is not None else None}


def settle(base: Path, now: datetime | None = None) -> dict:
    """在 base 下同次提交采样基线和增量. now 为可指定的采样时刻."""
    base = Path(base)
    with _writer(base):
        record = _read(base)
        now = _utc(now) if now is not None else datetime.now(timezone.utc)
        previous = record["sample"]
        if previous:
            previous_at = _timestamp(previous["sampled_at"])
            if now == previous_at:
                return _view(record, now)
            if now < previous_at:
                raise ValueError("整机采样时间早于上一次记录")
        sample = _read_sample(now)
        if previous:
            _allocate(record, previous, sample, now)
        record["sample"] = sample
        _write(base, record)
        return _view(record, now)


def status(base: Path, now: datetime | None = None) -> dict:
    """在 base 下读取最后一次完整提交, 给出可信的当期剩余或待校准原因."""
    return _view(_read(Path(base)), _utc(now) if now is not None else datetime.now(timezone.utc))


def balance_label(base: Path, now: datetime | None = None) -> str:
    """将 base 下的可用整机余额格式化为 Howe 节点组提示."""
    result = status(base, now)
    remaining = result["remaining_bytes"]
    if remaining is None:
        return "[自建][整机] 待校准"
    plan = result["plan"]
    unit = plan["unit"]
    percentage = Decimal(remaining) * 100 / plan["quota_bytes"]
    amount = Decimal(remaining) / UNITS[unit]
    if result["period"].get("estimate_reset_date"):
        as_of = _timestamp(result["sampled_at"]).strftime("%m-%d %H:%M UTC")
        return f"[自建][整机] 剩余约:{percentage:.2f}% ({amount:.2f} {unit}) · 截至 {as_of}"
    return f"[自建][整机] 剩余:{percentage:.2f}% ({amount:.2f} {unit})"


def calibrate(base: Path, *, sampled_at: datetime, used_bytes: int, quota_bytes: int, unit: str,
              direction: str, period_start: datetime, next_reset: datetime, timezone_name: str,
              used_rx_bytes: int | None = None, used_tx_bytes: int | None = None) -> dict:
    """以 base 下最新 eth0 样本及同期面板用量建立计费基线和准确的账期."""
    sampled_at, period_start, next_reset = map(_utc, (sampled_at, period_start, next_reset))
    _count(used_bytes)
    if _count(quota_bytes) == 0 or unit not in UNITS:
        raise ValueError("请提供有效的正整数总额度字节数及服务商显示单位")
    if not period_start <= sampled_at < next_reset:
        raise ValueError("面板用量必须与账期内的 eth0 样本同期")
    ZoneInfo(timezone_name)
    if direction == "max":
        if used_rx_bytes is None or used_tx_bytes is None:
            raise ValueError("按方向取较大值计费时需要面板的 RX 和 TX 当期用量")
        if max(_count(used_rx_bytes), _count(used_tx_bytes)) != used_bytes:
            raise ValueError("面板已用字节数与 RX/TX 较大值不一致")
    elif direction != "both" or used_rx_bytes is not None or used_tx_bytes is not None:
        raise ValueError("双向合计计费只需要面板已用总字节数")

    return _write_baseline(base, sampled_at, used_bytes, quota_bytes, unit, direction,
                           {"start": period_start.isoformat(), "end": next_reset.isoformat(),
                            "timezone": timezone_name}, used_rx_bytes, used_tx_bytes)


def estimate(base: Path, *, sampled_at: datetime, used_bytes: int, quota_bytes: int, unit: str,
             direction: str, reset_date: date) -> dict:
    """根据双向套餐的同期用量、最新样本及已知重置日期估算本期余额."""
    sampled_at = _utc(sampled_at)
    _count(used_bytes)
    if _count(quota_bytes) == 0 or unit not in UNITS:
        raise ValueError("请提供有效的正整数总额度字节数及服务商显示单位")
    if direction != "both":
        raise ValueError("仅双向合计套餐支持按重置日期估算")
    if sampled_at >= _estimate_deadline(reset_date):
        raise ValueError("样本已进入重置时间待确认窗口")
    return _write_baseline(base, sampled_at, used_bytes, quota_bytes, unit, direction,
                           {"start": None, "end": None, "timezone": None,
                            "estimate_reset_date": reset_date.isoformat()}, None, None)


def _write_baseline(base: Path, sampled_at: datetime, used_bytes: int, quota_bytes: int, unit: str,
                    direction: str, period: dict, used_rx_bytes: int | None, used_tx_bytes: int | None) -> dict:
    base = Path(base)
    with _writer(base):
        record = _read(base)
        if record["sample"] is None or _timestamp(record["sample"]["sampled_at"]) != sampled_at:
            raise ValueError("未找到同期最新样本, 请核对面板用量并重新采集 eth0")
        record["period"] = period
        record["plan"] = {"quota_bytes": quota_bytes, "unit": unit, "direction": direction}
        record["account"] = _account(None, {"sampled_at": sampled_at.isoformat(), "used_bytes": used_bytes,
                                            "used_rx_bytes": used_rx_bytes, "used_tx_bytes": used_tx_bytes})
        _write(base, record)
        return _view(record, sampled_at)


def main() -> int:
    """提供整机状态、补采、同期面板校准及日期估算命令."""
    parser = argparse.ArgumentParser(description="eth0 整机流量账本")
    parser.add_argument("--base", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="查看余额、本次样本和待校准原因")
    commands.add_parser("sample", help="补采一次, 输出用于面板校准的 sampled_at")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--sampled-at", required=True)
    common.add_argument("--used-bytes", required=True, type=int)
    common.add_argument("--quota-bytes", required=True, type=int)
    common.add_argument("--unit", required=True, choices=UNITS)
    common.add_argument("--direction", required=True, choices=("both", "max"))
    config = commands.add_parser("calibrate", parents=[common], help="用与最新 eth0 样本同期的服务商面板用量校准")
    config.add_argument("--used-rx-bytes", type=int)
    config.add_argument("--used-tx-bytes", type=int)
    config.add_argument("--period-start", required=True)
    config.add_argument("--next-reset", required=True)
    config.add_argument("--timezone", required=True, help="服务商账期的 IANA 时区")
    estimate_config = commands.add_parser("estimate", parents=[common], help="只有重置日期时估算本期双向余额")
    estimate_config.add_argument("--reset-date", required=True, help="面板显示的下次重置日期 YYYY-MM-DD")
    args = parser.parse_args()

    try:
        if args.command == "status":
            result = status(args.base)
        elif args.command == "sample":
            result = settle(args.base)
        elif args.command == "estimate":
            result = estimate(args.base, sampled_at=_timestamp(args.sampled_at), used_bytes=args.used_bytes,
                              quota_bytes=args.quota_bytes, unit=args.unit, direction=args.direction,
                              reset_date=date.fromisoformat(args.reset_date))
        else:
            result = calibrate(args.base, sampled_at=_timestamp(args.sampled_at), used_bytes=args.used_bytes,
                               quota_bytes=args.quota_bytes, unit=args.unit, direction=args.direction,
                               period_start=_timestamp(args.period_start), next_reset=_timestamp(args.next_reset),
                               timezone_name=args.timezone, used_rx_bytes=args.used_rx_bytes,
                               used_tx_bytes=args.used_tx_bytes)
    except (OSError, ValueError, ZoneInfoNotFoundError) as exc:
        print(f"整机流量账本: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
