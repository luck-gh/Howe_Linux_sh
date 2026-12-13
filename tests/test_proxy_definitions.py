"""代理恢复点的服务定义与中断重试测试. 仅访问临时目录."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack"))
if sys.platform.startswith("linux"):
    import proxy_release as release


@unittest.skipUnless(sys.platform.startswith("linux"), "需要 Linux")
class DefinitionTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.point = root / "backup"
        self.point.mkdir()
        self.unit = root / "caddy.service"
        self.unit.write_bytes(b"unit")
        self.drop = root / "caddy.service.d" / "override.conf"
        self.drop.parent.mkdir()
        self.target = self.drop.with_name(".original.conf")
        self.target.write_bytes(b"settings")
        self.target.chmod(0o640)
        self.drop.symlink_to(self.target)
        self.enterContext(patch.multiple(release, BASE=root, UNITS=root))
        self.command = self.enterContext(patch.object(release, "command"))
        self.listing = f"FragmentPath={self.unit}\nDropInPaths={self.drop}\n".encode()
        self.command.return_value = self.listing
        saved = release.save_definitions(self.point, "caddy")
        self.state = dict(id=self.point.name, units={"caddy": json.loads(json.dumps(saved))},
                          files={p.name: release.digest(p) for p in self.point.iterdir()})
        self.command.reset_mock()

    def test_restore_link_permissions_and_repeat_without_reloading(self):
        self.unit.write_bytes(b"new unit")
        self.target.write_bytes(b"new settings")
        self.target.chmod(0o600)
        with self.assertRaises(release.PackageError):
            release.verify_definitions(self.state, "caddy")
        self.assertTrue(release.restore_definitions(self.state, "caddy"))
        self.assertEqual(self.unit.read_bytes(), b"unit")
        self.assertTrue(self.drop.is_symlink())
        self.assertEqual(self.drop.read_bytes(), b"settings")
        self.assertEqual(self.drop.stat().st_mode & 0o777, 0o640)
        self.assertFalse(release.restore_definitions(self.state, "caddy"))
        self.assertEqual(sum(c.args[-1] == "daemon-reload" for c in self.command.call_args_list), 1)
        self.assertEqual({p.read_bytes() for p in self.point.glob("changed-*")}, {b"new unit", b"new settings"})

    def test_changed_or_unrelated_paths_never_overwrite(self):
        self.unit.write_bytes(b"current")
        other = self.drop.with_name("other.conf")
        other.write_bytes(b"other")
        self.command.return_value = self.listing.rstrip() + f" {other}\n".encode()
        with self.assertRaises(release.PackageError):
            release.restore_definitions(self.state, "caddy")
        self.command.return_value = self.listing
        for path in (other, self.unit):
            self.drop.unlink()
            self.drop.symlink_to(path)
            with self.assertRaises(release.PackageError):
                release.restore_definitions(self.state, "caddy")
        self.assertEqual(self.unit.read_bytes(), b"current")
        self.assertEqual(other.read_bytes(), b"other")
        self.assertFalse(any(self.point.glob("changed-*")))

    def test_rejects_corruption_before_first_write(self):
        self.unit.write_bytes(b"current")
        (self.point / "caddy.unit.1").write_bytes(b"corrupted")
        with self.assertRaises(release.PackageError):
            release.restore_definitions(self.state, "caddy")
        self.assertEqual(self.unit.read_bytes(), b"current")
        self.assertEqual(self.target.read_bytes(), b"settings")

    def test_incomplete_or_missing_definitions_are_rejected(self):
        for listing in (b"FragmentPath=\nDropInPaths=\n", b"DropInPaths=\n",
                        b"FragmentPath=caddy.service\nDropInPaths=\n"):
            self.command.return_value = listing
            with self.subTest(listing=listing), self.assertRaises(release.PackageError):
                release.verify_definitions(self.state, "caddy")
        self.command.return_value = self.listing
        self.target.unlink()
        with self.assertRaises(release.PackageError):
            release.restore_definitions(self.state, "caddy")
        self.assertTrue(self.drop.is_symlink())
        self.assertFalse(self.target.exists())

    def test_retry_after_interruption_before_daemon_reload(self):
        self.unit.write_bytes(b"new")
        self.command.side_effect = [self.listing, KeyboardInterrupt]
        with self.assertRaises(KeyboardInterrupt):
            release.restore_definitions(self.state, "caddy")
        self.assertEqual(self.unit.read_bytes(), b"unit")
        self.command.side_effect = None
        self.assertTrue(release.restore_definitions(self.state, "caddy"))
        self.assertEqual(sum(c.args[-1] == "daemon-reload" for c in self.command.call_args_list), 2)
        self.assertFalse(release.restore_definitions(self.state, "caddy"))
        self.assertEqual(len(list(self.point.glob("changed-*"))), 1)

    def test_caddy_requires_configured_package_and_matching_files(self):
        before = ["2.1.0", 123, "binary", "path", "digest"]
        state = dict(service="caddy", baseline={"caddy": before})
        with patch.object(release, "observe", return_value=[before[0], 987, *before[2:]]) as observe:
            for record in (b"install ok unpacked 2.1.0", b"install ok installed 2.2.0"):
                self.command.return_value = record
                self.assertFalse(release.restored(state))
            self.command.return_value = b"install ok installed 2.1.0"
            self.assertTrue(release.restored(state))
            observe.return_value[-1] = "changed"
            self.assertFalse(release.restored(state))
            observe.side_effect = release.PackageError("inode mismatch")
            self.assertFalse(release.restored(state))
