"""使用合成状态验证服务操作和手动预期记录。"""

from contextlib import redirect_stdout
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ai_stack'))
import service_control as services


API = services.Service('NEWAPI', 'New-API', 'docker', 'new-api')
CADDY = services.Service('CADDY', 'Caddy', 'systemd', 'caddy')
RUNNING = services.Status('installed', 'running')
STOPPED = services.Status('installed', 'stopped')


class ServiceControlTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)

    def read_snapshot(self):
        with redirect_stdout(io.StringIO()) as output:
            services.snapshot(self.base, [API])
        return output.getvalue().strip().split('|')

    def test_downloaded_image_can_create_only_the_selected_service(self):
        spec = {'new-api': {'image': 'docker.io/example/app:one'}}
        found = services.docker_status(API, spec, {}, {'docker.io/example/app:one'})
        self.assertEqual(found, services.Status('downloaded', 'missing'))
        self.assertEqual(services.allowed(API, found), ('start',))
        self.assertEqual(services.command(self.base, API, found, 'start'), (
            ['docker', 'compose', 'up', '-d', '--pull', 'never', '--no-build', '--no-recreate', '--no-deps', 'new-api'],
            self.base,
        ))
        self.assertEqual(services.docker_status(API, spec, {}, set()).installation, 'not-downloaded')

    def test_verified_commands_distinguish_manual_and_unexpected_stop(self):
        with patch.object(services, 'observe', side_effect=[{API.key: STOPPED}, {API.key: RUNNING}]), \
                patch.object(services.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)):
            services.control(self.base, API, 'start')
        with patch.object(services, 'observe', return_value={API.key: STOPPED}):
            result = self.read_snapshot()
        self.assertEqual(result[2:4], ['stopped', 'running'])
        self.assertEqual(result[5:7], ['start', 'done'])

        with patch.object(services, 'observe', side_effect=[{API.key: RUNNING}, {API.key: STOPPED}]), \
                patch.object(services.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)):
            services.control(self.base, API, 'stop')
        with patch.object(services, 'observe', return_value={API.key: STOPPED}):
            result = self.read_snapshot()
        self.assertEqual(result[2:4], ['stopped', 'stopped'])
        self.assertEqual(result[5:7], ['stop', 'done'])

    def test_failed_start_remains_in_history_without_changing_expected_state(self):
        with patch.object(services, 'observe', return_value={API.key: STOPPED}), \
                patch.object(services.subprocess, 'run', return_value=subprocess.CompletedProcess([], 5)):
            with self.assertRaises(services.ControlError):
                services.control(self.base, API, 'start')
            row = self.read_snapshot()
        self.assertEqual(row[2:4], ['stopped', '-'])
        self.assertEqual(row[5:7], ['start', 'failed'])
        with redirect_stdout(io.StringIO()) as output:
            services.history(self.base, API)
        self.assertIn('|start|failed|stopped|stopped', output.getvalue())

    def test_query_failure_does_not_mark_native_services_unknown(self):
        with patch.object(services, 'project', side_effect=OSError), \
                patch.object(services, 'native_status', return_value=RUNNING):
            report = services.observe(self.base, [API, CADDY])
        self.assertEqual(report, {API.key: services.Status('unknown', 'unknown'), CADDY.key: RUNNING})

    def test_read_only_and_proxy_protection_do_not_create_a_log(self):
        with patch.object(services, 'observe', return_value={API.key: RUNNING}):
            self.assertEqual(self.read_snapshot()[3:7], ['-', '-', '-', '-'])
        self.assertFalse((self.base / 'service-control.sqlite3').exists())
        self.assertEqual(services.allowed(CADDY, RUNNING), ('start',))
        with patch.object(services, 'observe', return_value={CADDY.key: RUNNING}), \
                patch.object(services.subprocess, 'run') as runner, self.assertRaises(services.ControlError):
            services.control(self.base, CADDY, 'restart')
        runner.assert_not_called()


if __name__ == '__main__':
    unittest.main()
