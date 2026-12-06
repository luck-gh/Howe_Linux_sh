import copy
from contextlib import nullcontext
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ai_stack'))
import migration_caddyfile as fence


def config():
    return {'apps': {'http': {'servers': {'https': {'routes': [
        {'handle': [{'handler': 'reverse_proxy', 'upstreams': [{'dial': f'127.0.0.1:{port}'}]}]}
        for port in [*sorted(fence.PORTS), '0']
    ]}}}, 'tls': {'certificates': {'unchanged': True}}}}


class CaddyfileFenceTest(unittest.TestCase):
    def setUp(self):
        self.source = ('# reverse_proxy 127.0.0.1:13000\n' + ''.join(
            f'example{port}.test {{\n  reverse_proxy 127.0.0.1:{port}\n}}\n'
            for port in [*sorted(fence.PORTS), 13888])).encode()

    def test_replaces_only_rendered_single_upstreams(self):
        candidate = fence.render(self.source)
        self.assertEqual(candidate.count(b'respond "AI maintenance" 503'), 4)
        self.assertIn(b'  reverse_proxy 127.0.0.1:13888', candidate)
        self.assertIn(b'# reverse_proxy 127.0.0.1:13000', candidate)
        with self.assertRaises(fence.FenceError):
            fence.render(self.source + b'\nimport /etc/caddy/sites/*\n')
        with self.assertRaises(fence.FenceError):
            fence.render(self.source.replace(b'127.0.0.1:13003', b'127.0.0.1:13003 {'))

    def test_expected_json_retains_proxy_and_tls_and_rejects_mixed_upstream(self):
        original = config()
        routes = original['apps']['http']['servers']['https']['routes']
        routes[-1]['handle'][0]['upstreams'][0]['dial'] = '127.0.0.1:13888'
        candidate = fence.expected_candidate(original)
        changed = candidate['apps']['http']['servers']['https']['routes']
        self.assertEqual([item['handle'][0] for item in changed[:-1]], [fence.RESPONSE] * 4)
        self.assertEqual(changed[-1], routes[-1])
        self.assertEqual(candidate['apps']['tls'], original['apps']['tls'])
        routes[0]['handle'][0]['upstreams'].append({'dial': '127.0.0.1:13888'})
        with self.assertRaises(fence.FenceError):
            fence.expected_candidate(original)

    def test_rejects_unsupported_systemd_start_flags(self):
        base = [str(fence.CADDY), 'run', '--config', str(fence.BOOT_FILE)]
        fence.boot_command(base)
        fence.boot_command(base + ['--adapter', 'caddyfile', '--environ'])
        for extra in (['--resume'], ['--watch'], ['--adapter', 'json']):
            with self.assertRaises(fence.FenceError):
                fence.boot_command(base + extra)

    def test_prepare_fails_closed_on_drift_or_changed_proxy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'original'
            source.write_bytes(self.source)
            baseline = config()
            candidate = copy.deepcopy(fence.expected_candidate(baseline))
            candidate['apps']['tls']['certificates']['unchanged'] = False
            target = root / 'candidate'
            with patch.object(fence, 'private_directory'), patch.object(fence, 'BOOT_FILE', source), \
                    patch.object(fence, 'boot_state', return_value={'pid': 123, 'entity': str(source)}), \
                    patch.object(fence, 'live', return_value=(baseline, 'etag')), \
                    patch.object(fence, 'adapt', return_value=baseline), \
                    patch.object(fence, 'adapt_candidate', return_value=candidate):
                with self.assertRaises(fence.FenceError):
                    fence.prepare(target)
            self.assertFalse(target.exists())
            self.assertEqual(source.read_bytes(), self.source)

    def test_diagnostics_redact_unrecognized_keys_and_values(self):
        expected = {'apps': {'servers': {'sensitive.host': {'status_code': 503, 'body': 'secret'}}}}
        actual = {'apps': {'servers': {'sensitive.host': {'status_code': '503', 'body': 'another secret'}}}}
        output = '\n'.join(fence.diagnostics(expected, actual))
        self.assertIn('status_code expected=503:int actual=503:str', output)
        self.assertNotIn('sensitive.host', output)
        self.assertNotIn('secret', output)

    def test_grant_even_unreadable_blocks_recovery_before_any_operation(self):
        with patch.object(fence, 'source_lock', return_value=nullcontext()), \
                patch.object(fence, 'grant_exists', return_value=True), patch.object(fence, 'check') as check, \
                patch.object(fence, 'containers') as containers, patch.object(fence, 'change') as change:
            fence.restore(Path('fixture'))
        check.assert_not_called()
        containers.assert_not_called()
        change.assert_not_called()

    def test_change_persists_disk_before_etag_post_and_checks_readback(self):
        path = Path('synthetic')
        files = {'original': b'original', 'candidate': b'candidate'}
        configs = {'original': {'original': 1}, 'candidate': {'candidate': 1}}
        phases = []
        with patch.object(fence, 'BOOT_FILE') as boot, patch.object(fence, 'bounded_read', side_effect=[b'original', b'candidate']), \
                patch.object(fence.os, 'listxattr', return_value=[], create=True), \
                patch.object(fence, 'atomic_write', side_effect=lambda *args: phases.append('disk')), \
                patch.object(fence, 'api', side_effect=lambda method, body, tag: phases.append((method, tag))), \
                patch.object(fence, 'adapt', return_value=configs['candidate']), \
                patch.object(fence, 'live', return_value=(configs['candidate'], 'new-tag')):
            boot.resolve.return_value = path
            fence.change(path, {'mode': 0o644, 'uid': 0, 'gid': 0}, files, configs,
                         'original', 'original', 'old-tag', 'candidate')
        self.assertEqual(phases, ['disk', ('POST', 'old-tag')])

    def test_candidate_adapter_uses_private_mount_and_the_boot_filename(self):
        result = subprocess.CompletedProcess([], 0, json.dumps({'synthetic': True}).encode())
        with patch.object(fence.subprocess, 'run', return_value=result) as run:
            self.assertEqual(fence.adapt_candidate(Path('candidate'), Path('entity')), {'synthetic': True})
        command = run.call_args.args[0]
        self.assertEqual(command[:5], ['/usr/bin/unshare', '--mount', '--propagation', 'private', '--'])
        self.assertIn('exec /usr/bin/caddy adapt --adapter caddyfile --config /etc/caddy/Caddyfile', command[7])

    def test_source_recovery_restores_processes_before_public_routes(self):
        actual = {name: (name + '-fixture', name == 'ai-db') for name in fence.SERVICES}
        state = {'phase': 'fenced', 'transaction_sha256': 'snapshot',
                 'containers': {name: values[0] for name, values in actual.items()}}
        phases = []

        def invoke(*args):
            phases.append(args[3:])
            return 'PONG' if args[-1] == 'PING' else ''

        with patch.object(fence, 'source_lock', return_value=nullcontext()), \
                patch.object(fence, 'grant_exists', return_value=False), \
                patch.object(fence, 'check', return_value='snapshot'), patch.object(fence, 'state_read', return_value=state), \
                patch.object(fence, 'current_documents', return_value=()), patch.object(fence, 'containers', return_value=actual), \
                patch.object(fence, 'state_write'), patch.object(fence, 'cmd', side_effect=invoke), \
                patch.object(fence, 'wait_applications', side_effect=lambda: phases.append('ports')), \
                patch.object(fence, 'change', side_effect=lambda *args: phases.append('open')):
            fence.restore(Path('fixture'))
        self.assertEqual(phases[1], ('start', 'ai-redis-fixture'))
        self.assertEqual(phases[-2:], ['ports', 'open'])
        self.assertEqual({event[1] for event in phases[3:-2]}, {name + '-fixture' for name in fence.SERVICES[2:]})

    def test_restored_retry_refuses_any_final_transfer_evidence(self):
        transaction = 'a' * 64
        unit = 'howe-ai-source-recovery-' + transaction[:16]
        restored = {'phase': 'restored', 'transaction_sha256': transaction, 'unit': unit}
        configs = {'candidate': config()}
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            final = base / 'outgoing-final'
            final.mkdir()
            with patch.object(fence, 'BASE', base), patch.object(fence, 'state_read', return_value=restored), \
                    patch.object(fence, 'current_documents',
                                 return_value=(Path('entity'), None, None, configs, 'original', 'original')), \
                    patch.object(fence, 'adapt_candidate', return_value=configs['candidate']):
                self.assertEqual(fence.restored_for_retry(base / 'fixture', transaction), restored)
                (final / '.target-restored.sha256').touch()
                with self.assertRaisesRegex(fence.FenceError, '最终包'):
                    fence.restored_for_retry(base / 'fixture', transaction)

    def test_check_live_uses_restored_verification_after_atomic_rollback(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            baseline = config()
            contents = dict.fromkeys(fence.FILES, b'fixture')
            contents.update({
                'Caddyfile.original': self.source,
                'Caddyfile.candidate': fence.render(self.source),
                'baseline.json': json.dumps(baseline).encode(),
                'candidate.json': json.dumps(fence.expected_candidate(baseline)).encode(),
            })
            for name, payload in contents.items():
                (directory / name).write_bytes(payload)
            record = {'format': 1, 'kind': 'caddyfile-fence-prepared',
                      'files': {name: fence.sha(payload) for name, payload in contents.items()}}
            (directory / 'transaction.json').write_text(json.dumps(record))
            (directory / 'state.json').write_text('{"phase": "restored"}')
            with patch.object(fence, 'restored_for_retry') as check_retry, patch.object(fence, 'boot_state') as old_boot:
                transaction = fence.check(directory, live_check=True)
            check_retry.assert_called_once_with(directory, transaction)
            old_boot.assert_not_called()

    def test_rearm_reuses_independent_service_and_replaces_timer_only(self):
        first = datetime(2026, 12, 6, 4, 30, tzinfo=timezone.utc)
        new = datetime(2026, 12, 6, 4, 45, tzinfo=timezone.utc)
        unit = 'howe-ai-source-recovery-fixture'
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            answers = {'is-active': 'active', 'is-enabled': 'enabled', 'show': 'inactive'}
            with patch.object(fence, 'SYSTEMD_PATH', root), patch.object(fence, 'sync_directory'), \
                    patch.object(fence, 'cmd', side_effect=lambda *args: answers.get(args[1], '')) as cmd:
                fence.arm(root / 'package', unit, first)
                service = root / (unit + '.service')
                previous = service.read_bytes()
                inode = service.stat().st_ino
                cmd.reset_mock()
                fence.arm(root / 'package', unit, new, rearm=True)
                self.assertEqual(service.read_bytes(), previous)
                self.assertEqual(service.stat().st_ino, inode)
                self.assertIn('04:45:00 UTC', (root / (unit + '.timer')).read_text())
                calls = [call.args[1:] for call in cmd.call_args_list]
                self.assertEqual(calls[:2], [('disable', '--now', unit + '.timer'), ('stop', unit + '.service')])
                self.assertIn(('enable', '--now', unit + '.timer'), calls)


if __name__ == '__main__':
    unittest.main()
