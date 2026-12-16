import io
import json
import os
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
import pr_worker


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

    def test_detects_pr_create_with_global_repo_flag(self):
        event = shell_event("gh --repo acme/app pr create", "https://github.com/acme/app/pull/42")
        self.assertEqual(pr_tracker.created_prs(event), [("acme/app", 42)])

    def test_detects_pr_create_with_attached_global_repo_flag(self):
        for flag in ("-R=acme/app", "-Racme/app"):
            with self.subTest(flag=flag):
                event = shell_event(f"gh {flag} pr create", "https://github.com/acme/app/pull/42")
                self.assertEqual(pr_tracker.created_prs(event), [("acme/app", 42)])

    def test_ignores_command_separators_inside_quoted_arguments(self):
        command = "printf '%s\\n' ';' gh pr create; cat saved-pr-url.txt"
        event = shell_event(command, "https://github.com/acme/app/pull/42")
        self.assertEqual(pr_tracker.created_prs(event), [])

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
    def test_hook_does_not_repair_herdr_identity_or_run_network_work(self):
        with mock.patch.object(pr_tracker, "worker_request", return_value={"accepted": True}) as request, \
             mock.patch.object(pr_tracker, "reconcile") as reconcile, \
             mock.patch.object(pr_status, "fetch_statuses") as statuses:
            pr_tracker.handle_event("session-start", {"sessionId": "session-1", "timestamp": 100})
        reconcile.assert_not_called()
        statuses.assert_not_called()
        self.command.assert_not_called()
        self.assertEqual(request.call_args.args[0]["action"], "hook-event")
        self.assertFalse((self.directory / "worker" / "events").exists())

    def test_unordered_start_cannot_claim_a_pane(self):
        with self.assertRaises(ValueError):
            pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
        self.assertFalse(self.directory.exists())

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
            "COPILOT_HOME": self.temporary.name,
            "HERDR_ENV": "1",
            "HERDR_PANE_ID": "w1:p1",
            "HERDR_SOCKET_PATH": "/tmp/herdr.sock",
            "HERDR_BIN_PATH": "fake-herdr",
            "HC_TERMINAL_ID": "",
            "HC_TERMINAL_SOCKET": "",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        (Path(self.temporary.name) / "session-state" / "session-1").mkdir(parents=True)
        self.run_patch = mock.patch.object(pr_tracker.subprocess, "run")
        self.command = self.run_patch.start()
        self.addCleanup(self.run_patch.stop)
        self.refresh_patch = mock.patch.object(pr_tracker, "refresh_details", return_value={})
        self.refresh = self.refresh_patch.start()
        self.addCleanup(self.refresh_patch.stop)
        self.stacks_patch = mock.patch.object(pr_tracker, "stack_members", return_value=[])
        self.stacks = self.stacks_patch.start()
        self.addCleanup(self.stacks_patch.stop)
        self.directory = Path(self.temporary.name) / "herdr-copilot-prs"

    def test_no_side_effects_outside_herdr(self):
        with mock.patch.dict(os.environ, {"HERDR_ENV": "0"}):
            pr_tracker.handle_event("session-start", {"sessionId": "session-1"})
            pr_tracker.handle_event("session-end", {"sessionId": "session-1"})
        self.assertFalse(self.directory.exists())
        self.command.assert_not_called()


    def write_state(self, *numbers):
        self.directory.mkdir(exist_ok=True)
        files = Path(self.temporary.name) / "session-state" / "session-1" / "files"
        files.mkdir(exist_ok=True)
        path = files / "copilot-pr-tracker.json"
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
        result, errors = pr_tracker.reconcile(prs, time.monotonic() + 10)
        self.assertEqual(errors, [])
        self.assertEqual([pr["number"] for pr in result], [1, 2, 3, 4])

    def test_orders_unregistered_branch_chain_as_one_group(self):
        prs = [{"repo": "acme/app", "number": n} for n in (3, 1, 2)]
        self.refresh.return_value = self.details({1: "OPEN", 2: "OPEN", 3: "OPEN"})
        self.refresh.return_value[("acme/app", 1)].update(base="main", head="root",
                                                         created_at="2026-03-01T00:00:00Z")
        self.refresh.return_value[("acme/app", 2)].update(base="root", head="tip",
                                                         created_at="2026-01-01T00:00:00Z")
        self.refresh.return_value[("acme/app", 3)]["created_at"] = "2026-02-01T00:00:00Z"
        result, _ = pr_tracker.reconcile(prs, time.monotonic() + 10)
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
        result, _ = pr_tracker.reconcile(prs, time.monotonic() + 10)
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

    def test_manual_add_reports_failure_when_the_worker_is_offline(self):
        with mock.patch("sys.stderr"):
            code, result = self.manual_command("add", "https://github.com/acme/app/pull/42")
        self.assertEqual(code, 1)
        self.assertIsNone(result)
        path = Path(self.temporary.name) / "session-state/session-1/files/copilot-pr-tracker.json"
        self.assertFalse(path.exists())


    def test_manual_add_preserves_refresh_error_after_capture(self):
        with mock.patch.object(pr_tracker, "worker_request", side_effect=[
                {"accepted": True}, ValueError("refresh timed out")]) as worker_request, \
             mock.patch("sys.stderr") as stderr:
            code, result = self.manual_command("add", "https://github.com/acme/app/pull/42")
        self.assertEqual((code, result), (1, None))
        self.assertEqual([call.args[0]["action"] for call in worker_request.call_args_list],
                         ["hook-event", "refresh"])
        self.assertIn("ValueError: refresh timed out", "".join(call.args[0] for call in stderr.write.call_args_list))

    def test_manual_remove_sends_exact_pr_reference_to_worker(self):
        response = {"sessionId": "session-1", "removed": True, "published": True, "prs": []}
        with mock.patch.object(pr_tracker, "worker_request", return_value=response) as worker_request:
            code, result = self.manual_command("remove", "https://github.com/acme/app/pull/42")
        self.assertEqual((code, result), (0, response))
        self.assertEqual(worker_request.call_args.args[0], {
            "action": "remove", "host": "herder-tui", "socket": "/tmp/herdr.sock", "pane": "w1:p1",
            "session": "session-1", "ref": ("acme/app", 42),
        })
        self.assertNotIn("refresh", [call.args[0]["action"] for call in worker_request.call_args_list])

    def test_manual_commands_reject_bad_inputs_without_side_effects(self):
        cases = [
            (("list",), {"session": ""}, {}),
            (("refresh",), {"session": "../other"}, {}),
            (("refresh",), {}, {"HERDR_ENV": "0"}),
            (("add", "https://github.com/acme/app/pull/2;echo"), {}, {}),
            (("add", "https://other.example/acme/app/pull/2"), {}, {}),
            (("remove", "https://github.com/acme/app/pull/2;echo"), {}, {}),
            (("remove", "https://other.example/acme/app/pull/2"), {}, {}),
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
        result, _ = pr_tracker.reconcile(pr_tracker.load_prs(path), time.monotonic() + 10)
        self.assertEqual([pr["number"] for pr in result], [9, 13, 11, 12])
        self.assertNotIn("state", result[0])
        self.assertEqual(self.stacks.call_count, 2)
        pr_tracker.report(result)
        self.assertIn("pr2=[unknown] acme/app#13 · T13", self.command.call_args.args[0])

    def test_removes_terminal_prs_and_clears_all_slots(self):
        path = self.write_state(1, 2)
        self.refresh.return_value = self.details({1: "MERGED", 2: "CLOSED"})
        result, _ = pr_tracker.reconcile(pr_tracker.load_prs(path), time.monotonic() + 10)
        self.assertEqual(result, [])
        pr_tracker.report(result)
        self.assertEqual(self.command.call_args.args[0].count("--clear-token"), 8)

    def test_overflow_entries_move_into_view(self):
        path = self.write_state(*range(1, 11))
        self.refresh.return_value = self.details({n: "MERGED" if n < 3 else "OPEN" for n in range(1, 11)})
        result, _ = pr_tracker.reconcile(pr_tracker.load_prs(path), time.monotonic() + 10)
        pr_tracker.report(result)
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
        result, _ = pr_tracker.reconcile(prs, time.monotonic() + 10)
        self.assertEqual(result[0]["status"], "ready")
        self.assertNotIn("status", result[1])
        pr_tracker.report(result)
        self.assertIn("pr1=[ready] acme/app#1 · T1", self.command.call_args.args[0])


    def test_unverified_details_keep_saved_entries_but_do_not_add_unverified_stack_members(self):
        path = self.write_state(1, 2, 3)
        self.stacks.side_effect = lambda repo, number, deadline: [1, 4] if number == 1 else []
        self.refresh.return_value = self.details({1: "MERGED", 2: "OPEN", 3: "UNKNOWN"})
        self.refresh.return_value[("acme/app", 2)]["created_at"] = "invalid"
        result, errors = pr_tracker.reconcile(pr_tracker.load_prs(path), time.monotonic() + 10)
        self.assertEqual([(pr["number"], pr["status"]) for pr in result], [(2, "unknown"), (3, "unknown")])
        self.assertEqual(len(errors), 3)


class RefreshTests(unittest.TestCase):
    @mock.patch.object(pr_tracker.subprocess, "run")
    def test_reads_partial_graphql_data_when_gh_exits_nonzero(self, run):
        run.side_effect = subprocess.CalledProcessError(1, ["gh"], output=json.dumps({
            "data": {"p0": None, "p1": {"pullRequest": {"state": "CLOSED"}}},
            "errors": [{"message": "Repository not accessible", "path": ["p0"]}],
        }))
        prs = [{"repo": "acme/private", "number": 1}, {"repo": "acme/app", "number": 2}]
        details = pr_tracker.refresh_details(prs, time.monotonic() + 10)
        self.assertNotIn(("acme/private", 1), details)
        self.assertEqual(details[("acme/app", 2)]["state"], "CLOSED")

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

    def test_unverified_checks_use_yellow_in_the_picker(self):
        lines = pr_tracker.picker_box(1, {"repo": "acme/app", "number": 7, "status": "checks-unknown"}, 60, True)
        self.assertTrue(all(line.startswith("\033[38;2;181;137;0m") for line in lines))
        self.assertIn("Status: checks-unknown", lines[-2])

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
             mock.patch.dict(os.environ, {"XDG_STATE_HOME": temporary, "COPILOT_HOME": temporary,
                                         "HERDR_ACTIVE_PANE_ID": "w1:p1",
                                         "HERDR_SOCKET_PATH": "/tmp/herdr.sock"}), \
             mock.patch.object(pr_status, "herdr", return_value={"result": {"pane": agent}}), \
             mock.patch.object(pr_tracker, "worker_request", return_value={"session": "session-1",
                                                                           "generation": "one"}), \
             mock.patch("builtins.input", return_value="9"), \
             mock.patch.object(pr_tracker.subprocess, "run") as run, redirect_stdout(io.StringIO()):
            (Path(temporary) / "session-state/session-1").mkdir(parents=True)
            with pr_tracker.locked_store("session-1") as path:
                pr_tracker.save_prs(path, [{"repo": "acme/app", "number": n, "title": f"PR {n}"}
                                           for n in range(1, 10)])
            self.assertEqual(pr_tracker.pick(), 0)
            self.assertEqual(run.call_args.args[0][-1], "https://github.com/acme/app/pull/9")

    def test_pane_replacement_cannot_open_an_old_session_pr(self):
        agent = {"agent": "copilot", "terminal_title_stripped": "Example session - GitHub Copilot",
                 "agent_session": {"agent": "copilot", "source": "herdr:copilot",
                                   "kind": "id", "value": "session-1"}}
        with tempfile.TemporaryDirectory() as temporary, \
             mock.patch.dict(os.environ, {"XDG_STATE_HOME": temporary, "COPILOT_HOME": temporary,
                                         "HERDR_ACTIVE_PANE_ID": "w1:p1",
                                         "HERDR_SOCKET_PATH": "/tmp/herdr.sock"}), \
             mock.patch.object(pr_status, "herdr", return_value={"result": {"pane": agent}}), \
             mock.patch.object(pr_tracker, "worker_request", side_effect=[
                 {"session": "session-1", "generation": "one"}, {"session": "session-2", "generation": "two"}]), \
             mock.patch("builtins.input", return_value="1"), \
             mock.patch.object(pr_tracker.subprocess, "run") as run, redirect_stdout(io.StringIO()):
            (Path(temporary) / "session-state/session-1").mkdir(parents=True)
            with pr_tracker.locked_store("session-1") as path:
                pr_tracker.save_prs(path, [{"repo": "acme/app", "number": 1}])
            with self.assertRaises(ValueError):
                pr_tracker.pick()
            run.assert_not_called()


class ConcurrentHooksTests(unittest.TestCase):
    def test_concurrent_hooks_preserve_all_prs_through_worker_socket(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            scripts = Path(pr_tracker.__file__).parent
            env = dict(os.environ, XDG_STATE_HOME=str(root), COPILOT_HOME=str(root),
                       HERDR_ENV="1", HERDR_PANE_ID="test:pane", HERDR_SOCKET_PATH="/tmp/herdr.sock")
            (root / "session-state/concurrent").mkdir(parents=True)
            worker = subprocess.Popen([sys.executable, str(scripts / "pr_worker.py")], env=env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(lambda: worker.poll() is None and (worker.terminate(), worker.wait(timeout=10)))
            socket_path = root / "herdr-copilot-prs" / "worker" / "worker.sock"
            for _ in range(100):
                if worker.poll() is not None:
                    self.fail(f"worker exited: {worker.returncode}")
                if socket_path.exists():
                    break
                time.sleep(0.05)
            self.assertTrue(socket_path.exists(), "worker did not start")
            script = scripts / "pr_tracker.py"
            processes = []
            for number in range(1, 13):
                event = shell_event("gh pr create", f"https://github.com/acme/app/pull/{number}")
                event["sessionId"] = "concurrent"
                process = subprocess.Popen(
                    [sys.executable, str(script), "post-tool"], env=env, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                process.stdin.write(json.dumps(event))
                process.stdin.close()
                processes.append(process)
            for process in processes:
                _stdout, stderr = process.communicate(timeout=20)
                self.assertEqual(process.returncode, 0, stderr)
            data = json.loads((root / "session-state/concurrent/files/copilot-pr-tracker.json").read_text())
            self.assertEqual({pr["number"] for pr in data}, set(range(1, 13)))


if __name__ == "__main__":
    unittest.main()
