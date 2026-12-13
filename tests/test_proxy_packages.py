"""代理软件包准备测试, 使用合成软件包和模拟命令."""

import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack"))
import proxy_packages as packages


class ProxyPackagesTests(unittest.TestCase):
    def test_sing_box_uses_exact_release_asset_and_checks_digest(self):
        version = "1.14.9"
        folder = f"sing-box-{version}-linux-amd64"
        name = f"{folder}.tar.gz"
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as bundle:
            binary = tarfile.TarInfo(f"{folder}/sing-box")
            binary.size = 3
            bundle.addfile(binary, io.BytesIO(b"new"))
        data = archive.getvalue()
        url = f"{packages.RELEASE}/v{version}/{name}"
        metadata = {
            "tag_name": f"v{version}", "draft": False, "prerelease": False,
            "assets": [{
                "name": name, "browser_download_url": url, "size": len(data),
                "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            }],
        }
        with patch.object(packages, "fetch", side_effect=[json.dumps(metadata).encode(), data]) as fetch:
            self.assertEqual(packages.sing_box_binary(version), b"new")
            self.assertEqual(fetch.call_args_list, [call(f"{packages.API}/v{version}", 1 << 20), call(url, len(data))])
        with patch.object(packages, "fetch", side_effect=[json.dumps(metadata).encode(), b"x" * len(data)]):
            with self.assertRaisesRegex(packages.PackageError, "SHA256"):
                packages.sing_box_binary(version)

    def test_caddy_download_uses_temporary_path_and_apt_digest(self):
        version = "2.11.9"
        data = b"mock deb"
        expected = hashlib.sha256(data).hexdigest()

        def command(label, *args, cwd=None):
            if args[0] == "apt-cache":
                return f"Version: {version}\nArchitecture: amd64\nSHA256: {expected}\n".encode()
            self.assertEqual(args, ("apt-get", "download", f"caddy={version}"))
            (Path(cwd) / f"caddy_{version}_amd64v1.deb").write_bytes(data)

        with tempfile.TemporaryDirectory() as cache, patch.object(packages, "APT_ARCHIVES", Path(cache)):
            with patch.object(packages, "command", side_effect=command):
                self.assertEqual(packages.caddy_package(version), data)
            self.assertEqual(list(Path(cache).iterdir()), [])

    def test_rejects_wrong_version_before_config_validation(self):
        with patch.object(packages, "command", return_value=b"sing-box version 1.13.16\n") as command:
            with self.assertRaises(packages.PackageError):
                packages.verify_binary(Path("sing-box.new"), "1.14.9", sing_box=True)
            command.assert_called_once()

    def test_checks_caddy_config_with_extracted_binary(self):
        candidate = Path("staged/usr/bin/caddy")
        with patch.object(packages, "command", side_effect=[b"v2.11.9 synthetic\n", b""]) as command:
            packages.verify_binary(candidate, "2.11.9", sing_box=False)
            self.assertEqual(command.call_args_list[1], call(
                "验证 Caddy 配置", candidate, "validate", "--config", "/etc/caddy/Caddyfile",
                cwd="/etc/caddy",
            ))


if __name__ == "__main__":
    unittest.main()
