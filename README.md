# Copilot PR tracker

![Illustrative Herdr sidebar showing fictional pull requests and their statuses](images/agents-pane.png)

See pull requests created by a Copilot CLI session in the Herdr TUI Agents sidebar or the Rex command palette.

Stacks are listed base to tip, and merged or closed PRs drop out automatically.

## Requirements

- Copilot CLI, Python 3, and the GitHub CLI (`gh`). Use Herdr TUI on macOS or Linux, or Rex on macOS. The separate Herdr desktop app is not supported.
- `gh` authenticated to github.com with access to the repositories being tracked. Run `gh auth status` to check.
- `open` (macOS) or `xdg-open` (Linux) for the optional Herdr keybinding.

Tested with Herdr TUI 0.9.5 and Copilot CLI 1.0.118. Install the plugin and dependencies on the machine running the Copilot session.

## Install

The repository is private; users need access to install it:

```sh
copilot plugin install brrygrdn/copilot-pr-tracker
```

To try a local checkout without installing it, start Copilot with `copilot --plugin-dir /path/to/copilot-pr-tracker`.

Set up the worker below before starting or resuming Copilot sessions.

## Slash commands

These commands act on the current Copilot session, identified by `COPILOT_AGENT_SESSION_ID`. They are user-invoked skills: Copilot runs the tracker script and explains its output.

| Command | Behaviour |
| --- | --- |
| `/copilot-pr-tracker:refresh` | Refresh saved PRs, native stacks and statuses from GitHub, and update the sidebar in Herdr. |
| `/copilot-pr-tracker:add https://github.com/owner/repo/pull/123` | Save a PR manually, then refresh it and discover its native stack. Duplicates are ignored; merged/closed PRs are removed during reconciliation. |
| `/copilot-pr-tracker:list` | Show every saved PR, including full titles and branches, without contacting GitHub. Not limited to the eight sidebar rows. |

Refresh and add require a Herdr pane or Rex block and a running worker. If the worker is stopped, add reports failure but queues the PR for when it restarts. If GitHub cannot be reached, an added PR remains saved, but the command reports that its refresh failed. Listing reads the saved data as-is; run refresh first if you need current GitHub data.

## Herdr setup

Add or merge this into `~/.config/herdr/config.toml`. If you already have a Copilot row layout, replace that layout rather than adding a second `copilot` entry. Adjust the colors and other rows to taste.

