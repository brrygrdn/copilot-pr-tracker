import { View, div } from "gpui-kit";
import { h_flex, ScrollHandle, v_flex } from "gpui-base";
import { closeOverlay, exec, focused, notify, props, terminals, theme, window } from "herdr";

const LABEL = "copilot-pr-tracker.prs";
const REPO = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;
const COLORS = new Map([
  ["review", "ansi4"], ["ready", "ansi2"], ["merging", "ansi2"],
  ["checks", "ansi3"], ["checks-unknown", "ansi3"], ["blocked", "ansi1"],
]);

function snapshot(address) {
  const terminal = terminals().find(t => t.address === address && t.state === "live");
  if ((terminal?.report?.app ?? terminal?.foreground?.name) !== "copilot") return null;
  try {
    const data = JSON.parse(terminal.labels?.[LABEL]);
    if (typeof data?.generation !== "string" || !Array.isArray(data.prs)) return null;
    if (!Number.isSafeInteger(data.pid) || data.pid !== terminal.foreground?.pid) return null;
    const prs = data.prs.filter(p => typeof p?.repo === "string" && REPO.test(p.repo)
      && Number.isSafeInteger(p.number) && p.number > 0);
    return { generation: data.generation, prs, total: data.total };
  } catch {
    return null;
  }
}

export default class CopilotPRs extends View {
  init(_props, cx) {
    const focus = focused();
    this.address = focus?.shown ?? focus?.terminal;
    this.overlay = props()?.overlay;
    this.handle = cx.focus_handle();
    this.scroll = ScrollHandle.new();
    this.index = 0;
    this.handle.focus();
  }

  open(row, generation, cx) {
    const current = snapshot(this.address);
    if (!row || !current || current.generation !== generation
        || !current.prs.some(p => p.repo === row.repo && p.number === row.number)) return;
    const url = `https://github.com/${row.repo}/pull/${row.number}`;
    cx.spawn(async () => {
      try {
        const opener = window()?.platform === "macos" ? "open" : "xdg-open";
        const result = await exec(opener, [url], { timeout: 5000 });
        if (result.code === 0) {
          closeOverlay(this.overlay);
          return;
        }
      } catch {}
      notify({ title: "Could not open pull request", body: url, level: "error" });
    });
  }

  render() {
    const t = theme();
    const current = snapshot(this.address);
    const rows = current?.prs ?? [];
    this.index = Math.max(0, Math.min(this.index, rows.length - 1));
    const list = v_flex().id("pr-list").flex_1().min_h(0).overflow_y_scrollbar().track_scroll(this.scroll);
    rows.forEach((row, i) => {
      const status = typeof row.status === "string" ? row.status : "unknown";
      list.child(v_flex()
        .id(`${row.repo}#${row.number}`).flex_none().px(10).py(6).rounded(6)
        .cursor_pointer().when(i === this.index, el => el.bg(t.selected))
        .hover(s => s.bg(t.hover))
        .on_click((_e, cx) => this.open(row, current.generation, cx))
        .child(h_flex().justify_between().gap(8)
          .child(div().truncate().child(`${row.repo}#${row.number}`))
          .child(div().flex_none().text_color(t[COLORS.get(status)] ?? t.muted).child(status)))
        .when(typeof row.title === "string" && row.title.length > 0, el =>
          el.child(div().truncate().text_color(t.muted).child(row.title))));
    });
    const root = v_flex().id("copilot-prs").size_full().p(12).gap(8)
      .track_focus(this.handle)
      .on_key_down((e, cx) => {
        if (!rows.length) return;
        if (e.key === "enter") this.open(rows[this.index], current.generation, cx);
        else if (e.key === "up" || e.key === "down") {
          this.index = (this.index + (e.key === "up" ? -1 : 1) + rows.length) % rows.length;
          this.scroll.scroll_to_item(this.index);
          cx.notify();
        } else return;
        cx.stop_propagation();
      })
      .child(div().font_semibold().child("Copilot PRs"));
    if (!rows.length) root.child(div().text_color(t.muted).child(current
      ? "No tracked pull requests."
      : "No tracked Copilot session in the focused terminal."));
    else root.child(list);
    if (current?.total > rows.length) root.child(div().text_color(t.muted)
      .child(`Showing ${rows.length} of ${current.total}. Use /copilot-pr-tracker:list for all PRs.`));
    return root;
  }
}
