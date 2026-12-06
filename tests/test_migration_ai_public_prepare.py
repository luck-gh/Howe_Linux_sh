"""验证原始文件和生效 JSON 的品牌路由对照，不接真实 Caddy API."""

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack"))
import migration_ai_public_prepare as preview


HOST = "new-api.example.test"


def route(group="group3", extra=None):
    routes = [
        {"match": [{"path": ["/brand/*"]}], "group": group,
         "handle": [{"handler": "subroute", "routes": [{"handle": [
             {"handler": "rewrite", "strip_path_prefix": "/brand"},
             {"handler": "vars", "root": "/opt/ai-stack/caddy/static"},
             {"handler": "file_server"},
         ]}]}]},
        {"group": group, "handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": "127.0.0.1:13000"}]}]},
    ]
    if extra:
        routes.append(extra)
    return {"match": [{"host": [HOST]}], "handle": [{"handler": "subroute", "routes": routes}], "terminal": True}


class PublicBrandTests(unittest.TestCase):
    def setUp(self):
        self.original = f"{HOST} {{\n  tls contact@example.test\n{preview.BRAND_BODY}{preview.BRAND_LOG}}}\n"

    def classify(self, actual, original=None):
        servers = {"https": {"routes": [actual]}}
        rows = preview.routes_report(servers, False)
        with patch.object(preview, "native_brand_route", return_value=route("group1")):
            return preview.source_scope("New-API", HOST, rows, servers, original or self.original)

    def test_exact_brand_scope_can_preview_with_handler_and_group(self):
        kind, candidate = self.classify(route())
        self.assertEqual(kind, "preview_brand_only_shared_host")
        self.assertEqual(candidate, preview.normalized_groups(route(), "howe-ai-brand"))

    def test_native_brand_fixture_adapts_using_canonical_boot_entity(self):
        with tempfile.TemporaryDirectory() as temporary:
            entity = Path(temporary) / "Caddyfile"
            entity.write_text("unchanged live Caddyfile")
            def adapt(candidate, actual_entity):
                self.assertNotEqual(candidate, actual_entity)
                self.assertEqual(actual_entity, entity)
                self.assertIn("/brand/*", candidate.read_text())
                return {"apps": {"http": {"servers": {"https": {"routes": [route()]}}}}}
            with patch.object(preview.fence, "BOOT_FILE", entity), \
                    patch.object(preview.fence, "BOOT_ENTITIES", {entity}), \
                    patch.object(preview.fence, "secure_entity", side_effect=Path.lstat), \
                    patch.object(preview.fence, "adapt_candidate", side_effect=adapt) as native:
                self.assertEqual(preview.native_brand_route(HOST), route())
            native.assert_called_once()
            self.assertEqual(entity.read_text(), "unchanged live Caddyfile")

    def test_incorrect_brand_root_or_extra_route_stays_blocked(self):
        actual = route()
        actual["handle"][0]["routes"][0]["handle"][0]["routes"][0]["handle"][1]["root"] = "/other"
        self.assertEqual(self.classify(actual)[0], "blocked_shared_or_unknown_source_host")
        original = self.original.replace("file_server", "file_server browse")
        self.assertEqual(self.classify(route(), original)[0], "blocked_shared_or_unknown_source_host")
        extra = {"handle": [{"handler": "static_response", "body": "unreviewed"}]}
        self.assertEqual(self.classify(route(extra=extra))[0], "blocked_shared_or_unknown_source_host")

    def test_subscription_has_own_blocked_classification(self):
        extra = {"handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": "127.0.0.1:13888"}]}]}
        self.assertEqual(self.classify(route(extra=extra))[0], "blocked_shared_subscription")

    def test_diagnostics_reports_scope_and_never_echoes_private_configuration(self):
        extra = {"match": [{"path": ["/private-sub-path"]}],
                 "handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": "private-address:13888"}],
                             "headers": {"private-name": "private-value"}}]}
        original = self.original.replace(HOST, f"https://{HOST}:443") \
            .replace("file_server", "file_server\n    unknown_private_directive private-token")
        with patch.object(preview, "native_brand_route", return_value=route()):
            result = preview.diagnose_brand(HOST, {"https": {"routes": [route(extra=extra)]}}, original)
        self.assertFalse(result["original"]["generated_brand_template_match"])
        self.assertEqual(result["original"]["matching_host_block_count"], 1)
        self.assertTrue(result["original"]["brand_path_present"])
        self.assertTrue(result["effective"]["subscription_13888_present"])
        self.assertIn({"path_scope": "brand_only", "root_class": "brand_static_root", "count": 1},
                      result["effective"]["roots"])
        output = json.dumps(result)
        for value in (HOST, "contact@example.test", "private-sub-path", "private-address",
                      "private-name", "private-value", "unknown_private_directive", "private-token"):
            self.assertNotIn(value, output)

    @unittest.skipUnless(os.name == "posix", "目录描述符与无跟随读取需要 Linux")
    def test_only_known_regular_images_are_hashed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            image = b"\0\0\x01\0" + b"fixture"
            (root / "AAPI_LOGO.ico").write_bytes(image)
            (root / "logo.png").symlink_to("/etc/passwd")
            (root / "unrelated").write_bytes(b"not an asset")
            result = preview.brand_digests(root)
            self.assertEqual(result["file_count"], 1)
            self.assertEqual(result["unexpected_count"], 1)
            self.assertEqual(result["unsupported_count"], 1)
            self.assertEqual(result["file_sha256"], [hashlib.sha256(image).hexdigest()])
