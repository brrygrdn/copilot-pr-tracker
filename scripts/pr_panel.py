import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

from pr_tracker import REPOSITORY, STATUS_COLORS, session_dir


def clean(value):
    value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", str(value))
    return " ".join("".join(char for char in value if char.isprintable()).split())


def shorten(value, width):
    if len(value) <= width:
        return value
    if width < 4:
        return value[:width]
    return value[:max(0, width - 3)] + "..."


def render(prs, width):
    lines = ["Copilot PRs"]
    for pr in prs[:8]:
        repo, number = pr["repo"], pr["number"]
        status = clean(pr.get("status", "unknown"))
        title = clean(pr.get("title", ""))
        summary = f"#{clean(number)} [{status}]"
        full_summary = clean(repo) + summary
        if len(full_summary) <= width:
            summary = full_summary
        row = shorten(summary, width)
        title_width = width - len(row) - 1
        if title and title_width >= 4:
            row += " " + shorten(title, title_width)
        if isinstance(repo, str) and REPOSITORY.fullmatch(repo) and type(number) is int and number > 0:
            color = STATUS_COLORS.get(status, STATUS_COLORS["unknown"])
            row = (f"\x1b]8;;https://github.com/{repo}/pull/{number}\x1b\\"
                   f"\x1b[4;{color}m{row}\x1b[0m\x1b]8;;\x1b\\")
        lines.append(row)
    if not prs:
        lines.append("No tracked PRs")
    elif len(prs) > 8:
        lines.append(f"... and {len(prs) - 8} more")
    return lines


def title(session):
    try:
        text = (session_dir(session) / "workspace.yaml").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return "Copilot PRs"
    match = re.search(r"^name:[ \t]*(.*?)[ \t]*$", text, re.MULTILINE)
    name = match[1] if match else ""
    if len(name) > 1 and name[0] == name[-1] == "'":
        name = name[1:-1].replace("''", "'")
    elif len(name) > 1 and name[0] == name[-1] == '"':
        name = name[1:-1]
    name = clean(name)
    return f"Copilot PRs: {name}" if name else "Copilot PRs"


def read_state(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, []
    if not isinstance(state, dict) or not isinstance(state.get("prs"), list):
        raise ValueError("invalid PR panel state")
    return state.get("session"), state["prs"]


def run(path):
    path = Path(path)
    previous = None
    try:
        while True:
            try:
                stat = path.stat()
                signature = stat.st_mtime_ns, stat.st_size
                session, prs = read_state(path)
            except FileNotFoundError:
                signature, session, prs = None, None, []
            size = shutil.get_terminal_size((80, 24))
            heading = title(session)
            state = signature, size.columns, size.lines, prs, heading
            if state != previous:
                text = (f"\x1b]2;{heading}\x1b\\\x1b[?25l\x1b[2J\x1b[H"
                        + "\n".join(render(prs, size.columns)) + "\x1b[J")
                sys.stdout.write(text)
                sys.stdout.flush()
                previous = state
            time.sleep(1)
    except KeyboardInterrupt:
        sys.stdout.write("\x1b[?25h\n")
        sys.stdout.flush()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: pr_panel.py <PR-cache-path>")
    run(sys.argv[1])
