"""FRPS 升级隔离回归, 仅使用合成归档和模拟命令."""

import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack"))

if os.name == "posix":
    import frps_release as release
    from migration_frps import FRPError


VERSION = "0.63.0"
ARCH = "amd64"
MEMBER = f"frp_{VERSION}_linux_{ARCH}/frps"
PAYLOAD = b"synthetic candidate"


def packaged(*members):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as bundle:
        for name, kind in members:
            info = tarfile.TarInfo(name)
            info.type = kind
            if kind == tarfile.REGTYPE:
                info.size = len(PAYLOAD)
                bundle.addfile(info, io.BytesIO(PAYLOAD))
            else:
                info.linkname = "../../outside"
                bundle.addfile(info)
    return output.getvalue()


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


@unittest.skipUnless(os.name == "posix", "需要 Linux")
class FRPSReleaseTests(unittest.TestCase):
    def release_fixture(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        binary, config, unit = (root / filename for filename in ("frps", "frps.toml", "frps.service"))
        binary.write_bytes(b"old")
        config.write_bytes(b"synthetic config")
        unit.write_bytes(b"synthetic unit")
        backups = root / "backups"
        backups.mkdir(mode=0o700)
        self.enterContext(patch.multiple(
            release, BINARY=binary, CONFIG=config, UNIT=unit, BACKUPS=backups,
            candidate_shape=Mock(return_value=17000), version=Mock(return_value=VERSION),
            command=Mock(), status=Mock(), restart_and_verify=Mock(), download=Mock(return_value=PAYLOAD),
        ))
        return binary, backups

    def test_prepare_preserves_running_binary_and_does_not_restart(self):
        binary, backups = self.release_fixture()
        release.run("prepare")
        point = backups / ("prepared-" + release.sha(PAYLOAD)[:12])
        self.assertEqual(binary.read_bytes(), b"old")
        self.assertEqual((point / "frps.old").read_bytes(), b"old")
        self.assertEqual((point / "frps.new").read_bytes(), PAYLOAD)
        self.assertEqual(json.loads((point / "record.json").read_text())["before"], release.sha(b"old"))
        release.restart_and_verify.assert_not_called()
        self.assertNotIn("systemctl", [args[1] for args, _ in release.command.call_args_list])

    def test_rollback_from_stopped_service_keeps_old_binary_if_restart_fails(self):
        binary, backups = self.release_fixture()
        release.run("prepare")
        point = backups / ("prepared-" + release.sha(PAYLOAD)[:12])
        binary.write_bytes(PAYLOAD)
        release.status.reset_mock()
        release.status.side_effect = FRPError("synthetic service stopped")
        release.restart_and_verify.side_effect = FRPError("synthetic restore restart failure")
        with patch.object(release, "target_state", return_value={"MainPID": "0"}):
            with self.assertRaisesRegex(FRPError, "restore restart failure"):
                release.run("rollback", point.name)
        release.status.assert_not_called()
        self.assertEqual(binary.read_bytes(), b"old")
        self.assertEqual((point / "frps.new").read_bytes(), PAYLOAD)
        self.assertEqual(release.restart_and_verify.call_args.args[1], b"old")
        self.assertEqual(release.restart_and_verify.call_count, 1)

    def test_unpack_requires_matching_official_digest(self):
        data = packaged((MEMBER, tarfile.REGTYPE))
        self.assertEqual(release.unpack_release(data, VERSION, ARCH, digest(data)), PAYLOAD)
        for value in ("", digest(data)[7:], "sha256:" + "0" * 64, "sha256:" + "z" * 64):
            with self.subTest(value=value), self.assertRaises(FRPError):
                release.unpack_release(data, VERSION, ARCH, value)

    def test_unpack_rejects_wrong_duplicate_or_nonregular_binary(self):
        for members in (
            ((f"../{MEMBER}", tarfile.REGTYPE),),
            ((MEMBER, tarfile.SYMTYPE),),
            ((MEMBER, tarfile.LNKTYPE),),
            ((MEMBER, tarfile.REGTYPE), (MEMBER, tarfile.REGTYPE)),
        ):
            with self.subTest(members=members), self.assertRaises(FRPError):
                data = packaged(*members)
                release.unpack_release(data, VERSION, ARCH, digest(data))

    def test_unpack_reports_invalid_archive_as_frp_error(self):
        data = b"invalid archive"
        with self.assertRaises(FRPError):
            release.unpack_release(data, VERSION, ARCH, digest(data))

    def test_ensure_idle_matches_complete_pid(self):
        other_connections = (
            b'ESTAB 0 0 127.0.0.1:17000 127.0.0.1:50001 users:(("frps",pid=5012,fd=7))\n'
            b'ESTAB 0 0 127.0.0.1:17000 127.0.0.1:50002 users:(("test",pid=1501,fd=8))\n'
        )
        active_connection = (
            b'ESTAB 0 0 127.0.0.1:17000 127.0.0.1:50003 users:(("frps",pid=501,fd=9))\n'
        )
        with patch.object(release, "command", return_value=other_connections) as command:
            release.ensure_idle("501")
            command.assert_called_once()
            command.return_value += active_connection
            with self.assertRaises(FRPError):
                release.ensure_idle("501")

    def test_replace_writes_and_verifies_candidate(self):
        previous = b"synthetic previous"
        record = {"version": VERSION}
        activity = Mock()
        with patch.object(release, "atomic", activity.atomic), patch.object(
            release, "restart_and_verify", activity.verify
        ):
            release.replace_binary(PAYLOAD, previous, record)
        self.assertEqual(activity.mock_calls, [
            call.atomic(release.BINARY, PAYLOAD, 0o755),
            call.verify(record, PAYLOAD),
        ])

    def test_replace_restores_binary_and_verifies_before_reporting_failure(self):
        previous = b"synthetic previous"
        record = {"version": VERSION}
        activity = Mock()
        activity.verify.side_effect = [FRPError("synthetic verification failure"), None]
        with patch.object(release, "atomic", activity.atomic), patch.object(
            release, "restart_and_verify", activity.verify
        ):
            with self.assertRaises(FRPError):
                release.replace_binary(PAYLOAD, previous, record)
        self.assertEqual(activity.mock_calls, [
            call.atomic(release.BINARY, PAYLOAD, 0o755),
            call.verify(record, PAYLOAD),
            call.atomic(release.BINARY, previous, 0o755),
            call.verify(record, previous),
        ])


if __name__ == "__main__":
    unittest.main()
