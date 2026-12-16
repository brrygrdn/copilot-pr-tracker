import argparse
import fcntl
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import pr_core


PR_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)/?"
)
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
OPERATORS = set(";&|()\n")
SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)[ \t]*(?:'([^']+)'|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_]*))")
SLOTS = 8
STATUSES = {"unknown", "review", "ready", "merging", "draft", "checks", "checks-unknown", "blocked"}
STATUS_COLORS = {"review": "38;2;38;139;210", "ready": "38;2;133;153;0", "merging": "38;2;133;153;0",
                 "draft": "38;2;131;148;150", "unknown": "38;2;131;148;150",
                 "checks": "38;2;181;137;0", "checks-unknown": "38;2;181;137;0", "blocked": "38;2;220;50;47"}
NETWORK_BUDGET = 20


class TargetNotFound(ValueError):
    pass


def is_gh_pr_create(command):
    lines = command.splitlines(keepends=True)
    code = []
    index = 0
    while index < len(lines):
        line = lines[index]
        code.append(line)
        index += 1
        for match in HEREDOC.finditer(line):
            delimiter = next(value for value in match.groups()[1:] if value is not None)
            for end in range(index, len(lines)):
                candidate = lines[end].rstrip("\r\n")
                if match.group(1):
                    candidate = candidate.lstrip("\t")
                if candidate == delimiter:
                    code.extend("\n" for _ in range(index, end + 1))
                    index = end + 1
                    break

    protected, quote, escaped, comment, in_word = [], None, False, False, False
    for char in "".join(code):
        if comment:
            if char == "\n":
                protected.append(char)
                comment, in_word = False, False
            else:
                protected.append(f"__comment_{ord(char)}__" if char in OPERATORS else char)
            continue
        if escaped:
            protected.append(char if char == "\n" else
                             f"__escaped_{ord(char)}__" if char in OPERATORS else char)
            escaped = False
            in_word = char != "\n"
            continue
        if quote:
            if char == "\\" and quote == '"':
                protected.append(char)
                escaped = True
            elif char == quote:
                protected.append(char)
                quote = None
            else:
                protected.append(f"__quoted_{ord(char)}__" if char in OPERATORS else char)
            continue
        if char in {"'", '"'}:
            quote, in_word = char, True
            protected.append(char)
        elif char == "\\":
            escaped = True
            protected.append(char)
        elif char == "#" and not in_word:
            comment = True
            protected.append(char)
        else:
            protected.append(char)
            if char.isspace() or char in OPERATORS:
                in_word = False
            else:
                in_word = True

    lexer = shlex.shlex("".join(protected), posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = "#"
    try:
        tokens = list(lexer)
    except ValueError:
        return False

    segment = []
    for token in tokens + [";"]:
        if token and all(char in OPERATORS for char in token):
            while segment and (ASSIGNMENT.match(segment[0]) or segment[0] in {"env", "command", "exec"}):
                segment.pop(0)
            if segment and segment[0].rsplit("/", 1)[-1] == "gh":
                index = 1
                while index < len(segment):
                    if segment[index] in {"--repo", "-R", "--hostname"}:
                        index += 2
                    elif segment[index].startswith(("--repo=", "--hostname=", "-R")):
                        index += 1
                    else:
                        break
                if segment[index:index + 2] == ["pr", "create"]:
                    return True
            segment = []
        else:
            segment.append(token)
    return False


def parse_pr_url(text):
    match = PR_URL.fullmatch(text.strip()) if isinstance(text, str) else None
    return (f"{match[1]}/{match[2]}", int(match[3])) if match else None


def created_prs(payload):
    name = payload.get("toolName", "")
    args = payload.get("toolArgs", {})
    result = payload.get("toolResult", {})
    if not isinstance(name, str) or not isinstance(result, dict) or result.get("resultType") != "success":
        return []
    text = result.get("textResultForLlm", "")
    if not isinstance(text, str):
        return []
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return []
    if not isinstance(args, dict):
        return []

    if name == "bash":
        command = args.get("command", "")
        if not isinstance(command, str) or not is_gh_pr_create(command):
            return []
        mentioned = {(f"{m[1]}/{m[2]}".lower(), int(m[3])) for m in PR_URL.finditer(command)}
        refs = [parse_pr_url(line) for line in text.splitlines()]
        return list(dict.fromkeys(ref for ref in refs if ref and (ref[0].lower(), ref[1]) not in mentioned))

    if name.endswith("create_pull_request"):
        try:
            response = json.loads(text)
        except ValueError:
            response = None
        url = response.get("url") or response.get("html_url") if isinstance(response, dict) else text
        ref = parse_pr_url(url)
        return [ref] if ref else []
    return []


def stack_order(prs):
    heads = {(p["repo"].lower(), p["head"]) for p in prs if p.get("head")}
    children = {}
    for pr in prs:
        if pr.get("base"):
            children.setdefault((pr["repo"].lower(), pr["base"]), []).append(pr)

    ordered, seen = [], set()

    def walk(root):
        pending = [root]
        while pending:
            pr = pending.pop()
            key = (pr["repo"].lower(), pr["number"])
            if key in seen:
                continue
            seen.add(key)
            ordered.append(pr)
            pending.extend(reversed(children.get((pr["repo"].lower(), pr.get("head")), [])))

    for pr in prs:
        if not pr.get("base") or (pr["repo"].lower(), pr["base"]) not in heads:
            walk(pr)
    for pr in prs:
        walk(pr)
    return ordered


def store_dir():
    state = os.environ.get("XDG_STATE_HOME")
    return (Path(state) if state else Path.home() / ".local" / "state") / "herdr-copilot-prs"


def session_dir(session):
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
        raise ValueError("invalid session ID")
    return session_root() / session


def session_root():
    home = os.environ.get("COPILOT_HOME")
    return (Path(home) if home else Path.home() / ".copilot") / "session-state"


@contextmanager
def locked_store(session, migrate=True):
    session_path = session_dir(session)
    if not session_path.is_dir():
        raise FileNotFoundError(f"Copilot session {session} does not exist")
    files = session_path / "files"
    files.mkdir(mode=0o700, exist_ok=True)
    # Kept with the session so Copilot's session cleanup removes it.
    fd = os.open(files / "copilot-pr-tracker.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+") as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        path = files / "copilot-pr-tracker.json"
        legacy = store_dir() / f"{session}.json"
        if migrate:
            if legacy.exists():
                if not path.exists():
                    save_prs(path, load_prs(legacy))
                if load_prs(path) == load_prs(legacy):
                    legacy.unlink()
        elif not path.exists() and legacy.exists():
            path = legacy
        yield path


def load_prs(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        path.chmod(0o600)
    except FileNotFoundError:
        return []
    if not isinstance(data, list):
        raise ValueError("invalid stored PR list")
    for pr in data:
        if isinstance(pr, dict) and pr.get("status") == "queued":
            pr["status"] = "merging"
        if (
            not isinstance(pr, dict)
            or not isinstance(pr.get("repo"), str)
            or not REPOSITORY.fullmatch(pr["repo"])
            or not isinstance(pr.get("number"), int)
            or isinstance(pr["number"], bool)
            or pr["number"] < 1
            or any(not isinstance(pr.get(key, ""), str) for key in ("title", "base", "head"))
            or not isinstance(pr.get("status", "unknown"), str)
            or pr.get("status", "unknown") not in STATUSES
        ):
            raise ValueError("invalid stored PR")
    return data


def save_prs(path, prs):
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            name = output.name
            json.dump(prs, output, indent=1)
            output.write("\n")
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def removed_path(path):
    return path.with_name("copilot-pr-tracker-removed.json")


def load_removed(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        path.chmod(0o600)
    except FileNotFoundError:
        return set()
    if not isinstance(data, list):
        raise ValueError("invalid removed PR list")
    removed = set()
    for pr in data:
        if (not isinstance(pr, dict) or not isinstance(pr.get("repo"), str)
                or not REPOSITORY.fullmatch(pr["repo"])
                or type(pr.get("number")) is not int or pr["number"] < 1):
            raise ValueError("invalid removed PR")
        removed.add((pr["repo"].lower(), pr["number"]))
    return removed


def save_removed(path, removed):
    if not removed:
        path.unlink(missing_ok=True)
        return
    data = [{"repo": repo, "number": number} for repo, number in sorted(removed)]
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            name = output.name
            json.dump(data, output, indent=1)
            output.write("\n")
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def report(prs, pane=None, sequence=None, socket=None):
    pane = pane or os.environ["HERDR_PANE_ID"]
    command = [os.environ.get("HERDR_BIN_PATH") or "herdr", "pane", "report-metadata", pane,
               "--source", "copilot-pr-tracker", "--seq", str(sequence or time.monotonic_ns())]
    for index in range(SLOTS):
        if index < len(prs):
            pr = prs[index]
            label = f"[{pr.get('status', 'unknown')}] {pr['repo']}#{pr['number']}"
            if pr.get("title"):
                label += f" · {pr['title']}"
            command.extend(["--token", f"pr{index + 1}={label}"])
        else:
            command.extend(["--clear-token", f"pr{index + 1}"])
    options = {"env": dict(os.environ, HERDR_ENV="1", HERDR_SOCKET_PATH=socket)} if socket else {}
    subprocess.run(command, capture_output=True, check=True, timeout=5, **options)


def remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("network budget exhausted")
    return left


def gh_api(args, deadline):
    result = subprocess.run(["gh", "api", "--hostname", "github.com", *args],
                            capture_output=True, text=True, check=True, timeout=remaining(deadline))
    return json.loads(result.stdout)


def stack_members(repo, number, deadline):
    stacks = gh_api([f"repos/{repo}/stacks?pull_request={number}"], deadline)
    if not isinstance(stacks, list) or len(stacks) > 1:
        raise ValueError("unexpected stack response")
    if not stacks:
        return []
    members = stacks[0].get("pull_requests") if isinstance(stacks[0], dict) else None
    numbers = [m.get("number") if isinstance(m, dict) else None for m in members or []]
    if number not in numbers or not all(type(n) is int and n > 0 for n in numbers):
        raise ValueError("unexpected stack members")
    return numbers


def refresh_details(prs, deadline):
    fields = []
    for index, pr in enumerate(prs):
        owner, repo = pr["repo"].split("/", 1)
        fields.append(
            f"p{index}: repository(owner:{json.dumps(owner)},name:{json.dumps(repo)}) "
            f"{{ pullRequest(number:{pr['number']}) {{ title baseRefName headRefName state createdAt }} }}"
        )
    try:
        data = gh_api(["graphql", "-f", "query=query { " + " ".join(fields) + " }"], deadline)["data"]
    except subprocess.CalledProcessError as error:
        # gh exits nonzero for GraphQL errors even when other aliases returned data.
        try:
            data = json.loads(error.stdout)["data"]
        except (ValueError, KeyError, TypeError):
            raise error from None
        if not isinstance(data, dict):
            raise
    details = {}
    for index, pr in enumerate(prs):
        repo = data.get(f"p{index}")
        item = repo.get("pullRequest") if isinstance(repo, dict) else None
        if not isinstance(item, dict):
            continue
        update = {"title": item.get("title"), "base": item.get("baseRefName"),
                  "head": item.get("headRefName"), "state": item.get("state"), "created_at": item.get("createdAt")}
        if update["state"] in ("CLOSED", "MERGED") or all(isinstance(value, str) for value in update.values()):
            details[(pr["repo"].lower(), pr["number"])] = update
    return details


def reconcile(prs, deadline):
    """Return the reconciled PRs and any per-PR lookup errors."""
    groups, errors = {}, []
    previous = {(pr["repo"].lower(), pr["number"]): pr for pr in prs}
    # Reserve time for PR details even when stack discovery times out.
    now = time.monotonic()
    stack_deadline = now + (deadline - now) / 2
    for pr in prs:
        key = (pr["repo"].lower(), pr["number"])
        if key not in groups:
            try:
                members = stack_members(pr["repo"], pr["number"], stack_deadline)
            except (OSError, subprocess.SubprocessError, ValueError, TypeError) as error:
                errors.append(f"{pr['repo']}#{pr['number']}: stack lookup failed: {error}")
                members = []
            stack = [(key[0], n) for n in members]
            for member in stack:
                groups[member] = stack
            groups.setdefault(key, [])

    candidates, seen = [], set()
    repos = {pr["repo"].lower(): pr["repo"] for pr in prs}
    for pr in prs:
        key = (pr["repo"].lower(), pr["number"])
        for repo, number in groups[key] or [key]:
            if (repo, number) not in seen:
                seen.add((repo, number))
                candidates.append({"repo": repos[repo], "number": number, "title": "", "base": "", "head": ""})

    details = refresh_details(candidates, deadline) if candidates else {}
    result, created_at = [], {}
    for pr in candidates:
        key = (pr["repo"].lower(), pr["number"])
        update = details.get(key) or {}
        if update.get("state") in ("MERGED", "CLOSED"):
            previous.pop(key, None)
            continue
        if update.get("state") != "OPEN":
            errors.append(f"{pr['repo']}#{pr['number']}: incomplete PR details")
            continue
        try:
            created = datetime.fromisoformat(update["created_at"].replace("Z", "+00:00"))
            if created.utcoffset() is None:
                raise ValueError("invalid PR creation time")
        except ValueError:
            errors.append(f"{pr['repo']}#{pr['number']}: invalid PR creation time")
            continue
        created_at[key] = created
        pr.update({k: v for k, v in update.items() if k not in {"state", "created_at"}})
        old = previous.pop(key, None)
        if old and "status" in old and old.get("base") == pr["base"] and old.get("head") == pr["head"]:
            pr["status"] = old["status"]
        result.append(pr)

    # Branch order handles unregistered chains; native membership wins where it exists.
    ordered, placed = [], set()
    for pr in stack_order(result):
        key = (pr["repo"].lower(), pr["number"])
        if key in placed:
            continue
        group = groups.get(key) or [key]
        for member in group:
            for candidate in result:
                if (candidate["repo"].lower(), candidate["number"]) == member and member not in placed:
                    placed.add(member)
                    ordered.append(candidate)
    by_key = {(pr["repo"].lower(), pr["number"]): pr for pr in ordered}
    components, seen = [], set()
    for pr in ordered:
        key = (pr["repo"].lower(), pr["number"])
        if key in seen:
            continue
        pending, members = [key], set()
        while pending:
            current = pending.pop()
            if current in members:
                continue
            members.add(current)
            item = by_key[current]
            for other, candidate in by_key.items():
                if other in members or other[0] != current[0]:
                    continue
                same_stack = other in (groups.get(current) or [])
                same_branch_chain = (
                    not groups.get(current) and not groups.get(other)
                    and ((item.get("head") and item["head"] == candidate.get("base"))
                         or (candidate.get("head") and candidate["head"] == item.get("base")))
                )
                if same_stack or same_branch_chain:
                    pending.append(other)
        seen.update(members)
        components.append([item for item in ordered if (item["repo"].lower(), item["number"]) in members])

    def age(group):
        return min((created_at[(pr["repo"].lower(), pr["number"])], pr["repo"].lower(), pr["number"])
                   for pr in group)

    ordered = [pr for group in sorted(components, key=age) for pr in group]
    return ordered + [dict(pr, status="unknown") for pr in previous.values()], errors


def current_location():
    pane, socket_path = os.environ.get("HERDR_PANE_ID"), os.environ.get("HERDR_SOCKET_PATH")
    if os.environ.get("HERDR_ENV") == "1" and pane and socket_path:
        return {"host": "herder-tui", "socket": socket_path, "pane": pane}
    return pr_core.location()


def handle_event(event, payload):
    target = current_location()
    if not target:
        return
    session = payload.get("sessionId")
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
        raise ValueError("invalid session ID")
    timestamp = payload.get("timestamp")
    if type(timestamp) is not int or timestamp < 0:
        if event == "session-start":
            raise ValueError("session start is missing its timestamp")
        timestamp = time.time_ns() // 1_000_000
    refs = created_prs(payload) if event == "post-tool" else []
    if event == "post-tool" and not refs:
        return
    if event not in {"post-tool", "session-start", "session-end"}:
        raise ValueError("invalid event")
    data = {"action": "hook-event", "event": event, "session": session, "timestamp": timestamp,
            "pane": target["pane"], "socket": target["socket"], "host": target["host"], "refs": refs}
    worker_request(data, timeout=25)


def worker_request(request, timeout=150):
    path = store_dir() / "worker" / "worker.sock"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect(str(path))
            client.sendall((json.dumps(request) + "\n").encode())
            with client.makefile("rb") as response:
                data = json.loads(response.readline())
    except (OSError, ValueError) as error:
        raise ValueError(f"tracker worker unavailable: {error}") from error
    if "error" in data:
        raise ValueError(data["error"])
    return data["result"]


def picker_box(index, pr, columns, color):
    status = pr.get("status", "unknown")
    width = max(20, columns - 2)
    top = f"┌─ {index} " + "─" * max(0, width - len(str(index)) - 5) + "┐"
    bottom = "└" + "─" * (width - 2) + "┘"
    rows = []
    for label, value in (("Title", pr.get("title") or "(untitled)"),
                         ("Repo", f"{pr['repo']}#{pr['number']}"), ("Status", status)):
        text = "".join(char if char.isprintable() else " " for char in value)
        for line in textwrap.wrap(f"{label}: {text}", width=width - 4, subsequent_indent="  ") or [""]:
            row, cells = "", 0
            for char in line:
                size = 0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in "WF" else 1
                if cells + size > width - 4:
                    rows.append((row, cells))
                    row, cells = "", 0
                row += char
                cells += size
            rows.append((row, cells))
    lines = [top] + [f"│ {row}{' ' * (width - 4 - cells)} │" for row, cells in rows] + [bottom]
    return [f"\033[{STATUS_COLORS[status]}m{line}\033[0m" for line in lines] if color else lines


def pick():
    import pr_status

    pane, socket = os.environ.get("HERDR_ACTIVE_PANE_ID"), os.environ.get("HERDR_SOCKET_PATH")
    if not pane or not socket:
        raise ValueError("run the picker from a Herdr pane")

    def pane_info():
        return pr_status.herdr("pane", "get", pane)["result"]["pane"]

    current = pane_info()
    request = {"action": "lookup", "pane": pane, "socket": socket}
    binding = worker_request(request)
    session = binding["session"]
    with locked_store(session) as path:
        prs = load_prs(path)

    name = current.get("terminal_title_stripped") or session
    name = "".join(char if char.isprintable() else " " for char in name)
    if name.endswith(" - GitHub Copilot"):
        name = name[:-len(" - GitHub Copilot")]
    columns, rows = shutil.get_terminal_size((80, 24))
    color = sys.stdout.isatty() and "NO_COLOR" not in os.environ
    pages, page = [], []
    remaining = max(5, rows - 5)
    for index, pr in enumerate(prs, 1):
        box = picker_box(index, pr, columns, color)
        if page and len(box) + 1 > remaining:
            pages.append(page)
            page, remaining = [], max(5, rows - 5)
        page.extend(box + [""])
        remaining -= len(box) + 1
    pages.append(page)
    page_number = 0
    try:
        while True:
            if sys.stdout.isatty():
                print("\033[2J\033[H", end="")
            print(f"Select pull request for {name}\n")
            print("\n".join(pages[page_number]) if prs else "No tracked PRs.")
            if len(pages) > 1:
                print(f"Page {page_number + 1}/{len(pages)} (n: next, p: previous)")
            choice = input("PR number (Enter to cancel): ").strip().lower()
            if not choice:
                return 0
            if choice == "n" and page_number < len(pages) - 1:
                page_number += 1
                continue
            if choice == "p" and page_number > 0:
                page_number -= 1
                continue
            if choice.isascii() and choice.isdigit() and 1 <= int(choice) <= len(prs):
                pr = prs[int(choice) - 1]
                break
            print("Choose a listed number or press Enter to cancel.")
    except (EOFError, KeyboardInterrupt):
        return 0

    current_binding = worker_request(request)
    with locked_store(session) as path:
        if (current_binding != binding
                or not any(p["repo"].lower() == pr["repo"].lower() and p["number"] == pr["number"]
                           for p in load_prs(path))):
            raise ValueError("the pane or PR list changed; open the picker again")
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.run([opener, f"https://github.com/{pr['repo']}/pull/{pr['number']}"], check=True, timeout=10)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Track this Copilot session's PRs in Herdr.")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("session-start", "session-end", "post-tool", "refresh", "list", "pick"):
        commands.add_parser(command)
    commands.add_parser("add").add_argument("url", help="https://github.com/owner/repo/pull/123")
    commands.add_parser("remove").add_argument("url", help="https://github.com/owner/repo/pull/123")
    args = parser.parse_args(argv)
    hook = args.command in {"session-start", "session-end", "post-tool"}
    try:
        if hook:
            handle_event(args.command, json.load(sys.stdin))
            return 0
        if args.command == "pick":
            return pick()

        session = os.environ.get("COPILOT_AGENT_SESSION_ID")
        if not session:
            raise ValueError("COPILOT_AGENT_SESSION_ID is not set; run this command from Copilot")
        if not SESSION_ID.fullmatch(session):
            raise ValueError("invalid session ID")
        result = {"sessionId": session}
        if args.command != "list":
            target = current_location()
            if not target:
                raise ValueError("run this command inside Herdr")
            if args.command in {"add", "remove"}:
                ref = parse_pr_url(args.url)
                if not ref:
                    raise ValueError("expected a github.com PR URL: https://github.com/owner/repo/pull/123")
                if args.command == "add":
                    worker_request({"action": "hook-event", "event": "post-tool", "session": session,
                                    "timestamp": time.time_ns() // 1_000_000, "pane": target["pane"],
                                    "socket": target["socket"], "host": target["host"], "refs": [ref]},
                                   timeout=25)
                    result = worker_request(dict(target, action="refresh", session=session))
                else:
                    result = worker_request(dict(target, action="remove", session=session, ref=ref))
            else:
                result = worker_request(dict(target, action="refresh", session=session))
            result["host"] = target["host"]
            for error in result.get("errors", []):
                print(f"copilot-pr-tracker: {error}", file=sys.stderr)
        else:
            with locked_store(session, migrate=False) as path:
                result["prs"] = load_prs(path)
        print(json.dumps(result, indent=2))
        return 0 if result.get("refreshed", result.get("published", True)) \
            and result.get("statusRefreshed", True) else 1
    except Exception as error:
        message = str(error)
        print(f"copilot-pr-tracker: {type(error).__name__}: {message}", file=sys.stderr)
        return 0 if hook else 1


if __name__ == "__main__":
    sys.exit(main())
