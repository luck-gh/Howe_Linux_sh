"""核对代理 Caddy 来源、策略差异、提交顺序和受控恢复."""

from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack"))
if os.name == "posix":
    import migration_proxy_caddy as proxy
    from migration_ai_public import remove_allowed_metadata


NODE = "node.example.test"
SUB = "subscription.example.test"
OLD = "old-ai.example.test"
DIGEST = "f" * 64


def tls_config(policies):
    return {"apps": {"tls": {"automation": {"policies": policies}},
                     "http": {"servers": {"srv": {"routes": []}}}}}


def proxy_route(host, port=None):
    handler = ({"handler": "reverse_proxy", "upstreams": [{"dial": f"127.0.0.1:{port}"}]} if port else
               {"handler": "static_response", "status_code": 404})
    return {"match": [{"host": [host]}], "handle": [handler], "terminal": True}


@unittest.skipUnless(os.name == "posix", "代理 Caddy 事务要求 Linux")
class ProxyCaddyTests(unittest.TestCase):
    def test_source_roles_come_from_signed_tls_and_original_subscription(self):
        servers = {"srv": {"routes": [proxy_route(NODE), proxy_route(SUB, 13888)]}}
        original = (f"{NODE} {{\n  tls {{\n    issuer acme {proxy.ACME[proxy.LE]}\n  }}\n  respond 404\n}}\n"
                    f"{SUB} {{\n  tls ops@example.test\n{proxy.SUB_BODY}}}\n")
        path = f"/var/lib/caddy/.local/share/caddy/certificates/{proxy.LE}/{NODE}/{NODE}"
        sing_box = {"inbounds": [{"type": "anytls", "tls": {"server_name": NODE, "enabled": True,
                    "certificate_path": path + ".crt", "key_path": path + ".key"}}]}
        self.assertEqual(proxy.source_roles(servers, original, sing_box), {"node": NODE, "subscription": SUB})
        servers["srv"]["routes"].append(proxy_route(SUB, 9900))
        with self.assertRaisesRegex(proxy.caddy.FenceError, "同域共享"):
            proxy.source_roles(servers, original, sing_box)

    def test_merging_exact_subjects_preserves_current_ai_and_default(self):
        issuer = [{"module": "acme", "ca": proxy.ACME[proxy.LE]}]
        packages = {NODE: (proxy.LE, {}), SUB: (proxy.LE, {})}
        before = tls_config([{"subjects": [OLD], "issuers": issuer}, {"issuers": issuer}])
        new = tls_config([{"subjects": [NODE, OLD, SUB], "issuers": issuer}, {"issuers": issuer}])
        comparison = deepcopy(new)
        proxy.split_merged_policies(before, comparison, packages)
        remove_allowed_metadata(before, comparison, "srv", packages)
        self.assertEqual(before, comparison)
        self.assertNotEqual(new, comparison)

    def test_merged_policy_cannot_replace_existing_subject_or_issuer(self):
        issuer = [{"module": "acme", "ca": proxy.ACME[proxy.LE]}]
        before = tls_config([{"subjects": [OLD], "issuers": issuer}])
        for policy in ({"subjects": [NODE, "unrelated.example.test"], "issuers": issuer},
                       {"subjects": [NODE, OLD], "issuers": [{"module": "acme", "ca": "changed"}]}):
            with self.assertRaises(proxy.caddy.FenceError):
                proxy.split_merged_policies(before, tls_config([policy]), {NODE: (proxy.LE, {})})

    def test_preview_persists_readable_standalone_recovery_and_private_cache(self):
        roles = {"node": NODE, "subscription": SUB}
        bundles = {host: (proxy.LE, {ext: (host + ext).encode() for ext in proxy.EXTENSIONS})
                   for host in roles.values()}
        snapshot = ({}, b"before", {"before": 1}, "fixture", b"after", {"after": 1},
                    None, None, bundles, roles, DIGEST)
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary) / "transaction"
            with patch.object(proxy, "documents", return_value=snapshot):
                digest = proxy.preview(Path("/fixture/archive"), package)
            _, checked, payloads = proxy.read_package(package)
            self.assertEqual(checked, digest)
            self.assertEqual(payloads["node.key"], (NODE + "key").encode())
            self.assertIn(str(package / "migration_proxy_caddy.py").encode(), payloads["restore.sh"])
            self.assertEqual(set(proxy.RECOVERY_MODULES) - set(payloads), set())

    def test_apply_arms_recovery_before_conditional_caddy_update(self):
        events = []
        observed = (Path("/example"), {}, {}, {}, "before", "before", "fixture-etag")
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            proof = {"rollback_epoch": int(datetime.now(timezone.utc).timestamp()) + 120,
                     "runtime_package": str(directory.parent / "runtime")}
            after = (*observed[:4], "after", "after", "new-etag")
            with patch.object(proxy, "check_runtime", return_value="a" * 64), \
                    patch.object(proxy, "private_bytes", return_value=json.dumps(
                        {"transaction_sha256": DIGEST, "verified": True}).encode()), \
                    patch.object(proxy, "cache_check"), patch.object(proxy, "current", side_effect=[observed, observed, after]), \
                    patch.object(proxy, "arm", side_effect=lambda *args: events.append("timer")), \
                    patch.object(proxy.caddy, "change", side_effect=lambda *args: events.append(args[-2:])), \
                    patch.object(proxy.caddy, "state_write", side_effect=lambda *args: events.append(args[-1])), \
                    patch.object(proxy.caddy, "cmd", side_effect=lambda *args, **kwargs:
                                      events.append(args[3]) or "TARGET_PROXY_CUTOVER_READY"):
                proxy.apply(directory, {}, DIGEST, {}, proof)
        self.assertEqual(events, ["timer", "applying", ("fixture-etag", "after"), "applied", "mark-cutover-ready"])

    def test_restore_refuses_unknown_current_config_instead_of_replacing(self):
        state = {"phase": "applied", "transaction_sha256": DIGEST}
        with patch.object(proxy, "private_bytes", return_value=json.dumps(state).encode()), \
                patch.object(proxy, "current", side_effect=proxy.caddy.FenceError("external change")), \
                patch.object(proxy.caddy, "change") as change:
            with self.assertRaisesRegex(proxy.caddy.FenceError, "external"):
                proxy.restore(Path("fixture"), {}, DIGEST, {})
        change.assert_not_called()

    def test_expiry_preserves_both_routes_after_handoff_but_manual_restore_is_available(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = root / "runtime"
            runtime.mkdir(mode=0o700)
            web = root / "routes"
            web.mkdir()
            web_state = {"phase": "applied", "runtime_package": str(runtime), "runtime_transaction_sha256": "runtime-digest",
                         "transaction_sha256": DIGEST}
            runtime_state = {"phase": "active", "transaction": "runtime-digest", "caddy_package": str(web),
                             "caddy_transaction": DIGEST, "cutover_ready": True}
            def read(path, limit):
                return json.dumps(runtime_state if path.parent == runtime else web_state).encode()
            with patch.object(proxy.caddy, "BASE", root), patch.object(proxy.caddy, "private_directory"), \
                    patch.object(proxy, "private_bytes", side_effect=read), patch.object(proxy, "current", return_value=()), \
                    patch.object(proxy.caddy, "change") as change, patch.object(proxy.caddy, "state_write") as save:
                proxy.restore(web, {}, DIGEST, {}, automatic=True)
                change.assert_not_called()
                save.assert_not_called()
                proxy.restore(web, {}, DIGEST, {})
                change.assert_called_once_with("before")
                save.assert_called_once_with(web, web_state, "restored")

                change.reset_mock()
                runtime_state["cutover_ready"] = False
                proxy.restore(web, {}, DIGEST, {}, automatic=True)
                change.assert_called_once_with("before")

    def test_client_can_accept_after_timer_deadline_once_cutover_was_ready(self):
        package = Path("fixture")
        state = {"phase": "applied", "transaction_sha256": DIGEST, "runtime_transaction_sha256": "runtime",
                 "rollback_epoch": 1, "unit": "fixture-recovery"}
        proof = {"transaction_sha256": DIGEST, "runtime_transaction_sha256": "runtime",
                 "mainland_anytls_verified": True, "original_subscription_verified": True,
                 "billing_headers_verified": True, "cloudflare_dns_verified": True,
                 "existing_ai_routes_verified": True}
        def read(path, limit):
            return json.dumps(state if path.name == "state.json" else proof).encode()
        with patch.object(proxy, "private_bytes", side_effect=read), \
                patch.object(proxy, "cutover_ready", return_value=True), \
                patch.object(proxy, "current", return_value=(None, None, None, None, "after", "after")), \
                patch.object(proxy.caddy, "state_write") as save, patch.object(proxy.caddy, "cmd") as command:
            proxy.accept(package, {}, DIGEST, {}, Path("approval.json"))
        save.assert_called_once_with(package, state, "accepted")
        command.assert_called_once_with("/usr/bin/systemctl", "disable", "--now", "fixture-recovery.timer")
