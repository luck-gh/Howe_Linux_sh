import copy
from io import BytesIO
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ai_stack'))
import migration_target_ai as target


def fixture():
    services = {}
    for name, ports in target.BINDINGS.items():
        entry = {'container_name': name, 'networks': {'ai-stack': None}, 'volumes': []}
        for root, (destination, read_only) in ports.items():
            entry['volumes'].append({'type': 'bind', 'source': str(target.AI / root), 'target': destination,
                                     'read_only': read_only})
        if name in target.PORTS:
            entry['ports'] = [{'published': target.PORTS[name], 'target': 3000, 'host_ip': '0.0.0.0'}]
        services[name] = entry
    images = {name: f'example/{name}@sha256:' + 'a' * 64 for name in services}
    return {'services': services, 'networks': {'ai-stack': {'name': 'ai-stack'}}}, images


class TargetAIRecoveryTest(unittest.TestCase):
    def test_preserves_target_shared_configuration(self):
        source = b'AI_DB_PASS=new_secret\nNEWAPI_TOKEN=new_token\nS2A_JWT_SECRET=new_jwt\nVPS_IP=source\nDOMAIN=source\n'
        current = b'# share this\nVPS_IP=target\nDOMAIN=target\nNEWAPI_TOKEN=old\nCLASH_TEST=$target\n'
        result = target.merged_env(source, current)
        self.assertTrue(result.startswith(b'# share this\nVPS_IP=target\nDOMAIN=target\nCLASH_TEST=$target\n'))
        self.assertIn(b'NEWAPI_TOKEN=new_token\n', result)
        self.assertNotIn(b'source\n', result)
        self.assertNotIn(b'old\n', result)

    def test_run_time_credentials_can_live_in_compose_and_config(self):
        document = {'services': {'ai-db': {'environment': {'POSTGRES_PASSWORD': 'synthetic-db'}},
                                 'new-api': {'environment': {'SESSION_SECRET': 'synthetic-session'}},
                                 'sub2api': {'environment': {}}}}
        with tempfile.TemporaryDirectory() as temporary:
            layout = Path(temporary)
            mounted = layout / 'sub2api/data/config.yaml'
            mounted.parent.mkdir(parents=True)
            mounted.write_text('jwt:\n  secret: "synthetic-token" # fixture\ntimezone: UTC\n', encoding='utf-8')
            report = target.authentication(document, layout)
            self.assertEqual(report, {
                'postgres_password': ('compose.ai-db.POSTGRES_PASSWORD', True),
                'newapi_session': ('compose.new-api.SESSION_SECRET', True),
                'sub2api_jwt': ('bind.sub2api/data/config.yaml.jwt.secret', True),
            })
            mounted.write_text('jwt:\n  secret: ""\n', encoding='utf-8')
            self.assertFalse(target.authentication(document, layout)['sub2api_jwt'][1])
            document['services']['sub2api']['environment']['JWT_SECRET'] = 'synthetic-override'
            self.assertEqual(target.authentication(document, layout)['sub2api_jwt'], ('compose.sub2api.JWT_SECRET', True))
        self.assertEqual(target.merged_env(b'INST_NEWAPI=true\n', b'VPS_IP=target\nAI_DB_PASS=stale\n'),
                         b'VPS_IP=target\nINST_NEWAPI=true\n')

    def test_pins_all_services_rejects_unsafe_features_and_exposes_only_loopback(self):
        document, images = fixture()
        validated = target.validate_compose(copy.deepcopy(document), images)['services']
        for service, image in images.items():
            self.assertEqual(validated[service]['image'], image)
            self.assertEqual(validated[service]['pull_policy'], 'never')
        self.assertEqual({validated[name]['ports'][0]['host_ip'] for name in target.PORTS}, {'127.0.0.1'})
        document['services']['new-api']['volumes'][0]['source'] = str(target.AI / 'clash')
        with self.assertRaises(target.TargetError):
            target.validate_compose(document, images)

    def test_does_not_start_when_source_write_grant_has_not_arrived(self):
        engine = object()
        with patch.object(target, 'read_state', return_value={'phase': 'prepared', 'manifest': 'fixture'}), \
                patch.object(target, 'check_grant', side_effect=target.TargetError('no grant')), \
                patch.object(target, 'check_fence') as fence, patch.object(target, 'compose') as compose:
            with self.assertRaisesRegex(target.TargetError, 'no grant'):
                target.start(engine, Path('fence'))
        fence.assert_not_called()
        compose.assert_not_called()

    def test_blocks_target_applications_until_target_routes_are_closed(self):
        with patch.object(target, 'read_state', return_value={'phase': 'prepared', 'manifest': 'fixture'}), \
                patch.object(target, 'check_grant'), \
                patch.object(target, 'check_fence', side_effect=target.TargetError('public route')), \
                patch.object(target, 'compose') as compose, patch.object(target, 'install') as install:
            with self.assertRaisesRegex(target.TargetError, 'public route'):
                target.start(object(), Path('fence'))
        install.assert_not_called()
        compose.assert_not_called()
        with self.assertRaises(target.TargetError):
            target.no_ai_proxy({'handler': 'reverse_proxy', 'upstreams': [{'dial': 'localhost:13001'}]})

    def test_nested_archives_refuse_injection(self):
        with tempfile.TemporaryDirectory() as root:
            archive_path = Path(root) / 'payload.tar.gz'
            output = Path(root) / 'destination'
            output.mkdir()
            with tarfile.open(archive_path, 'w:gz') as archive:
                member = tarfile.TarInfo('clash/subs.yaml')
                member.size = 1
                archive.addfile(member, BytesIO(b'x'))
            with self.assertRaises(target.TargetError):
                target.nested(archive_path, output, target.APP_FILES, True)
            self.assertEqual(list(output.iterdir()), [])

    def test_online_preflight_uses_same_validator_and_leaves_no_state_or_candidate(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            env, compose = base / '.env', base / 'docker-compose.yml'
            env.write_bytes(b'OLD=env\n')
            compose.write_bytes(b'old compose\n')
            workdirs = []

            def unpack(work):
                workdirs.append(work)
                (work / 'temporary-secret').write_bytes(b'fixture')

            def validate(_engine, work, old_env):
                self.assertEqual((work / 'temporary-secret').read_bytes(), b'fixture')
                self.assertEqual(old_env, env)

            with patch.object(target, 'BASE', base), \
                    patch.object(target, 'target_configuration', return_value=(env, compose)), \
                    patch.object(target, 'unpack_online', side_effect=unpack), \
                    patch.object(target, 'validate_configuration', side_effect=validate) as shared, \
                    patch.object(target, 'publish_state') as publish:
                target.preflight_online(object())
            shared.assert_called_once()
            publish.assert_not_called()
            self.assertFalse(workdirs[0].exists())
            self.assertEqual(set(base.iterdir()), {env, compose})


if __name__ == '__main__':
    unittest.main()
