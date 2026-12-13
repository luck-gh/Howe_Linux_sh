"""在独立的 Linux 进程中验证升级中断后的预备点回退."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock


INTERRUPTED = 85


def worker(entry, *args):
    """只加载指定目录中的脚本, 将服务和系统命令限制在测试替身内."""
    sys.path.insert(0, str(entry.parent))
    import proxy_release as release

    initiator = not args
    root = Path.cwd()
    release.BASE = root
    release.UNITS = root / "units"
    names = ("sing-box", "caddy")
    release.BINARIES = {name: root / name for name in names}
    release.CONFIGS = {name: root / (name + ".conf") for name in names}
    release.definitions = lambda name: [(root / (name + ".service"), b"unit")]
    release.running = lambda name: (release.BINARIES[name].read_text(), 123)
    release.endpoints = Mock(return_value=[["127.0.0.1", 443, "proxy.test"]])
    release.health = Mock(return_value=123)
    release.packages.verify = Mock()

    def stage(point, current, target):
        (point / "sing-box.old").write_text(current["sing-box"])
        (point / "sing-box.new").write_text(target["sing-box"])

    def command(label, *cmd):
        if initiator and cmd == ("systemctl", "restart", "sing-box.service"):
            # 新程序已落盘, 模拟配置漂移和发起进程突然退出, 不运行退出清理.
            release.CONFIGS["sing-box"].write_text("changed")
            os._exit(INTERRUPTED)
        if "NextElapseUSecRealtime" in cmd:
            return f"@{release.read_state()['deadline']}".encode()
        return b""

    release.command = release.packages.command = command
    release.packages.stage = stage
    if initiator:
        state = release.prepare(release.read_state(), {"sing-box": "1.1.0", "caddy": "1.0.0"})
        (root / state["id"] / "timer-probe").touch()
        with (root / "operation.lock").open("ab") as lock:
            release.fcntl.flock(lock, release.fcntl.LOCK_EX)
            return release.trial(state, "sing-box")
    sys.argv = [str(entry), *args]
    release.main()


@unittest.skipUnless(sys.platform == "linux", "需要 Linux")
class ProxyDisconnectTests(unittest.TestCase):
    def test_scheduled_copy_rolls_back_after_initiator_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            units = root / "units"
            units.mkdir()
            for name in ("sing-box", "caddy"):
                (root / name).write_text("1.0.0")
                (root / (name + ".service")).write_bytes(b"unit")
                (root / (name + ".conf")).write_text("original")

            runner = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker"]
            source = Path(__file__).resolve().parents[1] / "ai_stack" / "proxy_release.py"
            result = subprocess.run([*runner, source], cwd=root, timeout=15)
            self.assertEqual(result.returncode, INTERRUPTED)
            record = root / "current.json"
            state = json.loads(record.read_text())
            self.assertEqual(state["phase"], "applying")
            self.assertEqual((root / "sing-box").read_text(), "1.1.0")
            self.assertEqual((root / "sing-box.conf").read_text(), "changed")

            # 发起进程已退出并被回收. 以独立解释器代替定时器执行预备点入口.
            ident = state["id"]
            unit = units / ("howe-proxy-rollback-" + ident)
            self.assertTrue(unit.with_suffix(".timer").is_file())
            entry = root / ident / "proxy_release.py"
            self.assertIn(f"ExecStart=/usr/bin/python3 -B {entry} rollback --id {ident}",
                          unit.with_suffix(".service").read_text().splitlines())
            subprocess.run([*runner, entry, "rollback", "--id", ident], cwd=root,
                           check=True, timeout=15, start_new_session=True, stdout=subprocess.PIPE)
            self.assertEqual(json.loads(record.read_text())["phase"], "rolled_back")
            self.assertEqual((root / "sing-box").read_text(), "1.0.0")
            self.assertEqual((root / "sing-box.conf").read_text(), "original")
            self.assertEqual(list(units.iterdir()), [])


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        worker(Path(sys.argv[2]), *sys.argv[3:])
    else:
        unittest.main()
