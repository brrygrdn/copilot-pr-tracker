import json
import os
import subprocess
import sys
import time

import pr_tracker


class CheckStateUnavailable(ValueError):
    pass


class PullRequestChanged(ValueError):
    pass


def classify(pr, check_state):
    if pr.get("isDraft") is True:
        return "draft"
    if pr.get("isDraft") is not False:
        return "unknown"
    queue = pr.get("mergeQueueEntry")
    if queue:
        return "blocked" if queue.get("state") == "UNMERGEABLE" else "merging"
    if pr.get("mergeable") == "CONFLICTING" or pr.get("mergeStateStatus") == "BEHIND" or check_state in {"FAILURE", "ERROR"}:
        return "blocked"
    if check_state in {"EXPECTED", "PENDING"}:
        return "checks"
    if pr.get("reviewDecision") in {"REVIEW_REQUIRED", "CHANGES_REQUESTED"}:
        return "review"
    if pr.get("mergeStateStatus") == "BLOCKED":
        return "blocked"
    if (check_state in {None, "SUCCESS"} and pr.get("reviewDecision") in {None, "APPROVED"}
            and pr.get("mergeable") == "MERGEABLE"
            and pr.get("mergeStateStatus") in {"CLEAN", "HAS_HOOKS", "UNSTABLE"}):
        return "ready"
    return "unknown"