```toml
[ui.sidebar.agents.rows_by_agent]
copilot = [
  ["state_icon", "agent", "state_text"],
  ["terminal_title_stripped"],
  [{ token = "$pr1", fg = "#268bd2", rules = [{ starts_with = "[ready]", fg = "#859900" }, { starts_with = "[merging]", fg = "#859900" }, { starts_with = "[draft]", fg = "#839496" }, { starts_with = "[unknown]", fg = "#839496" }, { starts_with = "[checks]", fg = "#b58900" }, { starts_with = "[checks-unknown]", fg = "#b58900" }, { starts_with = "[blocked]", fg = "#dc322f" }] }],
  [{ token = "$pr2", fg = "#268bd2", rules = [{ starts_with = "[ready]", fg = "#859900" }, { starts_with = "[merging]", fg = "#859900" }, { starts_with = "[draft]", fg = "#839496" }, { starts_with = "[unknown]", fg = "#839496" }, { starts_with = "[checks]", fg = "#b58900" }, { starts_with = "[checks-unknown]", fg = "#b58900" }, { starts_with = "[blocked]", fg = "#dc322f" }] }],
  [{ token = "$pr3", fg = "#268bd2", rules = [{ starts_with = "[ready]", fg = "#859900" }, { starts_with = "[merging]", fg = "#859900" }, { starts_with = "[draft]", fg = "#839496" }, { starts_with = "[unknown]", fg = "#839496" }, { starts_with = "[checks]", fg = "#b58900" }, { starts_with = "[checks-unknown]", fg = "#b58900" }, { starts_with = "[blocked]", fg = "#dc322f" }] }],
  [{ token = "$pr4", fg = "#268bd2", rules = [{ starts_with = "[ready]", fg = "#859900" }, { starts_with = "[merging]", fg = "#859900" }, { starts_with = "[draft]", fg = "#839496" }, { starts_with = "[unknown]", fg = "#839496" }, { starts_with = "[checks]", fg = "#b58900" }, { starts_with = "[checks-unknown]", fg = "#b58900" }, { starts_with = "[blocked]", fg = "#dc322f" }] }],
  [{ token = "$pr5", fg = "#268bd2", rules = [{ starts_with = "[ready]", fg = "#859900" }, { starts_with = "[merging]", fg = "#859900" }, { starts_with = "[draft]", fg = "#839496" }, { starts_with = "[unknown]", fg = "#839496" }, { starts_with = "[checks]", fg = "#b58900" }, { starts_with = "[checks-unknown]", fg = "#b58900" }, { starts_with = "[blocked]", fg = "#dc322f" }] }],
  [{ token = "$pr6", fg = "#268bd2", rules = [{ starts_with = "[ready]", fg = "#859900" }, { starts_with = "[merging]", fg = "#859900" }, { starts_with = "[draft]", fg = "#839496" }, { starts_with = "[unknown]", fg = "#839496" }, { starts_with = "[checks]", fg = "#b58900" }, { starts_with = "[checks-unknown]", fg = "#b58900" }, { starts_with = "[blocked]", fg = "#dc322f" }] }],
  [{ token = "$pr7", fg = "#268bd2", rules = [{ starts_with = "[ready]", fg = "#859900" }, { starts_with = "[merging]", fg = "#859900" }, { starts_with = "[draft]", fg = "#839496" }, { starts_with = "[unknown]", fg = "#839496" }, { starts_with = "[checks]", fg = "#b58900" }, { starts_with = "[checks-unknown]", fg = "#b58900" }, { starts_with = "[blocked]", fg = "#dc322f" }] }],
  [{ token = "$pr8", fg = "#268bd2", rules = [{ starts_with = "[ready]", fg = "#859900" }, { starts_with = "[merging]", fg = "#859900" }, { starts_with = "[draft]", fg = "#839496" }, { starts_with = "[unknown]", fg = "#839496" }, { starts_with = "[checks]", fg = "#b58900" }, { starts_with = "[checks-unknown]", fg = "#b58900" }, { starts_with = "[blocked]", fg = "#dc322f" }] }],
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

### PR statuses

Rows show their status as well as a colour:

| Status | Colour | Meaning |
| --- | --- | --- |
| `review` | Blue | Needs review or changes requested |
| `ready` | Green | Ready to merge |
| `merging` | Green | In the merge queue |
| `draft` | Grey | Draft PR |
| `checks` | Yellow | Checks pending |
| `checks-unknown` | Yellow | PR found, but checks could not be verified |
| `blocked` | Red | Conflicts, an out-of-date branch (`BEHIND`), failing required checks, an unmergeable queue entry, or another merge restriction (`BLOCKED`) not explained by pending checks or reviews |
| `unknown` | Grey | Status unavailable or not yet classified |

Draft takes precedence over other states. Queue membership takes precedence over ordinary checks and mergeability fields; an `UNMERGEABLE` queue entry is shown as blocked. When the overall check state fails, the tracker checks whether the failures are required. Pending optional checks can still make the overall state show `checks`.

## Rex setup

Use the [worker setup](#worker-setup) below on the Mac that runs the Rex server and Copilot. The worker must be able to run `rex`. If it isn't on the worker's `PATH`, set `REX_BIN_PATH` in its LaunchAgent to the absolute path printed by `command -v rex` from a Rex terminal.

Add the following to `~/.config/rex/init.lua`. Replace the paths with the installed plugin and Python 3 paths, and copy `REX_SERVER` from a terminal on the Mac's Rex server. Use the `unix:///...` endpoint, not the Tailscale address. The action and worker must use the same `COPILOT_HOME` and `XDG_STATE_HOME` as the hooks.

```lua
local plugin = "/absolute/path/to/installed-plugin"
assert(loadfile(plugin .. "/rex/pr_tracker.lua"))({
  python = "/absolute/path/to/python3",
  script = plugin .. "/scripts/pr_tracker.py",
  server = "unix:///absolute/path/to/server.sock",
})
```

Run `rex config reload` and start or resume Copilot in a Rex terminal. Send a prompt if the session has not run yet. Focus that block and choose **Copilot PRs** to see the saved list or **Copilot PRs: Refresh** to request a background refresh. Reopen the list to see the latest saved data. The worker polls statuses for the first eight PRs; later entries may show `unknown`.

When a Copilot session starts or resumes, the worker opens **Copilot PRs** to the right of that block, using 20% of the split. If you close it, the worker can reopen it the next time it publishes PR data, such as after a capture or refresh. The panel closes when the worker detects Copilot has left the block. It shows up to eight PRs; on Mac, ⌘-click a row to open it. Use the picker for the full list or to open PRs on iPhone.

The actions work with sessions hosted on the Mac, including when you view that Mac from Rex on iPhone. They do not support sessions hosted on another Rex server. Rex may show the picker on more than one device; selecting a PR opens it only on the device that invoked the action.

## Worker setup

Run one shared worker per user. It processes hook events, owns pane mappings and sidebar writes, and polls statuses every 15 minutes. Captures are queued on disk while it is stopped. The worker and Copilot must use the same `HOME`, `COPILOT_HOME`, and `XDG_STATE_HOME` settings.

On macOS, use a user LaunchAgent so `gh` can access credentials in the logged-in user's Keychain. Replace the example paths with absolute paths on your machine, create the log directory, and save this as `~/Library/LaunchAgents/com.example.copilot-pr-tracker.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.copilot-pr-tracker</string>
  <key>ProgramArguments</key>
  <array>
    <string>/opt/homebrew/bin/python3</string>
    <string>/absolute/path/to/installed-plugin/scripts/pr_worker.py</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <key>GH_PROMPT_DISABLED</key><string>1</string>
  </dict>
  <key>StandardOutPath</key><string>/dev/null</string>
  <key>StandardErrorPath</key><string>/absolute/path/to/herdr-copilot-prs/worker.log</string>
