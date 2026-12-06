"""使用隔离目录检查 Caddy 归档与安全恢复."""

import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
ENTRY = Path("etc/caddy/Caddyfile")
MANAGED = Path("opt/ai-stack/caddy/Caddyfile")


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "需要 Linux bash 与 GNU tar")
class CaddyBackupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.source = base / "source"
        self.destination = base / "destination"
        self.backup = base / "backup"
        for directory in (self.source / ENTRY.parent, self.source / MANAGED.parent,
                          self.source / "var/lib/caddy", self.backup, self.destination):
            directory.mkdir(parents=True)
        self.archive = self.backup / "caddy.tar.gz"
        self.cert = Path("var/lib/caddy/cert.pem")
        (self.source / self.cert).write_text("test certificate\n")

    def run_shell(self, command):
        return subprocess.run(
            ["bash", "-c", 'source "$1/ai_stack/backup_lib.sh"\n'
             'warn() { printf "%s\\n" "$*" >&2; }\n' + command,
             "test", str(ROOT), str(self.source), str(self.backup), str(self.destination)],
            env=dict(os.environ, BACKUP_AI_BASE="/opt/ai-stack"),
            capture_output=True, text=True, timeout=20,
        )

    def round_trip(self):
        result = self.run_shell('_bk_do_caddy "$3" "$2" && _bk_rs_caddy "$3/caddy.tar.gz" "$4"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.destination / self.cert).read_text(), "test certificate\n")

    def test_managed_caddyfile_survives_backup_restore_and_rebackup(self):
        (self.source / MANAGED).write_text("source routes\n")
        (self.source / ENTRY).symlink_to("/" + MANAGED.as_posix())
        (self.source / "etc/caddy/routes").write_text("imported routes\n")
        (self.destination / ENTRY.parent).mkdir(parents=True)
        (self.destination / MANAGED.parent).mkdir(parents=True)
        (self.destination / MANAGED).write_text("old routes\n")
        (self.destination / ENTRY).symlink_to(self.destination / MANAGED)
        self.round_trip()
        with tarfile.open(self.archive) as archive:
            self.assertTrue(archive.getmember(MANAGED.as_posix()).isfile())
            self.assertEqual(archive.getmember(ENTRY.as_posix()).linkname, "../../" + MANAGED.as_posix())
        self.assertEqual(os.readlink(self.source / ENTRY), "/" + MANAGED.as_posix())
        self.assertEqual((self.destination / ENTRY).read_text(), "source routes\n")
        self.assertEqual((self.destination / "etc/caddy/routes").read_text(), "imported routes\n")
        self.assertEqual((self.destination / ENTRY).resolve(), self.destination / MANAGED)
        result = self.run_shell('_bk_do_caddy "$3" "$4"')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_regular_caddyfile_remains_regular(self):
        (self.source / ENTRY).write_text("package routes\n")
        self.round_trip()
        self.assertFalse((self.destination / ENTRY).is_symlink())
        self.assertEqual((self.destination / ENTRY).read_text(), "package routes\n")
        with tarfile.open(self.archive) as archive:
            self.assertNotIn(MANAGED.as_posix(), archive.getnames())

    def test_missing_managed_file_fails_before_creating_archive(self):
        (self.source / ENTRY).symlink_to("/" + MANAGED.as_posix())
        result = self.run_shell('_bk_do_caddy "$3" "$2"')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Caddyfile", result.stderr)
        self.assertFalse(self.archive.exists())

    def test_unmanaged_external_link_is_not_dereferenced(self):
        conf = self.source / "private.txt"
        conf.write_text("private\n")
        (self.source / ENTRY).symlink_to(conf)
        result = self.run_shell('_bk_do_caddy "$3" "$2"')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Caddyfile", result.stderr)
        self.assertFalse(self.archive.exists())
