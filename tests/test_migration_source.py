import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / 'ai_stack' / 'migration_source.sh'
CONFIG, MANIFEST = re.findall(r"<<'PY'[^\n]*\n(.*?)\nPY\n", SCRIPT.read_text(encoding='utf-8'), re.S)
SERVICES = ('ai-db', 'ai-redis', 'new-api', 'sub2api', '9router', 'kiro-rs')


class OnlinePreservationTest(unittest.TestCase):
    def run_body(self, body, *args):
        return subprocess.run([sys.executable, '-c', body, *args], capture_output=True)

    def test_pin_every_running_image_and_reject_unknown_mount(self):
        with tempfile.TemporaryDirectory() as directory:
            stage = Path(directory)
            images = {name: f'example/{name}@sha256:' + 'a' * 64 for name in SERVICES}
            (stage / 'images.json').write_text(json.dumps(images))
            compose = {'services': {name: {} for name in SERVICES}}
            config = stage / '.compose.resolved'
            config.write_text(json.dumps(compose))
            result = self.run_body(CONFIG, directory, '/opt/ai-stack', 'new-api/data')
            self.assertEqual(result.returncode, 0, result.stderr)
            override = json.loads((stage / 'compose.images.json').read_text())['services']
            self.assertEqual(override, {name: {'image': digest, 'pull_policy': 'never'} for name, digest in images.items()})
            compose['services']['new-api']['volumes'] = [{'type': 'bind', 'source': '/root/.ssh'}]
            config.write_text(json.dumps(compose))
            self.assertNotEqual(self.run_body(CONFIG, directory, '/opt/ai-stack', 'new-api/data').returncode, 0)

    def test_manifest_seals_payload_and_omits_private_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            stage = Path(directory)
            (stage / 'scope.tsv').write_text('postgres\tcaptured\nfrps\tnot-present\n')
            (stage / '.capture.log').write_text('private synthetic error')
            (stage / 'postgres').mkdir()
            (stage / 'postgres/newapi.dump').write_bytes(b'synthetic dump')
            result = self.run_body(MANIFEST, directory, 'online', '', '')
            self.assertEqual(result.returncode, 0, result.stderr)
            manifest = json.loads((stage / 'preservation.json').read_text())
            self.assertFalse(manifest['cross_service_consistent'])
            self.assertFalse(manifest['final_clash_metering'])
            self.assertEqual(manifest['scope']['frps'], 'not-present')
            self.assertEqual(set(manifest['files']), {'scope.tsv', 'postgres/newapi.dump'})
            self.assertEqual(manifest['files']['postgres/newapi.dump'], {
                'sha256': hashlib.sha256(b'synthetic dump').hexdigest(), 'size': len(b'synthetic dump'),
            })


if __name__ == '__main__':
    unittest.main()
