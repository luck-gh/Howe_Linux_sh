"""通过 CLI 和生成的订阅验证服务包的分流."""

import contextlib
import importlib.util
import io
import ipaddress
import json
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
        self.base = Path(temporary.name) / "clash"
        self.command("node-endpoint", "--init", "--server", "node.example.com")
        self.command("init")
        self.command("ssh-direct", "--observed", "1.1.1.1", "--confirm", "1.1.1.1")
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

    def add(self, *arguments):
        self.command("add", "sample", "--password", "synthetic-self", "--port", "13443",
                     "--token", "synthetic-token", "--expire", "2099-12-31", *arguments)

    def enable_static(self):
        self.command("defaults", "--static-strategy", "on", "--static-proxy-add",
                     "192.0.2.70:1080:synthetic-user:synthetic-password")

    def config(self):
        return yaml.safe_load(self.output.read_text(encoding="utf-8"))

    def pack_routes(self, *arguments):
        return dict(line.split("=", 1) for line in self.command("pack-routes", *arguments).splitlines())

    def domain_target(self, config, host, *, require_domain_rule=False):
        """按 Clash 首条命中语义判断生成配置里的域名规则."""
        for rule in config["rules"]:
            kind, value, *parts = rule.split(",")
            if require_domain_rule and kind in ("GEOIP", "GEOSITE", "RULE-SET", "MATCH"):
                self.fail(f"{host} 未在 {rule} 之前命中明确域名规则")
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
            "banking": "default", "ip": "static",
            "direct": "direct", "windows": "direct",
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
            "www.paypal.com": "代理", "x.com": "高速", "www.baidu.com": "DIRECT",
            "mirror.github.com": "DIRECT", "adservice.github.com": "REJECT",
            "apps.apple.com": "代理", "www.apple.com": "DIRECT",
        }.items():
            with self.subTest(host=host):
                self.assertEqual(self.domain_target(config, host), target)

        for attempt in (1, 2):
            with self.subTest(apply=attempt):
                self.command("pack-routes", "--name", "sample", "--apply")
                self.assertEqual(self.config()["proxy-groups"], config["proxy-groups"])

    def test_new_direct_packs_render_precise_domains_once(self):
        self.enable_static()
        self.add()
        self.command("render", "--all")
        for _ in range(2):
            config = self.config()
            for host in ("www.doubao.com", "api.deepseek.com", "quote.eastmoney.com",
                         "www.tianyancha.com", "www.huazhu.com", "www.hworld.com", "www.msftconnecttest.com",
                         "download.windowsupdate.com", "foo.update.microsoft.com",
                         "foo.dl.delivery.mp.microsoft.com", "displaycatalog.mp.microsoft.com",
                         "storeedgefd.dsx.mp.microsoft.com"):
                self.assertEqual(self.domain_target(config, host, require_domain_rule=True), "DIRECT")
            for host in ("notdeepseek.com", "deepseek.com.example.org", "notdoubao.com"):
                self.assertEqual(self.domain_target(config, host), "代理")
            self.assertEqual(self.domain_target(config, "api.openai.com"), "静态IP")
            self.assertEqual(config["rules"].count("DOMAIN-SUFFIX,windowsupdate.com,DIRECT"), 1)
            self.command("pack-routes", "--name", "sample", "--apply")

    def test_remote_and_finance_routes_have_separate_scopes(self):
        self.add()
        self.command("render", "--all")
        for target in ("DIRECT", "高速"):
            cfg = self.config()
            rules = cfg["rules"]
            for suffix in ("todesk.com", "oray.com", "oray.net", "anydesk.com",
                           "teamviewer.com", "rustdesk.com", "raylink.live"):
                self.assertEqual(rules.count(f"DOMAIN-SUFFIX,{suffix},DIRECT"), 1)
                for name in (suffix, "relay." + suffix):
                    self.assertEqual(self.domain_target(cfg, name, require_domain_rule=True), "DIRECT")
            for name in ("autodesk.com", "toray.com", "notraylink.live", "oray.net.example.org"):
                self.assertEqual(self.domain_target(cfg, name), "代理")
            for name in ("eastmoney.com", "quote.eastmoneyfutures.com", "test-eastmoney.example",
                         "data.dfcfw.com"):
                self.assertEqual(self.domain_target(cfg, name, require_domain_rule=True), target)
            self.assertEqual([s for s in rules if "eastmoney" in s], [f"DOMAIN-KEYWORD,eastmoney,{target}"])
            self.assertEqual(rules.count(f"DOMAIN-SUFFIX,dfcfw.com,{target}"), 1)
            if target == "DIRECT":
                self.command("pack-routes", "--name", "sample", "--set", "direct", "speed")

    def test_site_suffix_and_exact_exceptions_survive_both_render_paths(self):
        path = self.base / "template.yaml"
        tpl = clash.load_yaml(path)
        tpl["dns"]["nameserver-policy"] = {"vps.example.test": ["system"]}
        tpl["rules"][:0] = ["DOMAIN-SUFFIX,example.test,DIRECT", "DOMAIN,manual.example.test,代理",
                            "DOMAIN,blocked.todesk.com,REJECT"]
        clash.dump_yaml(str(path), tpl)
        self.add()
        for args in (("render", "--all"), ("pack-routes", "--apply"), ("render", "--all")):
            self.command(*args)
            cfg = self.config()
            self.assertEqual(cfg["dns"], tpl["dns"])
            for name in ("example.test", "vps.example.test", "telegram.example.test", "x.y.example.test"):
                self.assertEqual(self.domain_target(cfg, name, require_domain_rule=True), "DIRECT")
            self.assertEqual(self.domain_target(cfg, "manual.example.test"), "代理")
            self.assertEqual(self.domain_target(cfg, "blocked.todesk.com"), "REJECT")
            self.assertEqual(self.domain_target(cfg, "notexample.test"), "代理")
            self.assertEqual(cfg["rules"].count("DOMAIN-SUFFIX,example.test,DIRECT"), 1)

    def test_windows_override_does_not_route_office_or_login(self):
        self.add()
        self.command("render", "--all")
        self.command("pack-routes", "--name", "sample", "--set", "windows", "speed")
        cfg = self.config()
        for host in ("download.windowsupdate.com", "foo.dl.delivery.mp.microsoft.com",
                     "storeedgefd.dsx.mp.microsoft.com"):
            self.assertEqual(self.domain_target(cfg, host), "高速")
        for host in ("www.office.com", "login.live.com", "www.microsoft.com",
                     "www.microsoftonline.com"):
            self.assertEqual(self.domain_target(cfg, host), "DIRECT")
        self.command("pack-routes", "--name", "sample", "--set", "windows", "inherit")
        self.assertEqual(self.domain_target(self.config(), "download.windowsupdate.com"), "DIRECT")

    def literal_target(self, cfg, address):
        ip = ipaddress.ip_address(address)
        for rule in cfg["rules"]:
            kind, value, *rest = rule.split(",")
            if kind in ("IP-CIDR", "IP-CIDR6") and ip in ipaddress.ip_network(value, strict=False):
                return rest[0]
            if kind in ("GEOIP", "RULE-SET", "MATCH"):
                break
        self.fail("未命中明确的 Telegram 网段")

    def assert_streaming(self, cfg, target):
        for host in ("api.telegram.org", "telegram.dog", "cdn-telegram.org", "twitter.com", "www.x.com",
                     "pbs.twimg.com", "fb.me", "facebook.net", "facebook.com", "instagram.com", "cdninstagram.com",
                     "telegram.me", "telegram.example.test", "www.youtube.com"):
            self.assertEqual(self.domain_target(cfg, host, require_domain_rule=True), target)
        self.assertEqual([r for r in cfg["rules"] if "telegram" in r],
                         [f"DOMAIN-KEYWORD,telegram,{target}"])
        for host in ("t.me", "telegra.ph", "telesco.pe", "tdesktop.com"):
            self.assertEqual(self.domain_target(cfg, host), "代理")
        for kind, net in clash.TELEGRAM_IP_RULES:
            ip = str(ipaddress.ip_network(net, strict=False).network_address + 1)
            self.assertEqual(self.literal_target(cfg, ip), target)
            self.assertEqual([r for r in cfg["rules"] if r.startswith(f"{kind},{net},")],
                             [f"{kind},{net},{target},no-resolve"])

    def test_streaming_includes_telegram_and_social_sites(self):
        self.add()
        self.command("render", "--all")
        self.assert_streaming(self.config(), "高速")
        for option, target in (("default", "代理"), ("vps", "VPS 节点"),
                               ("direct", "DIRECT"), ("inherit", "高速")):
            self.command("pack-routes", "--name", "sample", "--set", "streaming", option)
            self.assert_streaming(self.config(), target)
        for host in ("notfacebook.com", "wise.example.net", "openai.internal.test"):
            self.assertEqual(self.domain_target(self.config(), host), "代理")

    def test_explicit_streaming_static_and_unavailable_group(self):
        self.enable_static()
        self.add()
        self.command("render", "--all")
        self.command("pack-routes", "--set", "streaming", "static")
        self.assert_streaming(self.config(), "静态IP")
        self.command("edit", "sample", "--static-strategy", "off")
        self.command("render", "--all")
        self.assert_streaming(self.config(), "代理")

    def test_custom_telegram_exceptions_keep_priority(self):
        path = self.base / "template.yaml"
        template = clash.load_yaml(path)
        template["rules"][:0] = ["DOMAIN,api.telegram.org,代理",
                                 "IP-CIDR,149.154.160.12/32,REJECT,no-resolve",
                                 "IP-CIDR6,2001:67c:4e8::5/128,DIRECT,no-resolve"]
        clash.dump_yaml(str(path), template)
        self.add()
        self.command("render", "--all")
        cfg = self.config()
        self.assertEqual(self.domain_target(cfg, "api.telegram.org"), "代理")
        self.assertEqual(self.literal_target(cfg, "149.154.160.12"), "REJECT")
        self.assertEqual(self.literal_target(cfg, "2001:67c:4e8::5"), "DIRECT")
        self.assertEqual(self.literal_target(cfg, "149.154.160.13"), "高速")

    def test_missing_speed_group_preserves_telegram_and_windows_default_paths(self):
        self.add("--speed-group", "off")
        self.command("render", "--all")
        for pack in ("streaming", "windows"):
            self.command("pack-routes", "--name", "sample", "--set", pack, "speed")
        cfg = self.config()
        self.assert_streaming(cfg, "代理")
        self.assertEqual(self.domain_target(cfg, "download.windowsupdate.com"), "DIRECT")
        self.assertFalse(any(r.split(",")[-1] == "高速" or ",高速,no-resolve" in r for r in cfg["rules"]))

    def test_telegram_special_ip_rule_is_not_overwritten(self):
        path = self.base / "template.yaml"
        template = yaml.safe_load(path.read_text(encoding="utf-8"))
        except_rule = "IP-CIDR,149.154.160.0/20,DIRECT,no-resolve"
        template["rules"].insert(0, except_rule)
        clash.dump_yaml(str(path), template)
        self.add()
        self.command("render", "--all")
        self.command("pack-routes", "--name", "sample", "--set", "streaming", "speed")
        cfg = self.config()
        self.assertEqual([r for r in cfg["rules"] if r.startswith("IP-CIDR,149.154.160.0/20,")],
                         [except_rule])

    def test_missing_static_exit_leaves_template_routes_in_effect(self):
        self.command("defaults", "--static-strategy", "on")
        self.add()
        self.command("render", "--all")
        config = self.config()
        groups = {group["name"]: group["proxies"] for group in config["proxy-groups"]}
        self.assertNotIn("静态IP", groups)
        self.assertEqual(groups["高速"], ["VPS 节点"])
        self.assertEqual(self.domain_target(config, "gemini.google.com"), "代理")
        for host in ("api.openai.com", "api.anthropic.com"):
            self.assertEqual(self.domain_target(config, host, require_domain_rule=True), "代理")
        self.assertFalse(any(",静态IP" in rule for rule in config["rules"]))
        self.assertEqual(self.domain_target(config, "api.github.com"), "高速")

    def test_development_downloads_follow_subscription_route(self):
        self.enable_static()
        self.add()
        self.command("add", "inherited", "--token", "inherited-token", "--port", "13444",
                     "--expire", "2099-12-31")
        template = clash.load_yaml(str(self.base / "template.yaml"))
        template["rules"][:0] = ["DOMAIN,excluded.aws.cdn.hf.co,DIRECT",
                                 "DOMAIN,blocked.us.gcp.cdn.hf.co,REJECT"]
        clash.dump_yaml(str(self.base / "template.yaml"), template)
        self.command("render", "--all")
        other = self.base / "output/inherited-token/clash.yaml"
        downloads = (
            "registry.npmjs.org", "pypi.org", "files.pythonhosted.org", "download.pytorch.org",
            "cas-server.xethub.hf.co", "cas-server.xethub-eu.hf.co",
            "transfer.xethub.hf.co", "transfer.xethub-eu.hf.co",
            "cdn-lfs.hf.co", "cdn-lfs-us-1.hf.co", "cdn-lfs-eu-1.hf.co",
            "us.aws.cdn.hf.co", "eu.aws.cdn.hf.co", "b2.us.gcp.cdn.hf.co",
        )
        controls = {
            "api.openai.com": "静态IP", "huggingface.co": "代理", "hf.co": "代理",
            "router.huggingface.co": "代理", "api-inference.huggingface.co": "代理",
            "www.npmjs.com": "代理", "www.python.org": "代理", "pytorch.org": "代理",
            "registry.npmjs.org.example.net": "代理",
            "excluded.aws.cdn.hf.co": "DIRECT", "blocked.us.gcp.cdn.hf.co": "REJECT",
        }
        for selection, target in ((None, "高速"), ("default", "代理"), ("static", "静态IP")):
            if selection:
                self.command("pack-routes", "--name", "sample", "--set", "dev", selection)
                self.command("pack-routes", "--apply")
            config = self.config()
            self.assertEqual(self.domain_target(clash.load_yaml(str(other)), "registry.npmjs.org",
                                                require_domain_rule=True), "高速")
            for host in downloads:
                with self.subTest(selection=selection, host=host):
                    self.assertEqual(self.domain_target(config, host, require_domain_rule=True), target)
            for host, route in controls.items():
                with self.subTest(selection=selection, host=host):
                    self.assertEqual(self.domain_target(config, host), route)

    def test_unavailable_speed_never_creates_a_group_for_downloads(self):
        self.add("--speed-group", "off")
        self.command("render", "--name", "sample")

        def check_downloads():
            config = self.config()
            for group in config["proxy-groups"]:
                self.assertNotEqual(group["name"], "高速")
                self.assertNotIn("高速", group["proxies"])
            self.assertFalse(any(rule.split(",")[-1] == "高速" for rule in config["rules"]))
            for host in ("registry.npmjs.org", "files.pythonhosted.org", "transfer.xethub.hf.co"):
                self.assertEqual(self.domain_target(config, host, require_domain_rule=True), "代理")

        check_downloads()
        # 模拟升级前尚未登记开通状态, 已有发布文件没有高速组的订阅.
        subs = clash.read_subs(str(self.base))
        del clash.find_sub(subs, "sample")["speed_group"]
        clash.write_subs(str(self.base), subs)
        for args in (("pack-routes", "--name", "sample", "--apply"), ("render", "--all")):
            with self.subTest(args=args):
                self.command(*args)
                check_downloads()
                self.assert_streaming(self.config(), "代理")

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

    def save(self, view, routes, rules):
        payload = dict(revision=view["revision"], pack_routes=routes, pack_rules=rules)
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
            self.command("pack-routes", "--name", "sample", "--save")

    def test_bulk_save_guards_metering_and_rejects_stale_snapshots(self):
        self.add()
        self.command("render", "--all")
        base = str(self.base)
        path = self.base / "subs.yaml"
        defs, subs, named = clash.route_scope(base, "sample")
        view = clash.route_view(base, defs, named)
        named["usage"]["period_bytes"] = 777
        clash.dump_yaml(str(path), {"subscriptions": subs, "port_meter": {"sequence": 27}})
        self.save(view, {"ip": "vps"}, {"ip": ["S tools.example.org", "K lookup"]})
        ledger = clash.load_yaml(path)
        self.assertEqual(ledger["port_meter"]["sequence"], 27)
        self.assertEqual(ledger["subscriptions"][0]["usage"]["period_bytes"], 777)
        self.assertIn("DOMAIN-SUFFIX,tools.example.org,VPS 节点", self.config()["rules"])
        before = (path.read_bytes(), self.output.read_bytes())
        with self.assertRaisesRegex(SystemExit, "已变化"):
            self.save(view, {}, {})
        self.assertEqual(before, (path.read_bytes(), self.output.read_bytes()))
        self.command("render", "--all")
        self.assertEqual(ledger["port_meter"], clash.load_yaml(path)["port_meter"])
        self.assertIn("DOMAIN-KEYWORD,lookup,VPS 节点", self.config()["rules"])

    def test_bad_items_and_cross_pack_duplicates_leave_original_files(self):
        self.add()
        self.command("render", "--all")
        base = str(self.base)
        defs, _, named = clash.route_scope(base, "sample")
        view = clash.route_view(base, defs, named)
        path = self.base / "subs.yaml"
        before = (path.read_bytes(), self.output.read_bytes())
        for rules in (["D bad,host.com"], ["D https://example.com"], ["S example.com,REJECT"],
                      ["K bad key"], ["S *.com"], ["D .a.org"], ["K e\n"], ["K -"], ["K x;whoami"],
                      ["4 2001:db8::/48"], ["6 192.0.2.0/24"], ["4 192.0.2.1/24"], ["4 0.0.0.0/0"],
                      ["4 10.0.0.0/8"], ["D my.vultr.com"], ["S sub.dmit.io"], ["4 1.1.1.1/32"],
                      ["K TeLeGrAm"], ["S sub.todesk.com"], ["D api.oray.net"], ["K test", "K TEST"], ["4 91.108.4.0/24"], ["9 bad"]):
            with self.subTest(rules=rules):
                with self.assertRaises(SystemExit):
                    self.save(view, {"ai": "speed"}, {"ai": rules})
                self.assertEqual(before, (path.read_bytes(), self.output.read_bytes()))
        with self.assertRaises(SystemExit):
            self.save(view, {"ai": "external"}, {})
        with self.assertRaises(SystemExit):
            self.save(view, {"ai": "static"}, {})
        self.assertEqual(before, (path.read_bytes(), self.output.read_bytes()))

    def test_empty_and_custom_rules_survive_refresh_without_template_duplicates(self):
        self.add()
        self.command("render", "--all")
        base = str(self.base)
        defs, _, named = clash.route_scope(base, "sample")
        view = clash.route_view(base, defs, named)
        self.save(view, {"ai": "vps", "ip": "direct", "windows": "speed"}, {
            "ai": ["D api.tools.example.com", "6 2001:db8:abcd::/48", "4 192.0.2.0/24"],
            "ip": ["S tools.example.com", "K detect-ip"], "streaming": [], "windows": [],
        })
        for args in [("pack-routes", "--apply"), ("render", "--all")]:
            self.command(*args)
            cfg = self.config()
            for host, group in (("api.tools.example.com", "VPS 节点"), ("www.tools.example.com", "DIRECT"),
                                ("test-detect-ip.example.org", "DIRECT"), ("x.com", "代理"),
                                ("www.youtube.com", "代理"), ("api.telegram.org", "代理")):
                self.assertEqual(self.domain_target(cfg, host), group)
            self.assertEqual(self.literal_target(cfg, "192.0.2.38"), "VPS 节点")
            self.assertEqual(self.literal_target(cfg, "2001:db8:abcd::9"), "VPS 节点")
            self.assertFalse(any("windowsupdate.com," in r or "91.108." in r for r in cfg["rules"]))

    def test_all_default_entries_and_fixed_direct_domains(self):
        self.enable_static()
        self.add()
        self.command("render", "--all")
        cfg = self.config()
        self.assertEqual(len(cfg["rules"]), len(set(cfg["rules"])))
        self.assertEqual(tuple(clash.PACK_DEFAULTS.values()),
                         ("static", "speed", "speed", "default", "static", "direct", "direct"))
        for key, items in clash.PACK_RULES.items():
            target = clash.PACK_GROUPS.get(clash.PACK_DEFAULTS[key], "代理")
            for item in items:
                case, value = item.split()
                if case in ("4", "6"):
                    self.assertEqual(self.literal_target(cfg, ipaddress.ip_network(value)[1]), target)
                else:
                    for host in ((value, "x." + value) if case == "S" else (value,)):
                        self.assertEqual(self.domain_target(cfg, host), target, host)
        self.assertEqual(self.domain_target(cfg, "mirror.github.com"), "DIRECT")
        for domain in clash.PROVIDER_SUFFIXES:
            self.assertEqual(self.domain_target(cfg, "portal." + domain), "DIRECT")
        for domain in clash.PROVIDER_HOSTS:
            self.assertEqual(self.domain_target(cfg, domain), "DIRECT")
            self.assertEqual(self.domain_target(cfg, "other." + domain), "代理")
        for net in ("17.0.0.0/8", "100.64.0.0/10", "198.18.0.0/16", "224.0.0.0/4"):
            self.assertNotIn(f"IP-CIDR,{net},DIRECT,no-resolve", cfg["rules"])
        for net in clash.LOCAL_NETWORKS:
            self.assertEqual(self.literal_target(cfg, ipaddress.ip_network(net)[0]), "DIRECT")
        text = self.output.read_text(encoding="utf-8")
        for key in clash.PACK_LABELS.values():
            self.assertIn(key, text)
        self.assertIn("# 高速 · 流媒体 → 高速", text)
        self.assertIn("# 固定直连", text)

    def test_legacy_custom_route_requires_explicit_review(self):
        self.add()
        self.command("render", "--all")
        before = self.output.read_bytes()
        subs = clash.read_subs(self.base)
        subs[0]["pack_routes"] = {"social": "static", "streaming": "speed"}
        clash.write_subs(self.base, subs)
        with self.assertRaisesRegex(SystemExit, "social"):
            self.command("pack-routes", "--apply")
        self.assertEqual(self.output.read_bytes(), before)

    def test_unknown_or_invalid_cli_values_do_not_change_routes(self):
        self.add()
        self.command("render", "--all")
        before = self.output.read_bytes()
        for arguments in (("--set", "social", "speed"), ("--set", "unknown", "speed"), ("--set", "dev", "DIRECT"),
                          ("--name", "missing", "--set", "dev", "static")):
            with self.subTest(arguments=arguments), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    self.command("pack-routes", *arguments)
                self.assertEqual(self.output.read_bytes(), before)
        self.assertEqual(self.pack_routes()["dev"], "speed")


if __name__ == "__main__":
    unittest.main()
