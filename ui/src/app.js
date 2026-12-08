import "@fontsource-variable/newsreader/wght.css";
import "@fontsource-variable/figtree/wght.css";
import "./app.css";
import { home } from "./home.js";
import { api, ask, h, toast } from "./lib.js";
import { notePage } from "./note.js";
import { settingsPage } from "./settings.js";
import { state } from "./state.js";

const root = document.getElementById("app");

/**
 * A page is { el, ready(), leave(): Promise<boolean>, destroy(), on(event), keys }.
 * leave() saves; false means it couldn't and the page should stay.
 */
let page = null;
let turn = 0;

async function show(build) {
  const mine = ++turn;
  if (page && !(await page.leave())) return false;
  let next;
  try {
    next = await build();
  } catch (error) {
    console.error(error);
    toast(`This page couldn't be opened. ${error.message}`);
  }
  if (!next || mine !== turn) return false;
  page?.destroy?.();
  page = next;
  root.replaceChildren(page.el);
  page.ready?.();
  return true;
}

const nav = {
  home: () => show(() => home(nav)),
  settings: () => show(() => settingsPage(nav)),
  /** Show the recording, or start one in a new note (titled after a calendar event, say). */
  record: ({ title = "" } = {}) =>
    (state.recording ? nav.open({ kind: "draft", id: state.recording.id }) : nav.open(null, { record: true, title })),
  /** Open an item from the list, or a new note when there is none. */
  open: (item, options = {}) =>
    show(async () => {
      let note = { id: null, kind: "draft", title: options.title ?? "", when: new Date().toISOString(), mine: "", ai: "", audio: "", job: null, transcript: [], duration: 0, tags: [] };
      if (item) {
        try {
          note = await api("get", { kind: item.kind, id: item.id });
        } catch (error) {
          toast(error.message);
          return null;
        }
      }
      state.lastOpened = note.id;
      return notePage(nav, note, options);
    }),
};

/** Everything the Python side reports; see gui/controller.py. */
window.omascribeEvent = (event) => {
  if (event.type === "recording") {
    state.recording = event.recording;
    if (!event.recording) state.live = [];
  } else if (event.type === "live") {
    state.live = [...state.live.slice(0, event.from), ...event.lines];
  } else if (event.type === "live-status") {
    state.liveStatus = event.message;
  } else if (event.type === "notice") {
    toast(event.message, 12000);
  }
  if (event.type === "go") go(event);
  else page?.on?.(event);
};

/** Somewhere the bar, the launcher or a command asked for. */
function go(place) {
  if (document.querySelector("dialog[open]")) return;
  if (place.to === "record") nav.record({ title: place.title });
  else if (place.to === "settings") nav.settings();
  else if (place.to === "note") nav.open({ kind: "meeting", id: place.id });
}

/** The window was asked to close: save, and never drop a recording silently. */
let closing = false;
window.omascribeClose = async () => {
  api("close_seen");
  if (closing) return;
  closing = true;
  try {
    if (page && !(await page.leave())) return;
    if (state.recording) {
      const stop = await ask("You're still recording", "Stop and turn it into a note? Omascribe finishes the note in the background.", "Stop and close", "Keep recording");
      if (!stop) return;
      await api("stop");
    }
    await api("close");
  } catch (error) {
    toast(error.message);
  } finally {
    closing = false;
  }
};

document.addEventListener("keydown", (event) => {
  if (event.isComposing || document.querySelector("dialog[open]")) return;
  const ctrl = event.ctrlKey && !event.altKey && !event.shiftKey;
  const typing = event.target.closest("input, textarea, [contenteditable=true]");
  const run = (action) => { if (action) { event.preventDefault(); action(); } };
  if (ctrl && event.key === "n") run(() => nav.open(null));
  else if (ctrl && event.key === "r") run(() => page?.keys.record?.());
  else if (ctrl && event.key === ",") run(nav.settings);
  else if (ctrl && event.key === "t") run(page?.keys.transcript);
  else if (ctrl && (event.key === "q" || event.key === "w")) run(window.omascribeClose);
  else if ((ctrl && (event.key === "k" || event.key === "f")) || (event.key === "/" && !typing)) run(page?.keys.search);
  else if (!event.ctrlKey && !event.altKey && !event.shiftKey) run(page?.keys[event.key]);
});

(async () => {
  try {
    state.recording = await api("recording");
    state.live = await api("live_lines");
  } catch (error) {
    toast(error.message);
  }
  await nav.home();
  const place = await api("ready");
  if (place) go(place);
})();
