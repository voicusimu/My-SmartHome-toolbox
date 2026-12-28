"""No real device, Docker or Restic access; use temporary fixtures and mocks."""
import contextlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch, Mock

spec = importlib.util.spec_from_file_location("secure_backup", Path(__file__).resolve().parents[1] / "secure-backup.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

BASE = {"uuid": "ABCD-1234", "filesystem": "exfat", "label": "TEST",
        "repo_name": "Hillhouse-energy-backup", "energy_dir": "/opt/hillhouse-energy",
        "intercom_dir": None, "time": "04:15"}


class Validation(unittest.TestCase):
    def test_validate_reject_bad_config(self):
        self.assertEqual(m.validate_config(dict(BASE), False), BASE)
        for k, v in (("uuid", "../etc"), ("repo_name", "/var/tmp"), ("filesystem", "ntfs"),
                     ("time", "99:00"), ("energy_dir", "relative"), ("intercom_dir", 5)):
            with self.subTest(k=k):
                with self.assertRaises(m.BackupError):
                    m.validate_config({**BASE, k: v}, False)
        with self.assertRaises(m.BackupError):
            m.validate_config({**BASE, "extra": 1}, False)

    def test_symlink_and_scope_rejection(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp)
            q = p / "link"
            q.symlink_to(p)
            with self.assertRaises(m.BackupError):
                m.canonical(q, directory=True)
            with self.assertRaises(m.BackupError):
                m.validate_project(p)
            real = p / "real"
            real.mkdir()
            self.assertEqual(m.canonical(real, directory=True), real)

    def test_credential_create_no_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp) / "password"
            m.atomic_private(p, b"example for test only\n")
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                m.atomic_private(p, b"overwritten")
            self.assertEqual(p.read_bytes(), b"example for test only\n")


class DatabaseTests(unittest.TestCase):
    def test_consistent_sqlite_with_live_wal(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "database.db"
            dest = Path(temp) / "grafana.db"
            with sqlite3.connect(db) as live:
                live.execute("pragma journal_mode=WAL")
                live.execute("create table t (v integer)")
                live.execute("insert into t values (42)")
                live.commit()
                m.sqlite_backup(db, dest)
                with sqlite3.connect(dest) as copy:
                    self.assertEqual(copy.execute("select v from t").fetchall(), [(42,)])
                    self.assertEqual(copy.execute("pragma quick_check").fetchone(), ("ok",))
                live.execute("insert into t values (99)")
                live.commit()
                with sqlite3.connect(dest) as copy:
                    self.assertEqual(copy.execute("select v from t").fetchall(), [(42,)])

    def test_influx_credential_path_only(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "secrets").mkdir()
            (root / "secrets/influx_token").write_text("fictional-test-token")
            (root / "secrets/influx_token").chmod(0o600)
            stage = root / "stage"
            stage.mkdir()
            dump = stage / "influx"
            dump.mkdir()
            (dump / "fake.manifest").touch()
            (dump / "fake.tar.gz").touch()
            with patch.object(m, "image_id", return_value="sha256:" + "a"*64), \
                 patch.object(m, "run") as run:
                m.influx_backup(stage, root)
            argv = tuple(str(x) for x in run.call_args_list[0].args)
            self.assertIn("container:hillhouse-influxdb", argv)
            self.assertTrue(any("dst=/run/token,readonly" in x for x in argv))
            self.assertTrue(any("influx backup --host http://127.0.0.1:8086" in x for x in argv))
            self.assertNotIn("fictional-test-token", str(argv))
            self.assertEqual(run.call_args_list[-1].args[:2], ("gzip", "-t"))


class MountTests(unittest.TestCase):
    def test_unmount_on_success_and_failure(self):
        for failure in (False, True):
            with tempfile.TemporaryDirectory() as temp:
                mp = Path(temp) / "media"
                mp.mkdir()
                with patch.object(m, "MOUNT", mp), \
                     patch.object(m, "identify", return_value=(Path("/dev/fake"), "exfat", "TEST")), \
                     patch.object(m, "device_mounted", return_value=False), \
                     patch.object(m, "secure_dir", side_effect=lambda p, **kw: p), \
                     patch.object(m, "run") as run, \
                     patch.object(m, "out", return_value=BASE["uuid"]):
                    if failure:
                        with self.assertRaises(RuntimeError):
                            with m.mounted(BASE):
                                raise RuntimeError("simulated failure")
                    else:
                        with m.mounted(BASE, readonly=True) as actual:
                            self.assertEqual(actual, mp)
                    self.assertEqual(run.call_args_list[0].args[:4], ("mount", "-t", "exfat", "-o"))
                    self.assertIn("nodev", run.call_args_list[0].args[4])
                    self.assertIn("ro" if not failure else "rw", run.call_args_list[0].args[4].split(","))
                    self.assertEqual(run.call_args_list[-1].args, ("umount", mp))

    def test_mount_preflight_conflict(self):
        with patch.object(m, "identify", return_value=(Path("/dev/fake"), "exfat", "TEST")), \
             patch.object(m, "device_mounted", return_value=True), patch.object(m, "run") as run:
            with self.assertRaises(m.BackupError):
                with m.mounted(BASE):
                    pass
            run.assert_not_called()


class ResticTests(unittest.TestCase):
    def test_exact_snapshot_summary(self):
        r = Mock()
        r.call.return_value.stdout = '\n'.join((json.dumps({"message_type": "status"}),
                                               json.dumps({"message_type": "summary", "snapshot_id": "f"*64})))
        self.assertEqual(m.backup_snapshot(r, ["backup", "--tag", "test", "/data"]), "f"*64)
        self.assertIn("--json", r.call.call_args.args)
        r.call.return_value.stdout = json.dumps({"message_type": "summary"})
        with self.assertRaises(m.BackupError):
            m.backup_snapshot(r, ["backup", "/data"])

    def test_tag_filters_recovery(self):
        r = Mock()
        r.call.return_value.stdout = json.dumps([{"id": "a"*64, "tags": [m.TAG]},
                                                {"id": "b"*64, "tags": ["unrelated"]}])
        self.assertEqual(m.tagged_snapshot(r, "aaaaaaaa"), "a"*64)
        self.assertEqual(m.tagged_snapshot(r, "latest"), "latest")
        for snap in ("bbbbbbbb", "../etc"):
            with self.assertRaises(m.BackupError):
                m.tagged_snapshot(r, snap)
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "restore"
            m.restore_to(r, "latest", target)
            self.assertTrue(target.is_dir())
            self.assertEqual(target.stat().st_mode & 0o777, 0o700)
            with self.assertRaises(m.BackupError):
                m.restore_to(r, "latest", target)

    def test_status_only_after_unmount(self):
        events = []
        @contextlib.contextmanager
        def fake_mount(c):
            events.append("mount")
            try:
                yield Path("/mock")
            finally:
                events.append("unmount")
        usage = Mock(free=100*m.GIB)
        with patch.object(m, "mounted", fake_mount), \
             patch.object(m.shutil, "disk_usage", return_value=usage), \
             patch.object(m, "repository", return_value=Path("/mock/repo")), \
             patch.object(m, "Restic"), \
             patch.object(m, "backup", side_effect=lambda *a, **k: events.append("backup") or "a"*64), \
             patch.object(m, "set_state", side_effect=lambda status, **kw: events.append(status)):
            m.execute_backup(BASE, Path("/mock/password"))
        self.assertEqual(events, ["running", "mount", "backup", "unmount", "ok"])


if __name__ == "__main__":
    unittest.main()
