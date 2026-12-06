import hashlib
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ai_stack'))
from migration_rehearse import Engine, RehearsalError, SERVICES, extract_payload


class OfflineRehearsalTest(unittest.TestCase):
    def archive(self, *, tampered=False, linked=False):
        images = {service: f'example/{service}@sha256:' + 'a' * 64 for service in SERVICES}
        files = {'images.json': json.dumps(images).encode(), 'postgres/newapi.dump': b'dump-newapi',
                 'postgres/sub2api.dump': b'dump-sub2api', 'redis.rdb': b'RDB-data'}
        manifest = {'format': 1, 'kind': 'online-preservation', 'cross_service_consistent': False,
                    'final_clash_metering': False, 'scope': dict.fromkeys(('ai-config', 'postgres', 'redis'), 'captured'),
                    'files': {name: {'size': len(value), 'sha256': hashlib.sha256(value).hexdigest()}
                              for name, value in files.items()}}
        if tampered:
            files['redis.rdb'] = b'RDB-fake'
        files['preservation.json'] = json.dumps(manifest).encode()
        files['ai-config.tar.gz'] = b'Excluded configuration and credential files'
        data = BytesIO()
        with tarfile.open(fileobj=data, mode='w') as archive:
            for name, value in files.items():
                member = tarfile.TarInfo('./' + name)
                member.size = len(value)
                archive.addfile(member, BytesIO(value))
            if linked:
                unsafe = tarfile.TarInfo('unsupported-link')
                unsafe.type = tarfile.SYMTYPE
                unsafe.linkname = '/root/.ssh'
                archive.addfile(unsafe)
        data.seek(0)
        return tarfile.open(fileobj=data, mode='r:')

    def test_only_extracts_verified_database_material(self):
        with tempfile.TemporaryDirectory() as temporary, self.archive() as archive:
            work = Path(temporary)
            self.assertEqual(set(extract_payload(archive, work)), set(SERVICES))
            self.assertEqual((work / 'postgres/newapi.dump').read_bytes(), b'dump-newapi')
            self.assertFalse((work / 'ai-config.tar.gz').exists())

    def test_rejects_tampered_or_linked_archive(self):
        for case in ({'tampered': True}, {'linked': True}):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temporary, self.archive(**case) as archive:
                with self.assertRaises(RehearsalError):
                    extract_payload(archive, Path(temporary))

    def test_container_isolated_and_removed_if_restore_fails(self):
        engine = Engine(None)
        identifier = 'a' * 64
        isolated = {'HostConfig': {'NetworkMode': 'none', 'PortBindings': {}, 'PublishAllPorts': False,
                                   'Binds': [], 'Privileged': False}, 'Mounts': [{'Type': 'volume'}]}
        engine.run = Mock(side_effect=[subprocess.CompletedProcess([], 0, identifier.encode()),
                                      subprocess.CompletedProcess([], 0, json.dumps([isolated]).encode()),
                                      subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 0)])
        with self.assertRaisesRegex(RuntimeError, 'synthetic restore failure'):
            with engine.container('pg', 'postgres@sha256:' + 'b' * 64, (), ('postgres',)):
                raise RuntimeError('synthetic restore failure')
        create = engine.run.call_args_list[0].args
        self.assertEqual(create[create.index('--network') + 1], 'none')
        self.assertNotIn('--publish', create)
        self.assertNotIn('--mount', create)
        self.assertEqual(engine.run.call_args_list[-1].args, ('rm', '-fv', identifier))


if __name__ == '__main__':
    unittest.main()
