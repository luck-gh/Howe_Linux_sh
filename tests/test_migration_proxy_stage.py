"""离线验证代理保全验包、展开范围和私有交接."""

import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack"))
import migration_proxy_stage as proxy


TOKEN = "9" * 32
PRIVATE_PASSWORD = "fixture-only-private"


def archive(files, compressed=False):
    result = io.BytesIO()
    with tarfile.open(fileobj=result, mode="w:gz" if compressed else "w") as tar:
        for name, value in files.items():
            item = tarfile.TarInfo(name)
            if isinstance(value, str):
                item.type = tarfile.SYMTYPE
                item.linkname = value
                tar.addfile(item)
            else:
                item.size = len(value)
                tar.addfile(item, io.BytesIO(value))
    return result.getvalue()


def encoded(value):
    return json.dumps(value).encode()


@unittest.skipUnless(os.name == "posix", "需要 Linux 私有文件权限")
class ProxyStageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.artifact = base / "artifact.tar"
        self.seal = base / "artifact.tar.sha256"
        self.destination = base / "proxy-candidate"
        self.subscription = {
            "name": "account", "port": 55201, "password": PRIVATE_PASSWORD, "token": TOKEN,
            "disabled": False, "expire": "2099-12-31",
            "usage": {"period_bytes": 11, "total_bytes": 29, "period_started": "2026-12-01"},
        }

    def write_artifact(self, extra_clash=None, password=PRIVATE_PASSWORD, frps=True):
        inbound = {"type": "anytls", "listen_port": 55201,
                   "users": [{"name": "account", "password": password}],
                   "tls": {"enabled": True, "server_name": "edge.example.test",
                           "certificate_path": "/var/lib/caddy/example.crt", "key_path": "/var/lib/caddy/example.key"}}
        clash = {
            "clash/subs.yaml": encoded({"subscriptions": [self.subscription]}),
            "clash/nodes.yaml": encoded({"nodes": [
                {"server": "edge.example.test", "sni": "edge.example.test", "skip_cert_verify": False}
            ]}),
            f"clash/output/{TOKEN}/clash.yaml": encoded({
                "proxies": [{"type": "anytls", "port": 55201, "password": PRIVATE_PASSWORD}], "proxy-groups": []
            }),
            "clash/.nft_state.yaml": encoded({"counters": {"c-in-55201": 5, "c-out-55201": 7}}),
        }
        clash.update(extra_clash or {})
        routes = [
            {"match": [{"host": ["subscription.example.test"]}], "handle": [{"handler": "subroute", "routes": [
                {"handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": "127.0.0.1:13888"}]}]}
            ]}]},
            {"match": [{"host": ["ai.example.test"]}], "handle": []},
        ]
        files = {
            "clash.tar.gz": archive(clash, True),
            "singbox.tar.gz": archive({"sing-box/config.json": encoded({"inbounds": [inbound]})}, True),
            "caddy.tar.gz": archive({
                "opt/ai-stack/caddy/Caddyfile": b"source config\n",
                "etc/caddy/Caddyfile": "../../opt/ai-stack/caddy/Caddyfile",
                "var/lib/caddy/example.crt": b"cert\n", "var/lib/caddy/example.key": b"key\n",
            }, True),
            "caddy-live.json": encoded({"apps": {"http": {"servers": {"srv0": {"routes": routes}}}}}),
            "postgres/newapi.dump": b"not extracted",
        }
        if frps:
            files["frps.tar.gz"] = archive({
                "frp/frps.toml": b'bindPort = 17000\n[auth]\nmethod = "token"\ntoken = "secret"\n',
            }, True)
        scopes = dict.fromkeys(("clash", "singbox", "caddy"), "captured")
        scopes["frps"] = "captured" if frps else "not-present"
        files["preservation.json"] = encoded({
            "format": 1, "kind": "online-preservation", "final_clash_metering": False, "scope": scopes,
            "files": {name: {"sha256": hashlib.sha256(value).hexdigest(), "size": len(value)}
                      for name, value in files.items()},
        })
        payload = archive({"./" + name: value for name, value in files.items()})
        self.artifact.write_bytes(payload)
        self.seal.write_text(f"{hashlib.sha256(payload).hexdigest()}  artifact.tar\n")
        self.artifact.chmod(0o600)
        self.seal.chmod(0o600)

    def test_offline_staging_checks_cert_and_keeps_dns_private(self):
        self.write_artifact()
        with patch.object(proxy, "run_openssl", return_value=b"public key") as openssl:
            proxy.stage(self.artifact, self.destination)
        self.assertEqual(openssl.call_count, 4)
        args = openssl.call_args.args
        self.assertEqual(args[:2], ("verify", "-untrusted"))
        self.assertIn("edge.example.test", args)
        handoff = self.destination / "handoff.txt"
        self.assertEqual(handoff.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o700)
        text = handoff.read_text()
        for domain in ("edge.example.test", "subscription.example.test", "ai.example.test"):
            self.assertIn(domain, text)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(PRIVATE_PASSWORD, text)
        self.assertFalse((self.destination / "root/postgres").exists())
        self.assertTrue((self.destination / "root/etc/frp/frps.toml").exists())
        self.assertEqual((self.destination / "root/etc/caddy/Caddyfile").read_bytes(), b"source config\n")
        with self.assertRaises(proxy.StageError):
            proxy.stage(self.artifact, self.destination)

    def test_changed_transport_hash_is_rejected_before_staging(self):
        self.write_artifact()
        self.artifact.write_bytes(b"changed")
        with self.assertRaisesRegex(proxy.StageError, "摘要不匹配"):
            proxy.stage(self.artifact, self.destination)
        self.assertFalse(self.destination.exists())

    def test_valid_archive_outside_scope_is_rejected(self):
        self.write_artifact({"outside": b"not allowed"})
        with self.assertRaisesRegex(proxy.StageError, "超出 scope"):
            proxy.stage(self.artifact, self.destination)
        self.assertFalse(self.destination.exists())

    def test_symlink_to_sibling_scope_is_rejected(self):
        self.write_artifact({"clash/external": "../unrelated"})
        with self.assertRaisesRegex(proxy.StageError, "链接越出 scope"):
            proxy.stage(self.artifact, self.destination)
        self.assertFalse(self.destination.exists())

    def test_password_mismatch_reports_no_password_and_leaves_no_candidate(self):
        self.write_artifact(password="wrong")
        with self.assertRaisesRegex(proxy.StageError, "认证与订阅登记不一致") as error:
            proxy.stage(self.artifact, self.destination)
        self.assertNotIn(PRIVATE_PASSWORD, str(error.exception))
        self.assertFalse(self.destination.exists())

    def test_explicit_absent_frps_is_accepted(self):
        self.write_artifact(frps=False)
        with patch.object(proxy, "run_openssl", return_value=b"public key"):
            proxy.stage(self.artifact, self.destination)
        self.assertIn("not-present", (self.destination / "handoff.txt").read_text())
        self.assertFalse((self.destination / "root/etc/frp").exists())
