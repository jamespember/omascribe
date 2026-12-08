import { api, h, icon, setAppearance, toast } from "./lib.js";

/** Draws what gui/settings.py describes. Every change is saved straight away. */
export function settingsPage(nav) {
  const status = h("span.status", { role: "status" });
  const body = h("div.settings");
  let pending = {}; // choices waiting for an API key before they can be saved

  async function change(changes) {
    status.textContent = "";
    try {
      const page = await api("change_settings", { changes: { ...pending, ...changes } });
      pending = page.pending ?? {};
      draw(page);
      if (page.pending) body.querySelector("input[data-required]")?.focus();
      else status.textContent = "Saved";
    } catch (error) {
      toast(`That wasn't saved. ${error.message}`, 10000);
      load(); // back to what's really set
    }
  }

  function control(field, id) {
    const described = field.hint || field.required ? `${id}-hint` : null;
    if (field.type === "select") {
      const numeric = typeof field.value === "number";
      const select = h("select", { id, "aria-describedby": described, onchange: () => (field.save ?? ((v) => change({ [field.key]: v })))(numeric ? Number(select.value) : select.value) },
        field.options.map((o) => h("option", { value: String(o.value), disabled: o.disabled, selected: o.value === field.value }, o.label)));
      return h("span.select", {}, select);
    }
    if (field.type === "toggle") {
      return h("input.switch", { id, type: "checkbox", role: "switch", checked: field.value, "aria-describedby": described,
        onchange: (event) => change({ [field.key]: event.target.checked }) });
    }
    if (field.type === "secret") {
      const input = h("input.text", { id, type: "password", autocomplete: "off", spellcheck: "false", "aria-describedby": described,
        "data-required": field.required, placeholder: field.saved ? "Saved. Paste a new one to replace it" : "Paste your key" });
      return h("form.with-button", { onsubmit: (event) => { event.preventDefault(); if (input.value.trim()) change({ [field.key]: input.value }); } },
        input, h("button.secondary", { type: "submit" }, "Save key"));
    }
    if (field.type === "calendars") {
      const input = h("input.text", { id, type: "url", autocomplete: "off", spellcheck: "false", "aria-describedby": described,
        placeholder: "https://… .ics" });
      return h("div.calendars", {},
        ...field.calendars.map((calendar) => h("span.with-button", {}, h("span.path", {}, calendar.label),
          h("button.secondary", { type: "button", "aria-label": `Remove ${calendar.label}`, onclick: () => change({ calendar_remove: calendar.index }) }, "Remove"))),
        h("form.with-button", { onsubmit: async (event) => {
          event.preventDefault();
          if (!input.value.trim()) return;
          const button = event.currentTarget.querySelector("button");
          button.disabled = true;
          status.textContent = "Reading the calendar…";
          await change({ calendar_add: input.value });
          button.disabled = false;
        } }, input, h("button.secondary", { type: "submit" }, "Add")));
    }
    return h("span.with-button", {}, h("span.path", { id, title: field.value }, field.value),
      h("button.secondary", {
        type: "button", "aria-label": `Change the ${field.label.toLowerCase()} folder`,
        onclick: () => api("choose_folder", { key: field.key, label: field.label }).catch((error) => toast(error.message)),
      }, "Change"));
  }

  function row(field) {
    const id = `set-${field.key}`;
    const hint = field.required ? "Needed before this can be saved." : field.hint;
    return h("div.setting", {},
      h("div.setting-text", {},
        h(field.type === "folder" ? "span" : "label", field.type === "folder" ? {} : { for: id }, field.label),
        hint && h("p", { id: `${id}-hint` }, hint)),
      control(field, id));
  }

  const appearance = () => ({
    title: "Appearance",
    fields: [{
      type: "select", key: "appearance", label: "Colours", value: window.__BOOT__.appearance,
      options: [["system", "Match Omarchy"], ["light", "Light"], ["dark", "Dark"]].map(([value, label]) => ({ value, label })),
      save: (value) => setAppearance(value).catch((error) => toast(error.message)),
    }],
  });

  function draw(page) {
    const focused = document.activeElement?.id;
    body.replaceChildren(...[...page.sections, appearance()].map((section) =>
      h("section", {}, h("h2", {}, section.title), h("div.card", {}, section.fields.map(row)))));
    if (focused) document.getElementById(focused)?.focus({ preventScroll: true });
  }

  async function load() {
    pending = {};
    try {
      draw(await api("settings"));
    } catch (error) {
      body.replaceChildren(h("p.empty", {}, `Your settings couldn't be loaded. ${error.message}`));
    }
  }

  return {
    el: h("div.page", {},
      h("header.bar", {}, h("button.quiet", { type: "button", title: "Back (Esc)", onclick: nav.home }, icon("back"), "Meetings"), status),
      h("main.scroll", {}, h("div.home", {}, h("h1", {}, "Settings"), body))),
    ready: load,
    leave: async () => true,
    on(event) {
      if (event.type === "settings") { draw(event.page); status.textContent = "Saved"; }
    },
    keys: { Escape: nav.home },
  };
}
