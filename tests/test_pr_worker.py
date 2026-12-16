import fcntl
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pr_core
import pr_status
import pr_tracker
import pr_worker


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": state.name, "COPILOT_HOME": state.name})
        env.start()
        self.addCleanup(env.stop)
        for session in ("session-1", "session-2", "old-session", "new-session", "same-session"):
            (Path(state.name) / "session-state" / session).mkdir(parents=True)
        self.reports = []
        self.pane = mock.patch.object(
            pr_worker, "pane_info",
            return_value={"agent": "copilot", "terminal_id": "terminal-1",
                          "agent_session": {"value": "stale-session"}},
        )
        self.pane.start()
        self.addCleanup(self.pane.stop)
        report = mock.patch.object(pr_tracker, "report",
                                   side_effect=lambda prs, **kwargs: self.reports.append((prs, kwargs)))
        report.start()
        self.addCleanup(report.stop)
        self.worker = pr_worker.Tracker()
        self.addCleanup(self.worker.close)

    def event(self, session, timestamp):
        return {"session": session, "timestamp": timestamp, "pane": "w1:p1", "socket": "/tmp/herdr.sock"}

    def test_start_owns_pane_even_if_herdr_session_id_is_stale(self):
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(self.event("new-session", 100))
        binding = self.worker.lookup("/tmp/herdr.sock", "w1:p1")
        self.assertEqual(binding["session"], "new-session")
        self.assertEqual(binding["host"], "herder-tui")
        self.assertEqual(self.reports[-1][0], [])

    def test_start_and_resume_keep_cached_status_until_refresh(self):
        event = self.event("session-1", 100)
        cached = {"repo": "a/b", "number": 1, "status": "ready"}
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, [cached])
        with mock.patch.object(self.worker, "schedule") as schedule:
            self.worker.start(event)
            self.worker.start(self.event("session-1", 200))
        self.assertEqual([report[0] for report in self.reports], [[cached], [cached]])
        self.assertEqual(schedule.call_count, 2)
        with pr_tracker.locked_store("session-1") as path:
            self.assertEqual(pr_tracker.load_prs(path), [cached])
        with mock.patch.object(pr_tracker, "reconcile", side_effect=lambda prs, deadline: (prs, [])), \
             mock.patch.object(pr_status, "fetch_statuses", return_value={("a/b", 1): "checks"}):
            self.assertEqual(self.worker.refresh(event["session"]), (True, True, []))
        with pr_tracker.locked_store("session-1") as path:
            self.assertEqual(pr_tracker.load_prs(path)[0]["status"], "checks")
        self.assertEqual(self.reports[-1][0][0]["status"], "checks")

    def test_late_result_is_saved_for_its_session_but_not_shown_in_replacement(self):
        entered, release = threading.Event(), threading.Event()
        with pr_tracker.locked_store("old-session") as path:
            pr_tracker.save_prs(path, [{"repo": "a/b", "number": 1, "title": "", "base": "", "head": ""}])

        def reconcile(prs, deadline):
            entered.set()
            self.assertTrue(release.wait(5))
            return [dict(prs[0], title="Old result")], []

        with mock.patch.object(self.worker, "schedule"), \
             mock.patch.object(pr_tracker, "reconcile", side_effect=reconcile):
            self.worker.start(self.event("old-session", 100))
            job = threading.Thread(target=self.worker.refresh, args=("old-session",))
            job.start()
            self.assertTrue(entered.wait(5))
            self.worker.start(self.event("new-session", 200))
            release.set()
            job.join(5)
        self.assertFalse(job.is_alive())
        self.assertEqual(self.worker.lookup("/tmp/herdr.sock", "w1:p1")["session"], "new-session")
        self.assertEqual(self.reports[-1][0], [])
        with pr_tracker.locked_store("old-session") as path:
            self.assertEqual(pr_tracker.load_prs(path)[0]["title"], "Old result")

    def test_end_clears_the_current_session_binding(self):
        event = self.event("same-session", 100)
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)
            self.worker.end(dict(event, timestamp=200))
        self.assertIsNone(self.worker.lookup(event["socket"], event["pane"]))
        self.assertEqual(self.reports[-1][0], [])

    def test_late_end_does_not_clear_a_resumed_session(self):
        event = self.event("same-session", 100)
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)
            self.worker.start(self.event("same-session", 200))
            report_count = len(self.reports)
            self.worker.end(self.event("same-session", 150))
        self.assertEqual(self.worker.lookup("/tmp/herdr.sock", "w1:p1")["session"], "same-session")
        self.assertEqual(len(self.reports), report_count)

    def test_end_does_not_clear_a_different_session_owning_the_pane(self):
        event = self.event("old-session", 100)
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)
            self.worker.start(self.event("new-session", 200))
            report_count = len(self.reports)
            self.worker.end(self.event("old-session", 300))
        self.assertEqual(self.worker.lookup(event["socket"], event["pane"])["session"], "new-session")
        self.assertEqual(len(self.reports), report_count)

    def test_end_keeps_binding_when_host_cannot_clear_it(self):
        event = self.event("session-1", 100)
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)
        with mock.patch.object(pr_worker.HERDR_TUI, "clear", side_effect=OSError("offline")):
            with self.assertRaisesRegex(OSError, "offline"):
                self.worker.end(self.event("session-1", 200))
        self.assertEqual(self.worker.lookup(event["socket"], event["pane"])["session"], "session-1")

    def test_binding_survives_worker_restart(self):
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(self.event("session-1", 100))
        restarted = pr_worker.Tracker()
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.lookup("/tmp/herdr.sock", "w1:p1")["session"], "session-1")

    def test_restart_skips_invalid_bindings_and_keeps_valid_ones(self):
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(self.event("session-1", 100))
        supported = list(self.worker.bindings.values())
        invalid = [{}, "not a binding", {"host": "herder-tui", "socket": "/tmp/incomplete.sock", "pane": "p1"},
                   {**supported[0], "unreachable_since": 10**400}]
        self.worker.bindings_path.write_text(json.dumps([*invalid, *supported]))
        restarted = pr_worker.Tracker()
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.lookup("/tmp/herdr.sock", "w1:p1")["session"], "session-1")
        self.assertEqual(len(restarted.bindings), 1)

    def test_restart_ignores_unsupported_bindings_without_losing_session_prs(self):
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, [{"repo": "a/b", "number": 1}])
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(self.event("session-1", 100))
        supported = list(self.worker.bindings.values())
        unknown = {"host": "unknown", "socket": "/tmp/unknown.sock", "pane": "p1", "session": "session-1"}
        self.worker.bindings_path.write_text(json.dumps([unknown, *supported]))
        restarted = pr_worker.Tracker()
        self.addCleanup(restarted.close)
        self.assertIsNone(restarted.lookup(unknown["socket"], unknown["pane"]))
        restarted.persist()
        self.assertEqual(json.loads(restarted.bindings_path.read_text()), supported)
        self.reports.clear()
        with mock.patch.object(restarted, "schedule"):
            restarted.sweep()
        self.assertEqual(self.reports[-1][0], [{"repo": "a/b", "number": 1}])

    def test_legacy_binding_without_host_defaults_to_herder_tui(self):
        binding = {"session": "session-1", "socket": "/tmp/herdr.sock", "pane": "w1:p1",
                   "timestamp": 100, "terminal": "terminal-1", "generation": "legacy"}
        self.worker.bindings_path.write_text(json.dumps([binding]))
        restarted = pr_worker.Tracker()
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.lookup("/tmp/herdr.sock", "w1:p1")["host"], "herder-tui")
        with mock.patch.object(restarted, "schedule"):
            restarted.sweep()
        self.assertEqual(self.reports[-1][1]["pane"], "w1:p1")

    def test_unknown_binding_host_is_not_treated_as_herdr(self):
        binding = {"host": "unknown", "session": "session-1", "socket": "/tmp/herdr.sock",
                   "pane": "w1:p1", "timestamp": 100, "terminal": "terminal-1"}
        with self.assertRaisesRegex(ValueError, "unsupported binding host"):
            self.worker.adapter(binding)

    def test_restart_migrates_legacy_binding_host_names(self):
        prs = [{"repo": "a/b", "number": 1, "status": "ready"}]
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, prs)
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(self.event("session-1", 100))
        tui = dict(self.worker.bindings["/tmp/herdr.sock", "w1:p1"], host="herdr")
        core = {**tui, "host": "core", "socket": "/tmp/core.sock", "pane": "t1", "terminal": "t1",
                "generation": "core-generation", "process_id": 41}
        self.worker.bindings_path.write_text(json.dumps([tui, core]))
        restarted = pr_worker.Tracker()
        self.addCleanup(restarted.close)
        for original in (tui, core):
            binding = restarted.lookup(original["socket"], original["pane"])
            self.assertEqual(binding["session"], original["session"])
            self.assertEqual(binding["generation"], original["generation"])
        self.assertEqual(restarted.lookup(tui["socket"], tui["pane"])["host"], "herder-tui")
        self.assertEqual(restarted.lookup(core["socket"], core["pane"])["host"], "herdr-core")
        restarted.persist()
        saved = json.loads(restarted.bindings_path.read_text())
        self.assertEqual({binding["host"] for binding in saved}, {"herder-tui", "herdr-core"})
        terminal = {"state": "live", "address": "t1", "created_ms": 50, "status": {"app": "copilot"},
                    "foreground": {"name": "copilot", "pid": 41}}
        with mock.patch.object(pr_worker.HERDR_CORE, "call", return_value=terminal), \
             mock.patch.object(pr_tracker, "reconcile", return_value=(prs, [])), \
             mock.patch.object(restarted, "fetch_statuses", return_value=({("a/b", 1): "ready"}, [])):
            for binding in restarted.bindings.values():
                with self.subTest(host=binding["host"]):
                    result = restarted.request(dict(binding, action="refresh"))
                    self.assertTrue(result["refreshed"], result["errors"])
                    self.assertTrue(result["statusRefreshed"], result["errors"])
                    self.assertEqual(result["prs"], prs)

    def test_restart_discards_pidless_core_binding_until_resume(self):
        binding = {"host": "herdr-core", "socket": "/tmp/core.sock", "pane": "t1",
                   "session": "session-1", "timestamp": 100, "terminal": "t1", "generation": "old"}
        self.worker.bindings_path.write_text(json.dumps([binding]))
        restarted = pr_worker.Tracker()
        self.addCleanup(restarted.close)
        terminal = {"state": "live", "address": "t1", "created_ms": 50, "status": {"app": "copilot"},
                    "foreground": {"name": "copilot"}}
        labels = {}

        def call(target, method, **params):
            if method == "terminal.label":
                labels[target["socket"]] = params["labels"][pr_core.LABEL]
            return terminal

        with mock.patch.object(pr_worker.HERDR_CORE, "call", side_effect=call), \
             mock.patch.object(restarted, "schedule"):
            restarted.sweep()
            self.assertIsNone(restarted.lookup(binding["socket"], binding["pane"]))
            self.assertEqual(labels[binding["socket"]], "")
            terminal["foreground"]["pid"] = 42
            restarted.start({"host": "herdr-core", "socket": binding["socket"], "pane": binding["pane"],
                             "session": binding["session"], "timestamp": 200})
        current = restarted.lookup(binding["socket"], binding["pane"])
        self.assertEqual(current["process_id"], 42)

    def test_missing_session_does_not_stop_recovery_of_other_bindings(self):
        first, second = self.event("session-1", 100), dict(self.event("session-2", 100), pane="w1:p2")
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(first)
            self.worker.start(second)
        self.worker.bindings[first["socket"], first["pane"]]["unreachable_since"] = (
            time.time() - pr_worker.UNREACHABLE_BINDING_TTL - 1)
        self.worker.persist()
        restarted = pr_worker.Tracker()
        self.addCleanup(restarted.close)
        shutil.rmtree(pr_tracker.session_dir("session-1"))
        with mock.patch.object(restarted, "schedule") as schedule, \
             mock.patch.object(pr_worker.HERDR_TUI, "clear", side_effect=OSError("offline")):
            restarted.sweep()
        self.assertIsNone(restarted.lookup(first["socket"], first["pane"]))
        self.assertEqual(restarted.lookup(second["socket"], second["pane"])["session"], "session-2")
        schedule.assert_called_once_with("session-2")

    def test_corrupt_session_does_not_stop_recovery_of_other_bindings(self):
        first, second = self.event("session-1", 100), dict(self.event("session-2", 100), pane="w1:p2")
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(first)
            self.worker.start(second)
        with pr_tracker.locked_store("session-1") as path:
            path.write_text("invalid json")
        self.worker.unavailable.update(self.worker.bindings)
        with mock.patch.object(self.worker, "schedule") as schedule:
            self.worker.sweep()
        with pr_tracker.locked_store("session-1", migrate=False) as path:
            self.assertEqual(path.read_text(), "invalid json")
        self.assertIsNotNone(self.worker.lookup(first["socket"], first["pane"]))
        self.assertEqual(self.worker.lookup(second["socket"], second["pane"])["session"], "session-2")
        schedule.assert_called_once_with("session-2")

    def test_sweep_forgets_herdr_binding_when_pane_is_missing(self):
        event = self.event("session-1", 100)
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)
        missing = subprocess.CalledProcessError(
            1, ["herdr"], output="{}", stderr=json.dumps({"error": {"code": "pane_not_found"}}))
        self.pane.stop()
        with mock.patch.object(pr_worker.subprocess, "run", side_effect=missing):
            self.worker.sweep()
        self.assertIsNone(self.worker.lookup(event["socket"], event["pane"]))
        self.assertEqual(json.loads(self.worker.bindings_path.read_text()), [])

    def test_sweep_keeps_herdr_binding_when_host_is_unavailable(self):
        event = self.event("session-1", 100)
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)
        unavailable = subprocess.CalledProcessError(
            1, ["herdr"], stderr=json.dumps({"error": {"code": "unavailable", "message": "offline"}}))
        self.pane.stop()
        with mock.patch.object(pr_worker.subprocess, "run", side_effect=unavailable):
            self.worker.sweep()
        self.assertEqual(self.worker.lookup(event["socket"], event["pane"])["session"], "session-1")
        with mock.patch.object(self.worker, "schedule"), mock.patch.object(pr_worker.HERDR_TUI, "publish") as publish:
            self.worker.capture({"session": "session-1", "refs": [["a/b", 1]]})
        publish.assert_not_called()
        with pr_tracker.locked_store("session-1") as path:
            self.assertEqual([pr["number"] for pr in pr_tracker.load_prs(path)], [1])

    def test_sweep_expires_an_unreachable_binding_after_a_day_even_across_restart(self):
        event = self.event("session-1", 100)
        key = (event["socket"], event["pane"])
        prs = [{"repo": "a/b", "number": 1}]
        with pr_tracker.locked_store(event["session"]) as path:
            pr_tracker.save_prs(path, prs)
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)

        with mock.patch.object(pr_worker.HERDR_TUI, "inspect", side_effect=OSError("offline")), \
             mock.patch.object(pr_worker.HERDR_TUI, "clear") as clear, \
             mock.patch.object(pr_worker.time, "time", return_value=1000) as clock:
            self.worker.sweep()
            restarted = pr_worker.Tracker()
            self.addCleanup(restarted.close)
            clock.return_value += 24 * 60 * 60 - 1
            restarted.sweep()
            self.assertIsNotNone(restarted.lookup(*key))
            clock.return_value += 1
            restarted.sweep()
            self.assertIsNone(restarted.lookup(*key))
            self.assertEqual(json.loads(restarted.bindings_path.read_text()), [])
        clear.assert_not_called()
        with pr_tracker.locked_store(event["session"]) as path:
            self.assertEqual(pr_tracker.load_prs(path), prs)

    def test_sweep_recovery_republishes_and_resets_the_outage_clock(self):
        event = self.event("session-1", 100)
        key = (event["socket"], event["pane"])
        healthy = {"agent": "copilot", "terminal_id": "terminal-1"}
        with mock.patch.object(self.worker, "schedule") as schedule, \
             mock.patch.object(pr_worker.time, "time", return_value=1000) as clock, \
             mock.patch.object(pr_worker.HERDR_TUI, "inspect", return_value=healthy) as inspect:
            self.worker.start(event)
            schedule.reset_mock()
            inspect.side_effect = OSError("offline")
            self.worker.sweep()
            published = len(self.reports)
            clock.return_value += 60
            inspect.side_effect = None
            self.worker.sweep()
            self.assertEqual(len(self.reports), published + 1)
            schedule.assert_called_once_with(event["session"])

            inspect.side_effect = OSError("offline")
            clock.return_value = 1000 + 24 * 60 * 60
            self.worker.sweep()
            self.assertIsNotNone(self.worker.lookup(*key))
            clock.return_value += 24 * 60 * 60
            self.worker.sweep()
            self.assertIsNone(self.worker.lookup(*key))

    def test_slow_inspection_does_not_block_requests_or_remove_a_replacement_binding(self):
        slow = self.event("old-session", 100)
        fast = dict(self.event("session-1", 100), pane="w1:p2")
        replacement = self.event("new-session", 200)
        entered, release = threading.Event(), threading.Event()

        def inspect(socket, pane):
            if pane == slow["pane"] and not entered.is_set():
                entered.set()
                self.assertTrue(release.wait(5))
                return {}
            return {"agent": "copilot", "terminal_id": "terminal-1"}

        with mock.patch.object(self.worker, "schedule"), ThreadPoolExecutor(max_workers=2) as threads:
            self.worker.start(slow)
            self.worker.start(fast)
            with mock.patch.object(pr_worker, "pane_info", side_effect=inspect):
                sweep = threads.submit(self.worker.sweep)
                try:
                    self.assertTrue(entered.wait(5))
                    lookup = threads.submit(self.worker.request, dict(fast, action="lookup"))
                    self.assertEqual(lookup.result(timeout=2)["session"], fast["session"])
                    threads.submit(self.worker.start, replacement).result(timeout=2)
                finally:
                    release.set()
                sweep.result(timeout=5)

        self.assertEqual(self.worker.lookup(slow["socket"], slow["pane"])["session"], replacement["session"])

    def test_slow_cleanup_does_not_block_requests_for_another_pane(self):
        slow = self.event("old-session", 100)
        fast = dict(self.event("session-1", 100), pane="w1:p2")
        entered, release = threading.Event(), threading.Event()

        def inspect(socket, pane):
            return {"agent": None if pane == slow["pane"] else "copilot", "terminal_id": "terminal-1"}

        def clear(binding):
            entered.set()
            self.assertTrue(release.wait(5))

        with mock.patch.object(self.worker, "schedule"), ThreadPoolExecutor(max_workers=2) as threads:
            self.worker.start(slow)
            self.worker.start(fast)
            with mock.patch.object(pr_worker, "pane_info", side_effect=inspect), \
                 mock.patch.object(pr_worker.HERDR_TUI, "clear", side_effect=clear):
                sweep = threads.submit(self.worker.sweep)
                try:
                    self.assertTrue(entered.wait(5))
                    lookup = threads.submit(self.worker.request, dict(fast, action="lookup"))
                    self.assertEqual(lookup.result(timeout=2)["session"], fast["session"])
                finally:
                    release.set()
                sweep.result(timeout=5)
        self.assertIsNone(self.worker.lookup(slow["socket"], slow["pane"]))

    def test_capture_is_saved_without_an_active_pane_and_deduplicated(self):
        event = {"session": "old-session", "refs": [["a/b", 1], ["A/b", 1], ["a/b", 2]]}
        self.worker.capture(event)
        with pr_tracker.locked_store("old-session") as path:
            self.assertEqual([pr["number"] for pr in pr_tracker.load_prs(path)], [1, 2])
        self.assertEqual(self.reports, [])

    def test_hook_sends_only_recognized_prs_directly_to_worker(self):
        payload = {"sessionId": "session-1", "toolName": "bash", "toolArgs": {"command": "gh pr create"},
                   "toolResult": {"resultType": "success", "textResultForLlm": "https://github.com/a/b/pull/42"}}
        with mock.patch.dict(os.environ, {"HERDR_ENV": "1", "HERDR_PANE_ID": "w1:p1",
                                         "HERDR_SOCKET_PATH": "/tmp/herdr.sock"}), \
             mock.patch.object(pr_tracker, "worker_request", return_value={"accepted": True}) as request:
            pr_tracker.handle_event("post-tool", payload)
        event = request.call_args.args[0]
        self.assertEqual({**event, "timestamp": mock.ANY}, {
            "action": "hook-event", "event": "post-tool", "session": "session-1", "timestamp": mock.ANY,
            "host": "herder-tui", "pane": "w1:p1", "socket": "/tmp/herdr.sock", "refs": [("a/b", 42)],
        })
        self.assertFalse((self.worker.directory / "events").exists())

    def test_desktop_hooks_send_events_to_the_originating_core(self):
        payload = {"sessionId": "session-1", "timestamp": 100}
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1", "HC_TERMINAL_SOCKET": "/tmp/core.sock",
                                         "HC_SOCKET": "/tmp/unrelated.sock"}, clear=True), \
             mock.patch.object(pr_tracker, "store_dir", return_value=self.worker.directory.parent), \
             mock.patch.object(pr_tracker, "worker_request", return_value={"accepted": True}) as request:
            pr_tracker.handle_event("session-start", payload)
            pr_tracker.handle_event("post-tool", dict(payload, toolName="bash", toolArgs={"command": "gh pr create"},
                toolResult={"resultType": "success", "textResultForLlm": "https://github.com/a/b/pull/42"}))
        events = [call.args[0] for call in request.call_args_list]
        self.assertEqual([(e["event"], e["host"], e["socket"], e["pane"]) for e in events], [
            ("session-start", "herdr-core", "/tmp/core.sock", "t1"),
            ("post-tool", "herdr-core", "/tmp/core.sock", "t1"),
        ])
        self.assertEqual(events[1]["refs"], [("a/b", 42)])

    def test_desktop_terminal_ids_are_not_limited_to_hex(self):
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1h", "HC_TERMINAL_SOCKET": "/tmp/core.sock"},
                             clear=True):
            self.assertEqual(pr_core.location(), {"host": "herdr-core", "socket": "/tmp/core.sock", "pane": "t1h"})

    def test_worker_applies_a_hook_event_directly(self):
        event = {"action": "hook-event", "event": "post-tool", "session": "session-1",
                 "refs": [["a/b", 42]], "timestamp": 100, "host": "herder-tui",
                 "pane": "w1:p1", "socket": "/tmp/herdr.sock"}
        self.assertEqual(self.worker.request(event), {"accepted": True})
        with pr_tracker.locked_store("session-1") as path:
            self.assertEqual([pr["number"] for pr in pr_tracker.load_prs(path)], [42])
        target = {"host": "herder-tui", "pane": "w1:p1", "socket": "/tmp/herdr.sock", "session": "session-1"}
        with mock.patch.object(self.worker, "schedule"):
            self.worker.request(dict(target, action="hook-event", event="session-start", timestamp=100))
            self.worker.request(dict(target, action="hook-event", event="session-end", timestamp=200))
        self.assertIsNone(self.worker.lookup(target["socket"], target["pane"]))

    def test_desktop_publishes_and_clears_only_the_bound_terminal_on_each_core(self):
        first = {"host": "herdr-core", "socket": "/tmp/first.sock", "pane": "t1"}
        second = dict(first, socket="/tmp/second.sock")
        records = {
            first["socket"]: {"state": "live", "address": "t1", "identity": "ghostty", "created_ms": 50,
                              "status": {"app": "copilot"}, "foreground": {"name": "copilot", "pid": 101}},
            second["socket"]: {"state": "live", "address": "t1", "identity": "", "created_ms": 50,
                               "foreground": {"name": "copilot", "pid": 202}},
        }
        labels = {}

        def call(binding, method, **params):
            record = records[binding["socket"]]
            self.assertEqual(binding["pane"], "t1")
            if method == "terminal.label":
                labels[binding["socket"]] = params["labels"][pr_core.LABEL]
            return record

        prs = [{"repo": "acme/app", "number": 42, "status": "ready"}]
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, prs)
        with mock.patch.object(pr_worker.HERDR_CORE, "call", side_effect=call), \
             mock.patch.object(self.worker, "schedule"), \
             mock.patch.object(pr_tracker, "reconcile", return_value=(prs, [])), \
             mock.patch.object(self.worker, "fetch_statuses", return_value=({("acme/app", 42): "review"}, [])):
            self.worker.start(dict(first, session="session-1", timestamp=100))
            self.worker.start(dict(second, session="new-session", timestamp=100))
            self.assertEqual(json.loads(labels[first["socket"]])["prs"], [dict(prs[0], title="")])
            self.assertEqual(json.loads(labels[second["socket"]])["prs"], [])
            result = self.worker.request(dict(first, session="session-1", action="refresh"))
            self.assertTrue(result["refreshed"])
            self.assertEqual(json.loads(labels[first["socket"]])["prs"][0]["status"], "review")
            self.assertTrue(labels[second["socket"]])
            records[first["socket"]]["status"] = None
            records[first["socket"]]["foreground"] = {"name": "zsh"}
            self.worker.sweep()
        self.assertEqual(labels[first["socket"]], "")
        self.assertIsNone(self.worker.lookup(first["socket"], "t1"))
        self.assertEqual(self.worker.lookup(second["socket"], "t1")["session"], "new-session")
        self.assertEqual(self.reports, [])

    def test_desktop_does_not_publish_to_another_terminal_with_the_same_program_identity(self):
        target = {"host": "herdr-core", "socket": "/tmp/core.sock", "pane": "t1"}
        terminal = {"state": "live", "address": "t1", "identity": "ghostty",
                    "created_ms": 50, "status": {"app": "copilot"},
                    "foreground": {"name": "copilot", "pid": 41}}
        with mock.patch.object(pr_worker.HERDR_CORE, "call", return_value=terminal) as core, \
             mock.patch.object(self.worker, "schedule"):
            self.worker.start(dict(target, session="session-1", timestamp=100))
            binding = self.worker.lookup(target["socket"], "t1")
            self.assertEqual(binding["terminal"], "t1")
            core.reset_mock()
            terminal["address"] = "t2"
            self.assertFalse(self.worker.publish(binding, []))
            core.assert_called_once_with(binding, "terminal.get")

    def test_sweep_drops_desktop_binding_when_copilot_process_changes(self):
        target = {"host": "herdr-core", "socket": "/tmp/core.sock", "pane": "t1"}
        terminal = {"state": "live", "address": "t1", "created_ms": 50, "status": {"app": "copilot"},
                    "foreground": {"name": "copilot", "pid": 41}}
        labels = {}

        def call(binding, method, **params):
            if method == "terminal.label":
                labels[binding["socket"]] = params["labels"][pr_core.LABEL]
            return terminal

        with mock.patch.object(pr_worker.HERDR_CORE, "call", side_effect=call), \
             mock.patch.object(self.worker, "schedule"):
            self.worker.start(dict(target, session="session-1", timestamp=100))
            terminal["foreground"]["pid"] = 42
            self.worker.sweep()
        self.assertIsNone(self.worker.lookup(target["socket"], target["pane"]))
        self.assertEqual(labels[target["socket"]], "")

    def test_desktop_rejects_start_from_before_terminal_creation(self):
        target = {"host": "herdr-core", "socket": "/tmp/core.sock", "pane": "t1"}
        terminal = {"state": "live", "address": "t1", "created_ms": 200, "status": {"app": "copilot"}}
        with mock.patch.object(pr_worker.HERDR_CORE, "call", return_value=terminal) as core:
            self.worker.start(dict(target, session="old-session", timestamp=100))
        self.assertIsNone(self.worker.lookup(target["socket"], "t1"))
        core.assert_called_once_with(target, "terminal.get")

    def test_desktop_end_clears_label_even_before_terminal_exits(self):
        target = {"host": "herdr-core", "socket": "/tmp/core.sock", "pane": "t1", "terminal": "t1"}
        terminal = {"state": "live", "address": "t1", "created_ms": 50, "status": {"app": "copilot"}}
        with mock.patch.object(pr_worker.HERDR_CORE, "call", return_value=terminal) as core:
            pr_worker.HERDR_CORE.clear(target)
        core.assert_has_calls([
            mock.call(target, "terminal.get"),
            mock.call(target, "terminal.label", labels={pr_core.LABEL: ""}),
        ])

    def test_herdr_clear_reports_missing_pane_as_already_cleared(self):
        payload = json.dumps({"error": {"code": "pane_not_found", "message": "pane not found"}})
        for stream in ("output", "stderr"):
            with self.subTest(stream=stream):
                missing = subprocess.CalledProcessError(1, ["herdr"], **{stream: payload})
                with mock.patch.object(pr_tracker, "report", side_effect=missing):
                    with self.assertRaisesRegex(pr_tracker.TargetNotFound, "pane not found"):
                        pr_worker.HERDR_TUI.clear({"pane": "w1:p1", "socket": "/tmp/herdr.sock"})

    def test_desktop_snapshot_stays_bounded_and_preserves_the_total(self):
        prs = [{"repo": "a/b", "number": n, "title": "\U0001f680" * 256} for n in range(1, 100)]
        snapshot = pr_core.snapshot({"generation": "test", "process_id": 41}, prs)
        decoded = json.loads(snapshot)
        self.assertLessEqual(len(snapshot.encode()), pr_core.MAX_LABEL_BYTES)
        self.assertEqual(decoded["total"], len(prs))
        self.assertEqual(decoded["pid"], 41)
        self.assertGreater(len(decoded["prs"]), 8)
        self.assertEqual([p["number"] for p in decoded["prs"]], list(range(1, len(decoded["prs"]) + 1)))

    def test_older_start_does_not_replace_newer_binding(self):
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(self.event("new-session", 200))
            self.worker.start(self.event("old-session", 100))
        self.assertEqual(self.worker.lookup("/tmp/herdr.sock", "w1:p1")["session"], "new-session")

    def test_start_retries_if_binding_cannot_be_saved(self):
        event = self.event("session-1", 100)
        with mock.patch.object(self.worker, "persist", side_effect=OSError("disk full")), \
             self.assertRaises(OSError):
            self.worker.start(event)
        self.assertIsNone(self.worker.lookup(event["socket"], event["pane"]))
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)
        self.assertEqual(self.worker.lookup(event["socket"], event["pane"])["session"], "session-1")

    def test_failure_retains_pr_and_marks_status_unknown(self):
        event = self.event("session-1", 100)
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, [{"repo": "a/b", "number": 1, "status": "ready"}])
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)
        with mock.patch.object(pr_tracker, "reconcile", side_effect=ValueError("offline")), \
             mock.patch.object(pr_status, "fetch_statuses", side_effect=ValueError("offline")):
            refreshed, status, errors = self.worker.refresh(event["session"])
            self.assertEqual((refreshed, status), (False, False))
            self.assertIn("offline", " ".join(errors))
        with pr_tracker.locked_store("session-1") as path:
            self.assertEqual(pr_tracker.load_prs(path)[0]["status"], "unknown")

    def test_one_status_failure_does_not_block_other_prs(self):
        event = self.event("session-1", 100)
        prs = [{"repo": "a/b", "number": 1}, {"repo": "a/b", "number": 2}]
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, prs)
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)

        def fetch(prs, deadline):
            pr = prs[0]
            if pr["number"] == 1:
                raise TimeoutError("slow PR")
            return {(pr["repo"], pr["number"]): "ready"}

        with mock.patch.object(pr_tracker, "reconcile", side_effect=lambda prs, deadline: (prs, [])), \
             mock.patch.object(pr_status, "fetch_statuses", side_effect=fetch):
            refreshed, status_refreshed, errors = self.worker.refresh(event["session"])
        self.assertTrue(refreshed)
        self.assertFalse(status_refreshed)
        self.assertIn("a/b#1", " ".join(errors))
        with pr_tracker.locked_store("session-1") as path:
            self.assertEqual([pr["status"] for pr in pr_tracker.load_prs(path)], ["unknown", "ready"])
        self.assertEqual([pr["status"] for pr in self.reports[-1][0]], ["unknown", "ready"])

    def test_partial_reconciliation_removes_closed_prs_and_keeps_unreadable_prs(self):
        event = self.event("session-1", 100)
        unreadable = {"repo": "other/repo", "number": 2, "title": "Cached title", "status": "ready"}
        prs = [{"repo": "a/b", "number": 1}, unreadable, {"repo": "a/b", "number": 3}]
        with pr_tracker.locked_store(event["session"]) as path:
            pr_tracker.save_prs(path, prs)
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)

        with mock.patch.object(pr_tracker, "stack_members", side_effect=[[], ValueError("unavailable"), []]), \
             mock.patch.object(pr_tracker, "refresh_details", return_value={
                 ("a/b", 1): {"state": "MERGED"},
                 ("a/b", 3): {"state": "OPEN", "title": "Fresh title", "base": "main", "head": "topic",
                              "created_at": "2026-01-01T00:00:00Z"},
             }), mock.patch.object(self.worker, "fetch_statuses", return_value=({("a/b", 3): "checks"}, [])):
            refreshed, _, errors = self.worker.refresh(event["session"])

        self.assertFalse(refreshed)
        self.assertIn("other/repo#2", " ".join(errors))
        with pr_tracker.locked_store(event["session"]) as path:
            saved = pr_tracker.load_prs(path)
        self.assertEqual([(pr["number"], pr["title"], pr["status"]) for pr in saved],
                         [(3, "Fresh title", "checks"), (2, "Cached title", "unknown")])
        self.assertEqual(self.reports[-1][0], saved)

    def test_check_lookup_failure_is_a_warning_and_other_prs_update(self):
        event = self.event("session-1", 100)
        prs = [{"repo": "a/b", "number": 1}, {"repo": "a/b", "number": 2}]
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, prs)
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)

        def gh_api(args, deadline):
            query = args[-1]
            if "contexts(" in query:
                raise TimeoutError("checks timed out")
            state = "FAILURE" if "pullRequest(number:1)" in query else "SUCCESS"
            item = {"state": "OPEN", "headRefOid": "abc", "isDraft": False, "mergeable": "MERGEABLE",
                    "mergeStateStatus": "CLEAN", "reviewDecision": None,
                    "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": state}}}]}}
            return {"data": {"p0": {"pullRequest": item}}}

        with mock.patch.object(pr_tracker, "reconcile", side_effect=lambda prs, deadline: (prs, [])), \
             mock.patch.object(pr_tracker, "gh_api", side_effect=gh_api):
            refreshed, status_refreshed, errors = self.worker.refresh(event["session"])
        self.assertTrue(refreshed)
        self.assertFalse(status_refreshed)
        self.assertIn("checks timed out", " ".join(errors))
        with pr_tracker.locked_store("session-1") as path:
            self.assertEqual([pr["status"] for pr in pr_tracker.load_prs(path)], ["checks-unknown", "ready"])
        self.assertEqual([pr["status"] for pr in self.reports[-1][0]], ["checks-unknown", "ready"])

    def test_status_lookups_run_independently(self):
        started = threading.Barrier(2)

        def fetch(prs, deadline):
            started.wait(timeout=5)
            pr = prs[0]
            return {(pr["repo"], pr["number"]): "ready"}

        with mock.patch.object(pr_status, "fetch_statuses", side_effect=fetch):
            statuses, errors = self.worker.fetch_statuses([
                {"repo": "a/b", "number": 1}, {"repo": "a/b", "number": 2}])
        self.assertEqual(statuses, {("a/b", 1): "ready", ("a/b", 2): "ready"})
        self.assertEqual(errors, [])

    def test_closed_pr_promotes_and_refreshes_next_pr(self):
        event = self.event("session-1", 100)
        original = {"repo": "a/b", "number": 1}
        promoted = {"repo": "a/b", "number": 2}
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, [original])
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)
        with mock.patch.object(pr_tracker, "reconcile", side_effect=[([original], []), ([promoted], [])]), \
             mock.patch.object(pr_status, "fetch_statuses", side_effect=[
                 {("a/b", 1): "closed"}, {("a/b", 2): "checks"}]):
            self.assertEqual(self.worker.refresh(event["session"]), (True, True, []))
        with pr_tracker.locked_store("session-1") as path:
            self.assertEqual(pr_tracker.load_prs(path), [dict(promoted, status="checks")])

    def test_partial_retry_does_not_restore_pr_confirmed_closed(self):
        event = self.event("session-1", 100)
        first, second = {"repo": "a/b", "number": 1}, {"repo": "a/b", "number": 2}
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, [first, second])
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)
        with mock.patch.object(pr_tracker, "reconcile", side_effect=[
                ([first, second], []), ([first, second], ["PR #1 details unavailable"])]), \
             mock.patch.object(self.worker, "fetch_statuses", side_effect=[
                 ({("a/b", 1): "closed", ("a/b", 2): "ready"}, []),
                 ({("a/b", 2): "ready"}, ["PR #1 status unavailable"])]):
            self.worker.refresh(event["session"])
        with pr_tracker.locked_store("session-1") as path:
            self.assertEqual(pr_tracker.load_prs(path), [dict(second, status="ready")])

    def test_refresh_marks_unchecked_overflow_prs_unknown(self):
        event = self.event("session-1", 100)
        prs = [{"repo": "a/b", "number": number, "status": "ready"} for number in range(1, 10)]
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, prs)
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)
        statuses = {(pr["repo"], pr["number"]): "checks" for pr in prs[:pr_tracker.SLOTS]}
        with mock.patch.object(pr_tracker, "reconcile", return_value=(prs, [])), \
             mock.patch.object(self.worker, "fetch_statuses", return_value=(statuses, [])):
            self.worker.refresh(event["session"])
        with pr_tracker.locked_store("session-1") as path:
            saved = pr_tracker.load_prs(path)
        self.assertEqual([pr["status"] for pr in saved],
                         ["checks"] * pr_tracker.SLOTS + ["unknown"])

    def test_closed_pr_reconciliation_failure_keeps_other_statuses(self):
        event = self.event("session-1", 100)
        prs = [{"repo": "a/b", "number": 1}, {"repo": "a/b", "number": 2}]
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, prs)
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)

        def fetch(prs, deadline):
            number = prs[0]["number"]
            return {("a/b", number): "closed" if number == 1 else "checks"}

        with mock.patch.object(pr_tracker, "reconcile", side_effect=[(prs, []), ValueError("offline")]), \
             mock.patch.object(pr_status, "fetch_statuses", side_effect=fetch):
            refreshed, status_refreshed, errors = self.worker.refresh(event["session"])
        self.assertFalse(refreshed)
        self.assertTrue(status_refreshed)
        self.assertIn("offline", " ".join(errors))
        with pr_tracker.locked_store("session-1") as path:
            self.assertEqual(pr_tracker.load_prs(path), [dict(prs[1], status="checks")])

    def test_changed_pr_list_discards_network_result(self):
        event = self.event("session-1", 100)
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, [{"repo": "a/b", "number": 1}])
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)

        def capture(prs, deadline):
            with mock.patch.object(self.worker, "schedule"):
                self.worker.capture({"session": "session-1", "refs": [["a/b", 2]]})
            return [dict(prs[0], title="Old result")], []

        with mock.patch.object(pr_tracker, "reconcile", side_effect=capture), \
             mock.patch.object(pr_status, "fetch_statuses", return_value={}):
            self.assertEqual(self.worker.refresh(event["session"]),
                             (False, False, ["PR list changed during refresh"]))
        with pr_tracker.locked_store("session-1") as path:
            prs = pr_tracker.load_prs(path)
        self.assertEqual([pr["number"] for pr in prs], [1, 2])
        self.assertNotEqual(prs[0].get("title"), "Old result")

    def test_exit_is_cleared_only_after_herdr_no_longer_reports_copilot(self):
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(self.event("session-1", 100))
        self.pane.stop()
        with mock.patch.object(pr_worker, "pane_info", return_value={"agent": None, "terminal_id": "terminal-1"}):
            self.worker.sweep()
        self.assertIsNone(self.worker.lookup("/tmp/herdr.sock", "w1:p1"))
        self.assertEqual(self.reports[-1][0], [])

    def test_failed_exit_clear_is_retried(self):
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(self.event("session-1", 100))
        with mock.patch.object(pr_worker, "pane_info", return_value={"agent": None, "terminal_id": "terminal-1"}):
            with mock.patch.object(pr_tracker, "report", side_effect=OSError("unavailable")):
                self.worker.sweep()
            self.assertIsNotNone(self.worker.lookup("/tmp/herdr.sock", "w1:p1"))
            self.worker.sweep()
        self.assertIsNone(self.worker.lookup("/tmp/herdr.sock", "w1:p1"))

    def test_invalid_stored_data_is_not_overwritten(self):
        with pr_tracker.locked_store("session-1") as path:
            path.write_text("invalid json")
        with self.assertRaises(ValueError):
            self.worker.capture({"session": "session-1", "refs": [["a/b", 1]]})
        self.assertEqual(path.read_text(), "invalid json")

    def test_refresh_request_checks_pane_ownership(self):
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(self.event("session-1", 100))
        binding = self.worker.lookup("/tmp/herdr.sock", "w1:p1")
        with self.assertRaisesRegex(ValueError, "different Copilot session"):
            with mock.patch.object(self.worker, "schedule"):
                self.worker.request({"action": "refresh", "socket": "/tmp/herdr.sock", "pane": "w1:p1",
                                     "session": "session-2"})
        self.assertEqual(self.worker.lookup("/tmp/herdr.sock", "w1:p1"), binding)

    def test_refresh_recovers_core_binding_only_after_process_changes(self):
        target = {"host": pr_worker.HERDR_CORE_HOST, "socket": "/tmp/core.sock", "pane": "t1"}
        terminal = {"state": "live", "address": "t1", "created_ms": 50, "status": {"app": "copilot"},
                    "foreground": {"name": "copilot", "pid": 41,
                                   "argv": ["copilot", "--resume=session-1"]}}
        with pr_tracker.locked_store("new-session") as path:
            pr_tracker.save_prs(path, [{"repo": "a/b", "number": 2, "status": "ready"}])
        with mock.patch.object(pr_worker.HERDR_CORE, "call", return_value=terminal), \
             mock.patch.object(self.worker, "schedule"), \
             mock.patch.object(pr_tracker, "reconcile", return_value=([{"repo": "a/b", "number": 2}], [])), \
             mock.patch.object(self.worker, "fetch_statuses", return_value=({("a/b", 2): "ready"}, [])):
            self.worker.start(dict(target, session="session-1", timestamp=100))
            original = self.worker.lookup(target["socket"], target["pane"])
            with self.assertRaisesRegex(ValueError, "different Copilot session"):
                self.worker.request(dict(target, action="refresh", session="new-session"))
            self.assertEqual(self.worker.lookup(target["socket"], target["pane"]), original)
            terminal["foreground"]["pid"] = 42
            terminal["foreground"]["argv"] = ["copilot", "--resume=new-session"]
            result = self.worker.request(dict(target, action="refresh", session="new-session"))
            current = self.worker.lookup(target["socket"], target["pane"])
            self.assertEqual(current["session"], "new-session")
            self.assertEqual(current["process_id"], 42)
            with self.assertRaisesRegex(ValueError, "different Copilot session"):
                self.worker.request(dict(target, action="refresh", session="session-1"))
            self.assertEqual(self.worker.lookup(target["socket"], target["pane"]), current)
            original_start = self.worker.start

            def remove_binding_then_start(event, **options):
                if options.get("if_process_changed"):
                    self.worker.replace_binding((target["socket"], target["pane"]), None)
                return original_start(event, **options)

            with mock.patch.object(self.worker, "start", side_effect=remove_binding_then_start):
                with self.assertRaisesRegex(ValueError, "not tracked yet"):
                    self.worker.request(dict(target, action="refresh", session="session-1"))
            self.assertIsNone(self.worker.lookup(target["socket"], target["pane"]))
        binding = self.worker.lookup(target["socket"], target["pane"])
        self.assertTrue(result["refreshed"], result["errors"])
        self.assertEqual([pr["number"] for pr in result["prs"]], [2])

    def test_refresh_restores_a_binding_when_the_start_hook_was_missed(self):
        requests = [
            {"host": pr_worker.HERDR_TUI_HOST, "socket": "/tmp/herdr.sock", "pane": "w1:p1"},
            {"host": pr_worker.HERDR_CORE_HOST, "socket": "/tmp/core.sock", "pane": "t1"},
        ]
        terminal = {"state": "live", "address": "t1", "created_ms": 50, "status": {"app": "copilot"},
                    "foreground": {"name": "copilot", "pid": 42,
                                   "argv": ["copilot", "--resume=session-1"]}}
        prs = [{"repo": "a/b", "number": 1, "status": "ready"}]
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, prs)
        with mock.patch.object(self.worker, "schedule"), \
             mock.patch.object(pr_worker.HERDR_CORE, "call", return_value=terminal), \
             mock.patch.object(pr_tracker, "reconcile", return_value=(prs, [])), \
             mock.patch.object(self.worker, "fetch_statuses",
                               return_value=({("a/b", 1): "checks"}, [])):
            for target in requests:
                with self.subTest(host=target["host"]):
                    with pr_tracker.locked_store("session-1") as path:
                        pr_tracker.save_prs(path, prs)
                    request = dict(target, action="refresh", session="session-1")
                    result = self.worker.request(request)
                    self.assertTrue(result["refreshed"], result["errors"])
                    self.assertEqual(result["prs"], [dict(prs[0], status="checks")])
                    binding = self.worker.lookup(target["socket"], target["pane"])
                    self.assertEqual(binding["session"], "session-1")
                    self.assertEqual(binding["host"], target["host"])

    def test_refresh_does_not_restore_a_non_copilot_pane(self):
        requests = [
            {"host": pr_worker.HERDR_TUI_HOST, "socket": "/tmp/herdr.sock", "pane": "w1:p1"},
            {"host": pr_worker.HERDR_CORE_HOST, "socket": "/tmp/core.sock", "pane": "t1"},
        ]
        terminal = {"state": "live", "address": "t1", "created_ms": 50, "status": {"app": "zsh"}}
        with mock.patch.object(pr_worker, "pane_info", return_value={"agent": "shell", "terminal_id": "terminal-1"}), \
             mock.patch.object(pr_worker.HERDR_CORE, "call", return_value=terminal), \
             mock.patch.object(self.worker, "schedule"):
            for target in requests:
                with self.subTest(host=target["host"]):
                    request = dict(target, action="refresh", session="session-1")
                    with self.assertRaisesRegex(ValueError, "pane is not yet a Copilot terminal"):
                        self.worker.request(request)
                    self.assertIsNone(self.worker.lookup(target["socket"], target["pane"]))

    def test_refresh_recovery_does_not_replace_a_concurrent_binding(self):
        target = self.event("old-session", 100)
        original_start = self.worker.start

        def start_after_concurrent_owner(event, schedule_refresh=True, if_missing=False):
            if not schedule_refresh:
                original_start(dict(event, session="new-session", timestamp=200), schedule_refresh=False)
            options = {"schedule_refresh": schedule_refresh}
            if if_missing:
                options["if_missing"] = True
            return original_start(event, **options)

        with mock.patch.object(self.worker, "start", side_effect=start_after_concurrent_owner):
            with self.assertRaisesRegex(ValueError, "different Copilot session"):
                self.worker.request(dict(target, action="refresh"))
        binding = self.worker.lookup(target["socket"], target["pane"])
        self.assertEqual(binding["session"], "new-session")

    def test_refresh_request_fails_if_requesting_pane_is_not_updated(self):
        for failure in ("replacement", "resume", "terminal", "write"):
            with self.subTest(failure=failure):
                event = self.event("session-1", 100)
                self.worker.bindings.clear()
                with pr_tracker.locked_store("session-1") as path:
                    pr_tracker.save_prs(path, [{"repo": "a/b", "number": 1}])
                with mock.patch.object(self.worker, "schedule"):
                    self.worker.start(event)

                def reconcile(prs, deadline):
                    if failure in ("replacement", "resume"):
                        session = "new-session" if failure == "replacement" else "session-1"
                        with mock.patch.object(self.worker, "schedule"):
                            self.worker.start(self.event(session, 200))
                    return [dict(prs[0], title="Refreshed")], []

                with mock.patch.object(pr_tracker, "reconcile", side_effect=reconcile), \
                     mock.patch.object(pr_status, "fetch_statuses", return_value={("a/b", 1): "ready"}), \
                     mock.patch.object(pr_worker, "pane_info", return_value={
                         "agent": "copilot",
                         "terminal_id": "terminal-2" if failure == "terminal" else "terminal-1",
                     }), \
                     mock.patch.object(pr_tracker, "report",
                                       side_effect=OSError("write failed") if failure == "write" else None):
                    result = self.worker.request(dict(event, action="refresh"))
                self.assertFalse(result["refreshed"])
                self.assertFalse(result["statusRefreshed"])
                self.assertTrue(result["errors"])
                self.assertEqual(result["prs"][0]["title"], "Refreshed")
                with pr_tracker.locked_store("session-1") as path:
                    self.assertEqual(pr_tracker.load_prs(path)[0]["status"], "ready")

    def test_terminal_replacement_saves_session_but_skips_stale_pane(self):
        event = self.event("session-1", 100)
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, [{"repo": "a/b", "number": 1}])
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)
        reports = len(self.reports)
        with mock.patch.object(pr_tracker, "reconcile",
                               return_value=([{"repo": "a/b", "number": 1, "title": "Changed"}], [])), \
             mock.patch.object(pr_status, "fetch_statuses", return_value={("a/b", 1): "ready"}), \
             mock.patch.object(pr_worker, "pane_info", return_value={"agent": "copilot",
                                                                      "terminal_id": "terminal-2"}):
            self.assertEqual(self.worker.refresh(event["session"]),
                             (False, False, ["could not report PRs to Herdr pane w1:p1"]))
        with pr_tracker.locked_store("session-1") as path:
            self.assertEqual(pr_tracker.load_prs(path)[0]["title"], "Changed")
        self.assertEqual(len(self.reports), reports)

    def test_capture_schedules_one_refresh_for_a_session_in_two_panes(self):
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(self.event("session-1", 100))
            self.worker.start(dict(self.event("session-1", 100), pane="w1:p2"))
        with mock.patch.object(self.worker, "schedule") as schedule:
            self.worker.capture({"session": "session-1", "refs": [["a/b", 1]]})
        schedule.assert_called_once_with("session-1")
        self.assertEqual([kwargs["pane"] for _, kwargs in self.reports[-2:]], ["w1:p1", "w1:p2"])

    def test_capture_during_refresh_schedules_a_fresh_result(self):
        event = self.event("session-1", 100)
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, [{"repo": "a/b", "number": 1}])
        entered, release = threading.Event(), threading.Event()
        calls = []

        def reconcile(prs, deadline):
            calls.append([pr["number"] for pr in prs])
            if len(calls) == 1:
                entered.set()
                self.assertTrue(release.wait(5))
            return [dict(pr, title="Fresh") for pr in prs], []

        with mock.patch.object(pr_tracker, "reconcile", side_effect=reconcile), \
             mock.patch.object(pr_status, "fetch_statuses", side_effect=lambda prs, deadline: {
                 (pr["repo"].lower(), pr["number"]): "ready" for pr in prs}):
            self.worker.start(event)
            self.assertTrue(entered.wait(5))
            self.worker.capture({"session": "session-1", "refs": [["a/b", 2]]})
            release.set()
            self.worker.close()
        self.assertEqual(calls, [[1], [1, 2]])
        with pr_tracker.locked_store("session-1") as path:
            prs = pr_tracker.load_prs(path)
        self.assertEqual([pr["number"] for pr in prs], [1, 2])
        self.assertTrue(all(pr["title"] == "Fresh" and pr["status"] == "ready" for pr in prs))

    def test_add_saves_before_a_failed_refresh(self):
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(self.event("session-1", 100))
            self.worker.capture({"session": "session-1", "refs": [["a/b", 3]]})
        with mock.patch.object(pr_tracker, "reconcile", side_effect=ValueError("offline")), \
             mock.patch.object(pr_status, "fetch_statuses", side_effect=ValueError("offline")), \
             mock.patch.object(self.worker, "schedule"):
            result = self.worker.request({"action": "refresh", "socket": "/tmp/herdr.sock", "pane": "w1:p1",
                                          "session": "session-1"})
        self.assertFalse(result["refreshed"])
        self.assertFalse(result["statusRefreshed"])
        self.assertEqual(result["prs"][0]["number"], 3)

    def test_remove_stays_removed_after_stack_refresh_until_captured_again(self):
        event = self.event("session-1", 100)
        original = [{"repo": "a/b", "number": number, "title": "", "base": "", "head": ""}
                    for number in (1, 2)]
        with pr_tracker.locked_store("session-1") as path:
            pr_tracker.save_prs(path, original)
        with mock.patch.object(self.worker, "schedule"):
            self.worker.start(event)
            result = self.worker.request({
                **event, "host": "herder-tui", "action": "remove", "ref": ["a/b", 2],
            })
        self.assertTrue(result["removed"])
        self.assertTrue(result["published"])
        self.assertEqual([pr["number"] for pr in result["prs"]], [1])
        self.assertEqual([pr["number"] for pr in self.reports[-1][0]], [1])

        restarted = pr_worker.Tracker()
        self.addCleanup(restarted.close)
        with mock.patch.object(pr_tracker, "reconcile", side_effect=lambda prs, deadline: (original, [])), \
             mock.patch.object(pr_status, "fetch_statuses", return_value={
                 ("a/b", 1): "ready", ("a/b", 2): "ready"}):
            self.assertEqual(restarted.refresh("session-1"), (True, True, []))
        with pr_tracker.locked_store("session-1") as path:
            self.assertEqual([pr["number"] for pr in pr_tracker.load_prs(path)], [1])

        with mock.patch.object(restarted, "schedule"):
            restarted.capture({"session": "session-1", "refs": [["a/b", 2]]})
        with pr_tracker.locked_store("session-1") as path:
            self.assertEqual([pr["number"] for pr in pr_tracker.load_prs(path)], [1, 2])
            self.assertEqual(pr_tracker.load_removed(pr_tracker.removed_path(path)), set())


