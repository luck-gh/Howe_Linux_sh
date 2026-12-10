"""验证单个计量入口的独立期限、晚跑和失败重试。"""

from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack"))
from doc import clash_host_meter, clash_subs, clash_subs_stats as stats


class MeterScheduleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.now = datetime(2026, 12, 10, 0, tzinfo=timezone.utc)
        self.port = Mock(return_value={"enforcement": "applied"})
        self.host = Mock(return_value={"calibration_required": "not_calibrated"})
        self.tasks = (("subscription", timedelta(minutes=10), self.port),
                      ("host", timedelta(minutes=15), self.host))

    def run_at(self, minutes, **kwargs):
        return stats.collect_due(self.base, self.tasks, lambda: self.now + timedelta(minutes=minutes), **kwargs)

    def test_due_times_stay_separate_and_do_not_drift_after_missed_runs(self):
        state, errors = self.run_at(0)
        self.assertFalse(errors)
        self.assertEqual(state["subscription"]["next_due"], "2026-12-10T00:10:00+00:00")
        self.assertEqual(state["host"]["next_due"], "2026-12-10T00:15:00+00:00")
        self.run_at(11)
        self.assertEqual(self.port.call_count, 2)
        self.assertEqual(self.host.call_count, 1)
        state, errors = self.run_at(49)
        self.assertFalse(errors)
        self.assertEqual(self.port.call_count, 3)
        self.assertEqual(self.host.call_count, 2)
        self.assertEqual(state["subscription"]["next_due"], "2026-12-10T00:50:00+00:00")
        self.assertEqual(state["host"]["next_due"], "2026-12-10T01:00:00+00:00")

    def test_failed_limit_sync_does_not_block_host_or_erase_last_success(self):
        self.run_at(0)
        self.port.side_effect = ValueError("限额未生效")
        state, errors = self.run_at(15)
        self.assertEqual(errors, {"subscription": "限额未生效"})
        self.assertEqual(state["subscription"]["last_success"], "2026-12-10T00:00:00+00:00")
        self.assertEqual(state["host"]["last_success"], "2026-12-10T00:15:00+00:00")
        self.assertEqual(stats.schedule_state(self.base), state)
        self.port.side_effect = None
        state, errors = self.run_at(20)
        self.assertFalse(errors)
        self.assertIsNone(state["subscription"]["last_error"])

    def test_manual_settlement_preserves_future_due(self):
        self.run_at(0)
        state, errors = stats.collect_due(self.base, self.tasks[:1],
                                         lambda: self.now + timedelta(minutes=3), force=True)
        self.assertFalse(errors)
        self.assertEqual(state["subscription"]["next_due"], "2026-12-10T00:10:00+00:00")
        self.assertEqual(self.port.call_count, 2)
        self.assertEqual(self.host.call_count, 1)

    def test_status_uses_pending_ledger_after_an_interrupted_sync(self):
        self.run_at(0)
        (self.base / "subs.yaml").write_text(
            "subscriptions: []\nport_meter: {enforcement: pending, desired_ports: [13443]}\n",
            encoding="utf-8",
        )
        status = stats.report(self.base)
        self.assertEqual(status["subscription"]["last_result"]["enforcement"], "applied")
        self.assertEqual(status["current_enforcement"], {"state": "pending", "desired_ports": [13443]})

    def test_host_balance_is_only_the_first_howe_group_entry(self):
        def command(*args):
            parsed = clash_subs.build_parser().parse_args(["--base", str(self.base), *args])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(clash_subs.HANDLERS[parsed.cmd](parsed) or 0, 0)

        command("node-endpoint", "--init", "--server", "node.example.com")
        command("init")
        command("defaults", "--exit-ip-show-enabled", "off", "--quality-check-enabled", "off")
        template = Path(clash_subs.__file__).with_name("vps.yaml")
        (self.base / "template.yaml").write_bytes(template.read_bytes())
        expiry = (date.today() + timedelta(days=30)).isoformat()
        command("add", "Howe", "--port", "13443", "--expire", expiry)
        command("add", "Separate", "--port", "13444", "--expire", expiry)
        label = "[自建][整机] 剩余:68.00% (680.00 GB)"
        with patch.object(clash_host_meter, "balance_label", return_value=label) as host_label:
            command("render", "--all")
        host_label.assert_called_once_with(self.base)
        for row in clash_subs.read_subs(self.base):
            profile = clash_subs.load_yaml(clash_subs.output_path(self.base, row))
            vps = next(group["proxies"] for group in profile["proxy-groups"] if group["name"] == "VPS 节点")
            if row["name"] == "Howe":
                self.assertEqual(vps[0], label)
                self.assertEqual(vps.count(label), 1)
            else:
                self.assertNotIn(label, vps)
