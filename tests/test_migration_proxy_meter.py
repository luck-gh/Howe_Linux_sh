import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack"))
import migration_proxy_meter as meter


def account(total, *, extra=False):
    row = {"token": "a" * 32, "name": "fixture", "port": 20001, "disabled": True,
           "usage": {"period_bytes": total, "total_bytes": total, "period_started": "2026-12-01"}}
    if extra:
        row["extra_vps_node"] = {"exit_ip": "8.8.8.8"}
    return row


def write_private(path, text):
    path.write_text(text)
    path.chmod(0o600)


class ProxyMeterTest(unittest.TestCase):
    def test_lockless_source_export_and_target_provisional_seed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "source"
            base.mkdir()
            source = base / "subs.yaml"
            write_private(source, yaml.safe_dump({"subscriptions": [account(47, extra=True)]}))
            write_private(base / ".nft_state.yaml", "counters: {c-in-20001: 3, c-out-20001: 4}\n")
            inactive = {"active_state": "inactive", "unit_file_state": ""}
            output = io.StringIO()
            lock = root / "missing.lock"
            with mock.patch.object(meter, "LIVE", base), mock.patch.object(meter, "LOCK", lock), \
                 mock.patch.object(meter, "machine", return_value="a" * 64), \
                 mock.patch.object(meter, "unit", return_value=inactive), \
                 mock.patch.object(meter, "has_table", return_value=False), contextlib.redirect_stdout(output):
                meter.source_snapshot(True)
            self.assertFalse(lock.exists())
            record = json.loads(output.getvalue())
            self.assertEqual(record["stats_lock"], "absent_double_read")
            self.assertIsNone(record["source_tail_bytes"])
            self.assertEqual(record["historical_raw_counter_sum"], 7)
            candidate = root / "candidate"
            candidate_base = candidate / "root/opt/ai-stack/clash"
            candidate_base.mkdir(parents=True)
            write_private(candidate_base / "subs.yaml", yaml.safe_dump({"subscriptions": [account(40)]}))
            write_private(candidate / "local-check.json",
                          '{"format":1,"final_clash_metering":false,"target_exit":"8.8.8.8"}')
            artifact = root / "export"
            write_private(artifact, output.getvalue())
            with mock.patch.object(meter, "machine", return_value="b" * 64):
                stage = root / "seed"
                meter.target_stage(artifact, candidate, "a" * 64, int(time.time()) - 10, stage)
            seeded = yaml.safe_load((stage / "subs.yaml").read_text())["subscriptions"][0]
            self.assertEqual(seeded["usage"]["total_bytes"], 47)
            self.assertTrue(seeded["disabled"])
            self.assertNotIn("extra_vps_node", seeded)
            self.assertEqual(yaml.safe_load((stage / ".nft_state.yaml").read_text())["counters"],
                             {"c-in-20001": 0, "c-out-20001": 0})
            self.assertIn("tcp dport @disabled_ports counter drop", (stage / "clash-subs.nft").read_text())

    def test_kernel_seed_refuses_historical_values_and_missing_drop(self):
        names = ("c-in-20001", "c-out-20001")
        items = [
            {"table": {"family": "inet", "name": "clash_subs"}},
            *({"counter": {"name": name, "packets": 0, "bytes": 0}} for name in names),
            {"set": {"name": "disabled_ports", "type": "inet_service", "elem": [20001]}},
            *({"chain": {"name": name, "hook": name, "type": "filter", "prio": 0, "policy": "accept"}}
              for name in ("input", "output")),
            {"rule": {"chain": "input", "expr": [
                {"match": {"op": "in", "left": {"payload": {"protocol": "tcp", "field": "dport"}},
                           "right": "@disabled_ports"}},
                {"counter": {"packets": 1, "bytes": 60}}, {"drop": None}]}},
            *({"rule": {"chain": chain, "expr": [
                {"match": {"op": "==", "left": {"payload": {"protocol": "tcp", "field": field}},
                           "right": 20001}}, {"counter": name}]}}
              for chain, field, name in (("input", "dport", names[0]), ("output", "sport", names[1]))),
        ]
        meter.check_table(items, names, [20001])
        items[1]["counter"]["bytes"] = 27
        with self.assertRaises(meter.MeterError):
            meter.check_table(items, names, [20001])
        items[1]["counter"]["bytes"] = 0
        with self.assertRaises(meter.MeterError):
            meter.check_table([*items[:6], *items[7:]], names, [20001])


if __name__ == "__main__":
    unittest.main()
