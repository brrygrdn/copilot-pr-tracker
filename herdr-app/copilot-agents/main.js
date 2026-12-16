import { View, div, svg } from "gpui-kit";
import { h_flex, v_flex } from "gpui-base";
import {
  agents, exec, notify, run, setAgentOrder, setShared, shared, terminals, theme, window,
} from "herdr";

const LABEL = "copilot-pr-tracker.prs";
const REPO = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;
const RANK = { blocked: 4, done: 3, working: 2, idle: 1 };
const COLORS = {
  blocked: "blocked", done: "done", working: "working", idle: "idle",
  review: "ansi4", ready: "ansi2", merging: "ansi2",
  checks: "ansi3", "checks-unknown": "ansi3", unknown: "muted",
};
const SECTIONS = { blocked: "Needs you", done: "Done", working: "Working", idle: "Idle" };

function snapshot(terminal) {
  if (terminal?.state !== "live"
      || (terminal.report?.app ?? terminal.foreground?.name) !== "copilot") return null;
  try {
    const data = JSON.parse(terminal?.labels?.[LABEL] ?? "null");
    if (typeof data?.generation !== "string" || !Array.isArray(data.prs)) return null;
    if (!Number.isSafeInteger(data.pid) || data.pid !== terminal.foreground?.pid) return null;
    const prs = data.prs.filter(pr => typeof pr?.repo === "string" && REPO.test(pr.repo)
      && Number.isSafeInteger(pr.number) && pr.number > 0);
    return {
      generation: data.generation,
      prs,
      total: Number.isSafeInteger(data.total) ? Math.max(data.total, prs.length) : prs.length,
    };
  } catch {
    return null;
  }
}

function statusMark(t, status) {
  if (status === "working") return svg("mods/workspace-chrome/spinner.svg")
    .size(12).flex_none().text_color(t.working).spin(900);
  if (status === "blocked") return div().w(14).h(18).flex_none().rounded(4).bg(t.blocked + "26")
    .text_size(10).font_semibold().text_color(t.blocked).flex().items_center().justify_center().child("!");
  if (status === "done") return div().size(7).mx(3).flex_none().rounded(4).bg(t.done);
  return div().size(7).mx(3).flex_none().rounded(4).border(1.5).border_color(t.idle ?? t.dim);
}

export default class CopilotAgents extends View {
  open(agent, pr, generation, cx) {
    const current = snapshot(terminals().find(terminal => terminal.address === agent.address));
    if (!current || current.generation !== generation
        || !current.prs.some(item => item.repo === pr.repo && item.number === pr.number)) return;
    const url = `https://github.com/${pr.repo}/pull/${pr.number}`;
    cx.spawn(async () => {
      try {
        const opener = window()?.platform === "macos" ? "open" : "xdg-open";
        const result = await exec(opener, [url], { timeout: 5000 });
        if (result.code === 0) return;
      } catch {}
      notify({ title: "Could not open pull request", body: url, level: "error" });
    });
  }

