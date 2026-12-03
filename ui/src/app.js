import "@fontsource-variable/newsreader/wght.css";
import "@fontsource-variable/figtree/wght.css";
import "./app.css";
import { createEditor } from "./editor.js";
import { api, dayLabel, durationLabel, h, icon, timeLabel } from "./lib.js";

const root = document.getElementById("app");
const SAVE_DELAY = 400;

let page = null; // { leave(): Promise<boolean>, keys: {…} }
let query = "";
let homeScroll = 0;
let lastOpened = null;

async function show(build) {
  if (page && !(await page.leave())) return;
  page?.destroy?.();
  page = build();
  root.replaceChildren(page.el);
  page.ready?.();
}

// -- shared pieces ---------------------------------------------------------

function themeButton() {
  const button = h("button.quiet.square", {
    type: "button",
    onclick: async () => {
      const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
      document.documentElement.dataset.theme = await api("set_appearance", { value: next });
      draw();
    },
  });
  const draw = () => {
    const dark = document.documentElement.dataset.theme === "dark";
    const label = dark ? "Switch to light" : "Switch to dark";
    button.replaceChildren(icon(dark ? "sun" : "moon"));
    button.title = label;
    button.setAttribute("aria-label", label);
  };
  draw();
  return button;
}

// -- home ------------------------------------------------------------------

function home() {
  const list = h("div.days");
  let latest = 0;

  const row = (item) =>
    h("button.row", { type: "button", "data-id": item.id, onclick: () => open(item) },
      h("span.row-main", {},
        h("span.row-title", {}, item.title || "Untitled note"),
        h("span.row-snippet", {}, item.snippet || "Nothing written yet")),
      h("span.row-side", {},
        h("span", {}, timeLabel(item.when)),
        h("span", {}, item.kind === "draft" ? "Draft" : item.duration ? durationLabel(item.duration) : "")));

  async function refresh() {
    const turn = ++latest;
    let items;
    try {
      items = await api("list", { query });
    } catch (error) {
      list.replaceChildren(h("p.empty", {}, `Your meetings couldn't be loaded. ${error.message}`));
      return;
    }
    if (turn !== latest) return; // a newer search has started
    const days = new Map();
    for (const item of items) {
      const label = dayLabel(item.when);
      days.set(label, [...(days.get(label) ?? []), item]);
    }
    list.replaceChildren(
      ...[...days].map(([label, group]) => h("section", {}, h("h2", {}, label), ...group.map(row))),
    );
    if (!items.length) {
      list.append(h("p.empty", {}, query.trim()
        ? `No meetings mention “${query.trim()}”.`
        : "No meetings yet. Start a note and it will show up here."));
    }
  }

  const search = h("input", {
    type: "search", placeholder: "Search meetings", "aria-label": "Search meetings", spellcheck: "false",
    oninput: () => { query = search.value; refresh(); },
  });
  search.value = query;

  const scroller = h("main.scroll", {},
    h("div.home", {},
      h("div.home-head", {}, h("h1", {}, "Meetings"),
        h("button.primary", { type: "button", title: "New note (Ctrl+N)", onclick: () => open(null) }, icon("plus"), "New note")),
      h("label.search", {}, icon("search"), search),
      list));

  const move = (step) => {
    const rows = [...list.querySelectorAll(".row")];
    const at = rows.indexOf(document.activeElement);
    if (at + step < 0) search.focus();
    else rows[Math.min(at + step, rows.length - 1)]?.focus();
  };

  return {
    el: h("div.page", {}, h("header.bar", {}, h("span.name", {}, "Omascribe"), themeButton()), scroller),
    async ready() {
      await refresh();
      scroller.scrollTop = homeScroll;
      list.querySelector(`[data-id="${CSS.escape(lastOpened ?? "")}"]`)?.focus({ preventScroll: true });
    },
    leave: async () => { homeScroll = scroller.scrollTop; return true; },
    keys: {
      ArrowDown: () => move(1),
      ArrowUp: () => move(-1),
      Escape: () => { search.value = query = ""; refresh(); search.focus(); },
      search: () => search.select(),
    },
  };
}

async function open(item) {
  let note = { id: null, kind: "draft", title: "", when: new Date().toISOString(), mine: "", ai: "", transcript: [], duration: 0, tags: [] };
  if (item) {
    try {
      note = await api("get", { kind: item.kind, id: item.id });
    } catch (error) {
      toast(error.message);
      return;
    }
  }
  lastOpened = note.id;
  await show(() => notePage(note));
}

// -- one meeting or draft --------------------------------------------------

