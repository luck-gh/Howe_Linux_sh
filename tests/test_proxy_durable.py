"""使用临时事务目录验证代理升级的持久化、定时保护及恢复重入."""

import json
import os
from pathlib import Path
import stat
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
if sys.platform.startswith("linux"):
    import test_proxy_release as fixtures
    import proxy_release as release


@unittest.skipUnless(sys.platform.startswith("linux"), "需要 Linux")
class DurableProxyTests(unittest.TestCase):
    def setUp(self):
        # 只复用隔离环境, 不继承和重复发现原有测试方法.
        self.fx = fixtures.ProxyReleaseTests()
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        self.state = release.read_state()
        (self.fx.point / "timer-probe").touch()

    def test_state_is_synced_before_replace_then_directory_is_synced(self):
        events = []
        fsync, replace = os.fsync, os.replace
        current = self.fx.base / "current.json"
        updated = dict(self.state, phase="armed")

        def sync(fd):
            fsync(fd)
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                self.assertTrue(os.path.samefile(fd, self.fx.base))
                events.append("directory")
            else:
                self.assertEqual(json.loads(Path(f"/proc/self/fd/{fd}").read_bytes()), updated)
                events.append("file")

        def publish(src, dst):
            self.assertEqual(Path(dst), current)
            self.assertEqual(json.loads(current.read_bytes()), self.state)
            replace(src, dst)
            events.append("replace")

        with patch.object(release.os, "fsync", side_effect=sync), \
                patch.object(release.os, "replace", side_effect=publish):
            release.save(updated)
        self.assertEqual(events, ["file", "replace", "directory"])
        self.assertEqual(release.read_state(), updated)

    def test_failed_file_sync_preserves_previous_transaction(self):
        with patch.object(release.os, "fsync", side_effect=OSError("storage failed")), \
                self.assertRaises((OSError, release.PackageError)):
            release.save(dict(self.state, phase="applying"))
        self.assertEqual(release.read_state(), self.state)

    def test_damage_after_arming_prevents_binary_replacement(self):
        real_arm = release.arm

        def damage(state):
            real_arm(state)
            (self.fx.point / "sing-box.old").write_bytes(b"damaged")

        with patch.object(release, "arm", side_effect=damage) as arm, \
                self.assertRaises(release.PackageError):
            release.trial(self.state, "sing-box")
        arm.assert_called_once()
        self.fx.install.assert_not_called()

    def test_timer_must_have_a_plausible_next_trigger(self):
        now = int(time.time())
        for stamp in (b"n/a", f"@{now - 3600}".encode(), f"@{now + 86400}".encode()):
            with self.subTest(stamp=stamp):
                def command(*args, **kwargs):
                    if "NextElapseUSecRealtime" in args:
                        self.assertIn("--timestamp=unix", args)
                        return stamp
                    return self.fx.command(*args, **kwargs)

                with patch.object(release, "command", side_effect=command), \
                        self.assertRaises(release.PackageError):
                    release.trial(release.read_state(), "sing-box")
                self.fx.install.assert_not_called()
                self.assertEqual(release.read_state()["phase"], "prepared")

    def test_recovery_is_enabled_for_boot_without_starting_it(self):
        for name in ("sing-box", "caddy"):
            self.assertTrue(self.state["units"][name])
        release.trial(self.state, "sing-box")
        base = release.unit(self.state)
        service, timer = base + ".service", base + ".timer"
        text = (self.fx.units / service).read_text()
        self.assertIn("WantedBy=", text)
        self.assertIn(f"rollback --id {self.state['id']}", text)
        self.assertIn("Persistent=yes", (self.fx.units / timer).read_text())
        calls = [tuple(Path(arg).name for arg in c.args[2:])
                 for c in self.fx.command.call_args_list if c.args[1] == "systemctl"]
        self.assertTrue(any("enable" in args and service in args for args in calls))
        self.assertTrue(any("enable" in args and timer in args for args in calls))
        self.assertTrue(any(timer in args and ("--now" in args or "start" in args) for args in calls))
        for args in calls:
            if service in args:
                self.assertFalse({"start", "restart", "--now"}.intersection(args))

    def run_rollback(self, ident):
        with patch.object(sys, "argv", ["proxy_release.py", "rollback", "--id", ident]), \
                patch.object(release.os, "umask"), patch.object(release, "report"):
            release.main()

    def test_expired_task_cannot_roll_back_successor(self):
        release.trial(self.state, "sing-box")
        release.accept(self.state)
        successor = release.prepare(release.read_state(), self.fx.target)
        self.assertNotEqual(successor["id"], self.state["id"])
        (self.fx.base / successor["id"] / "timer-probe").touch()
        release.trial(successor, "caddy")
        before = release.read_state()
        self.fx.install.reset_mock()
        self.run_rollback(self.state["id"])
        self.fx.install.assert_not_called()
        self.assertEqual(release.read_state(), before)
        self.assertTrue((self.fx.units / (release.unit(successor) + ".timer")).is_file())

    def test_queued_recovery_after_accept_does_not_revert(self):
        release.trial(self.state, "sing-box")
        release.accept(self.state)
        self.fx.install.reset_mock()
        self.run_rollback(self.state["id"])
        self.fx.install.assert_not_called()
        self.assertEqual(release.read_state()["phase"], "accepted")

    def test_failed_rollback_can_retry_from_persisted_state(self):
        release.trial(self.state, "sing-box")
        self.fx.install.reset_mock()
        self.fx.install.side_effect = [release.PackageError("restore failed"), None]
        with self.assertRaises(release.PackageError):
            release.rollback(release.read_state())
        self.assertIn(release.read_state()["phase"], release.ACTIVE)
        for suffix in (".timer", ".service"):
            self.assertTrue((self.fx.units / (release.unit(self.state) + suffix)).exists())
        self.run_rollback(self.state["id"])
        self.assertEqual([call.args[1] for call in self.fx.install.call_args_list], ["old", "old"])
        self.assertEqual(release.read_state()["phase"], "rolled_back")
