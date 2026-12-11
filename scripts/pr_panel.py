import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

from pr_tracker import REPOSITORY, STATUS_COLORS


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


def read_prs(path):
    try:
        prs = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if not isinstance(prs, list):
        raise ValueError("PR cache must be a list")
    return prs


def run(path):
    path = Path(path)
    previous = None
    try:
        while True:
            try:
                stat = path.stat()
                signature = stat.st_mtime_ns, stat.st_size
                prs = read_prs(path)
            except FileNotFoundError:
                signature, prs = None, []
            size = shutil.get_terminal_size((80, 24))
            state = signature, size.columns, size.lines, prs
            if state != previous:
                text = "\x1b[?25l\x1b[2J\x1b[H" + "\n".join(render(prs, size.columns)) + "\x1b[J"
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
