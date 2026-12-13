"""代理升级保护的隔离回归. 不调用系统服务, 不访问生产配置."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack"))
if os.name == "posix":
    import proxy_release as release


@unittest.skipUnless(os.name == "posix", "需要 Linux")
class ProxyReleaseTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.units = self.base / "units"
        self.units.mkdir()
        configs = {n: self.base / n for n in ("sing-box", "caddy")}
        for path in configs.values():
            path.write_bytes(b"config")
        self.live = {n: ["1.0.0", 123, "digest", str(p), release.digest(p)] for n, p in configs.items()}
        self.target = {n: "1.1.0" for n in configs}
        self.enterContext(patch.multiple(release, BASE=self.base, CONFIGS=configs, UNITS=self.units))
        self.snapshot = self.enterContext(patch.object(release, "baseline", return_value=self.live))
        self.enterContext(patch.object(release, "observe", side_effect=self.live.__getitem__))
        def definitions(name):
            path = self.base / (name + ".service")
            if not path.exists():
                path.write_bytes(b"original")
            return [(path, path.read_bytes())]

        self.enterContext(patch.object(release, "definitions", side_effect=definitions))
        self.command = self.enterContext(patch.object(release, "command"))
        self.command.side_effect = lambda *args: (
            f"@{release.read_state()['deadline']}".encode() if "NextElapseUSecRealtime" in args else b"")
        self.install = self.enterContext(patch.object(release, "install"))
        self.targets = [("0.0.0.0", 443, "proxy.test")]
        self.endpoints = self.enterContext(patch.object(release, "endpoints", return_value=self.targets))
        self.health = self.enterContext(patch.object(release, "health", return_value=456))
        self.restored = self.enterContext(patch.object(release, "restored", return_value=False))
        self.verify = self.enterContext(patch.object(release.packages, "verify"))
        self.stage = self.enterContext(patch.object(release.packages, "stage", side_effect=self.make_files))
        self.state = release.prepare(release.read_state(), self.target)
        self.point = self.base / self.state["id"]

    @staticmethod
    def make_files(point, current, target):
        for file in ("sing-box.old", "sing-box.new", "caddy.old.deb", "caddy.new.deb"):
            (point / file).write_bytes(b"binary")

    def test_prepare_and_manual_rollback_are_inert(self):
        state = release.read_state()
        release.rollback(state)
        self.assertEqual(state, self.state)
        self.assertEqual(release.prepare(state, self.target), state)
        self.stage.assert_called_once()
        self.verify.assert_called()
        self.install.assert_not_called()
        self.assertEqual(list(self.units.iterdir()), [])
        self.command.assert_called_once()
        self.assertEqual(self.command.call_args.args[1:3], ("systemd-analyze", "verify"))

    def test_rehearsal_can_only_touch_marker(self):
        release.rehearse(self.state)
        self.assertEqual(self.command.call_args.args[-2:], ("/usr/bin/touch", self.point / "timer-probe"))
        self.assertEqual(release.read_state()["phase"], "prepared")
        self.install.assert_not_called()

    def test_missing_probe_or_changed_binary_refuses_trial(self):
        with self.assertRaises(release.PackageError):
            release.trial(self.state, "sing-box")
        (self.point / "timer-probe").touch()
        (self.point / "sing-box.old").write_bytes(b"changed")
        with self.assertRaises(release.PackageError):
            release.trial(self.state, "sing-box")
        self.install.assert_not_called()

    def test_baseline_drift_stops_before_timer(self):
        (self.point / "timer-probe").touch()
        self.snapshot.return_value = {}
        with self.assertRaises(release.PackageError):
            release.trial(self.state, "caddy")
        self.assertEqual(release.read_state()["phase"], "prepared")
        self.install.assert_not_called()

    def test_arm_failure_prevents_first_write(self):
        (self.point / "timer-probe").touch()
        self.command.side_effect = None
        self.command.return_value = b"n/a"
        with self.assertRaises(release.PackageError):
            release.trial(self.state, "sing-box")
        self.assertEqual(release.read_state()["phase"], "prepared")
        self.assertEqual(list(self.units.iterdir()), [])
        release.rollback(self.state)
        self.install.assert_not_called()

    def test_unhealthy_baseline_never_arms_or_installs(self):
        (self.point / "timer-probe").touch()
        self.health.side_effect = release.PackageError("old listener missing")
        with self.assertRaisesRegex(release.PackageError, "old listener"):
            release.trial(self.state, "sing-box")
        self.assertEqual(release.read_state()["phase"], "prepared")
        self.assertEqual(list(self.units.iterdir()), [])
        self.install.assert_not_called()

    def test_bad_candidate_reuses_original_endpoints_to_verify_rollback(self):
        (self.point / "timer-probe").touch()
        self.health.side_effect = [123, release.PackageError("bad certificate"), 789]
        with self.assertRaisesRegex(release.PackageError, "bad certificate.*旧版复验通过"):
            release.trial(self.state, "sing-box")
        self.endpoints.assert_called_once_with("sing-box")
        self.assertEqual([c.args[1] for c in self.health.call_args_list], [self.targets] * 3)
        self.assertEqual([c.args[2] for c in self.health.call_args_list], ["1.0.0", "1.1.0", "1.0.0"])
        self.assertEqual([c.args[1] for c in self.install.call_args_list], ["new", "old"])
        self.assertEqual(release.read_state()["phase"], "rolled_back")

    def test_failed_restore_check_keeps_recovery_available(self):
        (self.point / "timer-probe").touch()
        self.health.side_effect = [123, release.PackageError("down"), release.PackageError("still down")]
        with self.assertRaisesRegex(release.PackageError, "down.*回退或复验失败.*still down"):
            release.trial(self.state, "sing-box")
        self.assertEqual(release.read_state()["phase"], "applying")
        self.assertTrue(list(self.units.glob("*.timer")))

    def test_interrupted_trial_uses_persisted_point_only_once(self):
        (self.point / "timer-probe").touch()
        with patch.object(release, "install", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                release.trial(self.state, "sing-box")
        state = release.read_state()
        self.assertEqual(state["phase"], "applying")
        service, = self.units.glob("*.service")
        self.assertIn(f"{self.point}/proxy_release.py rollback --id {state['id']}", service.read_text())
        release.rollback(state)
        release.rollback(release.read_state())
        self.install.assert_called_once_with(state, "old")
        self.assertEqual(release.read_state()["phase"], "rolled_back")

    def test_wait_running_retries_transient_startup_errors(self):
        stable = ("1.1.0", 456)
        for error in (release.PackageError("starting"), FileNotFoundError("missing process")):
            with self.subTest(error=type(error).__name__), \
                    patch.object(release, "running", side_effect=[error, stable, stable]) as running, \
                    patch.object(release.time, "sleep") as sleep:
                release.wait_running("sing-box", "1.1.0")
                self.assertEqual(running.call_count, 3)
                self.assertEqual(sleep.call_count, 2)

    def test_wait_running_stops_after_deadline(self):
        with patch.object(release, "running", side_effect=release.PackageError("stopped")) as running, \
                patch.object(release.time, "monotonic", side_effect=[0, 1, 3600]), \
                patch.object(release.time, "sleep") as sleep:
            with self.assertRaises(release.PackageError):
                release.wait_running("sing-box", "1.1.0")
            self.assertEqual(running.call_count, 2)
            sleep.assert_called_once()

    def test_rollback_completes_without_restarting_already_restored_service(self):
        (self.point / "timer-probe").touch()
        release.trial(self.state, "sing-box")
        self.install.reset_mock()
        self.restored.return_value = True
        release.rollback(self.state)
        self.restored.assert_called_once_with(self.state)
        self.health.assert_called_with("sing-box", self.targets, "1.0.0",
                                       self.live["sing-box"][3:], watch=True)
        self.install.assert_not_called()
        self.assertEqual(release.read_state()["phase"], "rolled_back")
        self.assertEqual(list(self.units.iterdir()), [])

    def test_failed_upgrade_restores_original(self):
        (self.point / "timer-probe").touch()
        self.install.side_effect = [release.PackageError("candidate failed"), None]
        with self.assertRaises(release.PackageError):
            release.trial(self.state, "caddy")
        self.assertEqual([c.args[1] for c in self.install.call_args_list], ["new", "old"])
        self.assertEqual(release.read_state()["phase"], "rolled_back")

    def test_config_recovery_preserves_symlink_and_keeps_changed_copy(self):
        path = release.CONFIGS["caddy"]
        target = path.with_suffix(".real")
        path.rename(target)
        path.symlink_to(target)
        self.state["baseline"]["caddy"][3] = str(target)
        target.write_bytes(b"drift")
        release.restore_config(self.state, "caddy")
        self.assertTrue(path.is_symlink())
        self.assertEqual(path.read_bytes(), b"config")
        saved, = self.point.glob("changed-*")
        self.assertEqual(saved.read_bytes(), b"drift")

    def test_report_keeps_transaction_when_service_down(self):
        with patch.object(release, "observe", side_effect=[release.PackageError("stopped"), self.live["caddy"]]), \
                patch("builtins.print") as report:
            release.report(self.state)
        self.assertIn('"unhealthy": ["sing-box"]', report.call_args.args[0])
        self.assertIn(self.state["id"], report.call_args.args[0])

    def test_accept_failure_immediately_rolls_back(self):
        (self.point / "timer-probe").touch()
        release.trial(self.state, "caddy")
        self.health.side_effect = [release.PackageError("TLS failed"), 789]
        with self.assertRaisesRegex(release.PackageError, "TLS failed.*已回退"):
            release.accept(release.read_state())
        self.assertEqual(release.read_state()["phase"], "rolled_back")

    def test_accept_rechecks_trial_pid_and_version(self):
        (self.point / "timer-probe").touch()
        release.trial(self.state, "caddy")
        release.accept(self.state)
        self.health.assert_called_with("caddy", self.targets, "1.1.0", self.live["caddy"][3:], pid=456)
        release.rollback(release.read_state())
        self.install.assert_called_once_with(self.state, "new")
        self.assertEqual(release.read_state()["phase"], "accepted")

    def test_cli_refuses_omitted_confirmation_flags(self):
        for args in (["trial", "--service", "sing-box"], ["accept"]):
            with patch.object(sys, "argv", ["proxy_release.py", *args, "--id", self.state["id"]]), \
                    patch("sys.stderr"), self.assertRaises(SystemExit) as error:
                release.main()
            self.assertEqual(error.exception.code, 2)
        self.install.assert_not_called()


@unittest.skipUnless(os.name == "posix", "需要 Linux")
class HealthTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve()
        self.enterContext(patch.object(release, "CONFIGS", {"caddy": path}))
        self.config = [str(path), release.digest(path)]
        self.running = self.enterContext(patch.object(release, "running", return_value=("1.0.0", 123)))
        self.probe = self.enterContext(patch.object(release, "probe"))
        self.real_watch = release.watch_process
        self.watch = self.enterContext(patch.object(release, "watch_process"))

    def check(self):
        return release.health("caddy", [("*", 443, "proxy.test")], "1.0.0", self.config, watch=True)

    def test_zero_traffic_checks_all_endpoints_twice(self):
        self.assertEqual(self.check(), 123)
        self.watch.assert_called_once_with("caddy", 123, 30)
        self.assertEqual(self.probe.call_count, 2)

    def test_restart_during_observation_fails(self):
        self.running.side_effect = [("1.0.0", 123)] * 2 + [("1.0.0", 456)]
        with self.assertRaisesRegex(release.PackageError, "进程已更换"):
            self.check()

    def test_exit_during_observation_fails(self):
        self.running.side_effect = [("1.0.0", 123)] * 2 + [release.PackageError("stopped")]
        with self.assertRaisesRegex(release.PackageError, "stopped"):
            self.check()

    def test_wrong_version_or_config_fails_before_probe(self):
        self.running.return_value = ("1.1.0", 123)
        with self.assertRaisesRegex(release.PackageError, "版本"):
            self.check()
        self.running.return_value = ("1.0.0", 123)
        self.config[1] = "changed"
        with self.assertRaisesRegex(release.PackageError, "配置"):
            self.check()
        self.probe.assert_not_called()

    def test_config_changed_while_checking_tls_is_rejected(self):
        self.probe.side_effect = lambda *args: self.config.__setitem__(1, "stale")
        with self.assertRaisesRegex(release.PackageError, "配置"):
            self.check()

    def test_actual_process_exit_wakes_observer(self):
        with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
            with self.assertRaisesRegex(release.PackageError, "进程退出"):
                self.real_watch("caddy", child.pid, 3)
