# Copilot PR tracker

Show pull requests created by a Copilot CLI session in the Herdr TUI Agents sidebar. Stacks are listed base to tip, and merged or closed PRs drop out automatically.

## Requirements

- macOS or Linux, Herdr TUI, Copilot CLI, Python 3, and the GitHub CLI (`gh`). This is for the Herdr TUI, not the separate Herdr desktop app.
- `gh` authenticated to github.com with access to the repositories being tracked. Run `gh auth status` to check.
- `jq` and `open` (macOS) or `xdg-open` (Linux) for the optional keybinding.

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
| `/copilot-pr-tracker:refresh` | Refresh saved PRs and native stacks from GitHub, save the result, and update Herdr. |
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
  [{ token = "$pr1", fg = "#268bd2" }],
  [{ token = "$pr2", fg = "#268bd2" }],
  [{ token = "$pr3", fg = "#268bd2" }],
  [{ token = "$pr4", fg = "#268bd2" }],
  [{ token = "$pr5", fg = "#268bd2" }],
  [{ token = "$pr6", fg = "#268bd2" }],
  [{ token = "$pr7", fg = "#268bd2" }],
  [{ token = "$pr8", fg = "#268bd2" }],
  ["workspace", "tab"],
]
```

Optionally add this macOS keybinding to open the first listed PR for the active pane. Choose another key if `prefix+shift+o` is already in use.

```toml
[[keys.command]]
key = "prefix+shift+o"
type = "shell"
command = '''url=$("$HERDR_BIN_PATH" pane get "$HERDR_ACTIVE_PANE_ID" | jq -er '.result.pane.tokens.pr1 // "" | capture("^(?<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(?<number>[1-9][0-9]*)(?:\\s|$)") | "https://github.com/\(.repo)/pull/\(.number)"') && open "$url"'''
description = "Open base PR in stack"
```

On Linux, replace `open` with `xdg-open`. Run `herdr server reload-config` or restart Herdr to apply the configuration. The tracker reserves pane metadata tokens `pr1` through `pr8`.

## How it works

The plugin records successful `gh pr create` shell calls and GitHub MCP `create_pull_request` calls made by Copilot inside Herdr. It saves the resulting github.com PR URLs per Copilot session and reports up to eight rows without a metadata expiry. Extra PRs remain saved even when they do not fit in the sidebar.

When a session ends, its sidebar rows are cleared so the next session in that pane does not inherit them. The saved PR list is kept and restored when that session resumes. A forced termination cannot run the cleanup hook; any leftover rows are cleared when the next session's startup hook runs.

On session start or resume, after a new PR is recorded, and when a manual refresh or add is requested, it reconciles the saved list with GitHub using `gh`:

- Each saved PR is looked up in GitHub's [native stacks](https://docs.github.com/en/pull-requests/reference/stacked-pull-requests-apis-and-webhooks). Open stack members the session missed are added, in native base-to-tip order, even when the saved PR has since merged.
- Merged and closed PRs are removed, including standalone ones. When rows are removed, saved PRs beyond the first eight move up into view.
- Titles and base/head branches are refreshed. PRs outside a native stack are ordered by branch.

Reconciliation is all-or-nothing. If any lookup fails, times out or returns unexpected data, the saved list is left unchanged and the next refresh tries again. A newly created PR is always saved before any network call. If another hook changes the list during a refresh, the stale result is discarded.

State is stored in `${XDG_STATE_HOME:-$HOME/.local/state}/herdr-copilot-prs` and includes repository names, PR numbers, titles, and branch names. The plugin restricts its state directory to `0700` and files it accesses to `0600`. Existing prototype files gain these protections as sessions are loaded.

## Limits

Tracking is best-effort, not a complete PR audit. PRs created in a browser, via `gh api`, on GitHub Enterprise, in background commands whose output appears later, or through unrecognized shell wrappers are not captured. PRs created before the plugin was enabled are not discovered unless already saved by the prototype. Use the add command for missed github.com PRs.

Changes on GitHub (titles, stack membership, merges) are reflected at the next refresh, not continuously. Stacks that are not registered as GitHub native stacks are not expanded. A saved PR that has been deleted or become inaccessible blocks reconciliation for that session until it is removed from the state file. Herdr truncates metadata values to 80 characters, so exceptionally long repository names may prevent the keybinding from reconstructing the URL.

## Development

```sh
python3 -m unittest discover -s tests -v
```
