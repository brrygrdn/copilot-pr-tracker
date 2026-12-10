import json
import os
import subprocess
import sys
import time

import pr_tracker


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
                if rollup is not None and not isinstance(state, str):
                    raise ValueError("invalid checks state")
            except (KeyError, TypeError, IndexError) as error:
                raise ValueError("incomplete checks response") from error
            status = classify(item, state)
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
