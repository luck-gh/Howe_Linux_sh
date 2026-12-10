from contextlib import nullcontext, redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack" / "doc"))
import clash_host_meter as meter


START = datetime(2026, 12, 1, tzinfo=timezone.utc)
RESET = datetime(2027, 1, 1, tzinfo=timezone.utc)
SAMPLE = START + timedelta(days=9)
STEP = timedelta(minutes=10)
ESTIMATE_RESET_DATE = date(2027, 1, 9)
ESTIMATE_CUTOFF = datetime(2027, 1, 8, 10, tzinfo=timezone.utc)


class HostMeterTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        if os.name != "posix":
            for patch in (mock.patch.object(meter, "_writer", side_effect=lambda _: nullcontext()),
                          mock.patch.object(meter, "_sync_directory")):
                patch.start()
                self.addCleanup(patch.stop)

    def sample(self, now, rx, tx, *, boot="boot1", boot_at=START, index=2, identity="device1"):
        snapshot = {"sampled_at": now.isoformat(), "boot_id": boot, "boot_at": boot_at.isoformat(),
                    "interface": "eth0", "ifindex": index, "identity": identity,
                    "rx_bytes": rx, "tx_bytes": tx}
        with mock.patch.object(meter, "_read_sample", return_value=snapshot):
            return meter.settle(self.base, now)

    def calibrate(self, at=SAMPLE, **changes):
        options = {"sampled_at": at, "used_bytes": 320_000_000_000, "quota_bytes": 10**12,
                   "unit": "GB", "direction": "both", "period_start": START, "next_reset": RESET,
                   "timezone_name": "UTC"}
        return meter.calibrate(self.base, **(options | changes))

    def estimate(self, at=SAMPLE, **changes):
        options = {"sampled_at": at, "used_bytes": 45_500_000_000, "quota_bytes": 10**12,
                   "unit": "GB", "direction": "both", "reset_date": ESTIMATE_RESET_DATE}
        return meter.estimate(self.base, **(options | changes))

    def test_estimate_credits_both_directions_from_same_latest_sample(self):
        self.sample(SAMPLE, 441_053_000_000, 10_000_000)
        same_instant = SAMPLE.astimezone(timezone(timedelta(hours=8)))
        with mock.patch.object(meter, "_read_sample") as read:
            self.estimate(at=same_instant)
            self.estimate()
            read.assert_not_called()
        baseline = meter.status(self.base, SAMPLE)
        self.assertEqual(baseline["period"]["estimate_reset_date"], "2027-01-09")
        self.assertIsNone(baseline["period"].get("start"))
        self.assertIsNone(baseline["period"].get("end"))
        self.assertIsNone(baseline["period"].get("timezone"))
        self.assertEqual(baseline["sampled_at"], SAMPLE.isoformat())
        self.assertEqual(baseline["remaining_bytes"], 954_500_000_000)
        self.assertRegex(meter.balance_label(self.base, SAMPLE),
                         r"^\[自建\]\[整机\] 剩余约:95\.45% \(954\.50? GB\)")

        current = self.sample(SAMPLE + STEP, 441_553_000_000, 1_510_000_000)
        self.assertEqual(current["remaining_bytes"], 952_500_000_000)
        label = meter.balance_label(self.base, SAMPLE + STEP)
        self.assertRegex(label, r"^\[自建\]\[整机\] 剩余约:95\.25% \(952\.50? GB\)")
        self.assertIn("截至 12-10 00:10 UTC", label)

    def test_estimate_stops_at_earliest_cutoff_without_starting_a_new_period(self):
        self.sample(SAMPLE, 100, 200)
        self.estimate()
        self.sample(ESTIMATE_CUTOFF - STEP, 110, 230)
        last_instant = ESTIMATE_CUTOFF - timedelta(microseconds=1)
        self.assertEqual(meter.status(self.base, last_instant)["remaining_bytes"], 954_499_999_960)

        due = meter.status(self.base, ESTIMATE_CUTOFF)
        self.assertEqual(due["calibration_required"], "reset_time_unconfirmed")
        self.assertIsNone(due["remaining_bytes"])
        self.assertEqual(meter.balance_label(self.base, ESTIMATE_CUTOFF), "[自建][整机] 待校准")

        result = self.sample(ESTIMATE_CUTOFF, 150, 300)
        self.assertEqual(result["calibration_required"], "reset_time_unconfirmed")
        self.assertIsNone(result["previous_period"])
        self.assertIsNone(result["remaining_bytes"])
        self.assertEqual((result["unallocated_rx_bytes"], result["unallocated_tx_bytes"]), (40, 70))
        follow = self.sample(ESTIMATE_CUTOFF + STEP, 165, 310)
        self.assertEqual(follow["calibration_required"], "reset_time_unconfirmed")
        self.assertIsNone(follow["previous_period"])
        self.assertIsNone(follow["remaining_bytes"])
        self.assertEqual((follow["unallocated_rx_bytes"], follow["unallocated_tx_bytes"]), (55, 80))

    def test_estimate_rejects_superseded_or_late_sample_and_max_direction(self):
        self.sample(SAMPLE, 100, 200)
        current = SAMPLE + STEP
        self.sample(current, 110, 210)
        with self.assertRaises(ValueError):
            self.estimate()
        with self.assertRaises(ValueError):
            self.estimate(at=current, direction="max")
        self.assertEqual(meter.status(self.base, current)["calibration_required"], "panel_baseline_missing")

        self.sample(ESTIMATE_CUTOFF, 120, 210)
        with self.assertRaises(ValueError):
            self.estimate(at=ESTIMATE_CUTOFF)
        self.assertIsNone(meter.status(self.base, ESTIMATE_CUTOFF)["remaining_bytes"])

    def test_estimate_cannot_continue_across_boot_generation_change(self):
        self.sample(SAMPLE, 500, 600)
        self.estimate()
        reboot = self.sample(SAMPLE + STEP, 620, 670, boot="boot2", boot_at=SAMPLE)
        self.assertIsNone(reboot["remaining_bytes"])
        self.assertEqual(meter.balance_label(self.base, SAMPLE + STEP), "[自建][整机] 待校准")

    def test_exact_calibration_replaces_estimate(self):
        self.sample(SAMPLE, 100, 200)
        self.estimate()
        self.calibrate()
        result = meter.status(self.base, SAMPLE)
        self.assertNotIn("estimate_reset_date", result["period"])
        self.assertEqual(meter.balance_label(self.base, SAMPLE), "[自建][整机] 剩余:68.00% (680.00 GB)")

    def test_only_panel_baseline_drives_label_and_atomic_delta(self):
        initial = meter.status(self.base, SAMPLE)
        self.assertIsNone(initial["sample"])
        first = self.sample(SAMPLE, 441_053_000_000, 10_000_000)
        self.assertIsNone(first["used_bytes"])
        self.assertEqual(meter.balance_label(self.base, SAMPLE), "[自建][整机] 待校准")
        self.calibrate()
        self.assertEqual(meter.balance_label(self.base, SAMPLE), "[自建][整机] 剩余:68.00% (680.00 GB)")
        result = self.sample(SAMPLE + STEP, 442_053_000_000, 1_010_000_000)
        self.assertEqual(result["used_bytes"], 322_000_000_000)
        self.assertEqual(meter.balance_label(self.base, SAMPLE + STEP), "[自建][整机] 剩余:67.80% (678.00 GB)")
        with mock.patch.object(meter, "_read_sample") as read:
            self.assertEqual(meter.settle(self.base, SAMPLE + STEP), result)
            read.assert_not_called()
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE((self.base / meter.LEDGER).stat().st_mode), 0o600)

    def test_atomic_replace_failure_keeps_previous_counters_and_retries_once(self):
        self.sample(SAMPLE, 500, 100)
        self.calibrate(used_bytes=40)
        with mock.patch.object(meter.os, "replace", side_effect=OSError("fixture interruption")):
            with self.assertRaisesRegex(OSError, "fixture interruption"):
                self.sample(SAMPLE + STEP, 520, 140)
        result = meter.status(self.base, SAMPLE)
        self.assertEqual(result["sample"]["rx_bytes"], 500)
        self.assertEqual(result["used_bytes"], 40)
        self.assertEqual(list(self.base.glob(".host-usage-*")), [])
        self.assertEqual(self.sample(SAMPLE + STEP, 520, 140)["used_bytes"], 100)

    def test_failed_sysfs_read_leaves_previous_sample(self):
        self.sample(SAMPLE, 500, 100)
        self.calibrate(used_bytes=40)
        with mock.patch.object(meter, "_read_sample", side_effect=FileNotFoundError("eth0 fixture")):
            with self.assertRaisesRegex(OSError, "eth0 fixture"):
                meter.settle(self.base, SAMPLE + STEP)
        self.assertEqual(meter.status(self.base, SAMPLE + STEP)["sampled_at"], SAMPLE.isoformat())
        self.assertEqual(self.sample(SAMPLE + STEP, 520, 140)["used_bytes"], 100)

    def test_max_is_larger_cumulative_direction_after_panel_baseline(self):
        self.sample(SAMPLE, 500, 600)
        with self.assertRaisesRegex(ValueError, "RX 和 TX"):
            self.calibrate(direction="max", used_bytes=100)
        self.calibrate(direction="max", used_bytes=100, used_rx_bytes=100, used_tx_bytes=10)
        self.assertEqual(self.sample(SAMPLE + STEP, 505, 630)["used_bytes"], 105)
        self.assertEqual(self.sample(SAMPLE + STEP * 2, 510, 720)["used_bytes"], 130)

    def test_balance_percentage_uses_raw_bytes_and_remaining_saturates_at_zero(self):
        self.sample(SAMPLE, 500, 600)
        self.calibrate(used_bytes=1, quota_bytes=3, unit="GiB")
        self.assertEqual(meter.balance_label(self.base, SAMPLE), "[自建][整机] 剩余:66.67% (0.00 GiB)")
        self.sample(SAMPLE + STEP, 503, 600)
        self.assertEqual(meter.balance_label(self.base, SAMPLE + STEP), "[自建][整机] 剩余:0.00% (0.00 GiB)")

    def test_reboot_keeps_known_new_boot_bytes_and_recalibration_replaces_baseline(self):
        self.sample(SAMPLE, 600, 500)
        self.calibrate(used_bytes=40)
        self.sample(SAMPLE + STEP, 620, 560)
        reboot = self.sample(SAMPLE + STEP * 2, 700, 15, boot="boot2", boot_at=SAMPLE + STEP)
        self.assertEqual(reboot["known_used_bytes"], 835)
        self.assertIsNone(reboot["used_bytes"])
        self.assertEqual(reboot["calibration_required"], "host_rebooted")
        self.assertEqual(meter.balance_label(self.base, SAMPLE + STEP * 2), "[自建][整机] 待校准")
        self.calibrate(SAMPLE + STEP * 2, used_bytes=950)
        self.assertEqual(self.sample(SAMPLE + STEP * 3, 720, 30, boot="boot2")["used_bytes"], 985)

    def test_counter_regression_and_interface_replacement_keep_lower_bound(self):
        self.sample(SAMPLE, 500, 600)
        self.calibrate(used_bytes=10)
        reset = self.sample(SAMPLE + STEP, 30, 630)
        self.assertEqual(reset["calibration_required"], "counter_reset")
        self.assertEqual(reset["known_used_bytes"], 70)
        replaced = self.sample(SAMPLE + STEP * 2, 100, 700, index=3, identity="device2")
        self.assertEqual(replaced["calibration_required"], "interface_changed")
        self.assertEqual(replaced["known_used_bytes"], 70)
        steady = self.sample(SAMPLE + STEP * 3, 105, 725, index=3, identity="device2")
        self.assertEqual(steady["known_used_bytes"], 100)

    def test_missed_boundary_preserves_unallocated_delta(self):
        self.sample(SAMPLE, 100, 100)
        self.calibrate(used_bytes=40)
        self.sample(RESET - STEP, 200, 180)
        self.assertEqual(meter.status(self.base, RESET)["calibration_required"], "reset_due")
        result = self.sample(RESET + STEP, 500, 220)
        self.assertEqual(result["period"], {"start": RESET.isoformat(), "end": None, "timezone": "UTC"})
        self.assertEqual(result["previous_period"]["account"]["known_rx_bytes"], 100)
        self.assertEqual(result["previous_period"]["account"]["calibration_required"], "missed_reset_boundary")
        self.assertEqual(result["unallocated_rx_bytes"], 300)
        self.assertEqual(result["unallocated_tx_bytes"], 40)
        self.assertIsNone(result["remaining_bytes"])
        follow = self.sample(RESET + STEP * 2, 515, 230)
        self.assertEqual(follow["account"]["known_rx_bytes"], 15)
        self.assertEqual(follow["unallocated_rx_bytes"], 300)

    def test_exact_boundary_closes_period_without_assigning_same_bytes_twice(self):
        self.sample(SAMPLE, 100, 100)
        self.calibrate(used_bytes=40)
        result = self.sample(RESET, 300, 200)
        self.assertEqual(result["previous_period"]["account"]["known_rx_bytes"], 200)
        self.assertIsNone(result["previous_period"]["account"]["calibration_required"])
        self.assertEqual(result["calibration_required"], "next_reset_unconfirmed")
        self.assertEqual(result["unallocated_rx_bytes"], 0)
        self.calibrate(RESET, used_bytes=0, period_start=RESET, next_reset=datetime(2027, 2, 1, tzinfo=timezone.utc))
        self.assertEqual(self.sample(RESET + STEP, 320, 215)["used_bytes"], 35)

    def test_cross_period_reboot_credits_only_counters_proven_after_boundary(self):
        self.sample(SAMPLE, 100, 100)
        self.calibrate(used_bytes=40)
        result = self.sample(RESET + STEP, 80, 30, boot="boot2", boot_at=RESET)
        self.assertEqual(result["account"]["known_rx_bytes"], 80)
        self.assertEqual(result["account"]["known_tx_bytes"], 30)
        self.assertEqual(result["unallocated_rx_bytes"], 0)
        self.assertIsNone(result["used_bytes"])

    def test_invalid_panel_data_does_not_replace_baseline(self):
        self.sample(SAMPLE, 100, 100)
        self.calibrate(used_bytes=40)
        with self.assertRaisesRegex(ValueError, "同期最新样本"):
            self.calibrate(at=SAMPLE + STEP)
        with self.assertRaisesRegex(ValueError, "账期内"):
            self.calibrate(next_reset=SAMPLE)
        with self.assertRaisesRegex(ValueError, "较大值不一致"):
            self.calibrate(direction="max", used_bytes=100, used_rx_bytes=90, used_tx_bytes=10)
        self.assertEqual(meter.status(self.base, SAMPLE)["used_bytes"], 40)

    def test_sysfs_snapshot_reads_both_counters_and_normalized_utc_timestamp(self):
        device = self.base / "eth0"
        (device / "statistics").mkdir(parents=True)
        files = {"eth0/ifindex": "2\n", "eth0/address": "02:00:00:00:00:00\n",
                 "eth0/statistics/rx_bytes": "100\n", "eth0/statistics/tx_bytes": "120\n",
                 "boot_id": "d8bf81d2-08c8-4d3e-8df7-75e952af58cb\n",
                 "stat": f"cpu 0 0 0 0\nbtime {int(START.timestamp())}\n"}
        for name, value in files.items():
            (self.base / name).write_text(value, encoding="ascii")
        with mock.patch.multiple(meter, INTERFACE=device, BOOT_ID=self.base / "boot_id", BOOT_STAT=self.base / "stat"):
            result = meter.settle(self.base, SAMPLE.astimezone(timezone(timedelta(hours=8))))
        self.assertEqual(result["sampled_at"], SAMPLE.isoformat())
        self.assertEqual(result["sample"]["boot_at"], START.isoformat())
        self.assertEqual(result["sample"]["identity"], f"{device.resolve()}:02:00:00:00:00:00")
        self.assertEqual((result["sample"]["rx_bytes"], result["sample"]["tx_bytes"]), (100, 120))

    def test_status_cli_returns_pending_and_corrupt_json_fails_explicitly(self):
        with mock.patch.object(sys, "argv", ["clash_host_meter.py", "--base", str(self.base), "status"]):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(meter.main(), 0)
            self.assertEqual(json.loads(output.getvalue())["calibration_required"], "panel_baseline_missing")
            (self.base / meter.LEDGER).write_text("{", encoding="utf-8")
            with redirect_stderr(io.StringIO()) as output:
                self.assertEqual(meter.main(), 1)
            self.assertIn("无法读取整机账本", output.getvalue())


if __name__ == "__main__":
    unittest.main()
