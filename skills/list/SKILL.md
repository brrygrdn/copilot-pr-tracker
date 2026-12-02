---
name: list
description: Show all PR tracking data for this Copilot session, including PRs beyond Herdr's eight visible rows.
disable-model-invocation: true
---

Resolve `../../scripts/pr_tracker.py` relative to this skill's base directory, not the working directory. Run it with Python 3 and the `list` argument. Quote the resolved script path.

The script uses `COPILOT_AGENT_SESSION_ID` to identify this session. Do not guess a session ID or use another session's file. This reads saved data only; do not refresh it or modify files.

Show the session ID, total tracked count, and every PR in saved order, not just the first eight. Include each PR's full title, base/head branches, and a clickable link built from its repository and number. Identify the first eight as Herdr's visible rows and the rest as saved overflow. If there are no saved PRs, say so. If tool output is truncated, retrieve the remaining output before answering; never silently omit entries. Report errors rather than guessing data.
