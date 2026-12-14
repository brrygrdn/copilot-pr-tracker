import fcntl
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pr_tracker
import pr_worker


class SessionStorageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.env = mock.patch.dict(os.environ, {"COPILOT_HOME": str(self.root / "copilot"),
                                               "XDG_STATE_HOME": str(self.root / "state")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.session = self.root / "copilot" / "session-state" / "session-1"
        self.session.mkdir(parents=True)
        self.prs = [{"repo": "a/b", "number": 1, "title": "Title", "base": "main", "head": "branch"}]

    def test_pr_list_lives_in_copilot_session_files(self):
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, self.prs)
        self.assertEqual(path.parent, self.session / "files")
        self.assertEqual(json.loads(path.read_text()), self.prs)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_process_session_ignores_stale_lock_files(self):
        (self.session / "inuse.42.lock").write_text("42\n")
        for hold_exists in (False, True):
            with self.subTest(hold_exists=hold_exists):
                if hold_exists:
                    (self.session / "inuse.42.hold").touch()
                self.assertEqual(pr_tracker.process_session([42]), (None, None))

    def test_process_session_uses_a_held_session_lock(self):
        lock = self.session / "inuse.42.lock"
        lock.write_text("42\n")
        with (self.session / "inuse.42.hold").open("w") as hold:
            fcntl.flock(hold, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(pr_tracker.process_session([42]),
                             ("session-1", lock.stat().st_mtime_ns // 1_000_000))

    def test_legacy_list_is_migrated_without_losing_its_content(self):
        legacy = self.root / "state" / "herdr-copilot-prs" / "session-1.json"
        legacy.parent.mkdir(parents=True)
        legacy.write_text(json.dumps(self.prs))
        with pr_tracker.locked_store("session-1") as path:
            self.assertEqual(pr_tracker.load_prs(path), self.prs)
        self.assertEqual(path.parent, self.session / "files")
        self.assertFalse(legacy.exists())

    def test_missing_session_is_not_recreated_or_migrated(self):
        self.session.rmdir()
        legacy = self.root / "state" / "herdr-copilot-prs" / "session-1.json"
        legacy.parent.mkdir(parents=True)
        legacy.write_text(json.dumps(self.prs))
        with self.assertRaises(FileNotFoundError):
            with pr_tracker.locked_store("session-1"):
                pass
        self.assertFalse(self.session.exists())
        self.assertEqual(json.loads(legacy.read_text()), self.prs)

    def test_worker_migrates_existing_session_without_waiting_for_resume(self):
        legacy = self.root / "state" / "herdr-copilot-prs" / "session-1.json"
        legacy.parent.mkdir(parents=True)
        legacy.write_text(json.dumps(self.prs))
        worker = pr_worker.Tracker()
        self.addCleanup(worker.close)
        self.assertFalse(legacy.exists())
        self.assertEqual(json.loads((self.session / "files" / "copilot-pr-tracker.json").read_text()), self.prs)

    def test_failed_migration_retains_legacy_list(self):
        legacy = self.root / "state" / "herdr-copilot-prs" / "session-1.json"
        legacy.parent.mkdir(parents=True)
        legacy.write_text(json.dumps(self.prs))
        with mock.patch.object(pr_tracker, "save_prs", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                with pr_tracker.locked_store("session-1"):
                    pass
        self.assertEqual(json.loads(legacy.read_text()), self.prs)

    def test_listing_legacy_state_does_not_migrate_it(self):
        legacy = self.root / "state" / "herdr-copilot-prs" / "session-1.json"
        legacy.parent.mkdir(parents=True)
        legacy.write_text(json.dumps(self.prs))
        with pr_tracker.locked_store("session-1", migrate=False) as path:
            self.assertEqual(pr_tracker.load_prs(path), self.prs)
        self.assertEqual(path, legacy)
        self.assertTrue(legacy.exists())
        self.assertFalse((self.session / "files").exists())

    def test_existing_different_list_does_not_delete_legacy_data(self):
        legacy = self.root / "state" / "herdr-copilot-prs" / "session-1.json"
        legacy.parent.mkdir(parents=True)
        legacy.write_text(json.dumps(self.prs))
        files = self.session / "files"
        files.mkdir()
        current = [{"repo": "a/b", "number": 2}]
        (files / "copilot-pr-tracker.json").write_text(json.dumps(current))
        with pr_tracker.locked_store("session-1") as path:
            self.assertEqual(pr_tracker.load_prs(path), current)
        self.assertEqual(json.loads(legacy.read_text()), self.prs)

    def test_deletion_during_refresh_does_not_restore_session(self):
        with mock.patch.object(pr_worker, "pane_info", return_value={"agent": "copilot", "terminal_id": "t1"}), \
             mock.patch.object(pr_tracker, "report") as report:
            worker = pr_worker.Tracker()
            self.addCleanup(worker.close)
            with pr_tracker.locked_store("session-1") as path:
                pr_tracker.save_prs(path, self.prs)
            with mock.patch.object(worker, "schedule"):
                worker.start({"session": "session-1", "timestamp": 1, "pane": "p1", "socket": "/tmp/herdr.sock"})
            report.reset_mock()

            def deleted(prs, deadline):
                shutil.rmtree(self.session)
                return prs

            with mock.patch.object(pr_tracker, "reconcile", side_effect=deleted), \
                 mock.patch("pr_status.fetch_statuses", return_value={}):
                result = worker.refresh("session-1")
            self.assertEqual(result[:2], (False, False))
            self.assertFalse(self.session.exists())
            report.assert_not_called()

    def test_queued_capture_does_not_recreate_a_deleted_session(self):
        pr_tracker.enqueue_event("post-tool", "session-1", 1, "p1", "/tmp/herdr.sock", [("a/b", 1)])
        shutil.rmtree(self.session)
        worker = pr_worker.Tracker()
        self.addCleanup(worker.close)
        with mock.patch("sys.stderr"):
            worker.drain()
        self.assertFalse(self.session.exists())
        self.assertEqual(list((worker.directory / "events").glob("*.json")), [])

    def test_failing_event_is_dropped_after_limited_retries(self):
        pr_tracker.enqueue_event("post-tool", "session-1", 1, "p1", "/tmp/herdr.sock", [("a/b", 1)])
        worker = pr_worker.Tracker()
        self.addCleanup(worker.close)
        clock = [1000.0]
        with (mock.patch.object(worker, "capture", side_effect=OSError("host unavailable")),
              mock.patch.object(pr_worker.time, "monotonic", side_effect=lambda: clock[0]),
              mock.patch("sys.stderr")):
            worker.drain()
            self.assertEqual(len(list((worker.directory / "events").glob("*.json"))), 1)
            for _ in range(20):
                clock[0] += 3600
                worker.drain()
        self.assertEqual(list((worker.directory / "events").glob("*.json")), [])


if __name__ == "__main__":
    unittest.main()
