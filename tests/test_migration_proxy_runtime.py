import json
from contextlib import nullcontext
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ai_stack'))
import migration_proxy_runtime as runtime
import yaml


class ProxyRuntimeTest(unittest.TestCase):
    def test_ssh_input_must_match_rehearsal(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(runtime, 'SUBS', Path(tmp, 'clash')):
            state = Path(tmp, 'clash.ssh-ipv4.yaml')
            state.write_text("address: 1.1.1.1\nnat: false\n")
            record = {'ssh_input_sha256': runtime.sha256(state)}
            runtime.check_host_input(record)
            state.write_text("address: 8.8.8.8\nnat: false\n")
            with self.assertRaises(runtime.RuntimeErrorSafe):
                runtime.check_host_input(record)

    def test_meter_stage_checks_source_age_ledger_and_zero_counter(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            stage = root / 'meter'
            stage.mkdir()
            source = 'a' * 64
            target = 'b' * 64
            counters = {f'c-{direction}-{port}': 0 for direction in ('in', 'out') for port in runtime.PORTS}
            rule = b'fixture rules'
            data = {'subscriptions': [{'token': f'{port:032x}', 'port': port, 'disabled': False,
                                       'usage': {'period_bytes': 7, 'total_bytes': 11, 'period_started': '2026-04-01'}}
                                      for port in sorted(runtime.PORTS)]}
            ledger = yaml.safe_dump(data).encode()
            sidecar = yaml.safe_dump({'counters': counters, 'last_at': None}).encode()
            receipt = {'source_machine': source, 'target_machine': target, 'captured_at_epoch': int(time.time()),
                       'format': 1, 'kind': 'target-meter-provisional-zero', 'final_clash_metering': False,
                       'source_tail_bytes': None, 'source_subs_sha256': runtime.meter.digest(ledger),
                       'subs_sha256': runtime.meter.digest(ledger), 'nft_state_sha256': runtime.meter.digest(sidecar),
                       'account_count': 5, 'persisted_total_bytes': 55, 'persisted_period_bytes': 35,
                       'disabled_ports': [], 'counter_names': sorted(counters)}
            (root / 'subs.yaml').write_bytes(ledger)
            for name, body in (('subs.yaml', ledger), ('.nft_state.yaml', sidecar), ('clash-subs.nft', rule)):
                (stage / name).write_bytes(body)
            def write():
                (stage / 'meter.json').write_text(json.dumps(receipt))

            write()
            local = {'target_exit': '1.1.1.1'}
            with patch.object(runtime, 'BASE', root), patch.object(runtime, 'private'), \
                    patch.object(runtime.meter, 'machine', return_value=target), \
                    patch.object(runtime.meter, 'private_bytes', side_effect=lambda path, *args, **kwargs: path.read_bytes()):
                self.assertEqual(runtime.checked_meter_stage(stage, source, root, local)[1:], (ledger, sidecar, rule))
                with self.assertRaisesRegex(runtime.RuntimeErrorSafe, '身份'):
                    runtime.checked_meter_stage(stage, 'c' * 64, root, local)
                counters[next(iter(counters))] = 1
                corrupt = yaml.safe_dump({'counters': counters, 'last_at': None}).encode()
                (stage / '.nft_state.yaml').write_bytes(corrupt)
                receipt['nft_state_sha256'] = runtime.meter.digest(corrupt)
                write()
                with self.assertRaisesRegex(runtime.RuntimeErrorSafe, '计数未验证为零'):
                    runtime.checked_meter_stage(stage, source, root, local)
                receipt['captured_at_epoch'] -= runtime.MAX_METER_AGE + 1
                write()
                with self.assertRaisesRegex(runtime.RuntimeErrorSafe, '已过期'):
                    runtime.checked_meter_stage(stage, source, root, local)

    def test_nft_scope_requires_exact_input_and_output_counters(self):
        counters = [{'counter': {'name': f'c-{direction}-{port}'}} for port in runtime.PORTS
                    for direction in ('in', 'out')]
        self.assertEqual(runtime.meter_ports(json.dumps({'nftables': counters})), runtime.PORTS)
        self.assertEqual(runtime.meter_ports(json.dumps({'nftables': counters[:-1]})), set())

    def test_root_starts_only_meter_before_sing_box(self):
        units = runtime.meter_files(Path('/var/lib/howe-migration/example'))
        self.assertEqual(set(units), {runtime.SYSTEMD / runtime.METER, runtime.DROP_IN})
        self.assertIn(b'boot-meter', units[runtime.SYSTEMD / runtime.METER])
        self.assertIn(b'Requires=howe-clash-subs-runtime-meter.service', units[runtime.DROP_IN])

    def test_initial_meter_checks_table_without_replacing_sidecar(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            base = package / 'clash'
            base.mkdir()
            (base / '.nft_state.yaml').write_bytes(b'checked zero')
            (package / 'meter.nft').write_bytes(b'sealed rules')
            state = {'phase': 'applying', 'meter_introduced': True, 'meter_verified': False,
                     'new_inode': base.stat().st_ino}
            with patch.object(runtime, 'package_manifest'), patch.object(runtime, 'state', return_value=state), \
                    patch.object(runtime, 'SUBS', base), patch.object(runtime.meter, 'LOCK', package / 'stats.lock'), \
                    patch.object(runtime, 'package_ports', return_value=runtime.PORTS), \
                    patch.object(runtime.meter, 'stats_lock', return_value=nullcontext()), \
                    patch.object(runtime, 'nft_table', side_effect=[None, b'new table']), \
                    patch.object(runtime, 'meter_ports', return_value=runtime.PORTS), \
                    patch.object(runtime, 'command') as command, \
                    patch.object(runtime.meter, 'target_check') as check:
                runtime.boot_meter(package)
            command.assert_called_once_with('nft', '-f', '-', stdin=b'sealed rules')
            check.assert_called_once_with(package)
            self.assertEqual((base / '.nft_state.yaml').read_bytes(), b'checked zero')

    def test_missing_source_ledger_approval_stops_before_any_write(self):
        approved = {'transaction_sha256': 'fixture', 'verified_source_ledger_sha256': 'old-ledger'}
        with tempfile.TemporaryDirectory() as temporary:
            approval = Path(temporary) / 'approval.json'
            approval.write_text(json.dumps(approved))
            with patch.object(runtime, 'private'), patch.object(runtime, 'systemctl') as systemctl, \
                    patch.object(runtime, 'save') as save:
                with self.assertRaises(runtime.RuntimeErrorSafe):
                    runtime.apply(Path(temporary), {'ledger_sha256': 'current-ledger'}, 'fixture', approval)
            systemctl.assert_not_called()
            save.assert_not_called()

    def test_automatic_recovery_does_not_undo_accepted_client_cutover(self):
        with patch.object(runtime, 'state', return_value={'phase': 'accepted', 'transaction': 'fixture'}), \
                patch.object(runtime, 'command') as command, patch.object(runtime, 'systemctl') as systemctl:
            runtime.restore(Path('fixture'), {}, 'fixture', automatic=True)
        command.assert_not_called()
        systemctl.assert_not_called()

    def test_successful_handoff_keeps_runtime_at_deadline_without_accepting_client(self):
        state = {'phase': 'active', 'transaction': 'fixture', 'cutover_ready': True}
        with patch.object(runtime, 'state', return_value=state), \
                patch.object(runtime, 'sha256') as digest, patch.object(runtime, 'save') as save:
            runtime.restore(Path('fixture'), {}, 'fixture', automatic=True)
        digest.assert_not_called()
        save.assert_not_called()

    def test_unfinished_automatic_recovery_still_restores_original_baseline(self):
        manifest = {'baseline': {'singbox_unit': 'original', 'singbox': 'original'}}
        initial = {'phase': 'arming', 'transaction': 'fixture'}
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            for name in runtime.NATIVE:
                (package / name).write_bytes(b'fixture')
            with patch.object(runtime, 'state', return_value=initial), \
                    patch.object(runtime, 'SYSTEMD', package / 'units'), \
                    patch.object(runtime, 'meter_files', return_value={}), \
                    patch.object(runtime, 'sha256', return_value='original'), \
                    patch.object(runtime, 'baseline', return_value=manifest['baseline']), \
                    patch.object(runtime, 'save') as save:
                runtime.restore(package, manifest, 'fixture', automatic=True)
            save.assert_called_once_with(package, initial, 'restored')

    def test_handoff_verifies_matching_https_and_live_nodes_before_marking_ready(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package, web = root / 'runtime', root / 'routes'
            web.mkdir()
            expiry = int(time.time()) + 300
            running = {'phase': 'active', 'transaction': 'runtime-digest', 'meter_verified': True,
                       'caddy_package': str(web), 'caddy_transaction': 'web-digest', 'rollback_epoch': expiry}
            state = {'phase': 'applying', 'runtime_package': str(package), 'transaction_sha256': 'web-digest',
                     'runtime_transaction_sha256': 'runtime-digest', 'rollback_epoch': expiry}
            receipt = web / 'state.json'
            receipt.write_text(json.dumps(state))
            with patch.object(runtime, 'state', return_value=running), patch.object(runtime, 'private'), \
                    patch.object(runtime, 'active') as active, patch.object(runtime, 'save') as save:
                with self.assertRaisesRegex(runtime.RuntimeErrorSafe, '尚未加载'):
                    runtime.mark_cutover_ready(package, 'runtime-digest', web, 'web-digest')
                active.assert_not_called()
                save.assert_not_called()
                state['phase'] = 'applied'
                receipt.write_text(json.dumps(state))
                runtime.mark_cutover_ready(package, 'runtime-digest', web, 'web-digest')
                active.assert_called_once_with(package)
                save.assert_called_once_with(package, {**running, 'cutover_ready': True}, 'active')


if __name__ == '__main__':
    unittest.main()
