"""在 unshare --net 或 Docker --network none --cap-add NET_ADMIN 隔离环境中验收."""


import argparse
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta
import io
import os
from pathlib import Path
import resource
import socket
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack"))
from doc import clash_port_meter as meter


def expect_timeout(receiver):
    receiver.settimeout(0.35)
    try:
        received = receiver.recv(1)
    except TimeoutError:
        return
    raise AssertionError(f"停用端口仍能传输, 收到 {received!r}")


def main():
    same_as_init = os.readlink("/proc/self/ns/net") == os.readlink("/proc/1/ns/net")
    if same_as_init and not Path("/.dockerenv").is_file():
        raise SystemExit("须在独立 unshare --net 或 Docker 空网络中运行")
    if same_as_init and {device.name for device in Path("/sys/class/net").iterdir()} != {"lo"}:
        raise SystemExit("Docker 测试容器必须使用 --network none")
    links = subprocess.check_output(["ip", "-o", "link", "show"], text=True).splitlines()
    if len(links) != 1 or ": lo:" not in links[0]:
        raise SystemExit("测试命名空间只能含 loopback")
    if any("table" in row for row in meter.nft_json("list", "tables")["nftables"]):
        raise SystemExit("隔离测试要求空的 nft 规则集")
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    with tempfile.TemporaryDirectory() as directory, socket.socket() as listener:
        base = Path(directory)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        now = datetime.now().astimezone()
        row = {"port": port, "name": "fixture", "token": "fixture", "traffic_gb": 1, "reset_day": 1,
               "expire": (now.date() + timedelta(days=60)).isoformat(), "disabled": False,
               "usage": {"period_started": meter.subs.expected_period_start(now.date(), 1).isoformat(),
                         "period_bytes": 1024**3 - 1, "total_bytes": 1024**3 - 1}}
        rows = [row]
        for spare in (61231, 61232, 61233, 61234):
            if spare != port:
                account = deepcopy(row)
                account.update(port=spare, name=f"test-{spare}", token=f"test-{spare}")
                rows.append(account)
                if len(rows) == 4:
                    break
        meter.save(base, {"subscriptions": rows})
        with redirect_stdout(io.StringIO()) as generated:
            meter.subs.cmd_nft_config(argparse.Namespace(base=directory))
        # 模拟升级前缺出站 drop 的原表. 首次结算须补齐并回读.
        rules = generated.getvalue().replace("        tcp sport @disabled_ports counter drop\n", "")
        subprocess.run(["nft", "-f", "-"], text=True, input=rules, check=True)
        meter.settle(base, now)
        with socket.create_connection(listener.getsockname(), timeout=2) as client:
            server, _ = listener.accept()
            with server:
                client.sendall(b"A")
                assert server.recv(1) == b"A"
                server.sendall(b"B")
                assert client.recv(1) == b"B"
                cpu_start, elapsed_start = time.process_time(), time.monotonic()
                result = meter.settle(base, now)
                result["elapsed_ms"] = round(1000 * (time.monotonic() - elapsed_start), 2)
                result["python_cpu_ms"] = round(1000 * (time.process_time() - cpu_start), 2)
                result["python_peak_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                assert result["subscriptions"] == 4 and result["booked_bytes"] > 1
                client.sendall(b"C")
                expect_timeout(server)
                server.sendall(b"D")
                expect_timeout(client)
                # 两个方向均出现实际 drop, 排除仅因延迟 ACK 造成的假阳性.
                for chain in ("input", "output"):
                    entries = meter.nft_json("list", "chain", "inet", "clash_subs", chain)["nftables"]
                    first = next(entry["rule"] for entry in entries if "rule" in entry)
                    assert first["expr"][1]["counter"]["packets"] > 0
                records = meter.subs.read_subs(base)
                records[0]["traffic_gb"] = 2
                meter.subs.write_subs(base, records)
                restored = meter.settle(base, now)
                server.settimeout(8)
                client.settimeout(8)
                assert server.recv(1) == b"C"
                assert client.recv(1) == b"D"
                print("双向停用及原连接恢复通过", result, restored)


if __name__ == "__main__":
    main()