class WorkerIntegrationTests(unittest.TestCase):
    def test_worker_checks_panes_every_five_minutes_and_refreshes_every_fifteen(self):
        tracker = mock.MagicMock()
        tracker.bindings = {("socket", "pane"): {"host": "herder-tui", "session": "session-1"}}
        clock = [0.0]

        class Stop:
            def __init__(self):
                self.waits = []

            def wait(self, seconds):
                self.waits.append(seconds)
                clock[0] += seconds
                return len(self.waits) > 4

            def set(self):
                pass

        stop = Stop()
        with tempfile.TemporaryDirectory() as temporary, \
             mock.patch.dict(os.environ, {"XDG_STATE_HOME": temporary}), \
             mock.patch.object(pr_worker, "Tracker", return_value=tracker), \
             mock.patch.object(pr_worker, "Server"), \
             mock.patch.object(pr_worker.os, "chmod"), \
             mock.patch.object(pr_worker.threading, "Event", return_value=stop), \
             mock.patch.object(pr_worker.threading, "Thread") as thread, \
             mock.patch("sys.stderr"):
            with mock.patch.object(pr_worker.time, "monotonic", side_effect=lambda: clock[0]):
                thread.return_value.start.side_effect = lambda: thread.call_args.kwargs["target"]()
                self.assertEqual(pr_worker.main(), 0)
        tracker.sweep.assert_has_calls([mock.call(), mock.call(), mock.call(), mock.call()])
        tracker.schedule.assert_called_once_with("session-1")
        self.assertEqual(stop.waits, [0, 300, 300, 300, 300])
        tracker.discover.assert_not_called()

    def test_second_worker_does_not_read_state_before_acquiring_lock(self):
        with tempfile.TemporaryDirectory() as temporary, \
             mock.patch.dict(os.environ, {"XDG_STATE_HOME": temporary}), \
             mock.patch.object(pr_worker.fcntl, "flock", side_effect=BlockingIOError), \
             mock.patch.object(pr_worker, "Tracker") as tracker:
            self.assertEqual(pr_worker.main(), 0)
            tracker.assert_not_called()

    def test_hooks_commands_and_restart_with_stale_herdr_identity(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as temporary, ExitStack() as cleanup:
            root = Path(temporary)
            reports = root / "reports"
            reports.touch()
            herdr = root / "herdr"
            herdr.write_text("""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
# A child that outlives the worker must not recreate the log during cleanup.
with os.fdopen(os.open(os.environ["FAKE_LOG"], os.O_WRONLY | os.O_APPEND), "w") as log:
    log.write(json.dumps(args) + "\\n")
pane = {"agent": "copilot", "terminal_id": "terminal-1",
        "terminal_title_stripped": "Example - GitHub Copilot",
        "agent_session": {"value": "stale-session"}}
print(json.dumps({"result": {"pane": pane}}))
""")
            gh = root / "gh"
            gh.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
if Path(os.environ["FAKE_GH_FAIL"]).exists():
    print("GitHub unavailable", file=sys.stderr)
    sys.exit(1)
if any("stacks?" in arg for arg in sys.argv):
    print("[]")
else:
    pr = {"state": "OPEN", "title": "PR", "baseRefName": "main", "headRefName": "branch",
          "createdAt": "2026-01-01T00:00:00Z", "isDraft": True, "mergeable": "MERGEABLE",
          "mergeStateStatus": "BLOCKED", "reviewDecision": None, "headRefOid": "abc",
          "commits": {"nodes": [{"commit": {"statusCheckRollup": None}}]}}
    print(json.dumps({"data": {"p0": {"pullRequest": pr}}}))
""")
            herdr.chmod(0o700)
            gh.chmod(0o700)
            opener = root / ("open" if sys.platform == "darwin" else "xdg-open")
            opener.write_text('#!/bin/sh\nprintf "%s\\n" "$1" > "$FAKE_OPEN_LOG"\n')
            opener.chmod(0o700)
            scripts = Path(pr_tracker.__file__).parent
            env = dict(os.environ, XDG_STATE_HOME=temporary, COPILOT_HOME=temporary,
                       HERDR_ENV="1", HERDR_PANE_ID="w1:p1",
                       HERDR_ACTIVE_PANE_ID="w1:p1", HERDR_SOCKET_PATH="/tmp/fake.sock",
                       HERDR_BIN_PATH=str(herdr), COPILOT_AGENT_SESSION_ID="session-1",
                       FAKE_LOG=str(reports), FAKE_OPEN_LOG=str(root / "opened"),
                       FAKE_GH_FAIL=str(root / "gh-fail"),
                       PATH=f"{root}{os.pathsep}{os.environ['PATH']}")
            for session in ("session-1", "offline"):
                (root / "session-state" / session).mkdir(parents=True)
            worker = None

            def start_worker():
                process = subprocess.Popen([sys.executable, str(scripts / "pr_worker.py")], env=env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                cleanup.callback(lambda: process.poll() is None and (process.terminate(), process.wait(timeout=10)))
                for _ in range(100):
                    if process.poll() is not None:
                        self.fail(f"worker exited: {process.returncode}")
                    try:
                        with mock.patch.dict(os.environ, env):
                            pr_tracker.worker_request({"action": "lookup", "pane": "w", "socket": "/tmp/fake.sock"},
                                                      timeout=1)
                    except ValueError as error:
                        if "tracker worker unavailable" not in str(error):
                            return process
                    time.sleep(0.05)
                self.fail("worker did not start")

            def hook(event, payload):
                return subprocess.run([sys.executable, str(scripts / "pr_tracker.py"), event],
                                      input=json.dumps(payload), env=env, text=True, capture_output=True,
                                      timeout=5, check=True)

            worker = start_worker()
            socket_path = root / "herdr-copilot-prs" / "worker" / "worker.sock"
            self.assertEqual(stat.S_IMODE(socket_path.stat().st_mode), 0o600)
            hook("session-start", {"sessionId": "session-1", "timestamp": 1000})
            hook("post-tool", {"sessionId": "session-1", "timestamp": 1001, "toolName": "bash",
                               "toolArgs": {"command": "gh pr create"}, "toolResult": {
                                   "resultType": "success",
                                   "textResultForLlm": "https://github.com/acme/app/pull/1"}})
            refresh = subprocess.run([sys.executable, str(scripts / "pr_tracker.py"), "refresh"],
                                     env=env, text=True, capture_output=True, timeout=70)
            result = json.loads(refresh.stdout)
            self.assertTrue(result["refreshed"], refresh.stderr)
            self.assertTrue(result["statusRefreshed"], refresh.stderr)
            self.assertEqual(result["prs"][0]["status"], "draft")
            added = subprocess.run([sys.executable, str(scripts / "pr_tracker.py"), "add",
                                    "https://github.com/acme/app/pull/1"], env=env, text=True,
                                   capture_output=True, timeout=70, check=True)
            self.assertEqual(len(json.loads(added.stdout)["prs"]), 1)
            listed = subprocess.run([sys.executable, str(scripts / "pr_tracker.py"), "list"], env=env,
                                    text=True, capture_output=True, timeout=5, check=True)
            self.assertEqual(json.loads(listed.stdout)["prs"][0]["number"], 1)
            picker = subprocess.run([sys.executable, str(scripts / "pr_tracker.py"), "pick"], env=env,
                                    input="1\n", text=True, capture_output=True, timeout=10, check=True)
            self.assertIn("Select pull request for Example", picker.stdout)
            self.assertEqual((root / "opened").read_text().strip(), "https://github.com/acme/app/pull/1")
            (root / "gh-fail").touch()
            failed = subprocess.run([sys.executable, str(scripts / "pr_tracker.py"), "refresh"], env=env,
                                    text=True, capture_output=True, timeout=70)
            self.assertEqual(failed.returncode, 1)
            self.assertIn("GitHub unavailable", failed.stderr)
            self.assertEqual(json.loads(failed.stdout)["prs"][0]["status"], "unknown")
            (root / "gh-fail").unlink()
            calls = [json.loads(line) for line in reports.read_text().splitlines()]
            self.assertFalse(any("release-agent" in call or "report-agent-session" in call for call in calls))
            self.assertTrue(any("report-metadata" in call for call in calls))

            worker.terminate()
            worker.wait(timeout=10)
            offline = hook("post-tool", {"sessionId": "offline", "timestamp": 1002, "toolName": "bash",
                                         "toolArgs": {"command": "gh pr create"}, "toolResult": {
                                             "resultType": "success",
                                             "textResultForLlm": "https://github.com/acme/app/pull/2"}})
            self.assertIn("tracker worker unavailable", offline.stderr)
            worker = start_worker()
            with mock.patch.dict(os.environ, env):
                binding = pr_tracker.worker_request({"action": "lookup", "pane": "w1:p1",
                                                     "socket": "/tmp/fake.sock"})
            self.assertEqual(binding["session"], "session-1")
            self.assertFalse((root / "session-state" / "offline").joinpath("files").exists())


if __name__ == "__main__":
    unittest.main()
