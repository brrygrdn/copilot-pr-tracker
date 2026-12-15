# Agents with PRs

Replace only Herdr's Agents panel with a list that shows tracked pull requests under each Copilot agent, while keeping the rest of the chosen layout.

![Agents with PRs](preview.png)

## What you see

- An Agents header with the agent count and a sort control.
- Agents grouped by space or by priority, with pinned agents first.
- Each agent's status, pin control, helper terminals and tracked PR rows.
- A bounded snapshot of each live Copilot terminal's PRs, with a note when the snapshot is incomplete.

## How it behaves

- Click an agent to focus its pane; click Pin or Pinned to change its pin state.
- Click the sort control to switch between grouping by space and priority order.
- Click a helper terminal to focus it, or peek at it if it is not in the agent list.
- Click a PR to open it in the system browser. The mod rechecks the terminal and PR snapshot before opening.
- Blocked, working, done and idle states use Herdr's theme colors and status marks.

## Built from

- Install `mod.json` and `main.js` as `mods/copilot-agents/`.
- Use the `copilot-agents` mod in the `agents` block of a personal layout. It has no required props.
- Reads `agents()`, live `terminals()`, and the `copilot-pr-tracker.prs` terminal label. Uses `setAgentOrder`, `setShared`, `run`, `exec`, `notify`, `theme`, and `window` from Herdr.
- PR links are opened with `open` on macOS or `xdg-open` on Linux. The mod does not contact GitHub.

## Watch out

- The Copilot PR Tracker worker must be running and publishing labels for PR rows to appear.
- The label is size-bounded, so long PR lists may be incomplete. Use `/copilot-pr-tracker:list` in that Copilot session for the full list.
- This replaces the built-in Agents block; built-in search and collapsible helper controls are not included.
- Use a copy of your chosen layout. Do not edit Herdr's shipped layout.
- The chosen layout needs a block with `"id": "agents"`; if it has none, choose a layout that does.

## Done when

- `herdr-app check "${HERDR_APP_HOME:-$HOME/.config/herdr-app}/mods/copilot-agents"` passes.
- A copied layout with its `agents` block set to `{ "mod": "copilot-agents" }` shows agents and PR rows.
- Clicking an agent focuses its pane, pinning works, and clicking a PR opens its GitHub pull request.
