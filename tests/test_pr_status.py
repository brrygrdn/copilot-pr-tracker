import io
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


class ClassificationTests(unittest.TestCase):
    def test_overall_check_state_drives_classification(self):
        for state, expected in (("SUCCESS", "ready"), ("PENDING", "checks"), ("EXPECTED", "checks"),
                                ("FAILURE", "blocked"), ("ERROR", "blocked"), ("OTHER", "unknown")):
            with self.subTest(state=state):
                self.assertEqual(pr_status.classify(detail(), state), expected)

    def test_merge_queue_membership_takes_precedence_over_mergeability_and_checks(self):
        queued = detail(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN", reviewDecision="APPROVED",
                        mergeQueueEntry={"state": "MERGEABLE"})
        self.assertEqual(pr_status.classify(queued, None), "merging")
        self.assertEqual(pr_status.classify(queued, "PENDING"), "merging")
        self.assertEqual(pr_status.classify(dict(queued, isDraft=True), None), "draft")
        self.assertEqual(pr_status.classify(dict(queued, mergeQueueEntry=None), None), "unknown")
        for state in ("QUEUED", "AWAITING_CHECKS", "LOCKED"):
            self.assertEqual(pr_status.classify(dict(queued, mergeQueueEntry={"state": state}), None), "merging")
        self.assertEqual(pr_status.classify(dict(queued, mergeQueueEntry={"state": "UNMERGEABLE"}), None), "blocked")

    def test_priority_and_overall_checks(self):
        cases = [
            (detail(isDraft=True, mergeable="CONFLICTING"), "FAILURE", "draft"),
            (detail(mergeable="CONFLICTING"), None, "blocked"),
            (detail(reviewDecision="REVIEW_REQUIRED"), "PENDING", "checks"),
            (detail(reviewDecision="CHANGES_REQUESTED"), None, "review"),
            (detail(mergeable="UNKNOWN"), None, "unknown"),
            (detail(mergeStateStatus="BLOCKED"), None, "blocked"),
            (detail(mergeStateStatus="BLOCKED"), "PENDING", "checks"),
            (detail(mergeStateStatus="BLOCKED", reviewDecision="REVIEW_REQUIRED"), None, "review"),
            (detail(mergeStateStatus="BEHIND"), None, "blocked"),
            (detail(mergeStateStatus="BEHIND"), "PENDING", "blocked"),
            (detail(isDraft=True, mergeStateStatus="BEHIND"), None, "draft"),
        ]
        for pr, checks, expected in cases:
            with self.subTest(pr=pr, checks=checks):
                self.assertEqual(pr_status.classify(pr, checks), expected)


