import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pr_status


def detail(**changes):
    result = {"isDraft": False, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
              "reviewDecision": None, "headRefOid": "abc"}
    result.update(changes)
    return result


def check(state, required=True):
    return {"__typename": "StatusContext", "state": state, "isRequired": required}


class ClassificationTests(unittest.TestCase):
    def test_merge_queue_membership_takes_precedence_over_mergeability_and_checks(self):
        queued = detail(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN", reviewDecision="APPROVED",
                        mergeQueueEntry={"state": "MERGEABLE"})
        self.assertEqual(pr_status.classify(queued, []), "merging")
        self.assertEqual(pr_status.classify(queued, [check("PENDING")]), "merging")
        self.assertEqual(pr_status.classify(dict(queued, isDraft=True), []), "draft")
        self.assertEqual(pr_status.classify(dict(queued, mergeQueueEntry=None), []), "unknown")
        for state in ("QUEUED", "AWAITING_CHECKS", "LOCKED"):
            self.assertEqual(pr_status.classify(dict(queued, mergeQueueEntry={"state": state}), []), "merging")
        self.assertEqual(pr_status.classify(dict(queued, mergeQueueEntry={"state": "UNMERGEABLE"}), []), "blocked")

    def test_priority_and_required_checks(self):
        cases = [
            (detail(isDraft=True, mergeable="CONFLICTING"), [check("FAILURE")], "draft"),
            (detail(mergeable="CONFLICTING"), [], "blocked"),
            (detail(), [check("FAILURE"), check("PENDING")], "blocked"),
            (detail(reviewDecision="REVIEW_REQUIRED"), [check("PENDING")], "checks"),
            (detail(reviewDecision="CHANGES_REQUESTED"), [], "review"),
            (detail(), [check("FAILURE", required=False)], "ready"),
            (detail(mergeStateStatus="UNSTABLE"), [check("FAILURE", required=False)], "ready"),
            (detail(mergeable="UNKNOWN"), [], "unknown"),
            (detail(mergeStateStatus="BLOCKED"), [], "blocked"),
            (detail(mergeStateStatus="BLOCKED"), [check("PENDING")], "checks"),
            (detail(mergeStateStatus="BLOCKED", reviewDecision="REVIEW_REQUIRED"), [], "review"),
            (detail(mergeStateStatus="BEHIND"), [], "blocked"),
            (detail(mergeStateStatus="BEHIND"), [check("PENDING")], "blocked"),
            (detail(isDraft=True, mergeStateStatus="BEHIND"), [], "draft"),
        ]
        for pr, checks, expected in cases:
            with self.subTest(pr=pr, checks=checks):
                self.assertEqual(pr_status.classify(pr, checks), expected)

    def test_required_check_run_results(self):
        run = {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "FAILURE", "isRequired": True}
        self.assertEqual(pr_status.classify(detail(), [run]), "blocked")
        run.update(status="IN_PROGRESS", conclusion=None)
        self.assertEqual(pr_status.classify(detail(), [run]), "checks")
        run.update(status="COMPLETED", conclusion="SKIPPED")
        self.assertEqual(pr_status.classify(detail(), [run]), "ready")
        run.update(conclusion="STALE")
        self.assertEqual(pr_status.classify(detail(), [run]), "blocked")
        run.update(isRequired=False)
        self.assertEqual(pr_status.classify(detail(), [run]), "ready")


