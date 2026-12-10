from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
import sys
import time
import unittest
from unittest.mock import call, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack"))
import clash_meter_release as release


class ReleaseTest(unittest.TestCase):
    def patch(self, name, **kwargs):
        replace = patch.object(release, name, **kwargs)
        self.addCleanup(replace.stop)
        return replace.start()

    def trial(self, http_failure=False):
        args = SimpleNamespace(independent_management_confirmed=True, backup_line_confirmed=True,
                               recovery_entry_delivered=True, rollback_minutes=20, expect_sha256="reviewed")
        record = {"phase": "prepared", "before": {"clash_subs.py": {"mode": 0o755}},
                  "deadline": time.monotonic() + 60}
        self.patch("release_lock", side_effect=nullcontext)
        self.patch("read_state", return_value=None)
        ops = self.patch("systemctl")
        self.patch("guard_active", side_effect=(False, True))
        self.patch("preflight", return_value=({"approval_sha256": "reviewed"}, {}, {"clash_subs.py": b"new"}))
        self.patch("prepare", return_value=record)
        self.patch("arm", side_effect=lambda record, _: record.update(phase="armed"))
        self.patch("parked_stats", side_effect=nullcontext)
        self.patch("live_digests")
        self.patch("save_outputs")
        writes = self.patch("atomic_write")
        self.patch("save_state", side_effect=lambda record, phase: record.update(phase=phase))
        self.patch("restore", side_effect=lambda record: record.update(phase="rolled_back"))
        self.patch("stop_guard")
        if http_failure:
            self.patch("http_ready", side_effect=release.ReleaseError("unavailable"))
        else:
            self.patch("http_ready")
        return args, record, ops, writes

    def test_trial_uses_guard_and_leaves_metering_timer_off(self):
        args, record, ops, writes = self.trial()
        self.assertEqual(release.apply(args)["phase"], "trial")
        release.arm.assert_called_once_with(record, 20)
        self.assertEqual(ops.call_args_list, [call("disable", "--now", release.TIMER),
                                            call("stop", release.SERVE), call("daemon-reload"),
                                            call("start", release.SERVE)])
        writes.assert_called_once_with(release.RUNTIME / "clash_subs.py", b"new", 0o755)
        release.stop_guard.assert_not_called()

    def test_http_failure_runs_local_rollback(self):
        args, record, _, _ = self.trial(http_failure=True)
        with self.assertRaisesRegex(release.ReleaseError, "unavailable"):
            release.apply(args)
        self.assertEqual(record["phase"], "rolled_back")
        release.restore.assert_called_once_with(record)
        release.stop_guard.assert_called_once()

    def test_enable_failure_after_confirmation_keeps_new_ledger_code(self):
        self.patch("release_lock", side_effect=nullcontext)
        record = {"phase": "trial", "transaction": "ref", "boot_id": "boot",
                  "deadline": time.monotonic() + 60}
        self.patch("BOOT_ID", read_text=lambda: "boot")
        self.patch("read_state", return_value=record)
        self.patch("live_digests")
        self.patch("http_ready")
        self.patch("guard_active", return_value=True)
        self.patch("parked_stats", side_effect=nullcontext)
        self.patch("save_state", side_effect=lambda record, phase: record.update(phase=phase))
        self.patch("systemctl", side_effect=release.ReleaseError("timer unavailable"))
        self.patch("stop_guard")
        self.patch("restore")
        confirmations = SimpleNamespace(original_urls_confirmed=True, mainland_client_confirmed=True)
        with self.assertRaisesRegex(release.ReleaseError, "timer unavailable"):
            release.accept(confirmations)
        self.assertEqual(record["phase"], "confirmed")
        self.assertEqual(release.rollback("ref")["automatic_rollback"], "ignored")
        release.restore.assert_not_called()
        release.stop_guard.assert_not_called()

    def test_rollback_leaves_outputs_after_concurrent_configuration_change(self):
        token = "a" * 32
        record = {"outputs": {token: None}, "protected": {"subs.yaml": "original"}}
        self.patch("output_entries", return_value=({"subs.yaml": "updated"}, [token]))
        file = self.patch("existing_output")
        self.assertEqual(release.restore_outputs(record), "preserved_after_config_change")
        self.assertNotIn(token, str(release.public_state(record)))
        file.assert_not_called()

    def test_rollback_restores_snapshots_when_protected_state_is_unchanged(self):
        token = "a" * 32
        content = b"existing subscription"
        metadata = {"sha256": release.digest(content), "mode": 0o600}
        record = {"transaction": "trial", "protected": {"subs.yaml": "unchanged"},
                  "outputs": {token: {**metadata, "file": "output-0.yaml"}}}
        self.patch("output_entries", return_value=(record["protected"], [token]))
        self.patch("existing_output", return_value=({"sha256": "trial"}, b"trial"))
        self.patch("checked_directory")
        self.patch("file_at", return_value=(metadata, content))
        write = self.patch("atomic_write")
        self.assertEqual(release.restore_outputs(record), "restored")
        write.assert_called_once_with(release.output_path(token), content, 0o600)

    def test_candidate_uses_exact_reviewed_unit_bytes_and_python_sources(self):
        candidates = release.candidate_files()
        self.assertEqual(set(candidates), {*release.SCRIPTS, *release.UNITS})
        self.assertEqual(candidates[release.TIMER], release.UNITS[release.TIMER].encode())


if __name__ == "__main__":
    unittest.main()
