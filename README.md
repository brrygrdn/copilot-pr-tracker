# Copilot PR tracker

Show pull requests created by a Copilot CLI session in the Herdr TUI Agents sidebar. Stacks are listed base to tip, and merged or closed PRs drop out automatically.

## Requirements

- macOS or Linux, Herdr TUI, Copilot CLI, Python 3, and the GitHub CLI (`gh`). This is for the Herdr TUI, not the separate Herdr desktop app.
- `gh` authenticated to github.com with access to the repositories being tracked. Run `gh auth status` to check.
- `open` (macOS) or `xdg-open` (Linux) for the optional keybinding.

Tested with Herdr TUI 0.9.5 and Copilot CLI 1.0.118. Install the plugin and dependencies on the machine running the Copilot session.

## Install

The repository is private: grant users access before they install it, or make it public. After the repository has been committed and pushed, install with:

```sh
copilot plugin install brrygrdn/copilot-pr-tracker
```

To try a local checkout without installing it, start Copilot with `copilot --plugin-dir /path/to/copilot-pr-tracker`.

If you used the earlier global prototype, move `~/.copilot/hooks/herdr-prs.json` out of the hooks directory before enabling the plugin. The plugin reuses its saved session data; the old Python script and state files do not need to be removed. Restart or resume Copilot sessions to load the plugin and restore their PR rows.

## Slash commands

These commands act on the current Copilot session, identified by `COPILOT_AGENT_SESSION_ID`. They are user-invoked skills: Copilot runs the tracker script and explains its output.

| Command | Behaviour |
| --- | --- |
| `/copilot-pr-tracker:refresh` | Refresh saved PRs, native stacks and visible PR statuses from GitHub, and update Herdr. |
| `/copilot-pr-tracker:add https://github.com/owner/repo/pull/123` | Save a PR manually, then refresh it and discover its native stack. Duplicates are ignored; merged/closed PRs are removed during reconciliation. |
| `/copilot-pr-tracker:list` | Show every saved PR, including full titles and branches, without contacting GitHub. Not limited to the eight sidebar rows. |

Refresh and add require a Herdr pane. If GitHub cannot be reached, an added PR remains saved, but the command reports that its refresh failed. Listing reads the saved data as-is; run refresh first if you need current GitHub data.

## Herdr setup

Add or merge this into `~/.config/herdr/config.toml`. If you already have a Copilot row layout, replace that layout rather than adding a second `copilot` entry. Adjust the colors and other rows to taste.

```toml
[ui.sidebar.agents.rows_by_agent]
copilot = [
  ["state_icon", "agent", "state_text"],
  ["terminal_title_stripped"],
  [{ token = "$pr1", fg = "#268bd2", rules = [{ starts_with = "[ready]", fg = "#859900" }, { starts_with = "[merging]", fg = "#859900" }, { starts_with = "[draft]", fg = "#839496" }, { starts_with = "[unknown]", fg = "#839496" }, { starts_with = "[checks]", fg = "#b58900" }, { starts_with = "[blocked]", fg = "#dc322f" }] }],
  [{ token = "$pr2", fg = "#268bd2", rules = [{ starts_with = "[ready]", fg = "#859900" }, { starts_with = "[merging]", fg = "#859900" }, { starts_with = "[draft]", fg = "#839496" }, { starts_with = "[unknown]", fg = "#839496" }, { starts_with = "[checks]", fg = "#b58900" }, { starts_with = "[blocked]", fg = "#dc322f" }] }],
  [{ token = "$pr3", fg = "#268bd2", rules = [{ starts_with = "[ready]", fg = "#859900" }, { starts_with = "[merging]", fg = "#859900" }, { starts_with = "[draft]", fg = "#839496" }, { starts_with = "[unknown]", fg = "#839496" }, { starts_with = "[checks]", fg = "#b58900" }, { starts_with = "[blocked]", fg = "#dc322f" }] }],
  [{ token = "$pr4", fg = "#268bd2", rules = [{ starts_with = "[ready]", fg = "#859900" }, { starts_with = "[merging]", fg = "#859900" }, { starts_with = "[draft]", fg = "#839496" }, { starts_with = "[unknown]", fg = "#839496" }, { starts_with = "[checks]", fg = "#b58900" }, { starts_with = "[blocked]", fg = "#dc322f" }] }],
  [{ token = "$pr5", fg = "#268bd2", rules = [{ starts_with = "[ready]", fg = "#859900" }, { starts_with = "[merging]", fg = "#859900" }, { starts_with = "[draft]", fg = "#839496" }, { starts_with = "[unknown]", fg = "#839496" }, { starts_with = "[checks]", fg = "#b58900" }, { starts_with = "[blocked]", fg = "#dc322f" }] }],
  [{ token = "$pr6", fg = "#268bd2", rules = [{ starts_with = "[ready]", fg = "#859900" }, { starts_with = "[merging]", fg = "#859900" }, { starts_with = "[draft]", fg = "#839496" }, { starts_with = "[unknown]", fg = "#839496" }, { starts_with = "[checks]", fg = "#b58900" }, { starts_with = "[blocked]", fg = "#dc322f" }] }],
  [{ token = "$pr7", fg = "#268bd2", rules = [{ starts_with = "[ready]", fg = "#859900" }, { starts_with = "[merging]", fg = "#859900" }, { starts_with = "[draft]", fg = "#839496" }, { starts_with = "[unknown]", fg = "#839496" }, { starts_with = "[checks]", fg = "#b58900" }, { starts_with = "[blocked]", fg = "#dc322f" }] }],
  [{ token = "$pr8", fg = "#268bd2", rules = [{ starts_with = "[ready]", fg = "#859900" }, { starts_with = "[merging]", fg = "#859900" }, { starts_with = "[draft]", fg = "#839496" }, { starts_with = "[unknown]", fg = "#839496" }, { starts_with = "[checks]", fg = "#b58900" }, { starts_with = "[blocked]", fg = "#dc322f" }] }],
  ["workspace", "tab"],
]
```

