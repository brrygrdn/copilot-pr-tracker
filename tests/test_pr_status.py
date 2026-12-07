import io
import json
import subprocess
import sys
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


if __name__ == "__main__":
    unittest.main()
