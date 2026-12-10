#!/usr/bin/env python3
"""试运行 Clash 计量版本, 保留当前线路及独立的限时回退入口."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
from uuid import uuid4


RUNTIME = Path("/opt/ai-stack/clash")
SYSTEMD = Path("/etc/systemd/system")
RELEASE = Path("/var/lib/howe-clash-meter-release")
STATS_LOCK = Path("/run/clash_subs.lock")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
STATS = "clash-subs-stats.service"
TIMER = "clash-subs-stats.timer"
SERVE = "clash-subs-serve.service"
GUARD = "howe-clash-meter-rollback"
PORT = 13888
SCRIPTS = ("clash_subs.py", "clash_subs_stats.py", "clash_subs_serve.py",
           "clash_host_meter.py", "clash_port_meter.py")
RENDER_INPUTS = ("subs.yaml", "defaults.yaml", "nodes.yaml", "template.yaml")
LEDGERS = (".nft_state.yaml", "host-usage.json", "meter-schedule.json")
UNITS = {
    STATS: f"""[Unit]
Description=Clash 订阅与整机流量计量
After=sing-box.service nftables.service
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 {RUNTIME}/clash_subs_stats.py --base {RUNTIME}
""",
    TIMER: """[Unit]
Description=Clash 订阅与整机流量计量定时器
[Timer]
OnCalendar=*-*-* *:00/10:00
OnBootSec=2min
Persistent=true
AccuracySec=15s
[Install]
WantedBy=timers.target
""",
    SERVE: f"""[Unit]
