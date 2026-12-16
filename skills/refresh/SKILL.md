---
name: refresh
description: Refresh this Copilot session's tracked PRs and native stacks on demand.
disable-model-invocation: true
---

Resolve `../../scripts/pr_tracker.py` relative to this skill's base directory, not the working directory. Run it with Python 3 and the `refresh` argument. Quote the resolved script path.

The script uses `COPILOT_AGENT_SESSION_ID` to identify this session. Do not guess a session ID or use another session's file. It requires a Herdr Desktop terminal or Herdr TUI pane.

Read the JSON output and any stderr. Report whether both `refreshed` and `statusRefreshed` succeeded and the tracked count. If both succeeded, `host: herder-tui` updated the TUI sidebar and `host: herdr-core` updated the desktop picker. Explain any failure rather than claiming a complete refresh succeeded. Do not change files or retry by hand.