</dict>
</plist>
```

Create the state/log directory before loading the agent, then load it into the current user's GUI session:

```sh
mkdir -p "$HOME/.local/state/herdr-copilot-prs"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.example.copilot-pr-tracker.plist"
```

To remove it, run `launchctl bootout "gui/$(id -u)/com.example.copilot-pr-tracker"` and delete the plist. On Linux, a user systemd service can supervise the worker; replace the paths and save this as `~/.config/systemd/user/copilot-pr-tracker.service`:

```ini
[Unit]
Description=Copilot PR tracker

[Service]
ExecStart=/usr/bin/python3 /absolute/path/to/installed-plugin/scripts/pr_worker.py
Environment=PATH=/usr/local/bin:/usr/bin:/bin
Environment=GH_PROMPT_DISABLED=1
Restart=on-failure

[Install]
WantedBy=default.target
```

Run `systemctl --user daemon-reload` and `systemctl --user enable --now copilot-pr-tracker.service`. Ensure `gh` credentials are available to the service.

Restart or resume each Copilot session so the worker learns its pane or block.

Only one worker can run at a time. It checks the first eight saved PRs per tracked Copilot session. If a displayed PR closes or merges, it reconciles the stack and checks the newly visible PRs.

Session start/resume and newly captured PRs trigger an immediate status refresh, and failed GitHub status requests are retried once.

Colours reflect the most recent successful poll, not live data. Status lookups run independently for each PR. If a lookup fails, the worker log identifies the PR and its row becomes `unknown`, or `checks-unknown` if only its checks could not be verified; other PRs can still update. If the worker stops, the last status can become stale. The manual refresh and add commands also update visible PR statuses.

## How it works

The plugin queues session lifecycle events and successful `gh pr create` or GitHub MCP `create_pull_request` results. The worker saves github.com PR URLs per Copilot session and reports up to eight rows without a metadata expiry. Extra PRs remain saved even when they do not fit in the sidebar.

The worker uses session-start events as its pane-to-session mapping, rather than Herdr's session ID, and retains that mapping across worker restarts. It does not change Herdr's agent identity; Herdr itself may still show or resume a stale identity. On start/resume, the last saved statuses are shown until the refresh completes.

An end event cannot distinguish an old activation from a newer resume of the same session. The worker therefore clears rows only after Herdr detects that Copilot has exited the pane; a subsequent session start replaces the mapping. If an inner Copilot session ends while another remains in the same pane, the previous session's rows return when it next starts or resumes.

On session start or resume, after a new PR is recorded, and when a manual refresh or add is requested, it reconciles the saved list with GitHub using `gh`:

- Each saved PR is looked up in GitHub's [native stacks](https://docs.github.com/en/pull-requests/reference/stacked-pull-requests-apis-and-webhooks). Open stack members the session missed are added, in native base-to-tip order, even when the saved PR has since merged.
- Merged and closed PRs are removed, including standalone ones. When rows are removed, saved PRs beyond the first eight move up into view.
- Titles and base/head branches are refreshed. PRs outside a native stack are ordered by branch.
- Stacks and individual PRs are ordered by the oldest open PR's creation time, with repository and PR number breaking ties. A stack remains base-to-tip.

Reconciliation is all-or-nothing. If a required lookup fails, times out or returns unexpected data, the saved membership is retained and the next refresh tries again. A newly created PR is saved before any network call. If a capture changes the list during a refresh, its stale result is discarded. A pane mapping change does not discard the refreshed session list, but the result is only reported to current bindings for that session. The worker also checks the terminal before reporting. Herdr does not offer an atomic occupant check and metadata update, so a pane change between that check and the write can briefly show stale rows; the next start event corrects them.

Each PR list is stored in `${COPILOT_HOME:-$HOME/.copilot}/session-state/<session-id>/files/copilot-pr-tracker.json`, so deleting the local Copilot session also removes its list. A queued event for a missing session is retried rather than recreating the session directory.

Pane mappings, locks and queued events remain in `${XDG_STATE_HOME:-$HOME/.local/state}/herdr-copilot-prs`. Queued PR events can include repository names and PR numbers. The plugin restricts its state directory to `0700` and PR files and worker socket to `0600`.

## Limits

Tracking is best-effort, not a complete PR audit. PRs created in a browser, via `gh api`, on GitHub Enterprise, in background commands whose output appears later, or through unrecognized shell wrappers are not captured. PRs created before the plugin was enabled are not discovered automatically. Use the add command for missed github.com PRs.

Stack membership and titles are refreshed on the usual triggers and during periodic polls. Stacks that are not registered as GitHub native stacks are not expanded. A saved PR that has been deleted or become inaccessible blocks reconciliation for that session until it is removed from the state file.

## Development

```sh
python3 -m unittest discover -s tests -v
```