Description=Clash 订阅按需刷新 HTTP 服务（127.0.0.1:{PORT}）
After=sing-box.service nftables.service
[Service]
Type=simple
ExecStart=/usr/bin/python3 {RUNTIME}/clash_subs_serve.py --base {RUNTIME} --clash-subs {RUNTIME}/clash_subs.py --listen 127.0.0.1 --port {PORT}
Restart=on-failure
RestartSec=3s
[Install]
WantedBy=multi-user.target
""",
}
PHASES = {"prepared", "armed", "trial", "confirmed", "accepted", "rolled_back"}


class ReleaseError(Exception):
    """版本、线上状态或回退条件偏离已核对的发布范围."""


def require(condition, message):
    if not condition:
        raise ReleaseError(message)


def location(name):
    return (SYSTEMD if name in UNITS else RUNTIME) / name


def digest(content):
    return hashlib.sha256(content).hexdigest()


def encode(record):
    return (json.dumps(record, sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode()


def checked_directory(path):
    for directory in reversed((path, *path.parents)):
        require(stat.S_ISDIR(directory.lstat().st_mode), f"目录不是普通目录 ({directory})")


def file_at(path, *, optional=False, root_owner=True):
    try:
        entry = path.lstat()
    except FileNotFoundError:
        if optional:
            return None
        raise
    require(stat.S_ISREG(entry.st_mode), f"文件不是普通文件 ({path})")
    if root_owner:
        require(entry.st_uid == 0 and entry.st_gid == 0 and not entry.st_mode & 0o7022,
                f"文件必须由 root 持有且仅允许所有者写入 ({path})")
    content = path.read_bytes()
    return {"sha256": digest(content), "mode": stat.S_IMODE(entry.st_mode)}, content


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path, content, mode):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".clash-meter-release-")
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        sync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def run(*arguments, codes=(0,), timeout=35):
    try:
        result = subprocess.run(arguments, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReleaseError(f"无法执行 {' '.join(arguments[:3])}") from exc
    require(result.returncode in codes, f"{' '.join(arguments[:4])} 失败 (退出码 {result.returncode})")
    return result


def systemctl(*arguments):
    return run("systemctl", *arguments).stdout


def properties(name, *fields):
    reply = systemctl("show", "--all", name, *(f"--property={field}" for field in fields))
    values = dict(line.split("=", 1) for line in reply.splitlines() if "=" in line)
    require(set(values) == set(fields), f"systemd 返回不完整的单元状态 ({name})")
    return values


def unit_state(name):
    fields = ("LoadState", "FragmentPath", "DropInPaths", "ActiveState", "UnitFileState", "Job")
    return properties(name, *fields, "MainPID") if name.endswith(".service") else properties(name, *fields)


def guard_active():
    check = run("systemctl", "is-active", "--quiet", f"{GUARD}.timer", codes=(0, 3, 4))
    return check.returncode == 0


def stop_guard():
    if guard_active():
        systemctl("stop", f"{GUARD}.timer")
        require(not guard_active(), "临时自动回退定时器仍处于运行状态")


def http_ready():
    """确认 localhost 上启动的是订阅服务, 使用未登记名称避免输出凭据."""
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        connection = HTTPConnection("127.0.0.1", PORT, timeout=1)
        try:
            connection.request("HEAD", "/..")
            response = connection.getresponse()
            if response.status == 404 and response.getheader("Server", "").startswith("ClashSubsServe/"):
                return
        except (OSError, HTTPException):
            time.sleep(0.2)
        finally:
            connection.close()
        time.sleep(0.1)
    raise ReleaseError("本机订阅服务未通过 HTTP 就绪检查")


def live_snapshot():
    checked_directory(RUNTIME)
    checked_directory(SYSTEMD)
    live = {name: file_at(location(name), optional=name in SCRIPTS[3:]) for name in (*SCRIPTS, *UNITS)}
    units = {name: unit_state(name) for name in UNITS}
    for name, state in units.items():
        require(state["LoadState"] == "loaded" and state["FragmentPath"] == str(location(name))
                and not state["DropInPaths"], f"单元来源或本地覆盖超出发布范围 ({name})")
    require(units[TIMER]["UnitFileState"] in {"enabled", "disabled"}
            and units[TIMER]["ActiveState"] in {"active", "inactive"}, "原计量定时器状态无法还原")
    require(units[SERVE]["ActiveState"] == "active", "原订阅服务没有运行")
    http_ready()
    return live, {"timer_enabled": units[TIMER]["UnitFileState"] == "enabled",
                  "timer_running": units[TIMER]["ActiveState"] == "active"}


def candidate_files():
    source = Path(__file__).absolute().parent / "doc"
    checked_directory(source)
    candidates = {name: file_at(source / name, root_owner=False)[1] for name in SCRIPTS}
    for name, content in candidates.items():
        try:
            compile(content, name, "exec")
        except (SyntaxError, ValueError) as exc:
            raise ReleaseError(f"候选 Python 编译失败 ({name})") from exc
    for name, content in UNITS.items():
        candidates[name] = content.encode()
    return candidates


def preflight():
    """用精确的候选内容、当前文件哈希和原计量单元状态生成审阅摘要."""
    live, units = live_snapshot()
    candidates = candidate_files()
    prior = {name: entry[0] if entry else None for name, entry in live.items()}
    manifest = {"before": prior, "candidate": {name: digest(content) for name, content in candidates.items()},
                "units_before": units, "launcher_sha256": digest(Path(__file__).read_bytes())}
    manifest["approval_sha256"] = digest(encode(manifest))
    return manifest, live, candidates


@contextmanager
def release_lock():
    """同一时间只允许一道发布、验收或回退事务写入."""
    import fcntl

    checked_directory(RELEASE.parent)
    RELEASE.mkdir(mode=0o700, exist_ok=True)
    checked_directory(RELEASE)
    info = RELEASE.lstat()
    require(info.st_uid == 0 and info.st_gid == 0 and stat.S_IMODE(info.st_mode) == 0o700,
            "回退目录应由 root 持有且权限为 0700")
    fd = os.open(RELEASE / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


@contextmanager
def parked_stats():
    """核对 oneshot 已退出, 并持有旧、新两版都使用的账本锁."""
    import fcntl

    timer = unit_state(TIMER)
    require(timer["ActiveState"] == "inactive" and timer["UnitFileState"] == "disabled",
            "计量定时器仍可触发, 暂停发布")
    for _ in range(30):
        service = unit_state(STATS)
        if (service["ActiveState"] in {"inactive", "failed"} and service["MainPID"] == "0"
                and service["Job"] in {"", "0"}):
            break
        time.sleep(1)
    else:
        raise ReleaseError("原计量 oneshot 未退出, 保留回退保护")
    fd = os.open(STATS_LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ReleaseError("统计或菜单操作仍持有账本锁") from exc
        directory = os.open(RUNTIME, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            yield
        finally:
            os.close(directory)
    finally:
        os.close(fd)


def read_state():
    entry = file_at(RELEASE / "state.json", optional=True)
    if entry is None:
        return None
    try:
        record = json.loads(entry[1])
        require(re.fullmatch(r"[0-9a-f]{32}", record["transaction"]) and record["phase"] in PHASES,
                "发布事务标识或状态无效")
        require(set(record["before"]) == set(record["candidate"]) == {*SCRIPTS, *UNITS},
                "回退清单文件范围无效")
    except (ValueError, TypeError, KeyError) as exc:
        raise ReleaseError("发布事务文件无效") from exc
    return record


def save_state(record, phase):
    record["phase"] = phase
    atomic_write(RELEASE / "state.json", encode(record), 0o600)


def backup_path(record):
    return RELEASE / record["transaction"]


def output_entries():
    """在持锁状态读取登记清单和影响输出的原始配置、账本摘要."""
    import yaml

    inputs = {name: file_at(RUNTIME / name, optional=name in LEDGERS) for name in (*RENDER_INPUTS, *LEDGERS)}
    try:
        document = yaml.safe_load(inputs["subs.yaml"][1])
        tokens = [item["token"] for item in document["subscriptions"]]
        require(tokens and len(set(tokens)) == len(tokens), "订阅登记必须包含唯一的 token")
        require(all(re.fullmatch(r"[0-9a-f]{32}", token) for token in tokens), "登记的订阅标识格式无效")
    except (yaml.YAMLError, TypeError, KeyError, ValueError) as exc:
        raise ReleaseError("订阅登记无法作为恢复输出的依据") from exc
    protected = {name: entry[0]["sha256"] if entry else None for name, entry in inputs.items()}
    return protected, tokens


def output_path(token):
    require(re.fullmatch(r"[0-9a-f]{32}", token), "回退点中含无效订阅标识")
    return RUNTIME / "output" / token / "clash.yaml"


def existing_output(path, index):
    try:
        checked_directory(path.parent.parent)
        try:
            checked_directory(path.parent)
        except FileNotFoundError:
            return None
        return file_at(path, optional=True)
    except (OSError, ReleaseError) as exc:
        raise ReleaseError(f"登记订阅的生成文件位置不安全 (序号 {index + 1})") from exc


def save_outputs(record):
    record["protected"], tokens = output_entries()
    outputs = {}
    for index, token in enumerate(tokens):
        name = f"output-{index}.yaml"
        path = output_path(token)
        entry = existing_output(path, index)
        if entry is None:
            outputs[token] = None
            continue
        metadata, content = entry
        atomic_write(backup_path(record) / name, content, 0o600)
        outputs[token] = {**metadata, "file": name}
    record["outputs"] = outputs
    save_state(record, "armed")


def restore_outputs(record):
    if "outputs" not in record:
        return "not_reached"
    protected, tokens = output_entries()
    if protected != record["protected"] or set(tokens) != set(record["outputs"]):
        return "preserved_after_config_change"
    originals = []
    for index, token in enumerate(tokens):
        entry = record["outputs"][token]
        path = output_path(token)
        found = existing_output(path, index)
        if entry is None:
            if found is not None:
                originals.append((path, None, None))
            continue
        require(entry["file"] == f"output-{index}.yaml", "订阅生成文件回退清单无效")
        checked_directory(path.parent)
        metadata, content = file_at(backup_path(record) / entry["file"])
        require(metadata["sha256"] == entry["sha256"], f"生成文件回退点摘要错误 (序号 {index + 1})")
        originals.append((path, content, entry["mode"]))
    for path, content, mode in originals:
        try:
            if content is None:
                path.unlink()
                sync_directory(path.parent)
            else:
                atomic_write(path, content, mode)
        except OSError as exc:
            raise ReleaseError("无法恢复订阅生成文件") from exc
    return "restored"


def public_state(record):
    if record is None:
        return None
    return {key: value for key, value in record.items() if key not in {"outputs", "protected", "boot_id"}} | {
        "generated_outputs_backed_up": sum(entry is not None for entry in record.get("outputs", {}).values())}


def prepare(manifest, live, minutes):
    now = datetime.now(timezone.utc)
    record = {**manifest, "transaction": uuid4().hex, "boot_id": BOOT_ID.read_text().strip(),
              "started_at": now.isoformat(), "rollback_at": (now + timedelta(minutes=minutes)).isoformat(),
              "deadline": time.monotonic() + 60 * minutes}
    backup = backup_path(record)
    backup.mkdir(mode=0o700)
    for name, entry in live.items():
        if entry is not None:
            atomic_write(backup / name, entry[1], 0o600)
            require(file_at(backup / name)[0]["sha256"] == entry[0]["sha256"],
                    f"原文件备份回读摘要不一致 ({name})")
    launcher = Path(__file__).read_bytes()
    require(digest(launcher) == record["launcher_sha256"], "审阅后回退启动器源码发生变化")
    atomic_write(RELEASE / "rollback.py", launcher, 0o600)
    require(file_at(RELEASE / "rollback.py")[0]["sha256"] == record["launcher_sha256"],
            "回退启动器回读摘要不一致")
    save_state(record, "prepared")
    return record


def arm(record, minutes):
    run("systemd-run", f"--unit={GUARD}", f"--on-active={minutes}min",
        "--timer-property=AccuracySec=1s", "--timer-property=RemainAfterElapse=no",
        "--property=Type=oneshot", "--property=Restart=on-failure", "--property=RestartSec=15s",
        "--property=StartLimitIntervalSec=0", "--property=TimeoutStartSec=180s",
        "/usr/bin/python3", "-B", str(RELEASE / "rollback.py"), "rollback",
        "--automatic", record["transaction"])
    require(guard_active(), "无法确认自动回退定时器已就绪")
    save_state(record, "armed")


def live_digests(record, *, candidate_only=False):
    checked_directory(RUNTIME)
    checked_directory(SYSTEMD)
    for name, after in record["candidate"].items():
        before = record["before"][name]
        entry = file_at(location(name), optional=before is None)
        found = entry[0]["sha256"] if entry else None
        allowed = {after} if candidate_only else {before["sha256"] if before else None, after}
        require(found in allowed, f"线上文件与待验收版本或回退点不一致 ({name})")


def restore(record):
    """只恢复白名单内的代码、单元和原计量定时器状态."""
    if record["phase"] == "prepared":
        save_state(record, "rolled_back")
        return
    require(record["phase"] in {"armed", "trial"}, "计量已获验收, 不能以试运行回退点覆盖代码")
    backup = backup_path(record)
    checked_directory(backup)
    originals = {}
    for name, entry in record["before"].items():
        if entry:
            metadata, content = file_at(backup / name)
            require(metadata["sha256"] == entry["sha256"], f"回退文件摘要校验失败 ({name})")
            originals[name] = content
    live_digests(record)
    systemctl("disable", "--now", TIMER)
    systemctl("stop", SERVE)
    with parked_stats():
        for name, entry in record["before"].items():
            path = location(name)
            if entry is None:
                path.unlink(missing_ok=True)
                sync_directory(path.parent)
            else:
                atomic_write(path, originals[name], entry["mode"])
        try:
            record["generated_output_rollback"] = restore_outputs(record)
        except (ReleaseError, OSError, ValueError):
            record["generated_output_rollback"] = "restore_failed"
            print("订阅生成文件未完整恢复, 继续恢复原订阅 HTTP 服务", file=sys.stderr)
        systemctl("daemon-reload")
    systemctl("start", SERVE)
    http_ready()
    units = record["units_before"]
    if units["timer_enabled"]:
        systemctl("enable", TIMER)
    if units["timer_running"]:
        systemctl("start", TIMER)
    restored = unit_state(TIMER)
    require(restored["ActiveState"] == ("active" if units["timer_running"] else "inactive")
            and restored["UnitFileState"] == ("enabled" if units["timer_enabled"] else "disabled"),
            "原计量定时器状态尚未恢复")
    save_state(record, "rolled_back")


def apply(args):
    require(args.independent_management_confirmed and args.backup_line_confirmed and args.recovery_entry_delivered,
            "试运行需要已验证的独立管理、备用线路和用户可执行的恢复命令")
    require(args.rollback_minutes > 0, "自动回退窗口必须为正数分钟")
    with release_lock():
        previous = read_state()
        require(previous is None or previous["phase"] in {"accepted", "rolled_back"}, "已有未关闭的试运行事务")
        require(not guard_active(), "前一事务的自动回退计时器仍在运行")
        manifest, live, candidates = preflight()
        require(manifest["approval_sha256"] == args.expect_sha256, "已审阅清单与当前版本或运行状态不同")
        record = prepare(manifest, live, args.rollback_minutes)
        try:
            arm(record, args.rollback_minutes)
            systemctl("disable", "--now", TIMER)
            with parked_stats():
                live_digests(record)
                systemctl("stop", SERVE)
                save_outputs(record)
                for name, content in candidates.items():
                    baseline = record["before"][name]
                    atomic_write(location(name), content, baseline["mode"] if baseline else 0o644)
                systemctl("daemon-reload")
            systemctl("start", SERVE)
            http_ready()
            require(guard_active() and time.monotonic() < record["deadline"], "回退窗口已到期")
            save_state(record, "trial")
        except (ReleaseError, OSError, ValueError):
            try:
                restore(record)
                stop_guard()
            except (ReleaseError, OSError, ValueError) as exc:
                print(f"即时回退未完成 ({exc})", file=sys.stderr)
            raise
        return record


def rollback(transaction):
    with release_lock():
        record = read_state()
        require(record is not None, "没有发布回退点")
        if transaction and (transaction != record["transaction"] or record["phase"] in {"confirmed", "accepted"}):
            return {"phase": record["phase"], "automatic_rollback": "ignored"}
        if record["phase"] != "rolled_back":
            restore(record)
        if transaction is None:
            stop_guard()
        return record


def accept(args):
    require(args.original_urls_confirmed and args.mainland_client_confirmed,
            "需完成原订阅地址和真实大陆客户端线路验收")
    with release_lock():
        record = read_state()
        require(record is not None and record["phase"] in {"trial", "confirmed", "accepted"}, "没有待验收版本")
        live_digests(record, candidate_only=True)
        http_ready()
        if record["phase"] == "trial":
            require(record["boot_id"] == BOOT_ID.read_text().strip() and guard_active()
                    and time.monotonic() < record["deadline"], "自动回退保护已失效, 请先回退")
            with parked_stats():
                # 确认完成后才能开始可能写入新账本的计量. 后续失败保留新版本, 可重试验收.
                save_state(record, "confirmed")
        systemctl("enable", "--now", TIMER)
        current = unit_state(TIMER)
        require(current["UnitFileState"] == "enabled" and current["ActiveState"] == "active",
                "已记录线路验收, 计量定时器启动未确认, 可重试 accept")
        save_state(record, "accepted")
        stop_guard()
        return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("preview", help="核对候选和线上版本, 输出批准所需摘要")
    sub.add_parser("status", help="查看发布事务、回退定时器和现用计量定时器")
    trial = sub.add_parser("apply", help="创建回退点后试运行订阅服务, 暂停计量直至验收")
    trial.add_argument("--expect-sha256", required=True)
    trial.add_argument("--rollback-minutes", type=int, default=20)
    trial.add_argument("--independent-management-confirmed", action="store_true")
    trial.add_argument("--backup-line-confirmed", action="store_true")
    trial.add_argument("--recovery-entry-delivered", action="store_true")
    undo = sub.add_parser("rollback", help="恢复试运行前脚本和计量定时器状态")
    undo.add_argument("--automatic", metavar="TRANSACTION", help=argparse.SUPPRESS)
    accepted = sub.add_parser("accept", help="确认大陆客户端验收, 正式启用计量")
    accepted.add_argument("--original-urls-confirmed", action="store_true")
    accepted.add_argument("--mainland-client-confirmed", action="store_true")
    args = parser.parse_args()
    try:
        require(os.geteuid() == 0, "请以 root 执行正式发布入口")
        os.umask(0o077)
        if args.command == "preview":
            result = preflight()[0]
        elif args.command == "status":
            result = {"release": public_state(read_state()), "automatic_rollback_active": guard_active(),
                      "stats_timer": unit_state(TIMER), "subscription_http": unit_state(SERVE)}
        elif args.command == "apply":
            result = public_state(apply(args))
        elif args.command == "rollback":
            result = public_state(rollback(args.automatic))
        else:
            result = public_state(accept(args))
    except (ReleaseError, OSError, ValueError) as exc:
        print(f"Clash 计量发布失败 ({exc})", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
