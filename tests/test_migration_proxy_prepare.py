"""隔离核验目标代理保护包及自带恢复工具."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack"))

if os.name == "posix":
    import migration_proxy_prepare as proxy


@unittest.skipUnless(os.name == "posix", "需要 Linux 文件权限与 flock")
class ProxyPrepareTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.root = base / "host"
        self.package = base / "recovery"
        self.candidate = base / "candidate"
        self.candidate.mkdir(mode=0o700)
        handoff = self.candidate / "handoff.txt"
        handoff.write_text("private source handoff\n")
        handoff.chmod(0o600)
        self.put("etc/machine-id", "test-target")
        self.put("opt/ai-stack/clash/subs.yaml", "secret-token")
        self.put("opt/ai-stack/clash/.nft_state.yaml", "existing counter")
        self.put("etc/sing-box/config.json", "existing inbound")
        self.put("opt/ai-stack/caddy/Caddyfile", "existing caddy routes")
        self.put("etc/systemd/system/sing-box.service.d/local.conf", "existing override")
        self.put("etc/ssh/sshd_config", "outside proxy scope")
        self.put("etc/nftables.conf", "outside proxy scope")
        entry = self.root / "etc/caddy/Caddyfile"
        entry.parent.mkdir()
        entry.symlink_to("/opt/ai-stack/caddy/Caddyfile")
        self.state = {
            "units": {"sing-box.service": {"ActiveState": "active", "UnitFileState": "enabled"}},
            "nft": {"nftables": [{"table": {"name": "clash_subs"}}, {"counter": {"bytes": 123}}]},
            "caddy": {"etag": "current-etag", "config": {"apps": {}}},
        }

    def put(self, path, text):
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def prepare(self):
        proxy.prepare(self.candidate, self.package, host_root=self.root, inspect=lambda: self.state)

    def test_preserves_target_units_caddy_and_metering_in_private_package(self):
        self.prepare()
        self.assertEqual(self.package.stat().st_mode & 0o777, 0o700)
        manifest = proxy.verify(self.package, self.root / "etc/machine-id")
        self.assertEqual(len(manifest["files"]), len(proxy.PACKAGE_FILES))
        state = json.loads((self.package / "target-state.json").read_text())
        self.assertEqual(state["nft"], self.state["nft"])
        self.assertEqual(state["caddy"], self.state["caddy"])
        self.assertFalse(state["tail_metering_final"])
        preview = self.package / "preview"
        preview.mkdir(mode=0o700)
        proxy.restore_directory(self.package, preview)
        self.assertEqual((preview / "etc/caddy/Caddyfile").read_text(), "existing caddy routes")
        self.assertEqual((preview / "opt/ai-stack/clash/.nft_state.yaml").read_text(), "existing counter")
        self.assertTrue((preview / "etc/systemd/system/sing-box.service.d/local.conf").is_file())
        self.assertFalse((preview / "etc/ssh").exists())
        self.assertFalse((preview / "etc/nftables.conf").exists())
        self.assertEqual(os.readlink(self.root / "etc/caddy/Caddyfile"), "/opt/ai-stack/caddy/Caddyfile")

    def test_tampered_recovery_file_or_machine_is_rejected(self):
        self.prepare()
        with self.assertRaisesRegex(proxy.PrepareError, "另一台"):
            proxy.verify(self.package, self.root / "etc/nftables.conf")
        (self.package / "target-state.json").write_text("{}")
        with self.assertRaisesRegex(proxy.PrepareError, "摘要不匹配"):
            proxy.verify(self.package, self.root / "etc/machine-id")

    def test_external_absolute_symlink_is_rejected(self):
        entry = self.root / "etc/caddy/Caddyfile"
        entry.unlink()
        entry.symlink_to("/etc/ssh/sshd_config")
        with self.assertRaisesRegex(proxy.PrepareError, "保全范围外"):
            self.prepare()
        self.assertFalse(self.package.exists())

    def test_portable_recovery_check_is_safe_default(self):
        self.put("etc/machine-id", Path("/etc/machine-id").read_text())
        self.prepare()
        outcome = subprocess.run(["bash", str(self.package / "restore.sh")],
                                 check=False, capture_output=True, text=True, timeout=15)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        self.assertEqual(outcome.stdout.strip(), "PROXY_TARGET_RECOVERY_CHECK_OK")
        self.assertFalse((self.package / "preview").exists())

    def test_reads_caddy_without_unpublished_dependencies(self):
        connection = Mock()
        response = connection.getresponse.return_value
        response.status = 200
        response.getheader.return_value = "fixture-etag"
        response.read.return_value = b'{"apps": {}}'
        with patch.object(proxy.http.client, "HTTPConnection", return_value=connection) as http:
            self.assertEqual(proxy.read_live_caddy(), {"config": {"apps": {}}, "etag": "fixture-etag"})
        http.assert_called_once_with("127.0.0.1", 2019, timeout=10)
        connection.request.assert_called_once_with("GET", "/config/")
        connection.close.assert_called_once()

    def test_refuses_to_read_caddy_error_body(self):
        connection = Mock()
        response = connection.getresponse.return_value
        response.status = 403
        with patch.object(proxy.http.client, "HTTPConnection", return_value=connection):
            with self.assertRaises(proxy.PrepareError):
                proxy.read_live_caddy()
        response.read.assert_not_called()
