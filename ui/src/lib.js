/** Call a method on the Python side (gui/window.py, class Api). */
export async function api(method, args = {}) {
  const raw = await window.webkit.messageHandlers.api.postMessage(JSON.stringify({ method, args }));
  const answer = JSON.parse(raw);
  if (answer.error !== undefined) throw new Error(answer.error);
  return answer.ok;
}

/** h("button.primary", { onclick }, "Text", child…). Text is never parsed as HTML. */
export function h(spec, props = {}, ...children) {
  const [tag, ...classes] = spec.split(".");
  const el = document.createElement(tag || "div");
  if (classes.length) el.className = classes.join(" ");
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key in el && typeof value !== "string") el[key] = value;
    else el.setAttribute(key, value === true ? "" : value);
  }
  el.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return el;
}

const ICONS = {
  back: "M15 5l-7 7 7 7",
  search: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM20 20l-4-4",
  plus: "M12 5v14M5 12h14",
  trash: "M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13",
  close: "M6 6l12 12M18 6L6 18",
  transcript: "M4 10v4M8 6v12M12 9v6M16 4v16M20 10v4",
  sun: "M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8zM12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.4 1.4M17.6 17.6L19 19M5 19l1.4-1.4M17.6 6.4L19 5",
  stop: "M7 7h10v10H7z",
  retry: "M4 12a8 8 0 1 1 2.5 5.8M4 12V7M4 12h5",
  settings: "M4 7h10M18 7h2M4 17h2M10 17h10M16 4.8a2.2 2.2 0 1 0 0 4.4 2.2 2.2 0 0 0 0-4.4zM8 14.8a2.2 2.2 0 1 0 0 4.4 2.2 2.2 0 0 0 0-4.4z",
  moon: "M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5z",
};

export function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.classList.add("icon");
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}

/** "system", "light" or "dark" */
export async function setAppearance(value) {
  document.documentElement.dataset.theme = await api("set_appearance", { value });
  window.__BOOT__.appearance = value;
}

/** A round button that flips between light and dark. */
export function themeButton() {
  const button = h("button.quiet.square", {
    type: "button",
    onclick: async () => {
      await setAppearance(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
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

const toasts = h("div.toasts", { role: "status" });
document.body.append(toasts);
export function toast(message, ms = 6000) {
  const el = h("div.toast", {}, h("span", {}, message),
    h("button", { type: "button", "aria-label": "Dismiss", onclick: () => el.remove() }, icon("close")));
  toasts.append(el);
  setTimeout(() => el.remove(), ms);
}

/** A yes/no question. Escape is "no". */
export function ask(title, text, yes, no) {
  return new Promise((resolve) => {
    const dialog = h("dialog", { "aria-label": title, onclose: () => { dialog.remove(); resolve(dialog.returnValue === "yes"); } },
      h("h2", {}, title), h("p", {}, text),
      h("div.dialog-buttons", {},
        h("button.secondary", { type: "button", onclick: () => dialog.close("no") }, no),
        h("button.primary", { type: "button", onclick: () => dialog.close("yes") }, yes)));
    document.body.append(dialog);
    dialog.showModal();
  });
}

/** Ask, then move a note to the Trash. True when it's gone. */
export async function deleteNote(note) {
  const draft = note.kind === "draft";
  const what = draft ? "The note goes to the Trash." : "The note and its transcript go to the Trash.";
  const audio = !draft || note.audio ? " The recording stays in your recordings folder." : "";
  if (!(await ask(`Delete “${note.title || "Untitled note"}”?`, what + audio, "Delete", "Cancel"))) return false;
  try {
    await api("delete", { kind: note.kind, id: note.id });
    return true;
  } catch (error) {
    toast(`The note wasn't deleted. ${error.message}`);
    return false;
  }
}

/** 3:07 or 1:02:07 */
export function clock(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  const pad = (n) => String(n).padStart(2, "0");
  const hours = Math.floor(s / 3600);
  return `${hours ? `${hours}:${pad(Math.floor(s / 60) % 60)}` : Math.floor(s / 60)}:${pad(s % 60)}`;
}

/** "Transcribing audio with Whisper base" → "Transcribing audio" */
export function jobLabel(job) {
  if (job.state === "running") return (job.stage || "Preparing").split(" with ")[0];
  return job.state === "failed" ? "Couldn't be processed" : "Processing was interrupted";
}

const startOfDay = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate());

export function dayLabel(iso) {
  const date = new Date(iso);
  const days = Math.round((startOfDay(new Date()) - startOfDay(date)) / 864e5);
  if (days === 0) return "Today";
  if (days === 1) return "Yesterday";
  const options = { weekday: "long", month: "long", day: "numeric" };
  if (date.getFullYear() !== new Date().getFullYear()) options.year = "numeric";
  return date.toLocaleDateString("en-US", options);
}

export const timeLabel = (iso) =>
  new Date(iso).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" });

export function durationLabel(seconds) {
  const minutes = Math.max(1, Math.round(seconds / 60));
  if (minutes < 60) return `${minutes} min`;
  const rest = minutes % 60;
  return `${Math.floor(minutes / 60)} h${rest ? ` ${rest} min` : ""}`;
}