class StatusLookupTests(unittest.TestCase):
    def test_failed_rollup_distinguishes_optional_and_required_checks(self):
        pr = {**detail(mergeStateStatus="UNSTABLE"), "state": "OPEN", "commits": {"nodes": [
            {"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]}}
        optional = {"__typename": "CheckRun", "isRequired": False, "status": "COMPLETED", "conclusion": "FAILURE"}
        required = {"__typename": "CheckRun", "isRequired": True, "status": "COMPLETED", "conclusion": "FAILURE"}
        pending = {"__typename": "StatusContext", "isRequired": True, "state": "PENDING"}
        for checks, expected in (([optional], "ready"), ([optional, required], "blocked"),
                                 ([optional, pending], "checks")):
            page = {"nodes": checks, "pageInfo": {"hasNextPage": False, "endCursor": None}}
            detailed = {"state": "OPEN", "headRefOid": "abc", "commits": {"nodes": [
                {"commit": {"statusCheckRollup": {"contexts": page}}}]}}
            with self.subTest(checks=checks), mock.patch.object(pr_status.pr_tracker, "gh_api", side_effect=[
                {"data": {"p0": {"pullRequest": pr}}}, {"data": {"p0": {"pullRequest": detailed}}}
            ]) as api:
                result = pr_status.fetch_statuses([{"repo": "acme/app", "number": 1}], time.monotonic() + 10)
                self.assertEqual(result, {("acme/app", 1): expected})
                self.assertIn("isRequired(", api.call_args_list[1].args[0][-1])

    def test_failed_rollup_checks_all_pages_and_rejects_head_changes(self):
        pr = {**detail(), "state": "OPEN", "commits": {"nodes": [
            {"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]}}
        optional = {"__typename": "StatusContext", "isRequired": False, "state": "FAILURE"}
        required = {"__typename": "StatusContext", "isRequired": True, "state": "FAILURE"}

        def page(head, nodes, more, cursor):
            return {"data": {"p0": {"pullRequest": {"state": "OPEN", "headRefOid": head, "commits": {"nodes": [
                {"commit": {"statusCheckRollup": {"contexts": {
                    "nodes": nodes, "pageInfo": {"hasNextPage": more, "endCursor": cursor}}}}}]}}}}}

        first = {"data": {"p0": {"pullRequest": pr}}}
        for head, expected in (("abc", "blocked"), ("changed", None)):
            with self.subTest(head=head), mock.patch.object(pr_status.pr_tracker, "gh_api", side_effect=[
                first, page("abc", [optional], True, "next"), page(head, [required], False, None)
            ]) as api:
                if expected:
                    self.assertEqual(pr_status.fetch_statuses([{"repo": "acme/app", "number": 1}],
                                                              time.monotonic() + 10), {("acme/app", 1): expected})
                else:
                    with self.assertRaisesRegex(pr_status.PullRequestChanged, "head changed"):
                        pr_status.fetch_statuses([{"repo": "acme/app", "number": 1}], time.monotonic() + 10)
                self.assertIn('after:"next"', api.call_args.args[0][-1])

    def test_incomplete_check_details_do_not_clear_a_failure(self):
        pr = {**detail(), "state": "OPEN", "commits": {"nodes": [
            {"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]}}
        for nodes, page_info in (
                ([{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "FAILURE"}],
                 {"hasNextPage": False, "endCursor": None}),
                ([], {"hasNextPage": True, "endCursor": None})):
            detailed = {"state": "OPEN", "headRefOid": "abc", "commits": {"nodes": [
                {"commit": {"statusCheckRollup": {"contexts": {"nodes": nodes, "pageInfo": page_info}}}}]}}
            with self.subTest(nodes=nodes, page_info=page_info), mock.patch.object(
                    pr_status.pr_tracker, "gh_api", side_effect=[
                        {"data": {"p0": {"pullRequest": pr}}}, {"data": {"p0": {"pullRequest": detailed}}}
                    ]):
                with self.assertRaises(ValueError):
                    pr_status.fetch_statuses([{"repo": "acme/app", "number": 1}], time.monotonic() + 10)

    def test_fetches_overall_state_without_enumerating_checks(self):
        pr = {**detail(), "state": "OPEN", "commits": {"nodes": [
            {"commit": {"statusCheckRollup": {"state": "PENDING"}}}]}}
        with mock.patch.object(pr_status.pr_tracker, "gh_api",
                               return_value={"data": {"p0": {"pullRequest": pr}}}) as api:
            result = pr_status.fetch_statuses([{"repo": "acme/app", "number": 1}], time.monotonic() + 10)
        self.assertEqual(result, {("acme/app", 1): "checks"})
        self.assertNotIn("contexts(", api.call_args.args[0][-1])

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
        pr = {**detail(), "state": "OPEN", "commits": {"nodes": [
            {"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]}}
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

    def test_missing_pr_or_incomplete_rollup_is_an_error(self):
        pr = {**detail(), "state": "OPEN", "commits": {"nodes": [
            {"commit": {"statusCheckRollup": {}}}]}}
        invalid = {**detail(), "state": "OPEN", "commits": {"nodes": [
            {"commit": {"statusCheckRollup": {"state": None}}}]}}
        for response in ({"data": {"p0": None}}, {"data": {"p0": {"pullRequest": pr}}},
                         {"data": {"p0": {"pullRequest": invalid}}}):
            with self.subTest(response=response), mock.patch.object(pr_status.pr_tracker, "gh_api", return_value=response):
                with self.assertRaises(ValueError):
                    pr_status.fetch_statuses([{"repo": "acme/app", "number": 1}], time.monotonic() + 10)

    def test_invalid_rollup_reports_unverified_checks(self):
        pr = {**detail(), "state": "OPEN", "commits": {"nodes": [
            {"commit": {"statusCheckRollup": {"state": "OTHER"}}}]}}
        with mock.patch.object(pr_status.pr_tracker, "gh_api", return_value={"data": {"p0": {"pullRequest": pr}}}):
            with self.assertRaises(pr_status.CheckStateUnavailable):
                pr_status.fetch_statuses([{"repo": "acme/app", "number": 1}], time.monotonic() + 10)


if __name__ == "__main__":
    unittest.main()