  render() {
    const t = theme();
    const list = agents();
    const all = terminals().filter(terminal => terminal.state === "live");
    const terminalByAddress = new Map(all.map(terminal => [terminal.address, terminal]));
    const listed = new Map(list.map(agent => [agent.address, agent]));
    const children = new Map();
    for (const terminal of all) {
      if (!terminal.parent) continue;
      if (!children.has(terminal.parent)) children.set(terminal.parent, []);
      children.get(terminal.parent).push(terminal);
    }

    const helpers = (address, depth = 1, parents = new Set()) => {
      if (parents.has(address)) return [];
      const path = new Set(parents).add(address);
      return (children.get(address) ?? []).filter(terminal => !listed.get(terminal.address)?.pinned)
        .flatMap(terminal => [
          { terminal, depth },
          ...helpers(terminal.address, depth + 1, path),
        ]);
    };
    const nested = new Set(list.flatMap(agent => helpers(agent.address)
      .map(helper => helper.terminal.address)));
    const top = list.filter(agent => agent.pinned || !nested.has(agent.address));
    const helperStatus = helper => listed.get(helper.address)?.status
      ?? (helper.status === "error" ? "blocked" : helper.status === "done" ? "idle" : helper.status);
    const overallStatus = agent => helpers(agent.address).reduce((status, helper) => {
      const next = helperStatus(helper.terminal);
      return (RANK[next] ?? 0) > (RANK[status] ?? 0) ? next : status;
    }, agent.status);
    const grouped = shared("agents.sort") === "grouped";
    top.sort((a, b) => Number(b.pinned) - Number(a.pinned)
      || (grouped ? 0
        : (RANK[overallStatus(b)] ?? 0) - (RANK[overallStatus(a)] ?? 0)
          || (b.since ?? 0) - (a.since ?? 0) || b.seq - a.seq));
    setAgentOrder(top.map(agent => agent.address));

    const groups = new Map();
    for (const agent of top) {
      const section = agent.pinned ? ["pinned", "Pinned"]
        : grouped ? [`space-${agent.space}`, agent.space_name || "Space"]
          : [`status-${overallStatus(agent)}`, SECTIONS[overallStatus(agent)] || "Other"];
      const [id, name] = section;
      if (!groups.has(id)) groups.set(id, { name, agents: [] });
      groups.get(id).agents.push(agent);
    }

    const content = [];
    for (const [id, group] of groups) {
      content.push(div().id(`section-${id}`).mt(6).px(8).pb(2).flex_none()
        .text_size(11).text_color(t.dim).truncate().child(group.name || "Space"));
      for (const agent of group.agents) {
        content.push(h_flex().id(`agent-${agent.address}`).h(28).px(8).gap(8).rounded(7).flex_none()
          .items_center().when(agent.focused, el => el.bg(t.selected))
          .hover(el => el.bg(t.hover)).cursor_pointer()
          .on_click(() => run("pane.focus", { terminal: agent.address }))
          .child(statusMark(t, agent.status))
          .child(div().flex_1().min_w(0).truncate()
            .text_color(agent.focused ? t.foreground : t.muted)
            .child(agent.pane_name || agent.title || agent.tab_name || agent.program?.name || agent.address))
          .child(div().id(`pin-${agent.address}`).px(4).text_size(10).text_color(t.dim).cursor_pointer()
            .tooltip(agent.pinned ? "Unpin" : "Pin")
            .on_click((event, cx) => {
              cx.stop_propagation();
              run("terminal.pin", { terminal: agent.address, pinned: !agent.pinned });
            })
            .child(agent.pinned ? "Pinned" : "Pin")));

        this.appendPrRows(content, agent, 30, terminalByAddress, t);

        for (const { terminal: helper, depth } of helpers(agent.address)) {
          const listedHelper = listed.get(helper.address);
          const status = helperStatus(helper);
          content.push(h_flex().id(`helper-${helper.address}`).h(25).pl(30 + depth * 12).pr(8).gap(7)
            .rounded(7).flex_none().items_center().hover(el => el.bg(t.hover)).cursor_pointer()
            .on_click(() => run(listedHelper ? "pane.focus" : "terminal.peek",
              { terminal: helper.address }))
            .child(div().flex_1().min_w(0).truncate().text_color(t.muted)
              .child(helper.name || helper.template || helper.program?.name || helper.address))
            .child(statusMark(t, status)));
          this.appendPrRows(content, helper, 30 + depth * 12, terminalByAddress, t);
        }
      }
    }

    const rows = v_flex().id("agent-rows").flex_1().min_h(0).overflow_y_scrollbar()
      .children(content);
    if (!content.length) rows.child(div().px(8).py(10).text_size(12)
      .text_color(t.dim).child("No running agents."));
    return v_flex().id("copilot-agents").size_full().p(6).gap(4)
      .child(h_flex().id("agents-header").h(28).px(8).gap(8).flex_none().items_center()
        .child(div().flex_1().font_semibold().child("Agents"))
        .child(div().id("agents-sort").px(4).text_size(10).text_color(t.dim).cursor_pointer()
          .tooltip(grouped ? "Sort by priority" : "Group by space")
          .on_click(() => setShared("agents.sort", grouped ? "priority" : "grouped"))
          .child(grouped ? "By space" : "By priority"))
        .child(div().text_size(11).text_color(t.dim).child(String(list.length))))
      .child(rows);
  }

  appendPrRows(content, agent, indent, terminalByAddress, t) {
    const prs = snapshot(terminalByAddress.get(agent.address));
    if (!prs) return;
    for (const pr of prs.prs) {
      const status = typeof pr.status === "string" ? pr.status : "unknown";
      content.push(h_flex().id(`pr-${agent.address}-${pr.repo}-${pr.number}`).h(23)
        .pl(indent).pr(8).gap(6).rounded(6).flex_none().items_center().cursor_pointer()
        .hover(el => el.bg(t.hover))
        .tooltip(`${pr.repo}#${pr.number} · ${status}`)
        .on_click((_event, cx) => this.open(agent, pr, prs.generation, cx))
        .child(div().flex_none().text_size(11).text_color(t[COLORS[status]] ?? t.muted)
          .child(`#${pr.number}`))
        .child(div().flex_1().min_w(0).truncate().text_size(11).text_color(t.muted)
          .child(typeof pr.title === "string" && pr.title ? pr.title : pr.repo))
        .child(div().flex_none().text_size(10).text_color(t[COLORS[status]] ?? t.muted)
          .child(status)));
    }
    if (prs.total > prs.prs.length) {
      const message = `Showing ${prs.prs.length} of ${prs.total}. Use /copilot-pr-tracker:list for all PRs.`;
      content.push(div().id(`pr-summary-${agent.address}`).pl(indent).pr(8).h(20)
        .flex_none().truncate().text_size(10).text_color(t.dim).tooltip(message).child(message));
    }
  }
}
