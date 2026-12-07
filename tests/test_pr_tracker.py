import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pr_tracker
import pr_status


def shell_event(command, output):
    return {
        "toolName": "bash",
        "toolArgs": {"command": command},
        "toolResult": {"resultType": "success", "textResultForLlm": output},
    }


class DetectionTests(unittest.TestCase):
    def test_detects_pr_create_after_other_commands(self):
        event = shell_event(
            'cd /repo && gh pr create --body "Depends on https://github.com/acme/app/pull/1"',
            "Creating pull request\nhttps://github.com/acme/app/pull/2\n<shellId: 1>",
        )
        self.assertEqual(pr_tracker.created_prs(event), [("acme/app", 2)])

    def test_ignores_comments_arguments_and_unrelated_tools(self):
        url = "https://github.com/acme/app/pull/2"
        for command in ("echo gh pr create", "printf x # gh pr create", 'echo "gh pr create"'):
            with self.subTest(command=command):
                self.assertEqual(pr_tracker.created_prs(shell_event(command, url)), [])
        event = shell_event(f'gh pr create --body "{url}"', url)
        self.assertEqual(pr_tracker.created_prs(event), [])
        self.assertEqual(pr_tracker.created_prs({"toolName": "view"}), [])

    def test_detects_github_mcp_result(self):
        event = {
            "toolName": "github-mcp-server-create_pull_request",
            "toolArgs": {"body": "https://github.com/acme/app/pull/1"},
            "toolResult": {
                "resultType": "success",
                "textResultForLlm": json.dumps({"id": "42", "url": "https://github.com/acme/app/pull/2"}),
            },
        }
        self.assertEqual(pr_tracker.created_prs(event), [("acme/app", 2)])
        event["toolResult"]["resultType"] = "failure"
        self.assertEqual(pr_tracker.created_prs(event), [])

    def test_shell_sequences_and_quoted_body(self):
        self.assertTrue(pr_tracker.is_gh_pr_create('echo ok\nFOO=1 command gh pr create --body "x"'))
        self.assertTrue(pr_tracker.is_gh_pr_create("url=$(gh pr create)"))
        self.assertFalse(pr_tracker.is_gh_pr_create('echo "unterminated'))

    def test_ignores_commands_inside_heredocs(self):
        command = "cat <<'EOF'\ngh pr create\nEOF\n"
        self.assertEqual(pr_tracker.created_prs(shell_event(command, "https://github.com/acme/app/pull/42")), [])
        command = "gh pr create --body \"$(cat <<'EOF'\nbody\nEOF\n)\""
        self.assertEqual(pr_tracker.created_prs(shell_event(command, "https://github.com/acme/app/pull/42")),
                         [("acme/app", 42)])


class StackTests(unittest.TestCase):
    def test_orders_stacks_by_branch_without_merging_independent_repositories(self):
        prs = [
            {"repo": "acme/app", "number": 3, "base": "b", "head": "c"},
            {"repo": "other/app", "number": 4, "base": "a", "head": "d"},
            {"repo": "acme/app", "number": 1, "base": "main", "head": "a"},
            {"repo": "acme/app", "number": 2, "base": "a", "head": "b"},
        ]
        self.assertEqual([p["number"] for p in pr_tracker.stack_order(prs)], [4, 1, 2, 3])

    def test_missing_branches_and_cycles_do_not_drop_prs(self):
        prs = [
            {"repo": "acme/app", "number": 1, "base": "", "head": ""},
            {"repo": "acme/app", "number": 2, "base": "a", "head": "b"},
            {"repo": "acme/app", "number": 3, "base": "b", "head": "a"},
        ]
        self.assertEqual([p["number"] for p in pr_tracker.stack_order(prs)], [1, 2, 3])


