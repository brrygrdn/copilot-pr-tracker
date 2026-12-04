import fcntl
import json
import os
import subprocess
import sys
import time

import pr_tracker


def classify(pr, contexts):
    if pr.get("isDraft") is True:
        return "draft"
    if pr.get("isDraft") is not False:
        return "unknown"
    queue = pr.get("mergeQueueEntry")
    if queue:
        return "blocked" if queue.get("state") == "UNMERGEABLE" else "merging"
    failed, pending, unknown = False, False, False
    for context in contexts:
        if context.get("isRequired") is False:
            continue
        if context.get("isRequired") is not True:
            unknown = True
            continue
        if context.get("__typename") == "StatusContext":
            state = context.get("state")
            failed |= state in {"FAILURE", "ERROR"}
            pending |= state in {"EXPECTED", "PENDING"}
            unknown |= state not in {"SUCCESS", "FAILURE", "ERROR", "EXPECTED", "PENDING"}
        elif context.get("__typename") == "CheckRun":
            status, conclusion = context.get("status"), context.get("conclusion")
            if status != "COMPLETED":
                pending |= status in {"QUEUED", "IN_PROGRESS", "WAITING", "PENDING", "REQUESTED"}
                unknown |= status not in {"QUEUED", "IN_PROGRESS", "WAITING", "PENDING", "REQUESTED"}
            else:
                failed |= conclusion in {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}
                unknown |= conclusion not in {"SUCCESS", "NEUTRAL", "SKIPPED", "FAILURE", "TIMED_OUT",
                                              "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}
        else:
            unknown = True
    if pr.get("mergeable") == "CONFLICTING" or pr.get("mergeStateStatus") == "BEHIND" or failed:
        return "blocked"
    if pending:
        return "checks"
    if pr.get("reviewDecision") in {"REVIEW_REQUIRED", "CHANGES_REQUESTED"}:
        return "review"
    if pr.get("mergeStateStatus") == "BLOCKED":
        return "blocked"
    if (not unknown and pr.get("reviewDecision") in {None, "APPROVED"}
            and pr.get("mergeable") == "MERGEABLE"
            and pr.get("mergeStateStatus") in {"CLEAN", "HAS_HOOKS", "UNSTABLE"}):
        return "ready"
    return "unknown"


def fetch_statuses(prs, deadline):
    pending = {index: None for index in range(len(prs))}
    checks, details = {}, {}
    while pending:
        fields = []
        for index, cursor in pending.items():
            pr = prs[index]
            owner, repo = pr["repo"].split("/", 1)
            after = f", after:{json.dumps(cursor)}" if cursor else ""
            fields.append(
                f"p{index}: repository(owner:{json.dumps(owner)},name:{json.dumps(repo)}) "
                f"{{ pullRequest(number:{pr['number']}) {{ state isDraft mergeable mergeStateStatus "
                f"reviewDecision mergeQueueEntry {{ state }} headRefOid commits(last:1) {{ nodes {{ commit {{ statusCheckRollup "
                f"{{ contexts(first:100{after}) {{ pageInfo {{ hasNextPage endCursor }} nodes {{ __typename "
                f"... on CheckRun {{ status conclusion isRequired(pullRequestNumber:{pr['number']}) }} "
                f"... on StatusContext {{ state isRequired(pullRequestNumber:{pr['number']}) }} "
                f"}} }} }} }} }} }} }} }}"
            )
        response = gh_api(["graphql", "-f", "query=query { " + " ".join(fields) + " }"], deadline)
        if response.get("errors") or not isinstance(response.get("data"), dict):
            raise ValueError("incomplete status response")
        next_pages = {}
        for index in pending:
            repo = response["data"].get(f"p{index}") or {}
            item = repo.get("pullRequest") or {}
            if item.get("state") not in {"OPEN", "CLOSED", "MERGED"} or not isinstance(item.get("headRefOid"), str):
                raise ValueError("missing PR status")
            if index in details and item["headRefOid"] != details[index]["headRefOid"]:
                raise ValueError("PR head changed during status lookup")
            details[index] = item
            if item["state"] != "OPEN":
                continue
            try:
                rollup = item["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
                page = rollup["contexts"] if rollup is not None else None
                if page is not None:
                    nodes, page_info = page["nodes"], page["pageInfo"]
                    if not isinstance(nodes, list) or not all(isinstance(node, dict) for node in nodes):
                        raise ValueError("invalid checks")
                    checks.setdefault(index, []).extend(nodes)
                    if page_info["hasNextPage"] is True:
                        cursor = page_info["endCursor"]
                        if not isinstance(cursor, str) or not cursor or cursor == pending[index]:
                            raise ValueError("invalid checks cursor")
                        next_pages[index] = cursor
                    elif page_info["hasNextPage"] is not False:
                        raise ValueError("invalid checks page")
            except (KeyError, TypeError, IndexError) as error:
                raise ValueError("incomplete checks response") from error
        pending = next_pages
    return {(pr["repo"].lower(), pr["number"]): (
        "closed" if details[index]["state"] != "OPEN" else classify(details[index], checks.get(index, []))
    ) for index, pr in enumerate(prs)}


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


def copilot_session(agent):
    session = agent.get("agent_session") or {}
    if (agent.get("agent") == "copilot" and session.get("agent") == "copilot"
            and session.get("source") == "herdr:copilot" and session.get("kind") == "id"):
        value = session.get("value")
        if isinstance(value, str) and pr_tracker.SESSION_ID.fullmatch(value):
            return value
    return None


def poll_agent(server, agent, deadline=None):
    session = copilot_session(agent)
    pane, terminal = agent.get("pane_id"), agent.get("terminal_id")
    if not session or not isinstance(pane, str) or not isinstance(terminal, str):
        return True
    sequence = time.monotonic_ns()
    with pr_tracker.locked_store(session) as path:
        active = pr_tracker.active_session(path)
        if not isinstance(active, dict) or active.get("pane") != pane or active.get("socket") != server["socket_path"]:
            return True
        snapshot = pr_tracker.load_prs(path)
    if not snapshot:
        return True

    deadline = deadline or time.monotonic() + 90
    # Keep time to validate the pane and report unknown if GitHub is still unavailable.
    status_deadline = max(time.monotonic(), deadline - 2)
    candidate = snapshot
    succeeded = True
    try:
        statuses = fetch_statuses(snapshot[:pr_tracker.SLOTS], status_deadline)
        if "closed" in statuses.values():
            candidate = pr_tracker.reconcile(snapshot, status_deadline)
            statuses = fetch_statuses(candidate[:pr_tracker.SLOTS], status_deadline)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as error:
        print(f"copilot-pr-tracker: status refresh failed: {error_detail(error)}", file=sys.stderr)
        candidate, statuses = snapshot, {}
        succeeded = False

    with pr_tracker.locked_store(session) as path:
        if pr_tracker.active_session(path) != active or pr_tracker.load_prs(path) != snapshot:
            return True
        current = herdr("--session", server["name"], "pane", "get", pane, deadline=deadline)["result"]["pane"]
        if copilot_session(current) != session or current.get("terminal_id") != terminal:
            return True
        candidate = [dict(pr) for pr in candidate]
        for pr in candidate[:pr_tracker.SLOTS]:
            status = statuses.get((pr["repo"].lower(), pr["number"]), "unknown")
            pr["status"] = status if status in pr_tracker.STATUSES else "unknown"
        if candidate != snapshot:
            pr_tracker.save_prs(path, candidate)
        pr_tracker.report(candidate, pane=pane, sequence=sequence, socket=server["socket_path"])
    return succeeded


def poll_current(session, timeout=90):
    socket, pane = os.environ.get("HERDR_SOCKET_PATH"), os.environ.get("HERDR_PANE_ID")
    if not socket or not pane:
        return False
    deadline = time.monotonic() + timeout
    try:
        servers = herdr("session", "list", "--json", deadline=deadline)["sessions"]
        server = next((s for s in servers if s.get("running") and s.get("socket_path") == socket), None)
        if not server:
            return False
        agent = herdr("--session", server["name"], "pane", "get", pane, deadline=deadline)["result"]["pane"]
        detected = copilot_session(agent)
        if detected != session:
            print(f"copilot-pr-tracker: status refresh failed: session mismatch in pane {pane}: "
                  f"expected {session}, Herdr reports {detected or 'no Copilot session'}. "
                  "Restart or resume Copilot in this pane so Herdr detects its current session.",
                  file=sys.stderr)
            return False
        return poll_agent(server, agent, deadline)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        print(f"copilot-pr-tracker: status refresh failed: {error_detail(error)}", file=sys.stderr)
        return False


def main():
    directory = pr_tracker.store_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    fd = os.open(directory / "poll.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+") as lock:
        os.fchmod(lock.fileno(), 0o600)
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        sessions = herdr("session", "list", "--json")["sessions"]
        failed = False
        for server in sessions:
            if not server.get("running") or not server.get("socket_path"):
                continue
            try:
                agents = herdr("--session", server["name"], "agent", "list")["result"]["agents"]
                for agent in agents:
                    try:
                        if not poll_agent(server, agent):
                            failed = True
                    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
                        print(f"copilot-pr-tracker: could not update pane: {error_detail(error)}", file=sys.stderr)
                        failed = True
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
                print(f"copilot-pr-tracker: could not list agents: {error_detail(error)}", file=sys.stderr)
                failed = True
        return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        print(f"copilot-pr-tracker: poll failed: {error_detail(error)}", file=sys.stderr)
        sys.exit(1)
