#!/usr/bin/env python3
"""运行到期的订阅与整机轻量计量, 并分别保存执行状态。"""
import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from time import monotonic

import yaml


LOCK_PATH = "/run/clash_subs.lock"
INTERVAL = timedelta(minutes=10)
SCHEDULE = "meter-schedule.json"


def schedule_state(base):
    path = Path(base) / SCHEDULE
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict):
        raise ValueError("计量调度状态必须为 JSON 对象")
    return state


def report(base):
    state = schedule_state(base)
    document = yaml.safe_load((Path(base) / "subs.yaml").read_bytes())
    meter = document.get("port_meter", {})
    state["current_enforcement"] = {
        "state": meter.get("enforcement", "not_initialized"),
        "desired_ports": meter.get("desired_ports", []),
    }
    return state


def write_schedule(base, state):
    stream = tempfile.NamedTemporaryFile(dir=base, mode="w", encoding="utf-8", delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(state, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(Path(base) / SCHEDULE)
    finally:
        temporary.unlink(missing_ok=True)


def collect_due(base, tasks, clock=lambda: datetime.now(timezone.utc), *, force=False):
    """按各任务的计划到期时间采样, 失败时继续处理另一个任务。"""
    state = schedule_state(base)
    errors = {}
    attempted = False
    for name, interval, settle in tasks:
        started = clock()
        record = state.setdefault(name, {})
        if "next_due" in record:
            due = datetime.fromisoformat(record["next_due"])
            if due.utcoffset() is None:
                raise ValueError(f"{name} 的计量到期时间没有时区")
        else:
            epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
            due = epoch + ((started - epoch) // interval) * interval
        if started < due and not force:
            continue
        attempted = True
        t0 = monotonic()
        try:
            result = settle(base, started)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            errors[name] = str(exc)
            record["last_error"] = errors[name]
        else:
            record["last_success"] = clock().isoformat()
            record["last_error"] = None
            record["last_result"] = result
        finished = clock()
        record["last_attempt"] = started.isoformat()
        record["elapsed_ms"] = round((monotonic() - t0) * 1000, 2)
        record["next_due"] = (due + max(0, (finished - due) // interval + 1) * interval).isoformat()
    if attempted:
        write_schedule(base, state)
    return state, errors


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--base", type=Path, default=Path("/opt/ai-stack/clash"))
    p.add_argument("--verbose", action="store_true")
    request = p.add_mutually_exclusive_group()
    request.add_argument("--status", action="store_true")
    request.add_argument("--subscription-now", action="store_true", help="设置订阅后立即重新核对端口")
    args = p.parse_args()
    if args.status:
        print(json.dumps(report(args.base), ensure_ascii=False))
        return 0

    import clash_host_meter
    import clash_port_meter

    tasks = (("subscription", INTERVAL, clash_port_meter.settle),
             ("host", INTERVAL, clash_host_meter.settle))
    os.umask(0o077)
    with open(LOCK_PATH, "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        selected = tasks[:1] if args.subscription_now else tasks
        state, errors = collect_due(args.base, selected, force=args.subscription_now)
    if args.verbose:
        print(json.dumps(state, ensure_ascii=False))
    for name, error in errors.items():
        print(f"{name} 计量失败: {error}", file=sys.stderr)
    return bool(errors)


if __name__ == "__main__":
    sys.exit(main())
