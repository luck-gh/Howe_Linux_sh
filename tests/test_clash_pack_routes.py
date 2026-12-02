"""通过 CLI 和生成的订阅验证六个服务包的分流."""

import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import yaml


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("pack_routes_clash", ROOT / "ai_stack/doc/clash_subs.py")
clash = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(clash)


class PackRoutesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.command("node-endpoint", "--init", "--server", "node.example.com")
        self.command("init")
        self.command("defaults", "--exit-ip-show-enabled", "off", "--quality-check-enabled", "off")
        template = yaml.safe_load((ROOT / "ai_stack/doc/vps.yaml").read_text(encoding="utf-8"))
        template["rules"].insert(0, "DOMAIN,mirror.github.com,DIRECT")
        clash.dump_yaml(str(self.base / "template.yaml"), template)
        self.output = self.base / "output/synthetic-token/clash.yaml"
        external = mock.patch.object(clash, "load_external_proxies", return_value=[])
        geo_label = mock.patch.object(clash, "format_geo_label", side_effect=lambda host, *args, **kwargs: host)
        self.external_proxies = external.start()
        self.addCleanup(external.stop)
        self.geo_label = geo_label.start()
        self.addCleanup(geo_label.stop)

    def command(self, *arguments):
        args = clash.build_parser().parse_args(["--base", str(self.base), *arguments])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            status = clash.HANDLERS[args.cmd](args)
        if status:
            raise SystemExit(status)
        return output.getvalue()

    def add(self):
        self.command("add", "sample", "--password", "synthetic-self", "--port", "13443",
                     "--token", "synthetic-token", "--expire", "2099-12-31")

    def enable_static(self):
        self.command("defaults", "--static-strategy", "on", "--static-proxy-add",
                     "192.0.2.70:1080:synthetic-user:synthetic-password")

    def config(self):
        return yaml.safe_load(self.output.read_text(encoding="utf-8"))

    def pack_routes(self, *arguments):
        return dict(line.split("=", 1) for line in self.command("pack-routes", *arguments).splitlines())

    def domain_target(self, config, host):
        """按 Clash 首条命中语义判断生成配置里的域名规则."""
        for rule in config["rules"]:
            kind, value, *parts = rule.split(",")
            if kind == "MATCH":
                return value
            if (kind == "DOMAIN" and host == value
                    or kind == "DOMAIN-SUFFIX" and (host == value or host.endswith("." + value))
                    or kind == "DOMAIN-KEYWORD" and value in host):
                return parts[0]
        self.fail(f"没有域名规则命中 {host}")

    def test_default_routes_and_group_relationships(self):
        self.enable_static()
        self.external_proxies.return_value = [
            {"name": "external", "type": "anytls", "server": "external.example.com",
             "port": 443, "password": "synthetic-external"},
        ]
        self.add()
        self.command("render", "--all")
        self.assertEqual(self.pack_routes(), {
            "ai": "static", "streaming": "speed", "dev": "speed",
            "banking": "default", "social": "default", "ip": "static",
        })
        config = self.config()
        groups = {group["name"]: group["proxies"] for group in config["proxy-groups"]}
        exit_names = {"VPS 节点", "静态IP", "高速", "外购"}
        exit_groups = [group["name"] for group in config["proxy-groups"] if group["name"] in exit_names]
        self.assertCountEqual(exit_groups, exit_names)
        self.assertEqual(exit_groups[-1], "外购")
        main_exits = [name for name in groups["代理"] if name in exit_names]
        self.assertCountEqual(main_exits, exit_names)
        self.assertEqual(main_exits[-1], "外购")
        self.assertEqual(groups["高速"], ["VPS 节点", "静态IP", "外购"])
        self.assertTrue({"VPS 节点", "外购"}.issubset(groups["静态IP"]))
        for group in ("VPS 节点", "静态IP", "外购"):
            self.assertTrue({"高速", "代理"}.isdisjoint(groups[group]))
        self.assertNotIn("静态IP", groups["VPS 节点"])
        for host, target in {
            "www.youtube.com": "高速", "rr1.googlevideo.com": "高速", "www.netflix.com": "高速",
            "api.github.com": "高速", "raw.githubusercontent.com": "高速", "notgithub.com": "代理",
            "grok.com": "静态IP", "gemini.google.com": "静态IP", "api.ipify.org": "静态IP",
            "www.paypal.com": "代理", "x.com": "代理", "www.baidu.com": "DIRECT",
            "mirror.github.com": "DIRECT", "adservice.github.com": "REJECT",
            "apps.apple.com": "代理", "www.apple.com": "DIRECT",
        }.items():
            with self.subTest(host=host):
                self.assertEqual(self.domain_target(config, host), target)

        for attempt in (1, 2):
            with self.subTest(apply=attempt):
                self.command("pack-routes", "--name", "sample", "--apply")
                self.assertEqual(self.config()["proxy-groups"], config["proxy-groups"])

    def test_missing_static_exit_leaves_template_routes_in_effect(self):
        self.command("defaults", "--static-strategy", "on")
        self.add()
        self.command("render", "--all")
        config = self.config()
        groups = {group["name"]: group["proxies"] for group in config["proxy-groups"]}
        self.assertNotIn("静态IP", groups)
        self.assertEqual(groups["高速"], ["VPS 节点"])
        self.assertEqual(self.domain_target(config, "gemini.google.com"), "代理")
        self.assertEqual(self.domain_target(config, "api.github.com"), "高速")

    def test_cli_writes_rerenders_and_restores_inheritance(self):
        self.enable_static()
        self.add()
        self.command("render", "--all")
        self.command("pack-routes", "--set", "dev", "static")
        self.assertEqual(self.domain_target(self.config(), "api.github.com"), "静态IP")
        self.command("pack-routes", "--name", "sample", "--set", "dev", "default")
        self.assertEqual(self.domain_target(self.config(), "api.github.com"), "代理")
        self.assertEqual(self.pack_routes("--name", "sample")["dev"], "default")
        self.assertEqual(self.pack_routes()["dev"], "static")
        self.command("pack-routes", "--name", "sample", "--set", "dev", "inherit")
        self.assertEqual(self.domain_target(self.config(), "api.github.com"), "静态IP")
        self.assertEqual(self.pack_routes("--name", "sample")["dev"], "static")
        self.command("pack-routes", "--set", "dev", "speed")
        self.assertEqual(self.domain_target(self.config(), "api.github.com"), "高速")
        self.assertEqual(self.domain_target(self.config(), "api.openai.com"), "静态IP")

    def test_apply_and_set_preserve_existing_nodes_and_dns_without_probing(self):
        self.enable_static()
        self.add()
        self.command("render", "--all")
        existing = self.config()
        existing["proxies"][0].update({"server": "cached.example.com", "password": "synthetic-cached"})
        existing["dns"]["nameserver"] = ["192.0.2.53"]
        existing["rules"] = ["MATCH,代理"]
        clash.dump_yaml(str(self.output), existing)
        self.command("defaults", "--exit-ip-show-enabled", "on", "--quality-check-enabled", "on")
        self.external_proxies.reset_mock()
        self.geo_label.reset_mock()

        with contextlib.ExitStack() as stack:
            for name in ("_probe_self_exit_ip", "_probe_static_exit_ip", "lookup_ip_quality"):
                stack.enter_context(mock.patch.object(clash, name, side_effect=AssertionError(name)))
            self.command("pack-routes", "--name", "sample", "--apply")
            applied = self.config()
            self.assertEqual(self.domain_target(applied, "api.github.com"), "高速")
            self.assertEqual(applied["proxies"], existing["proxies"])
            self.assertEqual(applied["dns"], existing["dns"])
            before = self.output.read_bytes()
            self.command("pack-routes", "--name", "sample", "--apply")
            self.assertEqual(self.output.read_bytes(), before)

            self.command("pack-routes", "--name", "sample", "--set", "dev", "default")
            updated = self.config()
            self.assertEqual(self.domain_target(updated, "api.github.com"), "代理")
            self.assertEqual(updated["proxies"], existing["proxies"])
            self.assertEqual(updated["dns"], existing["dns"])
        self.external_proxies.assert_not_called()
        self.geo_label.assert_not_called()

    def test_unknown_or_invalid_cli_values_do_not_change_routes(self):
        self.add()
        self.command("render", "--all")
        before = self.output.read_bytes()
        for arguments in (("--set", "unknown", "speed"), ("--set", "dev", "DIRECT"),
                          ("--name", "missing", "--set", "dev", "static")):
            with self.subTest(arguments=arguments), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    self.command("pack-routes", *arguments)
                self.assertEqual(self.output.read_bytes(), before)
        self.assertEqual(self.pack_routes()["dev"], "speed")


if __name__ == "__main__":
    unittest.main()