def required_check_state(pr, head, deadline):
    owner, repo = pr["repo"].split("/", 1)
    cursor, seen, pending = None, set(), False
    while True:
        after = f", after:{json.dumps(cursor)}" if cursor else ""
        query = (
            f"query {{ p0: repository(owner:{json.dumps(owner)},name:{json.dumps(repo)}) "
            f"{{ pullRequest(number:{pr['number']}) {{ state headRefOid commits(last:1) {{ nodes {{ commit "
            f"{{ statusCheckRollup {{ contexts(first:100{after}) {{ pageInfo {{ hasNextPage endCursor }} "
            f"nodes {{ __typename ... on CheckRun {{ status conclusion isRequired(pullRequestNumber:{pr['number']}) }} "
            f"... on StatusContext {{ state isRequired(pullRequestNumber:{pr['number']}) }} "
            f"}} }} }} }} }} }} }} }} }}"
        )
        response = gh_api(["graphql", "-f", "query=" + query], deadline)
        if response.get("errors") or not isinstance(response.get("data"), dict):
            raise ValueError("incomplete checks response")
        try:
            item = response["data"]["p0"]["pullRequest"]
            if item["headRefOid"] != head:
                raise PullRequestChanged("PR head changed during status lookup")
            if item["state"] in {"CLOSED", "MERGED"}:
                return "closed"
            if item["state"] != "OPEN":
                raise ValueError("missing PR status")
            page = item["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]
            nodes, page_info = page["nodes"], page["pageInfo"]
            if not isinstance(nodes, list) or not all(isinstance(node, dict) for node in nodes):
                raise ValueError("invalid checks")
            for node in nodes:
                if node.get("isRequired") is False:
                    continue
                if node.get("isRequired") is not True:
                    raise ValueError("unknown check requirement")
                if node.get("__typename") == "StatusContext":
                    state = node.get("state")
                    if state in {"FAILURE", "ERROR"}:
                        return "FAILURE"
                    if state in {"EXPECTED", "PENDING"}:
                        pending = True
                    elif state != "SUCCESS":
                        raise ValueError("unknown required check state")
                elif node.get("__typename") == "CheckRun":
                    status, conclusion = node.get("status"), node.get("conclusion")
                    if status in {"QUEUED", "IN_PROGRESS", "WAITING", "PENDING", "REQUESTED"}:
                        pending = True
                    elif status == "COMPLETED" and conclusion in {
                            "FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}:
                        return "FAILURE"
                    elif status != "COMPLETED" or conclusion not in {"SUCCESS", "NEUTRAL", "SKIPPED"}:
                        raise ValueError("unknown required check state")
                else:
                    raise ValueError("unknown required check type")
            if page_info["hasNextPage"] is False:
                return "PENDING" if pending else "SUCCESS"
            cursor = page_info["endCursor"]
            if page_info["hasNextPage"] is not True or not isinstance(cursor, str) or not cursor or cursor in seen:
                raise ValueError("invalid checks cursor")
            seen.add(cursor)
        except (KeyError, TypeError, IndexError) as error:
            raise ValueError("incomplete checks response") from error


def fetch_statuses(prs, deadline):
    fields = []
    for index, pr in enumerate(prs):
        owner, repo = pr["repo"].split("/", 1)
        fields.append(
            f"p{index}: repository(owner:{json.dumps(owner)},name:{json.dumps(repo)}) "
            f"{{ pullRequest(number:{pr['number']}) {{ state isDraft mergeable mergeStateStatus "
            f"reviewDecision mergeQueueEntry {{ state }} headRefOid commits(last:1) "
            f"{{ nodes {{ commit {{ statusCheckRollup {{ state }} }} }} }} }} }}"
        )
    response = gh_api(["graphql", "-f", "query=query { " + " ".join(fields) + " }"], deadline)
    if response.get("errors") or not isinstance(response.get("data"), dict):
        raise ValueError("incomplete status response")
    statuses = {}
    for index, pr in enumerate(prs):
        repo = response["data"].get(f"p{index}") or {}
        item = repo.get("pullRequest") or {}
        if item.get("state") not in {"OPEN", "CLOSED", "MERGED"} or not isinstance(item.get("headRefOid"), str):
            raise ValueError("missing PR status")
        if item["state"] != "OPEN":
            status = "closed"
        else:
            try:
                rollup = item["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
                state = rollup["state"] if rollup is not None else None
                if rollup is not None and state not in {"SUCCESS", "EXPECTED", "PENDING", "FAILURE", "ERROR"}:
                    raise ValueError("invalid checks state")
            except (KeyError, TypeError, IndexError, ValueError) as error:
                raise CheckStateUnavailable(f"incomplete checks response: {error}") from error
            if (state in {"FAILURE", "ERROR"} and item.get("isDraft") is False
                    and not item.get("mergeQueueEntry") and item.get("mergeable") != "CONFLICTING"
                    and item.get("mergeStateStatus") != "BEHIND"):
                try:
                    state = required_check_state(pr, item["headRefOid"], deadline)
                except PullRequestChanged:
                    raise
                except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as error:
                    raise CheckStateUnavailable(error_detail(error)) from error
            status = "closed" if state == "closed" else classify(item, state)
        statuses[(pr["repo"].lower(), pr["number"])] = status
    return statuses


def error_detail(error):
    detail = getattr(error, "stderr", None)
    if isinstance(detail, bytes):
        detail = detail.decode(errors="replace")
    detail = " ".join(detail.split()) if isinstance(detail, str) else ""
    return f"{type(error).__name__}: {detail or error}"[:600]


def gh_api(args, deadline):
    for attempt in range(2):
        attempt_deadline = deadline
        if attempt == 0:
            attempt_deadline = time.monotonic() + max(0, (deadline - time.monotonic()) / 2)
        try:
            return pr_tracker.gh_api(args, attempt_deadline)
        except (OSError, subprocess.SubprocessError) as error:
            if attempt == 0 and time.monotonic() < deadline:
                print(f"copilot-pr-tracker: GitHub status lookup failed; retrying once: {error_detail(error)}",
                      file=sys.stderr)
                continue
            print(f"copilot-pr-tracker: GitHub status lookup failed after retry: {error_detail(error)}",
                  file=sys.stderr)
            raise


def herdr(*args, deadline=None):
    command = [os.environ.get("HERDR_BIN_PATH") or "herdr", *args]
    timeout = min(10, pr_tracker.remaining(deadline)) if deadline is not None else 10
    result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=timeout)
    return json.loads(result.stdout)


if __name__ == "__main__":
    print("copilot-pr-tracker: the periodic updater was replaced by pr_worker.py", file=sys.stderr)
    sys.exit(1)