function notePage(note) {
  const draft = note.kind === "draft";
  const editors = [];
  const status = h("span.status", { role: "status" });
  const goHome = () => show(home);

  // Saving: one save at a time, and the last edit always wins.
  let timer = null;
  let dirty = false;
  let saving = null;
  let deleted = false;
  const changed = () => {
    dirty = true;
    status.textContent = "";
    clearTimeout(timer);
    timer = setTimeout(save, SAVE_DELAY);
  };
  async function save() {
    clearTimeout(timer);
    if (saving) await saving;
    if (!dirty || deleted) return true;
    dirty = false;
    saving = api("save_draft", { id: note.id, title: title.value, body: editors[0].getMarkdown() });
    try {
      note.id = (await saving).id;
      lastOpened = note.id;
      if (remove) remove.hidden = false;
      if (!dirty) status.textContent = "Saved";
      return true;
    } catch (error) {
      dirty = true;
      status.textContent = `Not saved: ${error.message}`;
      return false;
    } finally {
      saving = null;
    }
  }

  const title = draft
    ? h("textarea.title", {
        rows: "1", placeholder: "Untitled note", "aria-label": "Title", spellcheck: "false",
        oninput: () => { fit(); changed(); },
        onkeydown: (event) => {
          if (event.key === "Enter" || (event.key === "ArrowDown" && title.selectionEnd === title.value.length)) {
            event.preventDefault();
            editors[0].commands.focus("start");
          }
        },
      })
    : h("h1.title", {}, note.title);
  if (draft) title.value = note.title;
  const fit = () => {
    title.style.height = "auto";
    title.style.height = `${title.scrollHeight}px`;
  };

  let armed = null;
  const remove = draft && h("button.quiet", {
    type: "button", hidden: !note.id,
    onclick: async () => {
      if (!armed) {
        remove.replaceChildren(icon("trash"), "Delete this note?");
        remove.classList.add("danger");
        armed = setTimeout(disarm, 4000);
        return;
      }
      clearTimeout(armed);
      deleted = true;
      clearTimeout(timer);
      try {
        if (saving) await saving.catch(() => {});
        await api("delete_draft", { id: note.id });
        goHome();
      } catch (error) {
        deleted = false;
        disarm();
        toast(error.message);
      }
    },
  }, icon("trash"), "Delete");
  const disarm = () => {
    armed = null;
    remove.classList.remove("danger");
    remove.replaceChildren(icon("trash"), "Delete");
  };

  // Content: your own words in ink, what the AI wrote in grey.
  const content = h("div.content", {
    onclick: (event) => {
      const link = event.target.closest("a[href]");
      if (!link) return;
      event.preventDefault();
      if (!draft || event.ctrlKey) api("open_link", { url: link.getAttribute("href") });
    },
  });
  const mount = (className, options) => {
    const element = h(`div.${className}`);
    content.append(element);
    editors.push(createEditor({ element, ...options }));
  };
  if (draft) mount("mine", { markdown: note.mine, placeholder: "Write notes…", label: "Notes", onChange: changed });
  else {
    if (note.mine) mount("mine", { markdown: note.mine, editable: false });
    if (note.ai) mount("ai", { markdown: note.ai, editable: false });
    if (!note.mine && !note.ai) content.append(h("p.empty", {}, "This meeting has no notes."));
  }

  const meta = [dayLabel(note.when), timeLabel(note.when), note.duration && durationLabel(note.duration), ...note.tags]
    .filter(Boolean).join("  ·  ");

  // Transcript: a side panel, built the first time it's opened.
  let panel = null;
  const transcriptButton = h("button.pill", {
    type: "button", "aria-expanded": "false", title: "Transcript (Ctrl+T)", onclick: () => toggleTranscript(),
  }, icon("transcript"), "Transcript");
  function toggleTranscript(want = !el.classList.contains("with-transcript")) {
    if (!note.transcript.length) return;
    if (!panel) {
      panel = h("aside.transcript", { "aria-label": "Transcript" },
        h("div.transcript-head", {}, h("h2", {}, "Transcript"),
          h("button.quiet.square", { type: "button", "aria-label": "Close transcript", onclick: () => toggleTranscript(false) }, icon("close"))),
        h("div.transcript-body", { tabindex: "0" }, note.transcript.map((line) =>
          h("p", {}, h("span.stamp", {}, line.time), line.speaker && h("b", {}, `${line.speaker} `), line.text))));
      body.append(panel);
    }
    el.classList.toggle("with-transcript", want);
    transcriptButton.setAttribute("aria-expanded", String(want));
  }

  const dock = h("div.dock", {}, draft
    ? h("button.pill", { type: "button", disabled: true }, h("span.dot"), "Recording isn't in this prototype yet")
    : note.transcript.length > 0 && transcriptButton);

  const body = h("div.body", {},
    h("main.scroll", {}, h("article.note", {}, title, h("p.meta", {}, meta), content)));
  const el = h("div.page", {},
    h("header.bar", {},
      h("button.quiet", { type: "button", title: "Back (Esc)", onclick: goHome }, icon("back"), "Meetings"),
      h("span.bar-end", {}, status, remove, themeButton())),
    body, dock.childNodes.length > 0 && dock);

  return {
    el,
    ready() {
      if (!draft) return;
      fit();
      if (note.id) editors[0].commands.focus("end");
      else title.focus();
      window.addEventListener("resize", fit);
      document.fonts.ready.then(fit);
    },
    leave: save,
    destroy() {
      clearTimeout(armed);
      window.removeEventListener("resize", fit);
      editors.forEach((editor) => editor.destroy());
    },
    keys: {
      Escape: () => (el.classList.contains("with-transcript") ? toggleTranscript(false) : goHome()),
      transcript: () => toggleTranscript(),
    },
  };
}

// -- window-wide -----------------------------------------------------------

let toastTimer;
function toast(message) {
  document.querySelector(".toast")?.remove();
  const el = h("div.toast", { role: "alert" }, message);
  document.body.append(el);
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.remove(), 5000);
}

document.addEventListener("keydown", (event) => {
  if (event.isComposing) return;
  const ctrl = event.ctrlKey && !event.altKey && !event.shiftKey;
  const typing = event.target.closest("input, textarea, [contenteditable=true]");
  const run = (action) => { if (action) { event.preventDefault(); action(); } };
  if (ctrl && event.key === "n") run(() => open(null));
  else if (ctrl && event.key === "t") run(page?.keys.transcript);
  else if (ctrl && (event.key === "q" || event.key === "w")) run(window.omascribeClose);
  else if ((ctrl && (event.key === "k" || event.key === "f")) || (event.key === "/" && !typing)) run(page?.keys.search);
  else if (!event.ctrlKey && !event.altKey && !event.shiftKey) run(page?.keys[event.key]);
});

/** Called by the window when it's asked to close: save first. */
window.omascribeClose = async () => {
  if (!page || (await page.leave())) api("close");
};

show(home);
