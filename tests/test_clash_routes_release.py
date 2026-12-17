"""从分流发布入口检验独立候选、区域锁、回退及计量保护, 不连接生产."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml


ROOT = Path(__file__).resolve().parents[1]
if sys.platform.startswith("linux"):
    sys.path.insert(0, str(ROOT / "ai_stack"))
    import clash_routes_release as release
    sys.path.pop(0)


@unittest.skipUnless(sys.platform.startswith("linux"), "发布使用 Linux 文件锁")
class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.backups = self.root / "backups"
        self.repo, self.base, self.source = (self.root / name for name in ("repo", "clash", "dist"))
        self.base.mkdir()
        self.host = self.root / "clash.ssh-ipv4.yaml"
        self.manifest = self.root / "plan.json"
        self.cli = [sys.executable, "-B", ROOT / "ai_stack/clash_routes_release.py",
                    "--base", self.base, "--repository", self.repo, "--backups", self.backups]
        self.env = dict(os.environ, SSH_CONNECTION="192.0.2.3 4321 8.8.8.8 22")
        self.core = Path(os.environ.get("HOWE_TEST_MIHOMO", "/usr/bin/true")).resolve()
        self.extra = ["--source", self.source, "--baseline", self.manifest, "--core", self.core,
                      "--core-dir", os.environ.get("HOWE_TEST_MIHOMO_DIR", str(self.root))]
        self.paths = {"host": self.host}
        for key in release.CODE + release.PROTECTED:
            live = self.base / key.split("/")[1] if key.startswith("runtime/") else self.repo / key
            self.paths[key] = live
            live.parent.mkdir(parents=True, exist_ok=True)
            if key in release.CODE:
                path = self.source / key
                path.parent.mkdir(parents=True, exist_ok=True)
                origin = ROOT / "ai_stack/doc/clash_subs.py" if key.startswith("runtime/") else ROOT / key
                shutil.copyfile(origin, path)
                if key != "ai_stack/clash_routes_menu.py":
                    live.write_bytes(path.read_bytes() + b"\n# before\n")
            else:
                live.write_bytes(b"# protected\n")
        self.paths["lib/public_ip.sh"].write_text("refresh_current_ipv4() { VPS_IP=8.8.8.8; }\n")
        self.generator = self.base / "clash_subs.py"
        self.run_gen("init")
        self.run_gen("ssh-direct", "--observed", "1.1.1.1", "--confirm", "1.1.1.1")
        self.run_gen("defaults", "--exit-ip-show-enabled", "off", "--quality-check-enabled", "off")
        (self.base / "nodes.yaml").write_text(yaml.safe_dump({"nodes": [
            {"name": "synthetic", "sni": "node.example.test", "server": "node.example.test"}]}))
        shutil.copyfile(ROOT / "ai_stack/doc/vps.yaml", self.base / "template.yaml")
        self.run_gen("add", "sample", "--token", "synthetic", "--port", "13445", "--expire", "2099-01-01")
        self.run_gen("render", "--all")
        self.output = self.base / "output/synthetic/clash.yaml"
        self.original = self.output.read_bytes()
        self.manifest.write_text(json.dumps({
            "installed": self.snapshot(), "core": release.digest(self.core),
            "candidates": {key: release.digest(self.source / key) for key in release.CODE},
        }))

    def snapshot(self):
        return {key: release.sha(path) for key, path in self.paths.items()}

    def run_gen(self, *cmd):
        subprocess.run([sys.executable, "-B", self.generator, "--base", self.base, *cmd], timeout=30,
                       check=True, stdout=subprocess.DEVNULL)

    def invoke(self, *cmd, fail=False):
        result = subprocess.run([*self.cli, *cmd], input="8.8.8.8\n", env=self.env, text=True,
                                timeout=40, capture_output=True)
        self.assertEqual(result.returncode != 0, fail, result.stderr + result.stdout)
        return result.stdout

    def test_publish_and_restore_preserve_new_usage(self):
        previous = self.snapshot()
        self.assertIn("PUBLISHED=0", self.invoke("check", *self.extra))
        self.assertEqual(previous, self.snapshot())
        self.assertEqual(self.original, self.output.read_bytes())
        self.assertIn("OUTPUTS=1", self.invoke("publish", *self.extra))
        backup, = self.backups.glob("routes-before-*")
        self.assertEqual(self.host.stat().st_mode & 0o777, 0o600)
        for key in release.PROTECTED:
            self.assertEqual(previous[key], release.digest(self.paths[key]))
        self.run_gen("render", "--all")
        live = yaml.safe_load(self.output.read_bytes())
        self.assertEqual(live["rules"][0], "IP-CIDR,8.8.8.8/32,DIRECT,no-resolve")
        ledger = self.base / "subs.yaml"
        doc = yaml.safe_load(ledger.read_bytes())
        doc["subscriptions"][0]["usage"]["period_bytes"] = 12345
        ledger.write_text(yaml.safe_dump(doc))
        live["proxies"][0]["server"] = "new.example.test"
        self.output.write_text(yaml.safe_dump(live))
        after = self.snapshot()
        self.invoke("check-restore", backup.name)
        self.assertEqual(self.snapshot(), after)
        self.invoke("restore", backup.name)
        self.assertEqual(self.snapshot(), previous)
        self.assertEqual(yaml.safe_load(ledger.read_bytes()), doc)
        restored = yaml.safe_load(self.output.read_bytes())
        self.assertEqual(restored["proxies"], live["proxies"])
        self.assertEqual(restored["rules"], yaml.safe_load(self.original)["rules"])
        self.assertIn("CHANGES=0", self.invoke("restore", backup.name))

    def test_original_and_current_sites_must_both_match_caddy(self):
        template = self.base / "template.yaml"
        template.write_text(template.read_text().replace("YOUR_SUB_DOMAIN", "old.example.test"))
        (self.root / ".env").write_text("DOMAIN=example.test\n")
        caddy = self.root / "Caddyfile"
        site = " {\n  handle_path /sub/* {\n    reverse_proxy 127.0.0.1:13888\n  }\n}\n"
        caddy.write_text("old.example.test" + site)
        with self.assertRaisesRegex(ValueError, "Caddy"):
            release.subscription_hosts(self.base, caddy)
        caddy.write_text("old.example.test" + site + "vps.example.test" + site)
        self.assertEqual(release.subscription_hosts(self.base, caddy), ["old.example.test", "vps.example.test"])

    def test_site_suffix_publish_rerender_and_restore(self):
        template = self.base / "template.yaml"
        template.write_text("# keep\n" + template.read_text().replace("YOUR_SUB_DOMAIN", "vps.example.test"))
        self.run_gen("render", "--all")
        before = template.read_bytes()
        old = yaml.safe_load(self.output.read_bytes())
        for value in ("test", "different.example.test", "example.test,REJECT", "vps.example.test"):
            self.invoke("publish", *self.extra, "--direct-domain", value, fail=True)
            self.assertEqual(template.read_bytes(), before)
        options = [*self.extra, "--direct-domain", "example.test"]
        self.assertIn("PUBLISHED=0", self.invoke("check", *options))
        self.assertEqual(template.read_bytes(), before)
        self.assertIn("OUTPUTS=1", self.invoke("publish", *options))
        backup, = self.backups.glob("routes-before-*")
        self.assertEqual(template.read_bytes(), before.replace(
            b"DOMAIN,vps.example.test,DIRECT", b"DOMAIN-SUFFIX,example.test,DIRECT"))
        self.assertEqual(release.subscription_host(yaml.safe_load(template.read_bytes())), "vps.example.test")
        # 同一候选再次发布也必须审阅当前安装摘要. 旧清单不能越过检查.
        self.invoke("publish", *options, fail=True)
        plan = json.loads(self.manifest.read_bytes())
        plan["installed"] = self.snapshot()
        self.manifest.write_text(json.dumps(plan))
        self.assertIn("PUBLISHED=0", self.invoke("publish", *options))
        for args in (("pack-routes", "--apply"), ("render", "--all")):
            self.run_gen(*args)
            cfg = yaml.safe_load(self.output.read_bytes())
            self.assertEqual(cfg["dns"], old["dns"])
            self.assertNotIn("DOMAIN,vps.example.test,DIRECT", cfg["rules"])
            self.assertEqual(cfg["rules"].count("DOMAIN-SUFFIX,example.test,DIRECT"), 1)
            for host in ("vps.example.test", "example.test", "telegram.example.test"):
                self.assertEqual(release.rule_target(cfg, host), "DIRECT")
        self.run_gen("edit", "sample", "--traffic-gb", "256")
        self.invoke("check-restore", backup.name)
        self.invoke("restore", backup.name)
        self.assertEqual(template.read_bytes(), before)
        self.assertEqual(yaml.safe_load(self.output.read_bytes())["rules"], old["rules"])
        self.assertEqual(yaml.safe_load((self.base / "subs.yaml").read_bytes())["subscriptions"][0]["traffic_gb"], 256)

    def test_site_suffix_rejects_manual_policy_conflict(self):
        template = self.base / "template.yaml"
        original = template.read_text().replace("YOUR_SUB_DOMAIN", "vps.example.test")
        tpl = yaml.safe_load(original)
        tpl["rules"].insert(0, "DOMAIN-SUFFIX,example.test,REJECT")
        template.write_text(yaml.safe_dump(tpl))
        prior = template.read_bytes()
        with self.assertRaisesRegex(ValueError, "手工例外"):
            release.set_direct_domain(template, "example.test")
        self.assertEqual(template.read_bytes(), prior)

    def test_unknown_baseline_address_drift_and_unowned_rule_abort(self):
        self.env["SSH_CONNECTION"] = "192.0.2.3 4321 9.9.9.9 22"
        self.invoke("publish", *self.extra, fail=True)
        self.env["SSH_CONNECTION"] = "192.0.2.3 4321 8.8.8.8 22"
        self.assertEqual(self.output.read_bytes(), self.original)
        output = yaml.safe_load(self.original)
        output["rules"].insert(1, "DOMAIN,manual.example.test,DIRECT")
        self.output.write_text(yaml.safe_dump(output))
        self.invoke("publish", *self.extra, fail=True)
        self.assertEqual(yaml.safe_load(self.output.read_bytes()), output)
        self.output.write_bytes(self.original)
        self.paths["runtime/clash_subs_stats.py"].write_bytes(b"# newer")
        self.invoke("publish", *self.extra, fail=True)
        self.assertEqual(self.output.read_bytes(), self.original)
        self.assertFalse(list(self.backups.glob("routes-before-*")))

    def test_failed_replace_rolls_back_and_blocks_another_release(self):
        self.backups.mkdir()
        prior = self.snapshot()
        real = release.atomic

        def fail_once(dest, data, mode=0o600):
            if dest == self.generator and data == b"test":
                raise OSError("simulated full disk")
            real(dest, data, mode)

        with mock.patch.object(release, "atomic", side_effect=fail_once), self.assertRaises(OSError):
            release.write_batch(self.paths, {"host": b"changed", "runtime/clash_subs.py": b"test"},
                                self.backups, self.backups / "routes-before-test")
        self.assertEqual(prior, self.snapshot())
        self.assertTrue((self.backups / release.MARKER).exists())
        self.invoke("publish", *self.extra, fail=True)
