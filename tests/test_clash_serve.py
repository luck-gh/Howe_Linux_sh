from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack"))
from doc import clash_subs, clash_subs_serve as serve


class TestSubscriptionRefresh(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.stats_lock = self.base / "stats.lock"
        self.generator = Path(clash_subs.__file__).resolve()
        self.subs = [{"token": f"test-{i}", "name": f"test-{i}", "port": 19000 + i,
                      "traffic_gb": 1, "usage": {"period_bytes": 5},
                      "update_interval_hours": 72} for i in range(4)]
        clash_subs.write_subs(self.base, self.subs)
        clash_subs.write_defaults(self.base, {"refresh_mode": "off"})
        for name in ("nodes.yaml", "template.yaml"):
            (self.base / name).write_text("{}\n", encoding="utf-8")
        self.host = self.base / "host-usage.json"
        self.host.write_text('{"used": 1}', encoding="utf-8")
        self.cache = self.base / clash_subs.IP_GEO_CACHE_FILE
        self.cache.write_text("old: cache\n", encoding="utf-8")
        self.outputs = [Path(clash_subs.output_path(self.base, sub)) for sub in self.subs]
        for path in self.outputs:
            path.parent.mkdir(parents=True)
            path.write_bytes(b"old: subscription\n")
        if os.name != "posix":
            # Windows 沙箱验证线程与发布顺序. Linux 使用真实 flock 和硬链接.
            lock = threading.Lock()
            for patch in (mock.patch.object(serve, "publication_locks", return_value=lock),
                          mock.patch.object(serve.os, "link", side_effect=shutil.copy2)):
                patch.start()
                self.addCleanup(patch.stop)

    def fake_render(self, command, **kwargs):
        self.assertEqual(command[0:3], ["nice", "-n", "10"])
        self.assertEqual(command[3:6], [sys.executable, str(self.generator), "--base"])
        self.assertEqual(command[7:9], ["render", "--all"])
        self.assertTrue(kwargs["check"])
        work = Path(command[6])
        self.assertEqual((work / self.host.name).read_text(encoding="utf-8"), '{"used": 1}')
        self.assertEqual((work / self.cache.name).read_text(encoding="utf-8"), "old: cache\n")
        for path in self.outputs:
            local = work / path.relative_to(self.base)
            self.assertEqual(local.read_bytes(), b"old: subscription\n")
            clash_subs.dump_yaml(str(local), {"new": "subscription"})
        clash_subs.dump_yaml(str(work / self.cache.name), {"new": "cache"})

    def refresh(self):
        return serve.refresh_subscriptions(self.base, self.generator, self.stats_lock)

    def request(self, worker, token):
        handler = object.__new__(serve.Handler)
        handler.server = SimpleNamespace(worker=worker)
        handler.command = "GET"
        handler.path = f"/sub/{token}/clash.yaml"
        handler.request_version = "HTTP/1.1"
        handler.wfile = BytesIO()
        handler.log_request = mock.Mock()
        handler.do_GET()
        return handler.wfile.getvalue()

    def test_parallel_requests_coalesce_and_accounting_advances(self):
        worker = serve.RefreshWorker(self.base, self.generator, self.stats_lock)
        started, release = threading.Event(), threading.Event()

        def slow_render(command, **kwargs):
            self.fake_render(command, **kwargs)
            started.set()
            if not release.wait(5):
                raise TimeoutError("测试未释放生成线程")

        def account():
            with serve.publication_locks(self.base, self.stats_lock):
                self.subs[0]["usage"]["period_bytes"] = 42
                clash_subs.write_subs(self.base, self.subs)
                self.host.write_text('{"used": 2}', encoding="utf-8")

        background = threading.Thread(target=worker.run, daemon=True)
        with mock.patch.object(serve.subprocess, "run", side_effect=slow_render) as render:
            background.start()
            try:
                self.assertIn(b"404", self.request(worker, "unregistered"))
                self.assertFalse(worker.pending)
                with ThreadPoolExecutor() as requests:
                    responses = [requests.submit(self.request, worker, sub["token"]) for sub in self.subs]
                    self.assertTrue(started.wait(3))
                    for response in responses:
                        self.assertIn(b"old: subscription\n", response.result(timeout=2))
                    accounting = requests.submit(account)
                    try:
                        accounting.result(timeout=2)
                        updated = self.request(worker, self.subs[0]["token"])
                        self.assertIn(b"download=42", updated)
                        self.assertIn(b"Profile-Update-Interval: 72", updated)
                        self.assertIn(b"old: subscription\n", updated)
                    finally:
                        release.set()
                with worker.condition:
                    self.assertTrue(worker.condition.wait_for(lambda: not worker.running, timeout=3))
                response = self.request(worker, self.subs[0]["token"])
                self.assertEqual(response.split(b"\r\n\r\n", 1)[1].strip(), b"new: subscription")
                render.assert_called_once()
            finally:
                release.set()
                worker.stop()
                background.join(timeout=3)
        self.assertEqual(self.host.read_text(encoding="utf-8"), '{"used": 2}')
        self.assertEqual(self.cache.read_text(encoding="utf-8"), "new: cache\n")

    def test_configuration_change_rejects_old_candidate(self):
        def change_config(command, **kwargs):
            self.fake_render(command, **kwargs)
            with serve.publication_locks(self.base, self.stats_lock):
                self.subs[2]["port"] = 19800
                clash_subs.write_subs(self.base, self.subs)

        with mock.patch.object(serve.subprocess, "run", side_effect=change_config):
            self.assertIsNone(self.refresh())
        self.assertTrue(all(path.read_bytes() == b"old: subscription\n" for path in self.outputs))
        self.assertEqual(self.cache.read_text(encoding="utf-8"), "old: cache\n")

    def test_limit_transition_rejects_old_candidate_without_changing_manual_state(self):
        def disable_at_limit(command, **kwargs):
            self.fake_render(command, **kwargs)
            with serve.publication_locks(self.base, self.stats_lock):
                self.subs[1]["manual_disabled"] = False
                self.subs[1]["disabled"] = True
                clash_subs.write_subs(self.base, self.subs)

        with mock.patch.object(serve.subprocess, "run", side_effect=disable_at_limit):
            self.assertIsNone(self.refresh())
        self.assertTrue(all(path.read_bytes() == b"old: subscription\n" for path in self.outputs))

    def test_render_failure_preserves_published_files(self):
        def fail_render(command, **kwargs):
            self.fake_render(command, **kwargs)
            raise subprocess.CalledProcessError(2, command)

        with mock.patch.object(serve.subprocess, "run", side_effect=fail_render):
            with self.assertRaises(subprocess.CalledProcessError):
                self.refresh()
        self.assertTrue(all(path.read_bytes() == b"old: subscription\n" for path in self.outputs))
        self.assertEqual(self.cache.read_text(encoding="utf-8"), "old: cache\n")

    def test_publication_failure_restores_previous_outputs(self):
        replace = os.replace

        def fail_second(source, dest):
            if dest == self.outputs[1]:
                raise OSError("模拟第二份发布失败")
            replace(source, dest)

        with mock.patch.object(serve.subprocess, "run", side_effect=self.fake_render):
            with mock.patch.object(serve.os, "replace", side_effect=fail_second):
                with self.assertRaisesRegex(OSError, "模拟第二份发布失败"):
                    self.refresh()
        self.assertTrue(all(path.read_bytes() == b"old: subscription\n" for path in self.outputs))
        self.assertEqual(self.cache.read_text(encoding="utf-8"), "old: cache\n")

    def test_external_cache_body_is_published_before_its_etag(self):
        name = Path(clash_subs.EXTERNAL_CACHE_DIR) / "provider.yaml"
        meta = name.with_suffix(".meta.yaml")
        (self.base / name).parent.mkdir()
        for relative in (name, meta):
            (self.base / relative).write_text("old: vendor\n", encoding="utf-8")

        def cache_render(command, **kwargs):
            self.fake_render(command, **kwargs)
            for relative in (name, meta):
                clash_subs.dump_yaml(str(Path(command[6]) / relative), {"new": "vendor"})

        with mock.patch.object(serve.subprocess, "run", side_effect=cache_render):
            with mock.patch.object(serve.os, "replace", wraps=os.replace) as replace:
                self.assertEqual(self.refresh(), 4)
        installed = [dest for _, dest in (call.args for call in replace.call_args_list)
                     if dest in {self.base / name, self.base / meta}]
        self.assertEqual(installed, [self.base / name, self.base / meta])

    def test_daily_schedule_uses_configured_local_time_and_persisted_stamp(self):
        worker = serve.RefreshWorker(self.base, self.generator, self.stats_lock)
        schedule = {"refresh_mode": "daily", "daily_refresh_time": "04:30"}
        worker.daily_stamp.touch()
        previous = datetime(2026, 12, 9, 4, 30).timestamp()
        os.utime(worker.daily_stamp, (previous, previous))

        with mock.patch.object(serve, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 10, 4, 29)
            due, _, _ = worker.due(schedule)
            self.assertFalse(due)
            clock.now.return_value = datetime(2026, 12, 10, 4, 30)
            due, _, scheduled_at = worker.due(schedule)
            self.assertTrue(due)
            self.assertEqual(scheduled_at, datetime(2026, 12, 10, 4, 30))
            stamp = scheduled_at.timestamp()
            os.utime(worker.daily_stamp, (stamp, stamp))
            self.assertFalse(worker.due(schedule)[0])


if __name__ == "__main__":
    unittest.main()
