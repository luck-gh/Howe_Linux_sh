from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack"))
from doc import clash_port_meter as meter


NOW = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)


def snapshot(rx, tx, generation=1):
    rows = [{"table": {"handle": generation, "name": "clash_subs"}}]
    for direction, amount in (("in", rx), ("out", tx)):
        if amount is not None:
            rows.append({"counter": {"name": f"c-{direction}-20001", "bytes": amount, "handle": 2}})
    return {"nftables": rows}


def ledger():
    row = {"port": 20001, "name": "test", "token": "test", "traffic_gb": 1, "reset_day": 1,
           "expire": "2030-01-01", "disabled": False,
           "usage": {"total_bytes": 0, "period_started": "2026-12-01", "period_bytes": 0}}
    return {"subscriptions": [row], "port_meter": {"baselines": {}}}


class PortMeterTests(unittest.TestCase):
    def test_reboot_and_recreate_even_when_new_raw_is_larger(self):
        book = ledger()
        meter.account(book, snapshot(10, 20), NOW, "boot-a")
        for offset, generation, boot in ((1, 2, "boot-a"), (2, 2, "boot-b")):
            totals, missing = meter.account(book, snapshot(100, 210, generation),
                                           NOW + timedelta(minutes=offset), boot)
            self.assertEqual((totals, missing), (310, []))
        usage = book["subscriptions"][0]["usage"]
        self.assertEqual(usage["total_bytes"], 620)
        self.assertTrue(usage["needs_calibration"])

    def test_missed_boundary_and_missing_counter_recovery(self):
        book = ledger()
        meter.account(book, snapshot(100, 200), NOW, "boot")
        jan = datetime(2027, 1, 2, tzinfo=timezone.utc)
        self.assertEqual(meter.account(book, snapshot(110, None), jan, "boot"), (10, ["c-out-20001"]))
        self.assertEqual(meter.account(book, snapshot(113, 220), jan + timedelta(minutes=10), "boot"),
                         (23, []))
        usage = book["subscriptions"][0]["usage"]
        self.assertEqual((usage["total_bytes"], usage["period_bytes"], usage["unallocated_bytes"]),
                         (33, 3, 30))

    def test_manual_pause_survives_rollover_and_expiry_and_quota_still_apply(self):
        book = ledger()
        row = book["subscriptions"][0]
        row["disabled"] = True
        meter.account(book, snapshot(1, 2), NOW, "boot")
        jan = NOW.replace(year=2027, month=1)
        meter.account(book, snapshot(2, 3), jan, "boot")
        self.assertTrue(row["manual_disabled"] and row["disabled"])
        row["expire"] = "2027-01-01"
        row["manual_disabled"] = False
        meter.subs.apply_disabled_state(row, jan.date())
        self.assertTrue(row["disabled"])
        row["expire"] = "2030-01-01"
        row["usage"]["period_bytes"] = 1024**3
        meter.subs.apply_disabled_state(row, jan.date())
        self.assertTrue(row["disabled"])
        row["usage"]["period_bytes"] -= 1
        meter.subs.apply_disabled_state(row, jan.date())
        self.assertFalse(row["disabled"])

    def test_committed_baseline_survives_exit_before_firewall_and_readback_failure(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work)
            data = ledger()
            del data["port_meter"]
            meter.save(base, data)
            (base / ".nft_state.yaml").write_text(json.dumps({"counters": {"c-in-20001": 2, "c-out-20001": 3}}))
            with patch.object(meter, "ledger_lock", return_value=nullcontext()), \
                    patch.object(meter, "boot_id", return_value="boot"), \
                    patch.object(meter, "nft_json", return_value=snapshot(30, 35)), \
                    patch.object(meter, "sync", side_effect=[SystemExit, ValueError("回读不符"), None]):
                with self.assertRaises(SystemExit):
                    meter.settle(base, NOW)
                (base / ".nft_state.yaml").unlink()
                self.assertEqual(meter.read_document(base)["port_meter"]["enforcement"], "pending")
                with self.assertRaisesRegex(RuntimeError, "限额未生效"):
                    meter.settle(base, NOW)
                result = meter.settle(base, NOW)
                self.assertEqual(result["booked_bytes"], 0)
                self.assertEqual(result["enforcement"], "applied")
                self.assertEqual(meter.read_document(base)["subscriptions"][0]["usage"]["total_bytes"], 60)

    def test_mismatched_set_readback_rejected_after_single_transaction(self):
        def nft_set(values):
            return {"nftables": [{"set": {"name": "disabled_ports", "type": "inet_service", "elem": values}}]}
        with patch.object(meter, "nft_json", return_value=nft_set([100])), \
                patch.object(meter.subprocess, "run") as run, self.assertRaisesRegex(ValueError, "回读不符"):
            meter.sync(nft_set([100]), {200, 300}, False)
        self.assertEqual(run.call_count, 1)
        self.assertIn("delete element inet clash_subs disabled_ports { 100 }\nadd element", run.call_args.kwargs["input"])


if __name__ == "__main__":
    unittest.main()
