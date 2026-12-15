"""核验目标候选的隔离操作和失败边界."""

import ipaddress
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack"))

if os.name == "posix":
    import migration_proxy_local as proxy


@unittest.skipUnless(os.name == "posix", "需要 Linux 本机代理检查契约")
class ProxyLocalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)

    def test_removes_only_target_self_reference_and_preserves_account_fields(self):
        before = {"subscriptions": [
            {"name": "one", "password": "fixture-only", "usage": {"period_bytes": 31},
             "extra_vps_node": {"exit_ip": "1.0.0.1"}},
            {"name": "two", "extra_vps_node": {"exit_ip": "8.8.4.4"}},
        ]}
        path = self.base / "subs.yaml"
        path.write_text(json.dumps(before))
        summary = proxy.rewrite_extra(self.base, ipaddress.ip_address("1.0.0.1"))
        after = proxy.read_yaml(path)
        self.assertEqual(summary, 1)
        self.assertEqual(after["subscriptions"][0], {
            "name": "one", "password": "fixture-only", "usage": {"period_bytes": 31},
        })
        self.assertEqual(after["subscriptions"][1], before["subscriptions"][1])

    def test_unowned_listener_blocks_local_candidate(self):
        output = b'LISTEN 0 128 0.0.0.0:52001 0.0.0.0:* users:(("other",pid=551,fd=9))\n'
        with patch.object(proxy, "command", return_value=output):
            with self.assertRaisesRegex(proxy.LocalError, "端口被其他进程占用"):
                proxy.listener_check({52001}, self.base / "absent.toml", self.base)

    def test_subscription_listener_must_belong_to_actual_service(self):
        output = b'LISTEN 0 128 127.0.0.1:13888 0.0.0.0:* users:(("python3",pid=551,fd=9))\n'
        with patch.object(proxy, "command", side_effect=(output, b"552\n")):
            with self.assertRaisesRegex(proxy.LocalError, "独立 Python 进程"):
                proxy.listener_check(set(), self.base / "absent.toml", self.base)

    def test_candidate_must_match_target_recovery(self):
        stage = self.base / "stage"
        stage.mkdir(mode=0o700)
        handoff = stage / "handoff.txt"
        handoff.write_text("private source handoff\n")
        handoff.chmod(0o600)
        output = self.base / "local"
        with patch.object(proxy, "verify", return_value={"candidate_handoff_sha256": "incorrect"}):
            with self.assertRaisesRegex(proxy.LocalError, "恢复包与代理 staging 不匹配"):
                proxy.check_local(stage, self.base / "recovery", output)
        self.assertFalse(output.exists())

    def test_invalid_caddy_candidate_does_not_read_production_import(self):
        config = self.base / "etc/caddy/Caddyfile"
        config.parent.mkdir(parents=True)
        config.write_text("import /etc/caddy/secret\n")
        with patch.object(proxy, "command") as command:
            with self.assertRaisesRegex(proxy.LocalError, "import"):
                proxy.check_caddy(self.base, self.base)
        command.assert_not_called()

    def check_candidate(self, nft_failure=False):
        stage = self.base / "stage"
        stage.mkdir(mode=0o700)
        handoff = stage / "handoff.txt"
        handoff.write_text("signed source handoff\n")
        handoff.chmod(0o600)
        base = stage / "root/opt/ai-stack/clash"
        base.mkdir(parents=True)
        subs = base / "subs.yaml"
        data = {"subscriptions": [{"name": "one", "extra_vps_node": {"exit_ip": "1.0.0.1"}}]}
        subs.write_text(json.dumps(data))
        recovery = self.base / "recovery"
        recovery.mkdir()
        (recovery / "manifest.json").write_text("{}")
        output = self.base / "local"
        target = self.base / "target"
        Path(str(target) + ".ssh-ipv4.yaml").write_text("address: 1.0.0.1\nnat: false\n")
        with ExitStack() as stack:
            stack.enter_context(patch.object(proxy, "HOST_CLASH", target))
            stack.enter_context(patch.object(proxy, "verify", return_value={
                "candidate_handoff_sha256": proxy.sha256(handoff),
            }))
            stack.enter_context(patch.object(proxy, "check_clash", return_value=({52001}, True, set(), set())))
            stack.enter_context(patch.object(proxy, "check_caddy", return_value=({"example.test"}, set())))
            for action in ("listener_check", "check_singbox", "subscription_check"):
                stack.enter_context(patch.object(proxy, action))
            stack.enter_context(patch("doc.clash_subs._probe_self_exit_ip", return_value=("1.0.0.1", "self-exit")))
            stack.enter_context(patch.object(proxy, "generator", return_value=b"rules"))
            native = stack.enter_context(patch.object(proxy, "command"))
            if nft_failure:
                native.side_effect = proxy.LocalError("isolated nft verification failed")
                with self.assertRaisesRegex(proxy.LocalError, "isolated nft verification"):
                    proxy.check_local(stage, recovery, output)
                self.assertFalse(output.exists())
            else:
                proxy.check_local(stage, recovery, output)
                self.assertFalse(json.loads((output / "local-check.json").read_text())["final_clash_metering"])
                self.assertEqual(proxy.read_yaml(output / "root/opt/ai-stack/clash/subs.yaml"), {
                    "subscriptions": [{"name": "one"}],
                })
                self.assertEqual(native.call_args.args[1:6], ("unshare", "--net", "--", "nft", "--check"))
        self.assertEqual(json.loads(subs.read_text()), data)

    def test_success_publishes_only_private_copy_and_online_readiness(self):
        self.check_candidate()

    def test_failed_native_check_preserves_original_and_leaves_no_ready_candidate(self):
        self.check_candidate(nft_failure=True)
