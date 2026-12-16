# Copilot PR tracker

Track pull requests from a Copilot CLI session in Herdr Desktop or Herdr TUI.

The tracker shows GitHub's native stacks base to tip and drops merged or closed PRs on refresh.

## Install

**After updating:** Restart the worker before starting or refreshing Copilot sessions. The new host IDs are incompatible with an older running worker. Saved session PRs are preserved.

On the machine running Copilot CLI, install Python 3 and the GitHub CLI (`gh`). Run `gh auth status` to confirm you're signed in to GitHub.com with the account you use for your PRs. You also need access to this private repository:

```sh
copilot plugin install brrygrdn/copilot-pr-tracker
```

Set up the [shared worker](#worker-setup), then follow the instructions for your terminal.

## Using with Herdr Desktop

For Herdr Desktop on macOS or Linux:

1. Copy `herdr-app/copilot-prs/` from the plugin into `~/.config/herdr-app/mods/` (or the `mods/` directory under `$HERDR_APP_HOME`). Don't overwrite an existing mod of the same name.
2. Start or resume Copilot in a desktop terminal and send a prompt so Copilot runs its session-start hook. With that terminal focused, choose **Copilot PRs** in Herdr's command palette. Click a PR, or use the arrow keys and Enter, to open it in the desktop browser.

The worker publishes a bounded PR snapshot on the Core terminal. If the picker shows only part of the list, use `/copilot-pr-tracker:list` for the rest. The mod doesn't contact GitHub itself. For remote terminals, run the plugin and worker on the machine hosting Copilot; the mod stays on the desktop.

### Show PRs in the Agents list

Herdr installs mods into its own app home; it does not use Copilot's plugin installation path. Ask your Herdr agent to install `herdr-app/copilot-agents/` from a checkout of this repository, following its `RECIPE.md`. If you do not have a checkout, point the agent to that folder in the repository on GitHub, if it can access it. The agent should copy the mod to `~/.config/herdr-app/mods/copilot-agents/` (or `$HERDR_APP_HOME/mods/copilot-agents/`) without overwriting an existing mod, then run `herdr-app check` on it.

To keep your current layout, first find its name with `herdr-app status`, then clone it under a new name:

```sh
herdr-app do layout.clone '{"name":"<current-layout>","as":"copilot-agents"}'
```

In the new layout file under `~/.config/herdr-app/layouts/` (or `$HERDR_APP_HOME/layouts/`), change only the block with `"id": "agents"` to use `"content": { "mod": "copilot-agents" }`. The chosen layout needs an Agents block; if it has none, choose one that does. Keep the rest of the layout unchanged. Then check the mod and switch to the copy if needed:

```sh
herdr-app check "${HERDR_APP_HOME:-$HOME/.config/herdr-app}/mods/copilot-agents"
herdr-app do layout.switch '{"name":"copilot-agents"}'
```

The custom block groups agents by space or priority, keeps pinning and helper-terminal rows, and shows each Copilot terminal's tracked PRs. It replaces the built-in Agents block, so built-in search and collapsible helper controls aren't included. The worker publishes a size-bounded snapshot, so long lists may be incomplete; use `/copilot-pr-tracker:list` in that Copilot session to see every PR.

## Using with Herdr TUI

The **Herdr TUI** Agents sidebar shows the first eight PRs for each Copilot session.

1. Add this to `~/.config/herdr/config.toml`. If you already have a `copilot` row layout, replace it or add the `$pr1` through `$pr8` rows to it.

   ```toml
   [ui.sidebar.agents.rows_by_agent]
   copilot = [
     ["state_icon", "agent", "state_text"],
     ["terminal_title_stripped"],
     ["$pr1"], ["$pr2"], ["$pr3"], ["$pr4"],
     ["$pr5"], ["$pr6"], ["$pr7"], ["$pr8"],
     ["workspace", "tab"],
   ]
   ```

2. Run `herdr server reload-config`, then start or resume Copilot in a Herdr pane.

<details>
<summary>Optional: open PRs from a popup</summary>

Add this keybinding to the same config and replace the script path. Opening links requires `open` on macOS or `xdg-open` on Linux.

```toml
[[keys.command]]
key = "prefix+shift+o"
type = "popup"
width = "90%"
height = "85%"
command = 'python3 "/absolute/path/to/installed-plugin/scripts/pr_tracker.py" pick'
description = "Choose a tracked PR"
```

Reload the config. In the Copilot pane, press `prefix+shift+o` to list all its tracked PRs. Enter a number to open one, use `n` and `p` to change pages, or press Enter to cancel.

</details>

## Copilot commands

| Command | What it does |
| --- | --- |
| `/copilot-pr-tracker:add https://github.com/owner/repo/pull/123` | Track a PR the plugin missed. |
| `/copilot-pr-tracker:remove https://github.com/owner/repo/pull/123` | Stop tracking a PR in this session. |
| `/copilot-pr-tracker:list` | Show every saved PR in this session without contacting GitHub. |
| `/copilot-pr-tracker:refresh` | Refresh the session's list and statuses from GitHub. |

The tracker automatically picks up supported `gh pr create` and GitHub MCP `create_pull_request` calls. Use `add` for PRs created in a browser or before the plugin was installed. `remove` removes only the given PR from this session, even if a later stack refresh discovers it again; creating or adding that PR again will resume tracking it. It does not close the GitHub PR. `add`, `remove`, and `refresh` need a tracked pane and a running worker.

## Worker setup

Run **one worker per user** for both Herdr Desktop and TUI. To try it, run `python3 "/absolute/path/to/installed-plugin/scripts/pr_worker.py"` in a separate terminal and leave it running.

Use the same `HOME`, `COPILOT_HOME`, and `XDG_STATE_HOME` for the worker and Copilot. The worker needs `gh` on its `PATH`. For Herdr TUI, also put `herdr` on its `PATH` or set `HERDR_BIN_PATH` to the absolute path from `command -v herdr`.

The hooks send session and PR events directly to the worker; they are not queued if it is stopped. Keep the worker running to capture new PRs. It checks tracked panes every five minutes and refreshes PRs on session start or resume, when it captures a PR, and every 15 minutes. It fetches statuses for the first eight PRs; later entries may show `unknown`. If a visible PR unexpectedly shows `unknown` or `checks-unknown`, try refreshing and check the worker log if it persists.

If GitHub returns incomplete PR details, the worker keeps saved entries it cannot verify and still removes PRs it confirms are closed or merged.

If a host stops responding, the worker retries on the next pane check. After 24 hours of failed checks, it drops the binding but keeps the PR list. Resume the Copilot session to reattach the pane.

<details>
<summary>macOS: run at login with launchd</summary>

Save this as `~/Library/LaunchAgents/com.example.copilot-pr-tracker.plist`. Replace the Python, plugin, and log paths. Include any needed environment overrides in `EnvironmentVariables`.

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
  <key>StandardErrorPath</key><string>/absolute/path/to/herdr-copilot-prs/worker.log</string>
</dict>
</plist>
```

Stop any foreground worker, create the log directory you chose, then run:

```sh
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.example.copilot-pr-tracker.plist"
```

</details>

<details>
<summary>Linux: run at login with systemd</summary>

Save this as `~/.config/systemd/user/copilot-pr-tracker.service`. Replace the Python and plugin paths and make sure the service can access your `gh` credentials.

```ini
[Unit]
Description=Copilot PR tracker

[Service]
ExecStart=/usr/bin/python3 "/absolute/path/to/installed-plugin/scripts/pr_worker.py"
Environment=PATH=/usr/local/bin:/usr/bin:/bin
Environment=GH_PROMPT_DISABLED=1
Restart=on-failure

[Install]
WantedBy=default.target
```

Stop any foreground worker, then run:

```sh
systemctl --user daemon-reload
systemctl --user enable --now copilot-pr-tracker.service
```

Read worker logs with `journalctl --user -u copilot-pr-tracker.service`.

</details>

## Development

Try a checkout with `copilot --plugin-dir /path/to/copilot-pr-tracker`. Run tests with `python3 -m unittest discover -s tests -v`.
