import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / 'ai_stack' / 'migration_source.sh'
SOURCE = SCRIPT.read_text(encoding='utf-8')
CONFIG, MANIFEST = re.findall(r"<<'PY'[^\n]*\n(.*?)\nPY\n", SOURCE, re.S)
KIRO_JSON = re.search(r"<<'KIRO_JSON'\n(.*?)\nKIRO_JSON\n", SOURCE, re.S)[1]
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

    def test_ai_stop_bounds_only_kiro_and_checks_persistent_stop(self):
        self.assertIn('docker kill --signal=SIGTERM', DRAIN)
        self.assertNotRegex(DRAIN, r'SIGKILL|--kill-after')
        self.assertEqual(DRAIN.count('docker stop'), 1)
        self.assertIn('docker stop --timeout 15 "${ai_stop_ids[kiro-rs]}"', DRAIN)
        self.assertNotIn('ss -Htn state established', SOURCE)
        self.assertIn('record["HasBeenManuallyStopped"] is True', DRAIN)
        self.assertIn('rm -- "$stage/.kiro-json-before"', SOURCE)

    def test_kiro_json_uses_real_baseline_names_and_rejects_post_stop_changes(self):
        def add_file(archive, name, data):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, BytesIO(data))

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory).resolve()
            root, online, receipt = work / 'config', work / 'online.tar', work / 'receipt'
            root.mkdir()
            item = root / 'arbitrary-credential-filename.json'
            baseline = b'{"mock": 1234}'
            contents = BytesIO()
            with tarfile.open(fileobj=contents, mode='w:gz') as inner:
                add_file(inner, 'kiro-rs/config/' + item.name, baseline)
            with tarfile.open(online, mode='w:') as outer:
                add_file(outer, './ai-bind.tar.gz', contents.getvalue())
            item.write_bytes(b'{"mock": 1}')
            self.assertNotEqual(self.run_body(KIRO_JSON, str(root), str(online), str(receipt), 'before').returncode, 0)
            item.write_bytes(baseline)
            self.assertEqual(self.run_body(KIRO_JSON, str(root), str(online), str(receipt), 'before').returncode, 0)
            self.assertEqual(self.run_body(KIRO_JSON, str(root), str(online), str(receipt), 'after').returncode, 0)
            item.write_bytes(b'{"mock": 4321}')
            self.assertNotEqual(self.run_body(KIRO_JSON, str(root), str(online), str(receipt), 'after').returncode, 0)

    @unittest.skipUnless(BASH, '需要 Linux Bash')
    def test_stop_rejects_137_and_accepts_clean_sigterm(self):
        fixture = r'''
exec {journal_stderr}>&2
for app in "${ai_apps[@]}"; do
  ai_stop_ids[$app]=$app
  ai_stop_restarts[$app]=0
done
drain_cli() {
  if [[ ${@: -1} == "$FAILING_APP" ]]; then printf 'exited %s %s 0\n' "$EXIT_RESULT" "$FAILING_OOM"
  else printf 'exited 0 false 0\n'; fi
}
kiro_bounded_stop=$APPROVED_KIRO
stopped_apps
'''
        for code, app, oom, approved, expected in [('143', 'kiro-rs', 'false', 'false', 0),
                                                   ('137', 'kiro-rs', 'false', 'false', 2),
                                                   ('137', 'kiro-rs', 'false', 'true', 0),
                                                   ('137', 'kiro-rs', 'true', 'true', 2),
                                                   ('137', 'new-api', 'false', 'true', 2)]:
            with self.subTest(code=code, app=app, oom=oom, approved=approved):
                result = subprocess.run([BASH, '-c', 'kiro_diagnostic=false\n' + DRAIN + fixture],
                                        env={**os.environ, 'EXIT_RESULT': code, 'FAILING_APP': app,
                                             'FAILING_OOM': oom, 'APPROVED_KIRO': approved}, capture_output=True)
                self.assertEqual(result.returncode, expected, result.stderr)
                if expected:
                    self.assertIn(f'AI_STOP_ABNORMAL container={app} status=exited exit={code}'.encode(), result.stderr)


if __name__ == '__main__':
    unittest.main()
