"""FRPS 独立迁移回归，使用本地模拟进程和文件."""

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

if os.name == "posix":
    import migration_frps as frp


CONFIG = b'bindPort = 17000\n[auth]\nmethod = "token"\ntoken = "private-test"\n[log]\nto = "/var/log/frps.log"\n'
UNIT = b"""[Unit]
Description=FRPS fixture
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
ExecStart=/usr/local/bin/frps -c /etc/frp/frps.toml
Restart=on-failure
RestartSec=5s
LimitNOFILE=1048576
[Install]
WantedBy=multi-user.target
"""


def packed(files, compressed=False):
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz" if compressed else "w") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return body.getvalue()


@unittest.skipUnless(os.name == "posix", "需要 Linux 文件锁和路径权限")
class FRPSMigrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)

    def test_signed_frps_scope_matches_actual_source_unit(self):
        files = {
            frp.UNIT_FILE: b"# /etc/systemd/system/frps.service\n" + UNIT,
            "frps.tar.gz": packed({"frp/frps.toml": CONFIG, "systemd/system/frps.service": UNIT}, True),
        }
        files["preservation.json"] = json.dumps({
            "format": 1, "kind": "online-preservation", "scope": {"frps": "captured"},
            "files": {name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                      for name, data in files.items()},
        }).encode()
        artifact = self.base / "artifact.tar"
        seal = self.base / "artifact.tar.sha256"
        artifact.write_bytes(packed({f"./{name}": data for name, data in files.items()}))
        seal.write_text(f"{frp.sha(artifact.read_bytes())}  artifact.tar\n")
        artifact.chmod(0o600)
        seal.chmod(0o600)
        config, unit = frp.source_files(artifact)
        self.assertEqual(config, CONFIG)
        self.assertEqual(frp.candidate_shape(config, unit), 17000)

    def test_rejects_unreviewed_listener_and_unit_command(self):
        with self.assertRaises(frp.FRPError):
            frp.candidate_shape(b"vhostHTTPPort = 29999\n" + CONFIG, UNIT)
        with self.assertRaises(frp.FRPError):
            frp.candidate_shape(CONFIG, UNIT.replace(b"Type=simple", b"Type=simple\nExecStartPre=/bin/true"))

    def test_target_listener_is_checked_against_actual_frps_pid(self):
        output = b'LISTEN 0 32 0.0.0.0:17000 0.0.0.0:* users:(("frps",pid=501,fd=7))\n'
        with patch.object(frp, "command", return_value=output):
            frp.listener(17000, "501", required=True)
            with self.assertRaises(frp.FRPError):
                frp.listener(17000, "502")

    def test_failed_launch_restores_target_files_and_runs_only_frps_units(self):
        host, package = self.base / "host", self.base / "package"
        host.mkdir()
        package.mkdir()
        config, unit = host / "frps.toml", host / "frps.service"
        config.write_bytes(b"previous config")
        unit.write_bytes(b"previous unit")
        files = {"frps.toml": CONFIG, "frps.service": UNIT,
                 "before.toml": config.read_bytes(), "before.service": unit.read_bytes()}
        for name, body in files.items():
            (package / name).write_bytes(body)
        record = {"port": 17000, "version": "0.68.1", "before_active": True, "before_enabled": True,
                  "files": {name: frp.sha(body) for name, body in files.items()}}
        facts = {"ActiveState": "active", "UnitFileState": "enabled", "LoadState": "loaded", "MainPID": "501"}
        with patch.multiple(frp, CONFIG=config, UNIT=unit), patch.object(frp, "target_state", return_value=facts), \
                patch.object(frp, "listener"), patch.object(frp, "command", return_value=b"0.68.1") as command, \
                patch.object(frp, "wait_running", side_effect=frp.FRPError("launch failed")):
            with self.assertRaisesRegex(frp.FRPError, "已按回退点恢复"):
                frp.apply(package, record)
        self.assertEqual(config.read_bytes(), b"previous config")
        self.assertEqual(unit.read_bytes(), b"previous unit")
        self.assertEqual((package / "phase").read_bytes(), b"restored")
        systemctl = [call.args[2:] for call in command.call_args_list if call.args[1] == "systemctl"]
        self.assertTrue(systemctl)
        self.assertTrue(all(args == ("daemon-reload",) or args[-1] == "frps" for args in systemctl))