class PersistenceTests(unittest.TestCase):
    def test_saved_queued_status_loads_as_merging(self):
        path = self.write_state(1)
        prs = json.loads(path.read_text())
        prs[0]["status"] = "queued"
        path.write_text(json.dumps(prs))
        loaded = pr_tracker.load_prs(path)
        self.assertEqual(loaded[0]["status"], "merging")
        pr_tracker.report(loaded)
        self.assertIn("pr1=[merging] acme/app#1", self.command.call_args.args[0])

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.env = mock.patch.dict(os.environ, {
            "XDG_STATE_HOME": self.temporary.name,
            "HERDR_ENV": "1",
            "HERDR_PANE_ID": "w1:p1",
            "HERDR_BIN_PATH": "fake-herdr",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.run_patch = mock.patch.object(pr_tracker.subprocess, "run")
        self.command = self.run_patch.start()
        self.agent = {"agent": "copilot", "agent_session": {
            "agent": "copilot", "source": "herdr:copilot", "kind": "id", "value": "session-1"}}
        self.hook_sequence = 0
        self.metadata_sequence = 0
        self.rows = []
        self.command.side_effect = self.fake_herdr
        self.addCleanup(self.run_patch.stop)
        self.refresh_patch = mock.patch.object(pr_tracker, "refresh_details", return_value={})
        self.refresh = self.refresh_patch.start()
        self.addCleanup(self.refresh_patch.stop)
        self.stacks_patch = mock.patch.object(pr_tracker, "stack_members", return_value=[])
        self.stacks = self.stacks_patch.start()
        self.addCleanup(self.stacks_patch.stop)
        self.status_patch = mock.patch.object(pr_status, "poll_current", return_value=True)
        self.status = self.status_patch.start()
        self.addCleanup(self.status_patch.stop)
        self.directory = Path(self.temporary.name) / "herdr-copilot-prs"

    def fake_herdr(self, command, **kwargs):
        operation = command[2]
        if operation in {"release-agent", "report-agent-session"}:
            sequence = int(command[command.index("--seq") + 1])
            if sequence > self.hook_sequence:
                self.hook_sequence = sequence
                if operation == "release-agent":
                    self.agent["agent_session"] = None
                else:
                    session = command[command.index("--agent-session-id") + 1]
                    current = self.agent["agent_session"]
                    if current is None or current["value"] == session:
                        self.agent["agent_session"] = {
                            "agent": "copilot", "source": "herdr:copilot", "kind": "id", "value": session}
        elif operation == "report-metadata":
            sequence = int(command[command.index("--seq") + 1])
            if sequence > self.metadata_sequence:
                self.metadata_sequence = sequence
                self.rows = [command[index + 1] for index, value in enumerate(command) if value == "--token"]
        result = {"result": {"pane": self.agent}} if operation == "get" else {"result": {}}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(result), stderr="")

    def test_restores_existing_state_and_clears_unused_slots_without_expiry(self):
        self.directory.mkdir(mode=0o755)
        path = self.directory / "session-1.json"
        path.write_text(json.dumps([{"repo": "acme/app", "number": 1, "title": "A", "base": "main", "head": "a"}]))
        path.chmod(0o644)
        pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
        command = self.command.call_args.args[0]
        self.assertIn("pr1=[unknown] acme/app#1 · A", command)
        self.assertIn("pr2", command[command.index("--clear-token") + 1:])
        self.assertNotIn("--ttl-ms", command)
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_new_session_clears_old_pane_tokens(self):
        pr_tracker.handle_event("session-start", {"sessionId": "new-session"})
        command = self.command.call_args.args[0]
        self.assertEqual(command.count("--clear-token"), 8)
        self.assertIn("pr1", command)

    def test_start_and_resume_report_identity_before_status_refresh(self):
        for reason in ("startup", "resume"):
            with self.subTest(reason=reason):
                self.command.reset_mock()
                self.status.reset_mock()
                self.agent["agent_session"] = {
                    "agent": "copilot", "source": "herdr:copilot", "kind": "id", "value": "old-session"}
                self.hook_sequence = 0

                def check_identity(session, timeout):
                    self.assertEqual(session, "session-1")
                    self.assertEqual(self.agent["agent_session"]["value"], session)
                    operations = [call.args[0][2] for call in self.command.call_args_list]
                    self.assertEqual(operations[:5], [
                        "report-agent-session", "get", "release-agent", "report-agent-session", "get"])
                    sequences = [int(call.args[0][-1]) for call in self.command.call_args_list
                                 if call.args[0][2] in {"release-agent", "report-agent-session"}]
                    self.assertEqual(sequences, [123456789, 123456790, 123456791])
                    return True

                self.status.side_effect = check_identity
                with mock.patch.object(pr_tracker.time, "time_ns",
                                       side_effect=[123456789, 123456790, 123456791]):
                    pr_tracker.handle_event("session-start", {"sessionId": "session-1", "source": reason})
                self.status.assert_called_once_with("session-1", timeout=12)

    def test_matching_identity_is_not_released(self):
        pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
        self.command.reset_mock()
        pr_tracker.handle_event("session-start", {"sessionId": "session-1", "source": "resume"})
        operations = [call.args[0][2] for call in self.command.call_args_list]
        self.assertIn("get", operations)
        self.assertNotIn("release-agent", operations)

    def test_identity_repair_cannot_replace_a_newer_startup(self):
        self.agent["agent_session"]["value"] = "stale-session"
        replaced = False

        def resume_during_readback(command, **kwargs):
            nonlocal replaced
            if command[2] == "get" and not replaced:
                replaced = True
                pr_tracker.handle_event("session-start", {"sessionId": "new-session", "timestamp": 2000})
            return self.fake_herdr(command, **kwargs)

        self.command.side_effect = resume_during_readback
        with mock.patch("sys.stderr"):
            pr_tracker.handle_event("session-start", {"sessionId": "session-1", "timestamp": 1000})
        self.assertTrue(replaced)
        self.assertEqual(self.agent["agent_session"]["value"], "new-session")
        self.assertEqual(self.rows, [])

    def test_older_startup_cannot_reset_a_new_activation(self):
        path = self.write_state(42)
        self.refresh.return_value = self.details({42: "OPEN"})
        report_session = pr_tracker.report_session
        resumed = False

        def resume_before_refresh(*args, **kwargs):
            nonlocal resumed
            if not resumed:
                resumed = True
                pr_tracker.handle_event("session-start", {"sessionId": "session-1", "timestamp": 2000})
                with pr_tracker.locked_store("session-1"):
                    prs = pr_tracker.load_prs(path)
                    prs[0]["status"] = "ready"
                    pr_tracker.save_prs(path, prs)
            return report_session(*args, **kwargs)

        with mock.patch.object(pr_tracker, "report_session", side_effect=resume_before_refresh):
            pr_tracker.handle_event("session-start", {"sessionId": "session-1", "timestamp": 1000})
        self.assertEqual(pr_tracker.load_prs(path)[0].get("status"), "ready")

    def test_identity_readback_failure_warns_without_releasing_another_agent(self):
        self.agent = {"agent": "codex", "agent_session": {
            "agent": "codex", "source": "herdr:codex", "kind": "id", "value": "codex-session"}}
        with mock.patch("sys.stderr") as stderr:
            pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
        self.assertIn("could not report Copilot session identity",
                      "".join(call.args[0] for call in stderr.write.call_args_list))
        self.assertEqual(self.agent["agent_session"]["value"], "codex-session")
        self.assertFalse(any(call.args[0][2] == "release-agent" for call in self.command.call_args_list))
        self.status.assert_called_once_with("session-1", timeout=12)

    def test_identity_repair_is_bounded_and_reports_rejected_readback(self):
        self.agent["agent_session"] = {
            "agent": "copilot", "source": "herdr:copilot", "kind": "id", "value": "old-session"}

        def ignore_release(command, **kwargs):
            if command[2] == "release-agent":
                return subprocess.CompletedProcess(command, 0, stdout='{"result": {}}', stderr="")
            return self.fake_herdr(command, **kwargs)

        self.command.side_effect = ignore_release
        with mock.patch("sys.stderr") as stderr:
            pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
        self.assertIn("Herdr did not accept the current Copilot session ID",
                      "".join(call.args[0] for call in stderr.write.call_args_list))
        operations = [call.args[0][2] for call in self.command.call_args_list]
        self.assertEqual(operations.count("release-agent"), 1)
        self.assertEqual(operations.count("report-agent-session"), 2)

    def test_pr_capture_and_session_end_do_not_report_identity(self):
        self.refresh.return_value = self.details({42: "OPEN"})
        event = shell_event("gh pr create", "https://github.com/acme/app/pull/42")
        event["sessionId"] = "session-1"
        pr_tracker.handle_event("post-tool", event)
        pr_tracker.handle_event("session-end", {"sessionId": "session-1"})
        self.assertTrue(self.command.called)
        self.assertTrue(all(call.args[0][2] != "report-agent-session"
                            for call in self.command.call_args_list))

    def test_identity_report_failure_warns_and_preserves_pr_refresh(self):
        for error in (OSError("unavailable"), subprocess.CalledProcessError(1, "herdr"),
                      subprocess.TimeoutExpired("herdr", 2)):
            with self.subTest(error=error):
                self.command.reset_mock()
                self.status.reset_mock()

                def fail_identity(command, **kwargs):
                    if command[2] == "report-agent-session":
                        raise error
                    return self.fake_herdr(command, **kwargs)

                self.command.side_effect = fail_identity
                with mock.patch("sys.stderr") as stderr:
                    pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
                self.assertIn("could not report Copilot session identity",
                              "".join(call.args[0] for call in stderr.write.call_args_list))
                self.assertEqual(self.command.call_args.args[0].count("--clear-token"), 8)
                self.status.assert_called_once_with("session-1", timeout=12)

    def test_session_end_clears_pane_but_preserves_prs_for_resume(self):
        path = self.write_state(42)
        self.refresh.return_value = self.details({42: "OPEN"})
        pr_tracker.handle_event("session-start", {"sessionId": "session-1", "timestamp": 1000})
        reports = [call.args[0] for call in self.command.call_args_list if call.args[0][2] == "report-metadata"]
        self.assertIn("pr1=[unknown] acme/app#42", reports[0])
        saved = path.read_text()
        self.refresh.reset_mock()
        self.stacks.reset_mock()

        pr_tracker.handle_event("session-end", {"sessionId": "session-1", "timestamp": 2000})

        command = self.command.call_args.args[0]
        self.assertEqual(command.count("--clear-token"), 8)
        self.assertNotIn("--token", command)
        self.assertEqual(path.read_text(), saved)
        self.refresh.assert_not_called()
        self.stacks.assert_not_called()

        pr_tracker.handle_event("session-start", {"sessionId": "new-session"})
        self.assertEqual(self.command.call_args.args[0].count("--clear-token"), 8)
        pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
        self.assertIn("pr1=[unknown] acme/app#42 · T42", self.command.call_args.args[0])

    def test_obsolete_session_end_cannot_clear_current_session_rows(self):
        path = self.write_state(42)
        self.refresh.return_value = self.details({42: "OPEN"})
        pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
        active = pr_tracker.active_session(path)
        saved = path.read_text()
        for old_pane in (None, "w2:p1", "w1:p1"):
            with self.subTest(old_pane=old_pane):
                if old_pane:
                    with mock.patch.dict(os.environ, HERDR_PANE_ID=old_pane), \
                         pr_tracker.locked_store("old-session") as old_path:
                        pr_tracker.mark_session(old_path)
                self.command.reset_mock()
                pr_tracker.handle_event("session-end", {"sessionId": "old-session"})
                self.assertFalse(any(call.args[0][2] == "report-metadata"
                                     for call in self.command.call_args_list))
                self.assertEqual(pr_tracker.active_session(path), active)
                self.assertEqual(path.read_text(), saved)

    def test_session_end_sequence_precedes_identity_check(self):
        pr_tracker.handle_event("session-start", {"sessionId": "session-1", "timestamp": 1000})
        checked_at = []

        def pane_get(command, **kwargs):
            if command[2] == "get":
                checked_at.append(time.monotonic_ns())
            return self.fake_herdr(command, **kwargs)

        self.command.side_effect = pane_get
        with mock.patch.object(pr_tracker, "report") as report:
            pr_tracker.handle_event("session-end", {"sessionId": "session-1", "timestamp": 2000})
        report.assert_called_once()
        self.assertLess(report.call_args.kwargs["sequence"], checked_at[0])

    def test_old_or_unordered_end_cannot_clear_a_resumed_session(self):
        path = self.write_state(42)
        self.refresh.return_value = self.details({42: "OPEN"})
        pr_tracker.handle_event("session-start", {"sessionId": "session-1", "timestamp": 1000})
        pr_tracker.handle_event("session-start", {"sessionId": "session-1", "timestamp": 2000})
        active = pr_tracker.active_session(path)
        saved = path.read_text()
        self.command.reset_mock()
        for timestamp in (None, 1500, 2000, True, "3000"):
            with self.subTest(timestamp=timestamp):
                pr_tracker.handle_event("session-end", {"sessionId": "session-1", "timestamp": timestamp})
                self.assertEqual(pr_tracker.active_session(path), active)
                self.assertEqual(path.read_text(), saved)
                self.command.assert_not_called()

    def test_out_of_order_start_cannot_replace_a_resumed_activation(self):
        path = self.write_state(42)
        self.refresh.return_value = self.details({42: "OPEN"})
        pr_tracker.handle_event("session-start", {"sessionId": "session-1", "timestamp": 2000})
        active = pr_tracker.active_session(path)
        self.command.reset_mock()
        for timestamp in (1000, 2000):
            with self.subTest(timestamp=timestamp):
                pr_tracker.handle_event("session-start", {"sessionId": "session-1", "timestamp": timestamp})
                self.assertEqual(pr_tracker.active_session(path), active)
                self.command.assert_not_called()

    def test_obsolete_capture_is_saved_without_overwriting_current_rows(self):
        pr_tracker.handle_event("session-start", {"sessionId": "new-session", "timestamp": 2000})
        self.refresh.return_value = self.details({42: "OPEN"})
        event = shell_event("gh pr create", "https://github.com/acme/app/pull/42")
        event["sessionId"] = "session-1"
        with mock.patch("sys.stderr"):
            pr_tracker.handle_event("post-tool", event)
        saved = pr_tracker.load_prs(self.directory / "session-1.json")
        self.assertEqual([pr["number"] for pr in saved], [42])
        self.assertEqual(self.rows, [])

    def test_recycled_pane_cannot_receive_an_old_reconciliation(self):
        for stale_readback in (False, True):
            with self.subTest(stale_readback=stale_readback):
                path = self.write_state(42)
                self.agent["agent_session"]["value"] = "session-1"
                with pr_tracker.locked_store("session-1"):
                    pr_tracker.mark_session(path)
                original_pane = json.dumps({"result": {"pane": self.agent}})

                def replace_during_refresh(prs, deadline):
                    pr_tracker.handle_event("session-start", {
                        "sessionId": "new-session", "timestamp": 2000 + int(stale_readback)})
                    if stale_readback:
                        def stale_get(command, **kwargs):
                            if command[2] == "get":
                                return subprocess.CompletedProcess(command, 0, stdout=original_pane, stderr="")
                            return self.fake_herdr(command, **kwargs)
                        self.command.side_effect = stale_get
                    return [dict(prs[0], title="Late old-session result")]

                with mock.patch.object(pr_tracker, "reconcile", side_effect=replace_during_refresh), \
                     mock.patch("sys.stderr"):
                    pr_tracker.update_session("session-1")
                self.command.side_effect = self.fake_herdr
                self.assertEqual(self.agent["agent_session"]["value"], "new-session")
                self.assertEqual(self.rows, [])
                self.assertEqual(pr_tracker.load_prs(path)[0]["title"], "Late old-session result")

    def test_resumed_activation_discards_an_old_reconciliation(self):
        path = self.write_state(42)
        with pr_tracker.locked_store("session-1"):
            pr_tracker.mark_session(path)
        saved = path.read_text()

        def resume_during_refresh(prs, deadline):
            with pr_tracker.locked_store("session-1"):
                pr_tracker.mark_session(path)
            return [dict(prs[0], title="Late old-activation result")]

        with mock.patch.object(pr_tracker, "reconcile", side_effect=resume_during_refresh), \
             mock.patch("sys.stderr"):
            self.assertFalse(pr_tracker.update_session("session-1"))
        self.assertEqual(path.read_text(), saved)
        self.assertNotIn("Late old-activation result", "".join(self.rows))

    def test_records_and_deduplicates_without_herdr_expiry(self):
        event = shell_event("gh pr create", "https://github.com/acme/app/pull/42")
        event["sessionId"] = "session-1"
        pr_tracker.handle_event("post-tool", event)
        pr_tracker.handle_event("post-tool", event)
        path = self.directory / "session-1.json"
        data = json.loads(path.read_text())
        self.assertEqual([(pr["repo"], pr["number"]) for pr in data], [("acme/app", 42)])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertIn("pr1=[unknown] acme/app#42", self.command.call_args.args[0])

    def test_start_and_pr_capture_refresh_status_immediately(self):
        pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
        self.status.assert_called_once_with("session-1", timeout=12)
        self.status.reset_mock()
        event = shell_event("gh pr create", "https://github.com/acme/app/pull/42")
        event["sessionId"] = "session-1"
        pr_tracker.handle_event("post-tool", event)
        self.status.assert_called_once_with("session-1", timeout=12)

    def test_no_side_effects_outside_herdr(self):
        with mock.patch.dict(os.environ, {"HERDR_ENV": "0"}):
            pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
            pr_tracker.handle_event("session-end", {"sessionId": "session-1"})
        self.assertFalse(self.directory.exists())
        self.command.assert_not_called()

    def test_invalid_or_corrupted_state_is_not_overwritten(self):
        self.directory.mkdir()
        path = self.directory / "session-1.json"
        path.write_text("not JSON")
        event = shell_event("gh pr create", "https://github.com/acme/app/pull/42")
        event["sessionId"] = "session-1"
        with self.assertRaises(ValueError):
            pr_tracker.handle_event("post-tool", event)
        self.assertEqual(path.read_text(), "not JSON")
        self.command.reset_mock()
        with self.assertRaises(ValueError):
            pr_tracker.handle_event("session-start", {"sessionId": "../other"})
        self.command.assert_not_called()

    def test_refresh_updates_titles_and_reorders_existing_stack(self):
        self.directory.mkdir()
        path = self.directory / "session-1.json"
        path.write_text(json.dumps([
            {"repo": "acme/app", "number": 2, "title": "Old", "base": "main", "head": "b"},
            {"repo": "acme/app", "number": 1, "title": "Root", "base": "main", "head": "a"},
        ]))
        self.refresh.return_value = {
            ("acme/app", 2): {"title": "Updated", "base": "a", "head": "b", "state": "OPEN",
                              "created_at": "2026-01-02T00:00:00Z"},
            ("acme/app", 1): {"title": "Root", "base": "main", "head": "a", "state": "OPEN",
                              "created_at": "2026-01-01T00:00:00Z"},
        }
        pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
        self.assertEqual([pr["number"] for pr in json.loads(path.read_text())], [1, 2])
        self.assertIn("pr2=[unknown] acme/app#2 · Updated", self.command.call_args.args[0])

    def test_refresh_failure_keeps_new_pr(self):
        self.refresh.side_effect = subprocess.CalledProcessError(1, "gh")
        event = shell_event("gh pr create", "https://github.com/acme/app/pull/42")
        event["sessionId"] = "session-1"
        with mock.patch("sys.stderr") as stderr:
            pr_tracker.handle_event("post-tool", event)
        self.assertEqual(json.loads((self.directory / "session-1.json").read_text())[0]["number"], 42)
        self.assertIn("could not refresh", "".join(call.args[0] for call in stderr.write.call_args_list))

    def write_state(self, *numbers):
        self.directory.mkdir(exist_ok=True)
        path = self.directory / "session-1.json"
        path.write_text(json.dumps([
            {"repo": "acme/app", "number": n, "title": "", "base": "", "head": ""} for n in numbers
        ]))
        return path

    def details(self, states):
        return {("acme/app", n): {"title": f"T{n}", "base": "main", "head": f"h{n}", "state": state,
                                  "created_at": f"2026-01-01T00:00:{n:02}Z"}
                for n, state in states.items()}

    def test_orders_stacks_and_standalone_prs_by_oldest_open_creation_time(self):
        prs = [{"repo": "acme/app", "number": n} for n in (4, 3, 2, 1)]
        self.stacks.side_effect = lambda repo, number, deadline: [1, 2] if number in (1, 2) else []
        self.refresh.return_value = {
            ("acme/app", n): {"title": f"T{n}", "base": "main", "head": f"h{n}", "state": "OPEN",
                              "created_at": age}
            for n, age in [(1, "2026-03-01T00:00:00Z"), (2, "2026-01-01T00:00:00Z"),
                           (3, "2026-02-01T00:00:00Z"), (4, "2026-02-01T00:00:00Z")]
        }
        result = pr_tracker.reconcile(prs, time.monotonic() + 10)
        self.assertEqual([pr["number"] for pr in result], [1, 2, 3, 4])

    def test_orders_unregistered_branch_chain_as_one_group(self):
        prs = [{"repo": "acme/app", "number": n} for n in (3, 1, 2)]
        self.refresh.return_value = self.details({1: "OPEN", 2: "OPEN", 3: "OPEN"})
        self.refresh.return_value[("acme/app", 1)].update(base="main", head="root",
                                                         created_at="2026-03-01T00:00:00Z")
        self.refresh.return_value[("acme/app", 2)].update(base="root", head="tip",
                                                         created_at="2026-01-01T00:00:00Z")
        self.refresh.return_value[("acme/app", 3)]["created_at"] = "2026-02-01T00:00:00Z"
        result = pr_tracker.reconcile(prs, time.monotonic() + 10)
        self.assertEqual([pr["number"] for pr in result], [1, 2, 3])

    def test_equal_ages_are_ordered_by_repository_then_number(self):
        prs = [{"repo": repo, "number": number} for repo, number in
               [("Zeta/app", 1), ("acme/app", 2), ("Acme/app", 1)]]
        self.refresh.return_value = {
            (pr["repo"].lower(), pr["number"]): {
                "title": "", "base": "main", "head": f'h{pr["number"]}', "state": "OPEN",
                "created_at": "2026-01-01T00:00:00Z",
            } for pr in prs
        }
        result = pr_tracker.reconcile(prs, time.monotonic() + 10)
        self.assertEqual([(pr["repo"].lower(), pr["number"]) for pr in result],
                         [("acme/app", 1), ("acme/app", 2), ("zeta/app", 1)])

    def manual_command(self, *args, session="session-1"):
        output = io.StringIO()
        with mock.patch.dict(os.environ, {"COPILOT_AGENT_SESSION_ID": session}), redirect_stdout(output):
            code = pr_tracker.main(args)
        return code, json.loads(output.getvalue()) if output.getvalue() else None

    def test_manual_list_includes_overflow_without_refreshing_or_changing_prs(self):
        path = self.write_state(*range(1, 13))
        saved = path.read_text()
        (self.directory / "another-session.json").write_text(json.dumps([
            {"repo": "other/repo", "number": 99}]))

        code, result = self.manual_command("list")

        self.assertEqual(code, 0)
        self.assertEqual(result["sessionId"], "session-1")
        self.assertEqual([pr["number"] for pr in result["prs"]], list(range(1, 13)))
        self.assertEqual(path.read_text(), saved)
        self.command.assert_not_called()
        self.refresh.assert_not_called()
        self.stacks.assert_not_called()

    def test_manual_add_discovers_stack_and_deduplicates(self):
        self.stacks.return_value = [1, 2, 3]
        self.refresh.return_value = self.details({1: "OPEN", 2: "OPEN", 3: "OPEN"})

        code, result = self.manual_command("add", "https://github.com/acme/app/pull/2")

        self.assertEqual(code, 0)
        self.assertTrue(result["refreshed"])
        self.assertEqual([pr["number"] for pr in result["prs"]], [1, 2, 3])
        code, result = self.manual_command("add", "https://github.com/ACME/app/pull/2")
        self.assertEqual(code, 0)
        self.assertEqual([pr["number"] for pr in result["prs"]], [1, 2, 3])

    def test_manual_refresh_reconciles_and_reports(self):
        self.write_state(1)
        self.stacks.return_value = [1, 2, 3]
        self.refresh.return_value = self.details({1: "MERGED", 2: "OPEN", 3: "OPEN"})

        code, result = self.manual_command("refresh")

        self.assertEqual(code, 0)
        self.assertTrue(result["refreshed"])
        self.assertEqual([pr["number"] for pr in result["prs"]], [2, 3])
        self.assertIn("pr1=[unknown] acme/app#2 · T2", self.command.call_args.args[0])

    def test_manual_refresh_reports_status_failure_separately(self):
        self.write_state(1)
        self.refresh.return_value = self.details({1: "OPEN"})
        with mock.patch.object(pr_status, "poll_current", return_value=False):
            code, result = self.manual_command("refresh")
        self.assertEqual(code, 1)
        self.assertTrue(result["refreshed"])
        self.assertFalse(result["statusRefreshed"])

    def test_manual_add_saves_pr_but_reports_refresh_failure(self):
        self.write_state(1)
        self.refresh.side_effect = subprocess.CalledProcessError(1, "gh")

        with mock.patch("sys.stderr"):
            code, result = self.manual_command("add", "https://github.com/acme/app/pull/2")

        self.assertEqual(code, 1)
        self.assertFalse(result["refreshed"])
        self.assertEqual([pr["number"] for pr in result["prs"]], [1, 2])
        self.assertEqual(json.loads((self.directory / "session-1.json").read_text()), result["prs"])

    def test_manual_commands_reject_bad_inputs_without_side_effects(self):
        cases = [
            (("list",), {"session": ""}, {}),
            (("refresh",), {"session": "../other"}, {}),
            (("refresh",), {}, {"HERDR_ENV": "0"}),
            (("add", "https://github.com/acme/app/pull/2;echo"), {}, {}),
            (("add", "https://other.example/acme/app/pull/2"), {}, {}),
        ]
        for args, kwargs, env in cases:
            with self.subTest(args=args, kwargs=kwargs, env=env):
                with mock.patch.dict(os.environ, env), mock.patch("sys.stderr"):
                    code, result = self.manual_command(*args, **kwargs)
                self.assertEqual(code, 1)
                self.assertIsNone(result)
                self.assertFalse(self.directory.exists())
                self.command.assert_not_called()

    def test_merged_seed_discovers_open_stack_members_in_native_order(self):
        path = self.write_state(9, 10)
        self.stacks.side_effect = lambda repo, number, deadline: [10, 13, 11, 12] if number == 10 else []
        self.refresh.return_value = self.details({9: "OPEN", 10: "MERGED", 11: "OPEN", 12: "OPEN", 13: "OPEN"})
        pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
        self.assertEqual([pr["number"] for pr in json.loads(path.read_text())], [9, 13, 11, 12])
        self.assertNotIn("state", json.loads(path.read_text())[0])
        self.assertEqual(self.stacks.call_count, 2)
        self.assertIn("pr2=[unknown] acme/app#13 · T13", self.command.call_args.args[0])

    def test_removes_terminal_prs_and_clears_all_slots(self):
        path = self.write_state(1, 2)
        self.refresh.return_value = self.details({1: "MERGED", 2: "CLOSED"})
        pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
        self.assertEqual(json.loads(path.read_text()), [])
        self.assertEqual(self.command.call_args.args[0].count("--clear-token"), 8)

    def test_overflow_entries_move_into_view(self):
        self.write_state(*range(1, 11))
        self.refresh.return_value = self.details({n: "MERGED" if n < 3 else "OPEN" for n in range(1, 11)})
        pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
        command = self.command.call_args.args[0]
        self.assertIn("pr8=[unknown] acme/app#10 · T10", command)

    def test_reconciliation_preserves_status_only_when_branches_match(self):
        path = self.write_state(1, 2)
        prs = json.loads(path.read_text())
        for pr in prs:
            pr.update(base="main", head=f"h{pr['number']}", status="ready")
        path.write_text(json.dumps(prs))
        self.refresh.return_value = self.details({1: "OPEN", 2: "OPEN"})
        self.refresh.return_value[("acme/app", 2)]["head"] = "new"
        pr_tracker.update_session("session-1")
        result = json.loads(path.read_text())
        self.assertEqual(result[0]["status"], "ready")
        self.assertNotIn("status", result[1])
        self.assertIn("pr1=[ready] acme/app#1 · T1", self.command.call_args.args[0])

    def test_resume_discards_cached_status(self):
        path = self.write_state(1)
        prs = json.loads(path.read_text())
        prs[0]["status"] = "ready"
        path.write_text(json.dumps(prs))
        self.refresh.side_effect = subprocess.CalledProcessError(1, "gh")
        with mock.patch("sys.stderr"):
            pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
        self.assertNotIn("status", json.loads(path.read_text())[0])
        self.assertIn("pr1=[unknown] acme/app#1", self.command.call_args.args[0])

    def test_incomplete_lookups_keep_saved_list(self):
        failures = [
            {"refresh": self.details({1: "MERGED"})},
            {"refresh": self.details({1: "MERGED", 2: "OPEN"}), "stacks": subprocess.CalledProcessError(1, "gh")},
            {"refresh": self.details({1: "MERGED", 2: "UNKNOWN"})},
            {"refresh": {("acme/app", 1): dict(self.details({1: "OPEN"})[("acme/app", 1)], created_at="invalid"),
                         **self.details({2: "OPEN"})}},
        ]
        for case in failures:
            with self.subTest(case=case):
                path = self.write_state(1, 2)
                before = path.read_text()
                self.refresh.return_value = case["refresh"]
                self.stacks.side_effect = case.get("stacks")
                with mock.patch("sys.stderr"):
                    pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
                self.assertEqual(path.read_text(), before)

    def test_concurrent_change_discards_stale_reconciliation(self):
        path = self.write_state(1, 2)

        def capture_during_refresh(prs, deadline):
            path.write_text(json.dumps(json.loads(path.read_text()) + [
                {"repo": "acme/app", "number": 3, "title": "", "base": "", "head": ""}]))
            return self.details({1: "MERGED", 2: "OPEN"})

        self.refresh.side_effect = capture_during_refresh
        pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
        self.assertEqual([pr["number"] for pr in json.loads(path.read_text())], [1, 2, 3])


class RefreshTests(unittest.TestCase):
    @mock.patch.object(pr_tracker.subprocess, "run")
    def test_fetches_details_for_multiple_repositories(self, run):
        run.return_value.stdout = json.dumps({"data": {
            "p0": {"pullRequest": {"title": "First", "baseRefName": "main", "headRefName": "a", "state": "OPEN",
                                   "createdAt": "2026-01-01T00:00:00Z"}},
            "p1": {"pullRequest": {"title": "Second", "baseRefName": "a", "headRefName": "b", "state": "MERGED",
                                   "createdAt": "2026-01-02T00:00:00Z"}},
        }})
        prs = [{"repo": "acme/app", "number": 1}, {"repo": "another/repo", "number": 2}]
        details = pr_tracker.refresh_details(prs, time.monotonic() + 10)
        self.assertEqual(details[("acme/app", 1)], {"title": "First", "base": "main", "head": "a", "state": "OPEN",
                                                    "created_at": "2026-01-01T00:00:00Z"})
        self.assertEqual(details[("another/repo", 2)]["base"], "a")
        args = run.call_args.args[0]
        self.assertIn("--hostname", args)
        self.assertIn("github.com", args)

    @mock.patch.object(pr_tracker.subprocess, "run")
    def test_reads_native_stack_membership(self, run):
        stack = {"pull_requests": [{"number": 1, "state": "closed"}, {"number": 2, "state": "open"}]}
        deadline = time.monotonic() + 10
        run.return_value.stdout = json.dumps([stack])
        self.assertEqual(pr_tracker.stack_members("acme/app", 2, deadline), [1, 2])
        self.assertIn("repos/acme/app/stacks?pull_request=2", run.call_args.args[0])
        run.return_value.stdout = "[]"
        self.assertEqual(pr_tracker.stack_members("acme/app", 2, deadline), [])
        for bad in ([stack, stack], [{"pull_requests": [{"number": 3}]}], {"message": "Not Found"}):
            with self.subTest(bad=bad):
                run.return_value.stdout = json.dumps(bad)
                with self.assertRaises(ValueError):
                    pr_tracker.stack_members("acme/app", 2, deadline)

    def test_expired_deadline_stops_lookups(self):
        with self.assertRaises(TimeoutError):
            pr_tracker.stack_members("acme/app", 2, time.monotonic() - 1)


class PickerTests(unittest.TestCase):
    def test_merging_pr_uses_green_in_the_picker(self):
        lines = pr_tracker.picker_box(1, {"repo": "acme/app", "number": 7, "status": "merging"}, 60, True)
        self.assertTrue(all(line.startswith("\033[38;2;133;153;0m") for line in lines))
        self.assertIn("Status: merging", lines[-2])

    def test_box_separates_fields_and_colors_by_status(self):
        pr = {"repo": "acme/app", "number": 7, "title": "Fix issue", "status": "checks"}
        lines = pr_tracker.picker_box(1, pr, 60, True)
        self.assertIn("Title: Fix issue", lines[1])
        self.assertIn("Repo: acme/app#7", lines[2])
        self.assertIn("Status: checks", lines[3])
        self.assertTrue(all(line.startswith("\033[38;2;181;137;0m") for line in lines))
        plain = pr_tracker.picker_box(1, pr, 60, False)
        self.assertNotIn("\033", "".join(plain))
        self.assertEqual(len({len(line) for line in plain}), 1)

    def test_box_wraps_long_fields_and_aligns_wide_characters(self):
        pr = {"repo": f"acme/{'long' * 20}", "number": 7, "title": "Fix 界", "status": "ready"}
        lines = pr_tracker.picker_box(1, pr, 40, False)
        widths = [sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1
                      for c in line) for line in lines]
        self.assertEqual(len(set(widths)), 1)
        self.assertGreater(len(lines), 5)

    def test_selects_an_overflow_pr_from_the_active_pane(self):
        agent = {"agent": "copilot", "terminal_title_stripped": "Example session - GitHub Copilot",
                 "agent_session": {"agent": "copilot", "source": "herdr:copilot",
                                   "kind": "id", "value": "session-1"}}
        with tempfile.TemporaryDirectory() as temporary, \
             mock.patch.dict(os.environ, {"XDG_STATE_HOME": temporary, "HERDR_ACTIVE_PANE_ID": "w1:p1",
                                         "HERDR_SOCKET_PATH": "/tmp/herdr.sock"}), \
             mock.patch.object(pr_status, "herdr", return_value={"result": {"pane": agent}}), \
             mock.patch("builtins.input", return_value="9"), \
             mock.patch.object(pr_tracker.subprocess, "run") as run, redirect_stdout(io.StringIO()):
            with pr_tracker.locked_store("session-1") as path:
                path.with_suffix(".active").write_text(json.dumps({"pane": "w1:p1", "socket": "/tmp/herdr.sock"}))
                pr_tracker.save_prs(path, [{"repo": "acme/app", "number": n, "title": f"PR {n}"}
                                           for n in range(1, 10)])
            self.assertEqual(pr_tracker.pick(), 0)
            self.assertEqual(run.call_args.args[0][-1], "https://github.com/acme/app/pull/9")

    def test_pane_replacement_cannot_open_an_old_session_pr(self):
        agent = {"agent": "copilot", "terminal_title_stripped": "Example session - GitHub Copilot",
                 "agent_session": {"agent": "copilot", "source": "herdr:copilot",
                                   "kind": "id", "value": "session-1"}}
        replaced = dict(agent, agent_session=dict(agent["agent_session"], value="session-2"))
        with tempfile.TemporaryDirectory() as temporary, \
             mock.patch.dict(os.environ, {"XDG_STATE_HOME": temporary, "HERDR_ACTIVE_PANE_ID": "w1:p1",
                                         "HERDR_SOCKET_PATH": "/tmp/herdr.sock"}), \
             mock.patch.object(pr_status, "herdr", side_effect=[{"result": {"pane": agent}},
                                                                {"result": {"pane": replaced}}]), \
             mock.patch("builtins.input", return_value="1"), \
             mock.patch.object(pr_tracker.subprocess, "run") as run, redirect_stdout(io.StringIO()):
            with pr_tracker.locked_store("session-1") as path:
                path.with_suffix(".active").write_text(json.dumps({"pane": "w1:p1", "socket": "/tmp/herdr.sock"}))
                pr_tracker.save_prs(path, [{"repo": "acme/app", "number": 1}])
            with self.assertRaises(ValueError):
                pr_tracker.pick()
            run.assert_not_called()

    def test_picker_command_shows_and_opens_selected_pr(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            agent = {"agent": "copilot", "terminal_title_stripped": "Example session - GitHub Copilot",
                     "agent_session": {"agent": "copilot", "source": "herdr:copilot",
                                       "kind": "id", "value": "session-1"}}
            herdr = root / "herdr"
            herdr.write_text("#!/bin/sh\nprintf '%s\\n' \"$FAKE_PANE\"\n")
            opener = root / ("open" if sys.platform == "darwin" else "xdg-open")
            opener.write_text('#!/bin/sh\nprintf "%s\\n" "$1" > "$FAKE_OPEN_LOG"\n')
            herdr.chmod(0o700)
            opener.chmod(0o700)
            state = root / "herdr-copilot-prs"
            state.mkdir()
            (state / "session-1.active").write_text(json.dumps({"pane": "w1:p1", "socket": "/tmp/herdr.sock"}))
            (state / "session-1.json").write_text(json.dumps(
                [{"repo": "acme/app", "number": n, "title": f"PR {n}"} for n in range(1, 10)]))
            env = dict(os.environ, XDG_STATE_HOME=temporary, HERDR_ACTIVE_PANE_ID="w1:p1",
                       HERDR_SOCKET_PATH="/tmp/herdr.sock", HERDR_BIN_PATH=str(herdr),
                       FAKE_PANE=json.dumps({"result": {"pane": agent}}), FAKE_OPEN_LOG=str(root / "opened"),
                       PATH=f"{root}{os.pathsep}{os.environ['PATH']}", COLUMNS="80", LINES="24")
            result = subprocess.run([sys.executable, pr_tracker.__file__, "pick"], env=env, input="n\nn\n9\n",
                                    text=True, capture_output=True, check=True)
            self.assertIn("Select pull request for Example session", result.stdout)
            self.assertIn("Page 3/3", result.stdout)
            self.assertIn("Repo: acme/app#9", result.stdout)
            self.assertEqual((root / "opened").read_text().strip(), "https://github.com/acme/app/pull/9")


class ConcurrentHooksTests(unittest.TestCase):
    def test_concurrent_events_preserve_all_prs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("herdr", "gh"):
                tool = root / name
                tool.write_text("#!/bin/sh\nexit 0\n" if name == "herdr" else "#!/bin/sh\nexit 1\n")
                tool.chmod(0o700)
            env = dict(os.environ, XDG_STATE_HOME=str(root), HERDR_ENV="1", HERDR_PANE_ID="test:pane",
                       HERDR_BIN_PATH=str(root / "herdr"), PATH=f"{root}{os.pathsep}{os.environ['PATH']}")
            script = Path(pr_tracker.__file__)
            processes = []
            for number in range(1, 13):
                event = shell_event("gh pr create", f"https://github.com/acme/app/pull/{number}")
                event["sessionId"] = "concurrent"
                process = subprocess.Popen([sys.executable, str(script), "post-tool"], env=env,
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           text=True)
                process.stdin.write(json.dumps(event))
                process.stdin.close()
                processes.append(process)
            for process in processes:
                self.assertEqual(process.wait(timeout=20), 0)
                process.stdout.close()
                process.stderr.close()
            data = json.loads((root / "herdr-copilot-prs" / "concurrent.json").read_text())
            self.assertEqual({pr["number"] for pr in data}, set(range(1, 13)))


if __name__ == "__main__":
    unittest.main()