Optionally add this popup keybinding and replace the script path with the installed plugin's absolute path. It lists all PRs tracked by the active pane's Copilot session, including overflow beyond the eight sidebar rows; enter a number to open it, use `n` and `p` to change pages, or press Enter to cancel. Choose another key if `prefix+shift+o` is already in use.

```toml
[[keys.command]]
key = "prefix+shift+o"
type = "popup"
width = "90%"
height = "85%"
command = 'python3 "/absolute/path/to/installed-plugin/scripts/pr_tracker.py" pick'
description = "Choose a tracked PR"
```

Run `herdr server reload-config` or restart Herdr to apply the configuration. The tracker reserves pane metadata tokens `pr1` through `pr8`.

## Periodic status updates

Run one shared updater every 15 minutes. On macOS, use a user LaunchAgent so `gh` can access credentials in the logged-in user's Keychain. Replace the example paths with absolute paths on your machine, create the log directory, and save this as `~/Library/LaunchAgents/com.example.copilot-pr-tracker.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.copilot-pr-tracker</string>
  <key>ProgramArguments</key>
  <array>
    <string>/opt/homebrew/bin/python3</string>
    <string>/absolute/path/to/installed-plugin/scripts/pr_status.py</string>
  </array>
  <key>StartInterval</key><integer>900</integer>
  <key>RunAtLoad</key><true/>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <key>GH_PROMPT_DISABLED</key><string>1</string>
  </dict>
  <key>StandardOutPath</key><string>/dev/null</string>
  <key>StandardErrorPath</key><string>/absolute/path/to/herdr-copilot-prs/poll.log</string>
