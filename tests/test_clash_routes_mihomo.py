"""仅在独立 Linux 网络命名空间内用真实 Mihomo 验证分流和 Fake-IP."""
import ipaddress
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest

import yaml


STACK = Path(__file__).resolve().parents[1] / "ai_stack"
CORE = os.environ.get("HOWE_TEST_MIHOMO")
GEO = os.environ.get("HOWE_TEST_MIHOMO_DIR")
GENERATOR = STACK / "doc/clash_subs.py"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def addr(host, port):
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        address = bytes([3, len(host)]) + host.encode("ascii")
    else:
        address = bytes([1 if ip.version == 4 else 4]) + ip.packed
    return address + struct.pack("!H", port)


def dns_query(port, host):
    question = b"".join(bytes([len(label)]) + label.encode("ascii") for label in host.split("."))
    data = struct.pack("!6H", 7, 0x0100, 1, 0, 0, 0) + question + b"\0\0\1\0\1"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.settimeout(4)
        client.sendto(data, ("127.0.0.1", port))
        answer = client.recv(1024)
    if answer[:2] != data[:2] or answer[6:8] != b"\0\1":
        raise AssertionError("Fake-IP DNS 未返回一条 A 记录")
    return str(ipaddress.IPv4Address(answer[-4:]))


@unittest.skipUnless(CORE and GEO, "需要隔离网络、Mihomo 可执行文件及离线 GEO 数据目录")
class MihomoTests(unittest.TestCase):
    def setUp(self):
        self.assertEqual({name for _, name in socket.if_nameindex()}, {"lo"}, "只允许在独立回环网络执行")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base = self.root / "clash"
        self.run_cli("init")
        self.run_cli("ssh-direct", "--observed", "1.1.1.1", "--confirm", "1.1.1.1")
        self.run_cli("defaults", "--exit-ip-show-enabled", "off", "--quality-check-enabled", "off")
        (self.base / "nodes.yaml").write_text(yaml.safe_dump({"nodes": [
            {"name": "test", "sni": "node.example.test", "server": "node.example.test"}]}))
        template = yaml.safe_load((STACK / "doc/vps.yaml").read_bytes())
        template["dns"]["nameserver-policy"] = {"vps.example.test": ["system"]}
        rules = template["rules"]
        rules[rules.index("DOMAIN,YOUR_SUB_DOMAIN,DIRECT")] = "DOMAIN-SUFFIX,example.test,DIRECT"
        (self.base / "template.yaml").write_text(yaml.safe_dump(template, allow_unicode=True))
        for index, flag in enumerate(("on", "off")):
            self.run_cli("add", f"sample{index}", "--token", f"sample{index}", "--port", str(13443 + index),
                         "--speed-group", flag, "--expire", "2099-12-31")
        self.run_cli("render", "--all")

    def run_cli(self, *args):
        subprocess.run([sys.executable, "-B", GENERATOR, "--base", self.base, *args],
                       check=True, stdout=subprocess.DEVNULL, timeout=25)

    def test_real_core_routes(self):
        for i, target in enumerate(("高速", "代理")):
            config = self.base / f"output/sample{i}/clash.yaml"
            subprocess.run([CORE, "-t", "-d", GEO, "-f", config], check=True, timeout=10)
            with self.subTest(speed=i == 0):
                self.check_routes(yaml.safe_load(config.read_bytes()), target)

    def check_routes(self, document, target):
        # 只用候选的原始 rules. 测试策略组的唯一成员是 REJECT, 不会连接真实出口.
        port = free_port()
        dns = free_port()
        self.assertNotEqual(port, dns)
        config = self.root / "test.yaml"
        config.write_text(yaml.safe_dump({
            "mode": "rule", "log-level": "debug", "mixed-port": port, "allow-lan": False,
            "dns": {"enable": True, "enhanced-mode": "fake-ip", "listen": f"127.0.0.1:{dns}",
                    "fake-ip-range": document["dns"]["fake-ip-range"], "nameserver": ["127.0.0.1:1"]},
            "proxy-groups": [{"name": group["name"], "type": "select", "proxies": ["REJECT"]}
                             for group in document["proxy-groups"]], "rules": document["rules"],
        }, allow_unicode=True))
        log = self.root / "core.log"
        with log.open("wb") as output, subprocess.Popen([CORE, "-d", GEO, "-f", config],
                                                      stdout=output, stderr=subprocess.STDOUT) as proc:
            try:
                endpoint = ("127.0.0.1", port)
                for _ in range(100):
                    try:
                        with socket.create_connection(endpoint, timeout=1):
                            break
                    except ConnectionRefusedError:
                        if proc.poll() is not None:
                            self.fail(log.read_text())
                        time.sleep(0.05)
                fake = dns_query(dns, "api.telegram.org")
                time.sleep(0.2)
                self.assertIn(ipaddress.ip_address(fake), ipaddress.ip_network("198.18.0.0/16"))
                for host in (fake, "www.youtube.com", "telegram.org", "new-telegram.test", "www.facebook.com",
                             "x.com", "cdninstagram.com", "91.108.5.3", "2001:b28:f23d::1"):
                    self.probe(log, endpoint, host, 443, target)
                for host in ("example.test", "vps.example.test", "telegram.example.test",
                             "eastmoneyfutures.com", "data.dfcfw.com", "remote.todesk.com",
                             "sunlogin.oray.com", "remote.oray.net", "relay.net.anydesk.com",
                             "router.teamviewer.com", "rs.rustdesk.com", "raylink.live"):
                    self.probe(log, endpoint, host, 443, "DIRECT")
                for host in ("t.me", "telegra.ph", "telesco.pe", "tdesktop.com", "autodesk.com",
                             "toray.com", "17.20.0.10", "100.100.0.1", "224.9.8.7"):
                    self.probe(log, endpoint, host, 443, "代理")
                for host, udp in (("224.0.0.251", 5353), ("224.0.0.252", 5355), ("239.255.255.250", 1900)):
                    self.probe(log, endpoint, host, udp, "DIRECT", udp=True)
            finally:
                proc.terminate()
                proc.wait(timeout=5)

    def probe(self, log, endpoint, host, port, target, udp=False):
        tail = log.stat().st_size
        with socket.create_connection(endpoint, timeout=3) as client:
            client.sendall(b"\x05\x01\x00")
            self.assertEqual(client.recv(2), b"\x05\x00")
            if udp:
                client.sendall(b"\x05\x03\x00" + addr("0.0.0.0", 0))
                response = client.recv(32)
                self.assertEqual(response[:2], b"\x05\x00")
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as datagram:
                    datagram.sendto(b"\0\0\0" + addr(host, port) + b"test", endpoint)
            else:
                client.sendall(b"\x05\x01\x00" + addr(host, port))
                client.recv(30)
                client.sendall(b"test")
            for _ in range(175):
                output = log.read_bytes()[tail:].decode(errors="replace")
                # 隔离网络没有外部 DNS. 直连会记录命中的规则后才尝试解析.
                if target == "DIRECT" and not udp:
                    if any("dial DIRECT (match Domain" in line and f"--> {host}:{port} " in line
                           for line in output.splitlines()):
                        return
                elif ("using " + target) in output:
                    return
                time.sleep(0.04)
            self.fail(f"{host} 未命中 {target}，日志 {output[-850:]}")


if __name__ == "__main__":
    unittest.main()
