"""用合成订阅验证单独刷新、批量改期和失败恢复。"""

from contextlib import redirect_stdout
from datetime import date, timedelta
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import call, MagicMock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ai_stack'))
import clash_subscription_manage as manage


class SubscriptionManagementTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = directory.name
        self.today = date.today()
        self.future = (self.today + timedelta(days=30)).isoformat()
        self.command('node-endpoint', '--init', '--server', 'node.example.com')
        self.command('init')
        self.command('defaults', '--exit-ip-show-enabled', 'off', '--quality-check-enabled', 'off')
        template = Path(self.base, 'template.yaml')
        template.write_bytes((ROOT / 'ai_stack/doc/vps.yaml').read_bytes())
        self.command('add', 'first', '--port', '13443', '--password', 'first-password',
                     '--token', 'first-token', '--traffic-gb', '1',
                     '--expire', (self.today - timedelta(days=1)).isoformat())
        self.command('add', 'second', '--port', '13444', '--password', 'second-password',
                     '--token', 'second-token', '--traffic-gb', '1', '--expire', self.future)
        self.path = Path(self.base, 'subs.yaml')
        rows = manage.subs.read_subs(self.base)
        rows[0]['disabled'] = True
        rows[1]['usage']['period_bytes'] = 1024 ** 3
        manage.subs.write_subs(self.base, rows)
        self.outputs = [Path(manage.subs.output_path(self.base, row)) for row in rows]
        with redirect_stdout(io.StringIO()):
            self.command('render', '--all')

    def command(self, *args):
        parsed = manage.subs.build_parser().parse_args(['--base', self.base, *args])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(manage.subs.HANDLERS[parsed.cmd](parsed) or 0, 0)

    def test_refresh_only_selected_subscription(self):
        previous = self.path.read_bytes()
        untouched = self.outputs[1].read_bytes()
        url = 'https://upstream.example.com/sample'
        node = {'name': 'sample (192.0.2.8)', 'type': 'ss', 'server': 'edge.example.com', 'port': 443,
                'cipher': 'aes-128-gcm', 'password': 'synthetic'}
        with patch.object(manage.subs, 'resolve_external_url',
                          side_effect=lambda sub, _: url if sub['name'] == 'first' else None), \
                patch.object(manage.subs, 'fetch_external_yaml', return_value={'proxies': [node]}) as fetch, \
                redirect_stdout(io.StringIO()):
            manage.refresh_one(self.base, 'first')
        self.assertEqual(fetch.call_args_list[0], call(url, self.base, 0, force=True, prefer_cache=False,
                                                      validate=manage.validate_external))
        self.assertIn('edge.example.com', self.outputs[0].read_text(encoding='utf-8'))
        self.assertEqual(self.outputs[1].read_bytes(), untouched)
        self.assertEqual(self.path.read_bytes(), previous)

    def test_preview_is_read_only_and_expiry_preserves_usage(self):
        old_content = self.path.read_bytes()
        old_rows = manage.subs.read_subs(self.base)
        with redirect_stdout(io.StringIO()) as preview:
            manage.set_expiry(self.base, self.future, False)
        self.assertIn('first', preview.getvalue())
        self.assertIn('second', preview.getvalue())
        self.assertEqual(self.path.read_bytes(), old_content)

        with patch.object(manage, 'PRODUCTION_BASE', Path(self.base)), \
                patch.object(manage.stats, 'current_disabled_set', return_value={13443}), \
                patch.object(manage, 'change_ports') as ports, redirect_stdout(io.StringIO()):
            manage.set_expiry(self.base, self.future, True)

        old_rows[0].update(expire=self.future, disabled=False)
        old_rows[1].update(expire=self.future, disabled=True)
        self.assertEqual(manage.subs.read_subs(self.base), old_rows)
        self.assertIn(self.future, self.outputs[0].read_text(encoding='utf-8'))
        self.assertIn('流量用完', self.outputs[1].read_text(encoding='utf-8'))
        ports.assert_called_once_with({13443}, {13444})

    def snapshot(self, **overrides):
        counters = {'c-in-13443': 110, 'c-out-13443': 90, 'c-in-13444': 220, 'c-out-13444': 180}
        counters.update(overrides)
        return json.dumps({'nftables': [{'counter': {'name': key, 'bytes': total}}
                                        for key, total in counters.items()]})

    def test_usage_reset_settles_tail_and_only_counts_new_traffic_next_time(self):
        state_path = Path(self.base, '.nft_state.yaml')
        baseline = {'c-in-13443': 100, 'c-out-13443': 70, 'c-in-13444': 200, 'c-out-13444': 140}
        manage.subs.dump_yaml(str(state_path), {'counters': baseline})
        before = manage.subs.read_subs(self.base)
        before[1]['usage']['total_bytes'] = 2 * 1024 ** 3
        manage.subs.write_subs(self.base, before)
        other_output = self.outputs[0].read_bytes()
        with patch.object(manage, 'PRODUCTION_BASE', Path(self.base)), \
                patch.object(manage.stats, 'nft_dump_json', return_value=self.snapshot()), \
                patch.object(manage.stats, 'current_disabled_set', return_value={13443, 13444}), \
                patch.object(manage, 'change_ports') as ports, redirect_stdout(io.StringIO()):
            manage.reset_usage(self.base, ['second', 'second'])

        after = manage.subs.read_subs(self.base)
        self.assertEqual(after[0], before[0])
        self.assertEqual(self.outputs[0].read_bytes(), other_output)
        self.assertEqual(after[1]['usage']['total_bytes'], 2 * 1024 ** 3 + 60)
        self.assertEqual(after[1]['usage']['period_bytes'], 0)
        self.assertEqual(after[1]['usage']['period_started'], before[1]['usage']['period_started'])
        self.assertEqual(after[1]['expire'], before[1]['expire'])
        self.assertNotIn('流量用完', self.outputs[1].read_text(encoding='utf-8'))
        self.assertEqual(manage.subs.load_yaml(state_path)['counters'],
                         {**baseline, 'c-in-13444': 220, 'c-out-13444': 180})
        ports.assert_called_once_with({13443, 13444}, {13443})

        with patch.object(sys, 'stdin', io.StringIO(self.snapshot(**{'c-in-13444': 223, 'c-out-13444': 184}))):
            self.command('usage-from-nft', '--json', '-')
        records = manage.subs.read_subs(self.base)
        self.assertEqual(records[1]['usage']['period_bytes'], 7)
        self.assertEqual(records[1]['usage']['total_bytes'], 2 * 1024 ** 3 + 67)

    def test_batch_reset_keeps_expired_subscription_disabled(self):
        state_path = Path(self.base, '.nft_state.yaml')
        baseline = manage.subs.nft_byte_counters(json.loads(self.snapshot()))
        manage.subs.dump_yaml(str(state_path), {'counters': baseline})
        rows = manage.subs.read_subs(self.base)
        rows[1]['usage']['period_started'] = (self.today - timedelta(days=40)).isoformat()
        manage.subs.write_subs(self.base, rows)
        with patch.object(manage, 'PRODUCTION_BASE', Path(self.base)), \
                patch.object(manage.stats, 'nft_dump_json', return_value=self.snapshot()), \
                patch.object(manage.stats, 'current_disabled_set', return_value={13443, 13444}), \
                patch.object(manage, 'change_ports') as ports, redirect_stdout(io.StringIO()) as result:
            manage.reset_usage(self.base, ['first', 'second'])
        self.assertIn('已复位 2 条', result.getvalue())
        rows = manage.subs.read_subs(self.base)
        self.assertEqual([row['usage']['period_bytes'] for row in rows], [0, 0])
        self.assertEqual([row['disabled'] for row in rows], [True, False])
        self.assertEqual(rows[1]['usage']['period_started'],
                         manage.subs.expected_period_start(self.today, rows[1]['reset_day']).isoformat())
        ports.assert_called_once_with({13443, 13444}, {13443})

    def test_reset_missing_baseline_refuses_to_change_any_subscription(self):
        previous = self.path.read_bytes()
        with patch.object(manage, 'PRODUCTION_BASE', Path(self.base)), \
                patch.object(manage.stats, 'nft_dump_json') as nft, \
                self.assertRaisesRegex(ValueError, '缺少有效的 nft 计量基线'):
            manage.reset_usage(self.base, ['first'])
        nft.assert_not_called()
        self.assertEqual(self.path.read_bytes(), previous)

    def test_publish_failure_restores_disabled_ports(self):
        old_content = self.path.read_bytes()
        with patch.object(manage, 'PRODUCTION_BASE', Path(self.base)), \
                patch.object(manage.stats, 'current_disabled_set', return_value={13443}), \
                patch.object(manage, 'change_ports') as ports, \
                patch.object(manage.subs, 'publish_subscription_documents', side_effect=OSError), \
                self.assertRaises(OSError):
            manage.set_expiry(self.base, self.future, True)
        self.assertEqual(ports.call_args_list, [call({13443}, {13444}), call({13444}, {13443})])
        self.assertEqual(self.path.read_bytes(), old_content)

    def test_connection_ip_rejected_but_ip_in_name_allowed(self):
        node = {'name': 'sample (192.0.2.8)', 'server': 'node.example.com'}
        self.assertFalse(manage.has_ip_endpoint(node))
        node['ws-opts'] = {'headers': {'Host': '192.0.2.8:443'}}
        self.assertTrue(manage.has_ip_endpoint(node))

    def test_ip_from_upstream_does_not_replace_existing_cache(self):
        url = 'https://upstream.example.com/rejected'
        directory, cache, _ = manage.subs._external_cache_paths(self.base, url)
        Path(directory).mkdir()
        previous = b'proxies: [{name: valid, server: edge.example.com}]\n'
        Path(cache).write_bytes(previous)
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'proxies: [{name: bad, server: 192.0.2.8}]\n'
        with patch.object(manage.subs, 'resolve_external_url', return_value=url), \
                patch.object(manage.subs.urllib.request, 'urlopen', return_value=response), \
                self.assertRaises(ValueError):
            manage.refresh_one(self.base, 'first')
        self.assertEqual(Path(cache).read_bytes(), previous)


if __name__ == '__main__':
    unittest.main()