</dict>
</plist>
```

Create the state/log directory before loading the agent, then load it into the current user's GUI session:

```sh
mkdir -p "$HOME/.local/state/herdr-copilot-prs"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.example.copilot-pr-tracker.plist"
```

To remove it, run `launchctl bootout "gui/$(id -u)/com.example.copilot-pr-tracker"` and delete the plist. If you prefer cron, use this on Linux and make sure the scheduled user's `gh` credentials are available to non-interactive jobs:

```cron
PATH=/usr/local/bin:/usr/bin:/bin
*/15 * * * * python3 "/absolute/path/to/installed-plugin/scripts/pr_status.py" 2>> "$HOME/.local/state/herdr-copilot-prs/poll.log"
```

Use only one scheduler for a given installation; running both can cause overlapping polls. The updater also skips a run if another one is already active.

The updater reads active local Herdr sessions, checks the first eight saved PRs per Copilot session, and updates their rows. A session must start or resume with this plugin version before it can be polled. It skips overlapping runs and panes whose session identity changed. If a displayed PR closes or merges, it reconciles the stack and checks the newly visible PRs.

Rows show their status as well as a colour:

| Status | Colour | Meaning |
| --- | --- | --- |
| `review` | Blue | Needs review or changes requested |
| `ready` | Green | Ready to merge |
| `merging` | Green | In the merge queue |
| `draft` | Grey | Draft PR |
| `checks` | Yellow | Required checks pending |
| `blocked` | Red | Conflicts, an out-of-date branch (`BEHIND`), failing or stale required checks, an unmergeable queue entry, or another merge restriction (`BLOCKED`) not explained by pending checks or reviews |
| `unknown` | Grey | Status unavailable or not yet classified |

Draft takes precedence over other states. Queue membership takes precedence over ordinary checks and mergeability fields; an `UNMERGEABLE` queue entry is shown as blocked. Optional checks do not affect the colour. Session start/resume and newly captured PRs trigger an immediate status refresh, and failed GitHub status requests are retried once.

Colours reflect the most recent successful poll, not live data. If both attempts fail, the poll log includes the GitHub CLI error and affected rows become unknown; if the scheduler stops, the last status can become stale. The manual refresh and add commands also update visible PR statuses.

## How it works

The plugin records successful `gh pr create` shell calls and GitHub MCP `create_pull_request` calls made by Copilot inside Herdr. It saves the resulting github.com PR URLs per Copilot session and reports up to eight rows without a metadata expiry. Extra PRs remain saved even when they do not fit in the sidebar.

When a session ends, its sidebar rows are cleared only if its active marker matches the pane, Herdr still identifies it as the current session, and the end event is newer than its latest start. Older or missing lifecycle timestamps cannot clear a resumed session's rows, even when it uses the same session ID. The saved PR list is kept and restored when that session resumes. A forced termination cannot run the cleanup hook; any leftover rows are cleared when the next session's startup hook runs.

On session start or resume, the plugin reports the hook's session ID to Herdr and reads it back to verify acceptance. If Herdr retains an older Copilot ID, the plugin releases that registration and reports the current ID again without stopping Copilot; Herdr metadata may reset briefly. It never releases another agent's registration. Repair sequence numbers are reserved before network work, so an older repair cannot override a newer startup. Identity-reporting failures emit a warning without stopping PR refresh; row reporting and status polling still refuse to update a mismatched pane. Cached statuses reset to `unknown` on start/resume until a fresh status lookup succeeds.

On session start or resume, after a new PR is recorded, and when a manual refresh or add is requested, it reconciles the saved list with GitHub using `gh`:

- Each saved PR is looked up in GitHub's [native stacks](https://docs.github.com/en/pull-requests/reference/stacked-pull-requests-apis-and-webhooks). Open stack members the session missed are added, in native base-to-tip order, even when the saved PR has since merged.
- Merged and closed PRs are removed, including standalone ones. When rows are removed, saved PRs beyond the first eight move up into view.
- Titles and base/head branches are refreshed. PRs outside a native stack are ordered by branch.
- Stacks and individual PRs are ordered by the oldest open PR's creation time, with repository and PR number breaking ties. A stack remains base-to-tip.

Reconciliation is all-or-nothing. If any lookup fails, times out or returns unexpected data, the saved list is left unchanged and the next refresh tries again. A newly created PR is always saved before any network call. If another hook changes the list or resumes the session during a refresh, the stale result is discarded. Rows are reported only while the pane still belongs to that session, with sequence numbers reserved before network work so late reports cannot replace a newer session's rows.

State is stored in `${XDG_STATE_HOME:-$HOME/.local/state}/herdr-copilot-prs` and includes repository names, PR numbers, titles, branch names, and cached statuses. The plugin restricts its state directory to `0700` and files it accesses to `0600`. Existing prototype files gain these protections as sessions are loaded.

## Limits

Tracking is best-effort, not a complete PR audit. PRs created in a browser, via `gh api`, on GitHub Enterprise, in background commands whose output appears later, or through unrecognized shell wrappers are not captured. PRs created before the plugin was enabled are not discovered unless already saved by the prototype. Use the add command for missed github.com PRs.

Stack membership and titles are refreshed on the usual triggers; the poll also reconciles when a visible PR closes or merges. Stacks that are not registered as GitHub native stacks are not expanded. A saved PR that has been deleted or become inaccessible blocks reconciliation for that session until it is removed from the state file.

## Development

```sh
python3 -m unittest discover -s tests -v
```