class StatusLookupTests(unittest.TestCase):
    def test_queries_and_classifies_merge_queue_membership(self):
        pr = {**detail(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN",
                        mergeQueueEntry={"state": "MERGEABLE"}),
              "state": "OPEN", "commits": {"nodes": [{"commit": {"statusCheckRollup": None}}]}}
        with mock.patch.object(pr_status.pr_tracker, "gh_api",
                               return_value={"data": {"p0": {"pullRequest": pr}}}) as api:
            result = pr_status.fetch_statuses([{"repo": "acme/app", "number": 1}], time.monotonic() + 10)
        self.assertEqual(result, {("acme/app", 1): "merging"})
        self.assertIn("mergeQueueEntry { state }", api.call_args.args[0][-1])

    def test_retries_a_transient_github_failure_once(self):
        pr = {**detail(), "state": "OPEN", "commits": {"nodes": [{"commit": {"statusCheckRollup": {
            "contexts": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}]}}
        response = {"data": {"p0": {"pullRequest": pr}}}
        error = subprocess.CalledProcessError(1, "gh", stderr="temporary GitHub failure")
        stderr = io.StringIO()
        with mock.patch.object(pr_status.pr_tracker, "gh_api", side_effect=[error, response]) as api, \
             redirect_stderr(stderr):
            result = pr_status.fetch_statuses([{"repo": "acme/app", "number": 1}], time.monotonic() + 10)
        self.assertEqual(result, {("acme/app", 1): "ready"})
        self.assertEqual(api.call_count, 2)
        self.assertIn("temporary GitHub failure", stderr.getvalue())

    def test_reports_the_github_error_after_retry_fails(self):
        error = subprocess.CalledProcessError(1, "gh", stderr="persistent GitHub failure")
        stderr = io.StringIO()
        with mock.patch.object(pr_status.pr_tracker, "gh_api", side_effect=[error, error]) as api, \
             redirect_stderr(stderr):
            with self.assertRaises(subprocess.CalledProcessError):
                pr_status.gh_api(["graphql"], time.monotonic() + 10)
        self.assertEqual(api.call_count, 2)
        self.assertIn("persistent GitHub failure", stderr.getvalue())

    def test_paginates_before_classifying_required_checks(self):
        pr = {**detail(), "state": "OPEN", "commits": {"nodes": [{"commit": {"statusCheckRollup": {
            "contexts": {"nodes": [check("SUCCESS")],
                         "pageInfo": {"hasNextPage": True, "endCursor": "next"}}}}}]}}
        second = json.loads(json.dumps(pr))
        contexts = second["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]
        contexts.update(nodes=[check("FAILURE")], pageInfo={"hasNextPage": False, "endCursor": None})
        with mock.patch.object(pr_status.pr_tracker, "gh_api", side_effect=[
            {"data": {"p0": {"pullRequest": pr}}}, {"data": {"p0": {"pullRequest": second}}}
        ]) as api:
            result = pr_status.fetch_statuses([{"repo": "acme/app", "number": 1}], time.monotonic() + 10)
        self.assertEqual(result, {("acme/app", 1): "blocked"})
        self.assertIn('after:"next"', api.call_args.args[0][-1])

    def test_missing_pr_or_incomplete_page_is_an_error(self):
        pr = {**detail(), "state": "OPEN", "commits": {"nodes": [{"commit": {"statusCheckRollup": {
            "contexts": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": None}}}}}]}}
        for response in ({"data": {"p0": None}}, {"data": {"p0": {"pullRequest": pr}}}):
            with self.subTest(response=response), mock.patch.object(pr_status.pr_tracker, "gh_api", return_value=response):
                with self.assertRaises(ValueError):
                    pr_status.fetch_statuses([{"repo": "acme/app", "number": 1}], time.monotonic() + 10)

    def test_head_change_between_pages_is_not_classified(self):
        pr = {**detail(), "state": "OPEN", "commits": {"nodes": [{"commit": {"statusCheckRollup": {
            "contexts": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "next"}}}}}]}}
        changed = dict(pr, headRefOid="different")
        with mock.patch.object(pr_status.pr_tracker, "gh_api", side_effect=[
            {"data": {"p0": {"pullRequest": pr}}}, {"data": {"p0": {"pullRequest": changed}}}
        ]):
            with self.assertRaises(ValueError):
                pr_status.fetch_statuses([{"repo": "acme/app", "number": 1}], time.monotonic() + 10)


class PollTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        environment = mock.patch.dict(os.environ, {"XDG_STATE_HOME": temporary.name, "HERDR_PANE_ID": "w1:p1",
                                                    "HERDR_SOCKET_PATH": "/tmp/herdr.sock"})
        environment.start()
        self.addCleanup(environment.stop)
        self.server = {"name": "default", "socket_path": "/tmp/herdr.sock"}
        self.agent = {"pane_id": "w1:p1", "terminal_id": "term1", "agent": "copilot",
                      "agent_session": {"agent": "copilot", "source": "herdr:copilot",
                                        "kind": "id", "value": "session-1"}}
        self.pr = {"repo": "acme/app", "number": 1, "title": "PR", "base": "main", "head": "branch"}
        with pr_status.pr_tracker.locked_store("session-1") as path:
            self.path = path
            pr_status.pr_tracker.mark_session(path)
            pr_status.pr_tracker.save_prs(path, [self.pr])
        self.pane = mock.patch.object(pr_status, "herdr", return_value={"result": {"pane": self.agent}})
        self.pane.start()
        self.addCleanup(self.pane.stop)
        self.report_patch = mock.patch.object(pr_status.pr_tracker, "report")
        self.report = self.report_patch.start()
        self.addCleanup(self.report_patch.stop)

    def test_current_session_mismatch_explains_failure_without_polling(self):
        for detected in ("old-session", None):
            agent = dict(self.agent, agent_session=dict(self.agent["agent_session"], value=detected))
            stderr = io.StringIO()
            with self.subTest(detected=detected), mock.patch.object(pr_status, "herdr", side_effect=[
                {"sessions": [dict(self.server, running=True)]}, {"result": {"pane": agent}}
            ]), mock.patch.object(pr_status, "poll_agent") as poll, redirect_stderr(stderr):
                self.assertFalse(pr_status.poll_current("session-1"))
                poll.assert_not_called()
                message = stderr.getvalue()
                self.assertIn("session mismatch", message)
                self.assertIn("w1:p1", message)
                self.assertIn("session-1", message)
                self.assertIn(detected or "no Copilot session", message)
                self.assertIn("Restart or resume Copilot", message)
            self.report.assert_not_called()
            self.assertEqual(json.loads(self.path.read_text()), [self.pr])

    def test_saves_and_reports_status_for_the_matching_session(self):
        for status in ("ready", "merging"):
            with self.subTest(status=status), mock.patch.object(
                    pr_status, "fetch_statuses", return_value={("acme/app", 1): status}):
                pr_status.poll_agent(self.server, self.agent)
                self.assertEqual(pr_status.pr_tracker.load_prs(self.path)[0]["status"], status)
                args, kwargs = self.report.call_args
                self.assertEqual(args[0][0]["status"], status)
                self.assertEqual(kwargs["socket"], self.server["socket_path"])
                self.assertGreater(kwargs["sequence"], 0)

    def test_ended_or_replaced_session_cannot_be_updated(self):
        def ended(*args):
            with pr_status.pr_tracker.locked_store("session-1") as path:
                path.with_suffix(".active").unlink()
            return {("acme/app", 1): "ready"}

        with mock.patch.object(pr_status, "fetch_statuses", side_effect=ended):
            pr_status.poll_agent(self.server, self.agent)
        self.report.assert_not_called()
        self.assertEqual(json.loads(self.path.read_text()), [self.pr])

    def test_changed_pane_or_concurrent_pr_update_is_not_overwritten(self):
        replacement = dict(self.agent, terminal_id="term2")
        with mock.patch.object(pr_status, "herdr", return_value={"result": {"pane": replacement}}), \
             mock.patch.object(pr_status, "fetch_statuses", return_value={("acme/app", 1): "ready"}):
            pr_status.poll_agent(self.server, self.agent)
        self.report.assert_not_called()
        self.assertEqual(json.loads(self.path.read_text()), [self.pr])

        def changed(*args):
            with pr_status.pr_tracker.locked_store("session-1") as path:
                pr_status.pr_tracker.save_prs(path, [self.pr, dict(self.pr, number=2)])
            return {("acme/app", 1): "ready"}

        with mock.patch.object(pr_status, "fetch_statuses", side_effect=changed):
            pr_status.poll_agent(self.server, self.agent)
        self.report.assert_not_called()
        self.assertEqual(len(json.loads(self.path.read_text())), 2)

    def test_poller_sequence_precedes_a_pane_replacement(self):
        newer_sequence = []

        def pane_get(*args, **kwargs):
            newer_sequence.append(time.monotonic_ns())
            return {"result": {"pane": self.agent}}

        with mock.patch.object(pr_status, "herdr", side_effect=pane_get), \
             mock.patch.object(pr_status, "fetch_statuses", return_value={("acme/app", 1): "ready"}):
            pr_status.poll_agent(self.server, self.agent)
        self.assertLess(self.report.call_args.kwargs["sequence"], newer_sequence[0])

    def test_failure_does_not_show_old_status_as_ready(self):
        pr_status.pr_tracker.save_prs(self.path, [dict(self.pr, status="ready")])
        error = subprocess.CalledProcessError(1, "gh", stderr="GitHub says unavailable")
        stderr = io.StringIO()
        with mock.patch.object(pr_status, "fetch_statuses", side_effect=error), redirect_stderr(stderr):
            pr_status.poll_agent(self.server, self.agent)
        self.assertEqual(json.loads(self.path.read_text())[0]["status"], "unknown")
        self.assertEqual(self.report.call_args.args[0][0]["status"], "unknown")
        self.assertIn("GitHub says unavailable", stderr.getvalue())

    def test_closed_pr_reconciles_then_colours_promoted_pr(self):
        promoted = dict(self.pr, number=2)
        with mock.patch.object(pr_status, "fetch_statuses", side_effect=[
            {("acme/app", 1): "closed"}, {("acme/app", 2): "checks"}
        ]), mock.patch.object(pr_status.pr_tracker, "reconcile", return_value=[promoted]):
            pr_status.poll_agent(self.server, self.agent)
        self.assertEqual(json.loads(self.path.read_text()), [dict(promoted, status="checks")])

    def test_updater_exits_nonzero_when_a_status_poll_fails(self):
        with mock.patch.object(pr_status, "herdr", side_effect=[
            {"sessions": [dict(self.server, running=True)]}, {"result": {"agents": [self.agent]}}
        ]), mock.patch.object(pr_status, "poll_agent", return_value=False):
            self.assertEqual(pr_status.main(), 1)

class IntegrationTests(unittest.TestCase):
    def test_resume_repairs_stale_identity_then_polls_refreshes_and_ends(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            agent = {"pane_id": "w1:p1", "terminal_id": "term1", "agent": "copilot",
                     "agent_session": {"agent": "copilot", "source": "herdr:copilot",
                                       "kind": "id", "value": "stale-session"}}
            identity = root / "agent.json"
            identity.write_text(json.dumps(agent))
            herdr = root / "herdr"
            herdr.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
identity = Path(os.environ['FAKE_AGENT'])
agent = json.loads(identity.read_text())
if args[:3] == ['session', 'list', '--json']:
    result = {'sessions': [{'name': 'default', 'running': True, 'socket_path': '/tmp/fake.sock'}]}
elif 'report-agent-session' in args:
    session = args[args.index('--agent-session-id') + 1]
    if agent['agent_session'] is None or agent['agent_session']['value'] == session:
        agent['agent_session'] = {'agent': 'copilot', 'source': 'herdr:copilot',
                                  'kind': 'id', 'value': session}
        identity.write_text(json.dumps(agent))
    result = {'result': {}}
elif 'release-agent' in args:
    agent['agent_session'] = None
    identity.write_text(json.dumps(agent))
    result = {'result': {}}
elif 'report-metadata' in args:
    with open(os.environ['FAKE_LOG'], 'a') as log:
        log.write(json.dumps(args) + '\\n')
    result = {'result': {}}
elif 'list' in args:
    result = {'result': {'agents': [agent]}}
else:
    result = {'result': {'pane': agent}}
print(json.dumps(result))
""")
            gh = root / "gh"
            gh.write_text("""#!/usr/bin/env python3
import json, os, sys, time
if any('isDraft' in arg for arg in sys.argv):
    time.sleep(float(os.environ.get('FAKE_STATUS_DELAY', '0')))
if any('stacks?' in arg for arg in sys.argv):
    print('[]')
else:
    pr = {'state': 'OPEN', 'title': 'PR', 'baseRefName': 'main', 'headRefName': 'branch',
          'createdAt': '2026-01-01T00:00:00Z',
          'isDraft': True, 'mergeable': 'MERGEABLE', 'mergeStateStatus': 'BLOCKED',
          'reviewDecision': None, 'headRefOid': 'abc', 'commits': {'nodes': [{'commit': {
              'statusCheckRollup': {'contexts': {'nodes': [{'__typename': 'StatusContext',
                  'state': 'PENDING', 'isRequired': True}],
                  'pageInfo': {'hasNextPage': False, 'endCursor': None}}}}}]}}
    print(json.dumps({'data': {'p0': {'pullRequest': pr}}}))
""")
            herdr.chmod(0o700)
            gh.chmod(0o700)
            env = dict(os.environ, XDG_STATE_HOME=temporary, HERDR_ENV="1", HERDR_PANE_ID="w1:p1",
                       HERDR_SOCKET_PATH="/tmp/fake.sock", HERDR_BIN_PATH=str(herdr),
                       COPILOT_AGENT_SESSION_ID="session-1", FAKE_AGENT=str(identity),
                       FAKE_STATUS_DELAY="4",
                       FAKE_LOG=str(root / "reports"), PATH=f"{root}{os.pathsep}{os.environ['PATH']}")
            directory = root / "herdr-copilot-prs"
            directory.mkdir()
            state = directory / "session-1.json"
            state.write_text(json.dumps([{"repo": "acme/app", "number": 1, "title": "PR",
                                          "base": "main", "head": "branch"}]))
            scripts = Path(pr_status.__file__).parent
            subprocess.run([sys.executable, str(scripts / "pr_tracker.py"), "session-start"], env=env,
                           input=json.dumps({"sessionId": "session-1", "source": "resume", "timestamp": 1000}),
                           text=True, check=True, capture_output=True)
            self.assertEqual(json.loads(identity.read_text())["agent_session"]["value"], "session-1")
            self.assertEqual(json.loads(state.read_text())[0]["status"], "draft")
            env.pop("FAKE_STATUS_DELAY")
            subprocess.run([sys.executable, str(scripts / "pr_status.py")], env=env, check=True, capture_output=True)
            self.assertEqual(json.loads(state.read_text())[0]["status"], "draft")
            reports = [json.loads(line) for line in (root / "reports").read_text().splitlines()]
            self.assertIn("pr1=[draft] acme/app#1 · PR", reports[-1])
            self.assertIn("--seq", reports[-1])

            refresh = subprocess.run([sys.executable, str(scripts / "pr_tracker.py"), "refresh"], env=env,
                                     text=True, check=True, capture_output=True)
            self.assertTrue(json.loads(refresh.stdout)["statusRefreshed"])
            subprocess.run([sys.executable, str(scripts / "pr_tracker.py"), "session-end"], env=env,
                           input=json.dumps({"sessionId": "session-1", "timestamp": 2000}),
                           text=True, check=True, capture_output=True)
            after_end = (root / "reports").read_text()
            subprocess.run([sys.executable, str(scripts / "pr_status.py")], env=env, check=True, capture_output=True)
            self.assertEqual((root / "reports").read_text(), after_end)


if __name__ == "__main__":
    unittest.main()
