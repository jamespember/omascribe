import { api, clock, dayLabel, deleteNote, durationLabel, h, icon, jobLabel, themeButton, timeLabel, toast } from "./lib.js";
import { state } from "./state.js";

export function home(nav) {
  const list = h("div.days");
  let shown = [];
  let latest = 0;

  const act = (method, args) => async (event) => {
    event.currentTarget.disabled = true;
    try {
      await api(method, args);
    } catch (error) {
      toast(error.message);
    }
    refresh();
  };

  function side(item) {
    if (item.recording) return h("span.recording-text", {}, "Recording");
    if (item.job) return h("span", {}, jobLabel(item.job));
    if (item.kind === "draft") return h("span", {}, item.audio ? "Not processed" : "Draft");
    return h("span", {}, item.duration ? durationLabel(item.duration) : "");
  }

  function row(item) {
    const content = [
      h("span.row-main", {},
        h("span.row-title", {}, item.title || "Untitled note"),
        h("span.row-snippet", {}, item.snippet || (item.kind === "job" ? "Recorded in the terminal app" : "Nothing written yet"))),
      h("span.row-side", {}, h("span", {}, timeLabel(item.when)), side(item)),
    ];
    if (item.kind !== "job") {
      return h("button.row", { type: "button", "data-id": item.id, onclick: () => nav.open(item) }, content);
    }
    // A recording from the terminal app has no page here until it's a note.
    return h("div.row.row-job", {}, content, item.job.state !== "running" && h("span.row-actions", {},
      h("button.quiet", { type: "button", onclick: act("retry", { kind: "job", id: item.id }) }, icon("retry"), "Try again"),
      h("button.quiet", { type: "button", title: "The audio file is kept", onclick: act("dismiss", { id: item.id }) }, "Dismiss")));
  }

  async function refresh() {
    const turn = ++latest;
    let items;
    try {
      items = await api("list", { query: state.query });
    } catch (error) {
      list.replaceChildren(h("p.empty", {}, `Your meetings couldn't be loaded. ${error.message}`));
      return;
    }
    if (turn !== latest) return; // a newer search has started
    shown = items;
    const focused = document.activeElement?.dataset?.id;
    const days = new Map();
    for (const item of items) {
      const label = dayLabel(item.when);
      days.set(label, [...(days.get(label) ?? []), item]);
    }
    list.replaceChildren(
      ...[...days].map(([label, group]) => h("section", {}, h("h2", {}, label), ...group.map(row))),
    );
    if (!items.length) {
      list.append(h("p.empty", {}, state.query.trim()
        ? `No meetings mention “${state.query.trim()}”.`
        : "No meetings yet. Record one, or start a note, and it will show up here."));
    }
    if (focused) list.querySelector(`[data-id="${CSS.escape(focused)}"]`)?.focus({ preventScroll: true });
  }

  const search = h("input", {
    type: "search", placeholder: "Search meetings", "aria-label": "Search meetings", spellcheck: "false",
    oninput: () => { state.query = search.value; refresh(); },
  });
  search.value = state.query;

  const record = h("button.primary", { type: "button", title: "Record a meeting (Ctrl+R)", onclick: () => startRecording() },
    h("span.dot"), "Record");
  const startRecording = () => {
    if (state.recording) nav.open({ kind: "draft", id: state.recording.id });
    else nav.open(null, { record: true });
  };

  const scroller = h("main.scroll", {},
    h("div.home", {},
      h("div.home-head", {}, h("h1", {}, "Meetings"),
        h("div.home-actions", {},
          h("button.secondary", { type: "button", title: "New note (Ctrl+N)", onclick: () => nav.open(null) }, icon("plus"), "New note"),
          record)),
      h("label.search", {}, icon("search"), search),
      list));

  // While recording, a bar that leads back to the note.
  const time = h("span.clock");
  const dock = h("div.dock", {},
    h("button.pill", { type: "button", onclick: () => startRecording() }, h("span.dot.live"), time, "Back to your note"));
  const drawDock = () => {
    dock.hidden = !state.recording;
    record.hidden = Boolean(state.recording);
    if (state.recording) time.textContent = clock(Date.now() / 1000 - state.recording.started);
  };
  const ticking = setInterval(drawDock, 500);
  drawDock();

  const move = (step) => {
    const rows = [...list.querySelectorAll("button.row")];
    const at = rows.indexOf(document.activeElement);
    if (at + step < 0) search.focus();
    else rows[Math.min(at + step, rows.length - 1)]?.focus();
  };

  return {
    el: h("div.page", {}, h("header.bar", {}, h("span.name", {}, "Omascribe"), themeButton()), scroller, dock),
    async ready() {
      await refresh();
      scroller.scrollTop = state.homeScroll;
      list.querySelector(`[data-id="${CSS.escape(state.lastOpened ?? "")}"]`)?.focus({ preventScroll: true });
    },
    leave: async () => { state.homeScroll = scroller.scrollTop; return true; },
    destroy: () => clearInterval(ticking),
    on(event) {
      if (event.type === "recording") drawDock();
      if (["recording", "jobs", "finished"].includes(event.type)) refresh();
    },
    keys: {
      ArrowDown: () => move(1),
      ArrowUp: () => move(-1),
      get Delete() {
        const item = shown.find((i) => i.kind !== "job" && i.id === document.activeElement?.dataset?.id);
        if (!item || item.recording || item.job?.state === "running") return undefined; // in the search box it's just a key
        return async () => {
          const rows = [...list.querySelectorAll("button.row")];
          const next = rows[rows.indexOf(document.activeElement) + 1] ?? rows.at(-2);
          if (!(await deleteNote(item))) return;
          next?.focus();
          refresh();
        };
      },
      Escape: () => { search.value = state.query = ""; refresh(); search.focus(); },
      search: () => search.select(),
      record: startRecording,
    },
  };
}
