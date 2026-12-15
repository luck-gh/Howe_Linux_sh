"""在临时目录用真实 CLI 验证本机入口、全量发布和订阅按需刷新。"""

import http.client
import importlib.util
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import shutil
import unittest
from unittest import mock

import yaml


STACK = Path(__file__).resolve().parents[1] / "ai_stack"
GEN = STACK / "doc/clash_subs.py"
STATS = STACK / "doc/clash_subs_stats.py"
SERVE = STACK / "doc/clash_subs_serve.py"
SPEC = importlib.util.spec_from_file_location("host_clash", GEN)
clash = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(clash)
OLD, NEW = "1.1.1.1", "8.8.8.8"
MANUAL = "IP-CIDR,192.0.2.7/32,DIRECT,no-resolve"


def put(path, value):
    path.write_text(yaml.safe_dump(value, allow_unicode=True, sort_keys=False), encoding="utf8")


def direct(ip):
    return f"IP-CIDR,{ip}/32,DIRECT,no-resolve"


class HostRules(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base = self.root / "clash"
        self.host = self.root / "clash.ssh-ipv4.yaml"
        self.outputs = [self.base / f"output/sample{i}/clash.yaml" for i in (1, 2)]
        self.env = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        for key in ("VPS_IP", "PUBLIC_IP"):
            self.env.pop(key, None)
        self.cli("init")
        self.cli("defaults", "--exit-ip-show-enabled", "off", "--quality-check-enabled", "off")
        put(self.base / "nodes.yaml", {"nodes": [
            {"name": "local-test", "server": "node.example.test", "sni": "node.example.test"}]})
        template = yaml.safe_load((STACK / "doc/vps.yaml").read_bytes())
        template["rules"].insert(0, MANUAL)
        put(self.base / "template.yaml", template)

    def execute(self, cmd, fail=False):
        result = subprocess.run(cmd, env=self.env, capture_output=True, timeout=30)
        self.assertEqual(result.returncode != 0, fail, result.stderr.decode(errors="replace"))
        if fail:
            self.assertTrue(result.stderr)

    def cli(self, *args, fail=False):
        self.execute([sys.executable, "-B", GEN, "--base", self.base, *args], fail)

    def register(self, ip):
        self.cli("ssh-direct", "--observed", ip, "--confirm", ip)

    def generate(self):
        self.register(OLD)
        for i, speed in enumerate(("on", "off"), 1):
            self.cli("add", f"test{i}", "--port", str(13442 + i), "--token", f"sample{i}",
                     "--traffic-gb", "1", "--expire", "2099-12-31", "--speed-group", speed)
        self.cli("render", "--all")

    def snapshot(self):
        return [p.read_bytes() for p in [self.host, *self.outputs, self.base / "subs.yaml"]]

    def configs(self, ip):
        result = []
        for path in self.outputs:
            data = yaml.safe_load(path.read_bytes())
            rules = data["rules"]
            self.assertEqual(rules[0], direct(ip))
            self.assertEqual(rules.count(direct(ip)), 1)
            self.assertEqual(rules.count(MANUAL), 1)
            self.assertNotIn(direct(NEW if ip == OLD else OLD), rules)
            self.assertTrue(rules[-1].startswith("MATCH,"))
            result.append(data)
        return result

    def test_rotate_and_rerender(self):
        self.generate()
        old = self.configs(OLD)
        self.register(NEW)
        self.assertEqual(yaml.safe_load(self.host.read_bytes()), {"address": NEW, "nat": False})
        for before in old:
            before["rules"][0] = direct(NEW)
        self.assertEqual(self.configs(NEW), old)
        self.cli("render", "--all")
        self.assertEqual(self.configs(NEW), old)
        self.cli("pack-routes", "--apply")
        self.assertEqual(self.configs(NEW), old)
        if sys.platform == "linux":
            self.assertEqual(self.host.stat().st_mode & 0o777, 0o600)

    def test_no_input_drift_nat_and_separate_hosts(self):
        self.cli("render", "--all", fail=True)
        self.cli("ssh-direct", "--observed", OLD, fail=True)
        self.assertFalse(self.host.exists())
        self.assertFalse(any(p.exists() for p in self.outputs))
        self.generate()
        saved = self.snapshot()
        for args in (("--observed", NEW), ("--observed", OLD, "--confirm", NEW),
                     ("--observed", "10.0.0.1"), ("--observed", OLD, "--nat", "224.0.0.1")):
            self.cli("ssh-direct", *args, fail=True)
            self.assertEqual(self.snapshot(), saved)
        self.cli("ssh-direct", "--observed", OLD, "--nat", NEW)
        self.cli("ssh-direct", "--observed", OLD, "--check")
        self.cli("render", "--all")
        self.configs(NEW)
        other = self.root / "other"
        self.execute([sys.executable, GEN, "--base", other, "ssh-direct",
                      "--observed", OLD, "--confirm", OLD])
        self.assertEqual(clash.read_ssh_address(other), OLD)
        self.assertEqual(clash.read_ssh_address(self.base), NEW)
        put(self.host, {"address": "127.0.0.1", "nat": True})
        saved = self.snapshot()
        self.cli("render", "--all", fail=True)
        self.assertEqual(self.snapshot(), saved)

    def test_unfinished_publication_and_different_runtime_block_changes(self):
        self.generate()
        saved = self.snapshot()
        runtime = self.base / STATS.name
        runtime.write_text("# different metering logic")
        self.cli("ssh-direct", "--observed", NEW, "--confirm", NEW, fail=True)
        self.cli("ssh-direct", "--observed", OLD, "--check", fail=True)
        self.assertEqual(self.snapshot(), saved)
        runtime.unlink()
        (self.base / ".clash-publish").mkdir()
        self.cli("render", "--all", fail=True)
        self.cli("ssh-direct", "--observed", NEW, "--confirm", NEW, fail=True)
        self.assertEqual(self.snapshot(), saved)

    def test_same_address_manual_exception_survives_rotation(self):
        path = self.base / "template.yaml"
        tpl = yaml.safe_load(path.read_bytes())
        tpl["rules"].insert(0, direct(OLD))
        put(path, tpl)
        self.generate()
        self.configs(OLD)
        self.register(NEW)
        self.cli("render", "--all")
        for path in self.outputs:
            rules = yaml.safe_load(path.read_bytes())["rules"]
            self.assertEqual(rules[0], direct(NEW))
            self.assertEqual(rules.count(direct(OLD)), 1)

    def test_invalid_last_candidate_does_not_publish_first(self):
        self.generate()
        last = self.outputs[-1]
        config = yaml.safe_load(last.read_bytes())
        config["proxy-groups"][0]["proxies"].append("missing")
        put(last, config)
        saved = self.snapshot()
        self.cli("ssh-direct", "--observed", NEW, "--confirm", NEW, fail=True)
        self.assertEqual(self.snapshot(), saved)

    def test_failed_replace_and_bad_yaml_readback(self):
        self.generate()
        saved = self.snapshot()
        args = clash.build_parser().parse_args(["--base", str(self.base), "ssh-direct",
                                                "--observed", NEW, "--confirm", NEW])
        replace = os.replace
        for target in (self.outputs[-1], self.host):
            def interrupted(src, dest):
                if Path(dest) == target:
                    raise OSError("simulated replace failure")
                replace(src, dest)

            with mock.patch.object(os, "replace", interrupted), self.assertRaises(OSError):
                clash.cmd_ssh_direct(args)
            self.assertEqual(self.snapshot(), saved)
        with mock.patch.object(clash, "dump_yaml", lambda path, data: put(Path(path), {})):
            with self.assertRaisesRegex(OSError, "回读"):
                clash.cmd_ssh_direct(args)
        self.assertEqual(self.snapshot(), saved)

    def stub(self, name, body):
        path = self.root / name
        path.write_bytes(("#!/bin/sh\n" + body).encode())
        path.chmod(0o700)
        self.env["PATH"] = str(self.root) + os.pathsep + self.env["PATH"]

    @unittest.skipUnless(sys.platform == "linux", "Linux Shell")
    def test_shell_discovery(self):
        self.generate()
        cmd = ["bash", STACK / "ai-stack-setup.sh", "clash-ssh", "--base", self.base]
        self.stub("curl", 'test "$1" = -4 || exit 2\necho "$TEST_IP"\n')
        self.env["TEST_IP"] = NEW
        self.execute(cmd, fail=True)
        self.execute([*cmd, "--confirm", NEW])
        self.configs(NEW)
        saved = self.snapshot()
        self.execute([*cmd, "--check"])
        self.execute(cmd)
        self.env["TEST_IP"] = "10.0.0.1"
        self.execute(cmd, fail=True)
        self.stub("curl", "exit 28\n")
        self.execute([*cmd, "--confirm", OLD], fail=True)
        self.assertEqual(self.snapshot(), saved)

    @unittest.skipUnless(sys.platform == "linux", "Linux flock 和本机回环")
    @unittest.skipUnless(os.environ.get("HOWE_TEST_CLASH_RUNTIME"), "需提供审阅过的轻量计量版运行副本")
    def test_meter_worker_private_render_keeps_host_and_accounting(self):
        """用已审阅的异步下载服务验证私有快照. 只在合成订阅根目录内监听回环."""
        self.generate()
        runtime = Path(os.environ["HOWE_TEST_CLASH_RUNTIME"])
        for name in ("clash_subs.py", "clash_subs_serve.py", "clash_subs_stats.py",
                     "clash_host_meter.py", "clash_port_meter.py"):
            shutil.copyfile(runtime / name, self.base / name)
        worker = self.base / "clash_subs_serve.py"
        generator = self.base / "clash_subs.py"
        self.execute([sys.executable, generator, "--base", self.base, "ssh-direct",
                      "--observed", NEW, "--confirm", NEW])
        self.execute([sys.executable, generator, "--base", self.base, "pack-routes",
                      "--name", "test1", "--set", "ip", "vps"])
        expected = self.configs(NEW)
        ledger = self.base / "subs.yaml"
        data = yaml.safe_load(ledger.read_bytes())
        data["port_meter"] = {"sequence": 9}
        data["subscriptions"][0]["usage"]["period_bytes"] = 987
        put(ledger, data)
        before = ledger.read_bytes()
        for path, item in zip(self.outputs, expected):
            put(path, dict(item, rules=["MATCH,代理"]))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with subprocess.Popen([sys.executable, "-B", worker, "--base", self.base,
                               "--clash-subs", generator, "--stats-lock", self.base / ".stats.lock",
                               "--port", str(port)], stderr=subprocess.PIPE, env=self.env) as server:
            try:
                self.assertIn(b"listening", server.stderr.readline())
                def download(i):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn.request("GET", f"/sub/sample{i + 1}/clash.yaml")
                        response = conn.getresponse()
                        self.assertEqual(response.status, 200)
                        if i == 0:
                            self.assertIn("download=987;", response.getheader("Subscription-Userinfo"))
                        return yaml.safe_load(response.read())
                    finally:
                        conn.close()

                download(0)
                for _ in range(250):
                    if all(yaml.safe_load(path.read_bytes())["rules"] == doc["rules"]
                           for path, doc in zip(self.outputs, expected)):
                        break
                    time.sleep(0.08)
                for i, item in enumerate(expected):
                    self.assertEqual(download(i)["rules"], item["rules"])
                self.assertIn("DOMAIN-SUFFIX,ipify.org,VPS 节点", download(0)["rules"])
                self.assertNotIn("DOMAIN-SUFFIX,ipify.org,VPS 节点", download(1)["rules"])
                self.assertEqual(ledger.read_bytes(), before)
            finally:
                server.terminate()

    @unittest.skipUnless(sys.platform == "linux", "Linux flock 和本机回环")
    def test_serve_metering_and_noninteractive_render(self):
        self.generate()
        self.register(NEW)
        self.cli("edit", "test2", "--expire", "2001-01-01")
        self.cli("reset-period")
        self.cli("render", "--all")
        expected = self.configs(NEW)
        for path, item in zip(self.outputs, expected):
            put(path, dict(item, rules=["MATCH,代理"]))
        log = self.root / "nft.log"
        self.env["TEST_LOG"] = str(log)
        put(self.base / ".nft_state.yaml", {"counters": {"c-in-13443": 0}})
        self.stub("nft", """echo "$*" >> "$TEST_LOG"
case "$*" in
  "-j list table "*) echo '{"nftables":[{"counter":{"name":"c-in-13443","bytes":1073741824}}]}' ;;
  "-j list set "*) echo '{"nftables":[]}' ;;
esac
""")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        args = ["--base", self.base, "--clash-subs", GEN]
        with subprocess.Popen([sys.executable, SERVE, *args, "--stats-py", STATS, "--port", str(port)],
                              stderr=subprocess.PIPE, env=self.env) as server:
            try:
                self.assertIn(b"listening", server.stderr.readline())
                for i, endpoint in enumerate(("/sub/sample1/clash.yaml", "/sub/sample2")):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
                    try:
                        conn.request("GET", endpoint)
                        response = conn.getresponse()
                        self.assertEqual(response.status, 200)
                        actual = yaml.safe_load(response.read())
                        self.assertEqual(actual, yaml.safe_load(self.outputs[i].read_bytes()))
                        self.assertEqual(actual["rules"], expected[i]["rules"])
                        self.assertIn(("流量用完", "套餐已到期")[i], actual["proxies"][0]["name"])
                        used = (1073741824, 0)[i]
                        self.assertIn(f"download={used}; total=1073741824;",
                                      response.getheader("Subscription-Userinfo"))
                    finally:
                        conn.close()
                pending = self.base / ".clash-publish"
                pending.mkdir()
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
                try:
                    conn.request("GET", "/sub/sample1")
                    response = conn.getresponse()
                    self.assertEqual(response.status, 503)
                    self.assertNotIn(b"proxies", response.read())
                finally:
                    conn.close()
                    pending.rmdir()
            finally:
                server.terminate()
        self.configs(NEW)
        changes = [s for s in log.read_text().splitlines() if s.startswith("add element")]
        for port in ("13443", "13444"):
            self.assertIn(port, " ".join(changes))
        self.execute([sys.executable, STATS, *args])
        subs = yaml.safe_load((self.base / "subs.yaml").read_bytes())["subscriptions"]
        self.assertTrue(all(row["disabled"] for row in subs))
        for field in ("period_bytes", "total_bytes"):
            self.assertEqual(subs[0]["usage"][field], 1073741824)
        saved = [p.read_bytes() for p in self.outputs]
        self.host.unlink()
        self.execute([sys.executable, STATS, *args], fail=True)
        self.assertEqual([p.read_bytes() for p in self.outputs], saved)
