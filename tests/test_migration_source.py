import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / 'ai_stack' / 'migration_source.sh'
SOURCE = SCRIPT.read_text(encoding='utf-8')
CONFIG, MANIFEST = re.findall(r"<<'PY'[^\n]*\n(.*?)\nPY\n", SOURCE, re.S)
DRAIN = SOURCE[SOURCE.index('ai_apps=('):SOURCE.index('\ncapture() {')]
BASH = os.environ.get('HOWE_TEST_BASH') or (shutil.which('bash') if sys.platform.startswith('linux') else None)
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

    def test_ai_stop_explicitly_uses_only_sigterm_and_checks_persistent_stop(self):
        self.assertIn('docker kill --signal=SIGTERM', DRAIN)
        self.assertNotRegex(DRAIN, r'SIGKILL|--kill-after|docker stop')
        self.assertIn('AI_DRAIN_WAIT_ELAPSED_GRACEFUL_SIGTERM_NEXT', SOURCE)
        self.assertIn('record["HasBeenManuallyStopped"] is True', DRAIN)

    @unittest.skipUnless(BASH, '需要 Linux Bash')
    def test_stop_rejects_137_and_accepts_clean_sigterm(self):
        fixture = r'''
exec {journal_stderr}>&2
for app in "${ai_apps[@]}"; do
  ai_stop_ids[$app]=$app
  ai_stop_restarts[$app]=0
done
drain_cli() {
  if [[ ${@: -1} == kiro-rs ]]; then printf 'exited %s false 0\n' "$EXIT_RESULT"
  else printf 'exited 0 false 0\n'; fi
}
stopped_apps
'''
        okay = subprocess.run([BASH, '-c', DRAIN + fixture], env={**os.environ, 'EXIT_RESULT': '143'}, capture_output=True)
        self.assertEqual(okay.returncode, 0, okay.stderr)
        failed = subprocess.run([BASH, '-c', DRAIN + fixture], env={**os.environ, 'EXIT_RESULT': '137'}, capture_output=True)
        self.assertEqual(failed.returncode, 2)
        self.assertIn(b'AI_STOP_ABNORMAL container=kiro-rs status=exited exit=137', failed.stderr)


if __name__ == '__main__':
    unittest.main()
