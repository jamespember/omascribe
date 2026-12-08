import { createEditor, keepsEverything, toMarkdown } from "./editor.js";
import { api, ask, clock, dayLabel, deleteNote, durationLabel, h, icon, jobLabel, themeButton, timeLabel, toast } from "./lib.js";
import { state } from "./state.js";

const SAVE_DELAY = 400;

/** One note: a draft (which may be recording or processing) or a saved meeting. */
export function notePage(nav, note, { record = false } = {}) {
  const draft = note.kind === "draft";
  const status = h("span.status", { role: "status" });
  const isRecording = () => draft && note.id !== null && state.recording?.id === note.id;
  let gone = false; // deleted, or replaced by its finished meeting
  let starting = false;

  // -- title and text ------------------------------------------------------

  const title = h("textarea.title", {
    rows: "1", placeholder: "Untitled note", "aria-label": "Title", spellcheck: "false",
    oninput: () => { fit(); changed(); },
    onkeydown: (event) => {
      if (event.key === "Enter" || (event.key === "ArrowDown" && title.selectionEnd === title.value.length)) {
        event.preventDefault();
        (mine ?? ai)?.editor.commands.focus("start");
      }
    },
  });
  title.value = note.title;
  const fit = () => {
    title.style.height = "auto";
    title.style.height = `${title.scrollHeight}px`;
  };

  const content = h("div.content", {
    onclick: (event) => {
      const link = event.target.closest("a[href]");
      if (!link) return;
      event.preventDefault();
      if (event.ctrlKey) api("open_link", { url: link.getAttribute("href") });
    },
  });

  /** { editor, saved }: saved is the text as last written, in the editor's own spelling. */
  function section(className, markdown, label, placeholder) {
    const element = h(`div.${className}`);
    content.append(element);
    const editor = createEditor({ element, markdown, label, placeholder, onChange: () => changed() });
    if (!draft && !keepsEverything(editor, markdown)) {
      editor.setEditable(false, false); // without an update event
      element.before(h("p.locked", {}, "This part uses formatting Omascribe can't edit without losing some of it. You can change it in Obsidian."));
    }
    return { editor, saved: toMarkdown(editor) };
  }
  const mine = section("mine", note.mine, "Your notes", draft ? "Write notes…" : "Add your own notes…");
  const ai = note.ai ? section("ai", note.ai, "AI notes") : null;

  // -- saving: one at a time, and the last edit always wins ------------------

  let timer = null;
  let saving = null;
  let savedTitle = title.value;
  let conflict = false;
  const changed = () => {
    if (!conflict) status.textContent = "";
    clearTimeout(timer);
    timer = setTimeout(save, SAVE_DELAY);
  };

  /** Write what differs from the last save. True when nothing is left unsaved. */
  async function save({ create = false } = {}) {
    clearTimeout(timer);
    while (saving) await saving;
    if (gone) return true;
    const text = { title: title.value, mine: toMarkdown(mine.editor), ai: ai && toMarkdown(ai.editor) };
    const edited = {
      title: text.title !== savedTitle,
      mine: text.mine !== mine.saved,
      ai: ai !== null && text.ai !== ai.saved,
    };
    if (!edited.title && !edited.mine && !edited.ai && !(create && !note.id)) return true;
    if (conflict) return false;
    let done;
    saving = new Promise((resolve) => { done = resolve; });
    try {
      if (draft) {
        note.id = (await api("save_draft", { id: note.id, title: text.title, body: text.mine })).id;
        state.lastOpened = note.id;
      } else {
        const args = { id: note.id, version: note.version };
        if (edited.title) args.title = text.title;
        if (edited.mine) args.mine = text.mine;
        if (edited.ai) args.ai = text.ai;
        const result = await api("save_meeting", args);
        if (result.conflict) {
          conflict = true;
          showConflict();
          return false;
        }
        note.version = result.version;
      }
      savedTitle = text.title;
      mine.saved = text.mine;
      if (ai) ai.saved = text.ai;
      status.textContent = "Saved";
      drawActions();
      return true;
    } catch (error) {
      status.textContent = `Not saved: ${error.message}`;
      return false;
    } finally {
      saving = null;
      done();
    }
  }

  function showConflict() {
    status.replaceChildren("Changed outside Omascribe, so this isn't saved. ",
      h("button.link", {
        type: "button",
        onclick: async () => {
          if (await ask("Load the newer version?", "Your unsaved changes on this page will be lost. Copy anything you want to keep first.", "Load it", "Not yet")) {
            gone = true;
            nav.open(note);
          }
        },
      }, "Load the newer version"));
  }

  async function leave() {
    if (await save()) return true;
    // Never trap someone on a page that can't save.
    return ask("Your last changes aren't saved", conflict ? "The note was changed outside Omascribe." : status.textContent, "Leave without saving", "Stay here");
  }

  // -- top right: delete or discard -------------------------------------------

  const actions = h("span.actions");
  function drawActions() {
    const button = (label, onclick) => h("button.quiet", { type: "button", onclick }, icon("trash"), label);
    const busy = note.job?.state === "running" || starting || state.recording?.stopping;
    actions.replaceChildren();
    if (!note.id || (draft && busy && !isRecording())) return;
    if (isRecording()) {
      if (!state.recording.stopping) {
        actions.append(button("Discard recording", async () => {
          if (!(await ask("Discard this recording?", "The audio will be deleted. Your written notes stay.", "Discard", "Cancel"))) return;
          try {
            await api("discard");
          } catch (error) {
            toast(error.message);
          }
        }));
      }
    } else {
      actions.append(button("Delete", async () => {
        await save(); // so the copy in the Trash is complete, and no save follows
        if (!(await deleteNote({ ...note, title: title.value }))) return;
        gone = true;
        clearTimeout(timer);
        nav.home();
      }));
    }
  }

  // -- transcript panel ----------------------------------------------------------

  const panelBody = h("div.transcript-body", { tabindex: "0" });
  const panelTitle = h("h2", {}, "Transcript");
  const panel = h("aside.transcript", { "aria-label": "Transcript" },
    h("div.transcript-head", {}, panelTitle,
      h("button.quiet.square", { type: "button", "aria-label": "Close transcript", onclick: () => toggleTranscript(false) }, icon("close"))),
    panelBody);
  const isOpen = () => el.classList.contains("with-transcript");
  const line = (item) =>
    h(item.final === false ? "p.partial" : "p", {}, h("span.stamp", {}, item.time), item.speaker && h("b", {}, `${item.speaker} `), item.text);

  let drawn = null; // what the panel shows, so live updates only touch the end
  function drawPanel(from = 0) {
    if (!isOpen()) { drawn = null; return; }
    const live = isRecording();
    const lines = live ? state.live : note.transcript;
    panelTitle.textContent = live || draft ? "Live transcript" : "Transcript";
    const follow = live && panelBody.scrollTop + panelBody.clientHeight >= panelBody.scrollHeight - 40;
    if (live && !lines.length) {
      drawn = null;
      panelBody.replaceChildren(state.recording.live
        ? h("p.hint", {}, state.liveStatus || "Listening…")
        : h("div.hint", {}, h("p", {}, "The live transcript is off. It runs on this computer and is free. The first time, it downloads a speech model of about 100 MB."),
            h("button.secondary", { type: "button", onclick: turnOnLive }, "Turn on live transcript")));
      return;
    }
    if (drawn !== "lines") { panelBody.replaceChildren(); from = 0; }
    drawn = "lines";
    while (panelBody.children.length > from) panelBody.lastElementChild.remove();
    panelBody.append(...lines.slice(from).map(line));
    if (follow) panelBody.scrollTop = panelBody.scrollHeight;
  }
  async function turnOnLive(event) {
    event.currentTarget.disabled = true;
    try {
      await api("enable_live");
    } catch (error) {
      toast(error.message);
    }
  }
  function toggleTranscript(want = !isOpen()) {
    if (want && !isRecording() && !note.transcript.length) return;
    el.classList.toggle("with-transcript", want);
    drawPanel();
    if (want && isRecording()) panelBody.scrollTop = panelBody.scrollHeight;
    drawDock();
  }

  // -- the bar at the bottom -----------------------------------------------------

  const dock = h("div.dock");
  const time = h("span.clock");
  const bars = { mic: h("i"), system: h("i") };
  const meter = h("span.meter", { title: "Your microphone and the call's sound" }, bars.mic, bars.system);
  const transcriptButton = () =>
    h("button.quiet", { type: "button", "aria-pressed": String(isOpen()), title: "Transcript (Ctrl+T)", onclick: () => toggleTranscript() }, icon("transcript"), "Transcript");
  const tickClock = () => {
    if (state.recording) time.textContent = clock(Date.now() / 1000 - state.recording.started);
  };

  function drawDock() {
    tickClock();
    const recording = isRecording() ? state.recording : null;
    const parts = [];
    if (starting) {
      parts.push(h("div.pill", {}, h("span.spinner"), "Starting…"));
    } else if (recording?.stopping) {
      parts.push(h("div.pill", {}, h("span.spinner"), "Saving the recording…"));
    } else if (recording) {
      if (recording.silence) {
        parts.push(h("div.pill.warning", { role: "alert" }, `No sound for ${clock(recording.silence.silent)}. Stopping in ${recording.silence.remaining} s.`,
          h("button.secondary", { type: "button", onclick: () => api("keep_recording") }, "Keep recording")));
      }
      parts.push(h("div.pill.recorder", {}, h("span.dot.live"), time, meter, transcriptButton(),
        h("button.stop", { type: "button", title: "Stop recording (Ctrl+R)", onclick: stop }, icon("stop"), "Stop")));
    } else if (draft && note.audio && state.recording) {
      parts.push(h("div.pill", { role: "status" }, note.job?.state === "running" && h("span.spinner"),
        note.job ? `${jobLabel(note.job)}${note.job.state === "running" ? "…" : "."}` : "This recording isn't a note yet."));
      parts.push(h("button.pill", { type: "button", onclick: () => nav.open({ kind: "draft", id: state.recording.id }) },
        h("span.dot.live"), "Recording another note"));
    } else if (draft && note.job?.state === "running") {
      parts.push(h("div.pill", { role: "status" }, h("span.spinner"), `${jobLabel(note.job)}…`, note.transcript.length > 0 && transcriptButton()),
        recordNextButton());
    } else if (draft && note.audio) {
      parts.push(h("div.pill", {}, note.job ? `${jobLabel(note.job)}.` : "This recording isn't a note yet.",
        h("button.secondary", { type: "button", title: note.job?.error || "", onclick: retry }, icon("retry"), note.job ? "Try again" : "Make the note")),
        recordNextButton());
    } else if (draft && state.recording) {
      parts.push(h("button.pill", { type: "button", onclick: () => nav.open({ kind: "draft", id: state.recording.id }) },
        h("span.dot.live"), "Recording another note"));
    } else if (draft) {
      parts.push(h("button.pill", { type: "button", title: "Record (Ctrl+R)", onclick: start }, h("span.dot"), "Start recording"));
    } else if (note.transcript.length && !isOpen()) {
      parts.push(h("button.pill", { type: "button", title: "Transcript (Ctrl+T)", onclick: () => toggleTranscript() }, icon("transcript"), "Transcript"));
    }
    dock.replaceChildren(...parts);
  }

  /** This note is being made in the background; the next meeting needn't wait. */
  const recordNextButton = () =>
    h("button.pill", { type: "button", title: "Record the next meeting in a new note (Ctrl+R)", onclick: () => nav.record() },
      h("span.dot"), "Record next meeting");

  async function start() {
    if (starting || state.recording || note.audio) return;
    starting = true;
    state.live = [];
    state.liveStatus = "";
    drawDock();
    try {
      if (!(await save({ create: true }))) throw new Error("Recording didn't start because the note couldn't be saved.");
      await api("start", { id: note.id });
      state.recording ??= await api("recording");
    } catch (error) {
      toast(error.message, 12000);
    }
    starting = false;
    redraw();
  }
  async function stop() {
    await save(); // so the summary is made from everything written
    try {
      await api("stop");
    } catch (error) {
      toast(error.message);
    }
  }
  async function retry(event) {
    event.currentTarget.disabled = true;
    await save();
    try {
      await api("retry", { kind: "draft", id: note.id });
    } catch (error) {
      toast(error.message);
      drawDock();
    }
  }
  const redraw = () => { drawActions(); drawDock(); drawPanel(); };

  /** Re-read what isn't typed here: the recording and its processing. */
  async function refreshJob() {
    if (!draft || !note.id || gone) return;
    try {
      const fresh = await api("get", { kind: "draft", id: note.id });
      const { audio, job, transcript } = fresh;
      Object.assign(note, { audio, job, transcript });
      redraw();
    } catch {
      // It just became a meeting; "finished" is on its way.
    }
  }

  // -- page ------------------------------------------------------------------------

  const meta = [dayLabel(note.when), timeLabel(note.when), note.duration && durationLabel(note.duration), ...note.tags]
    .filter(Boolean).join("  ·  ");
  const el = h("div.page", {},
    h("header.bar", {},
      h("button.quiet", { type: "button", title: "Back (Esc)", onclick: nav.home }, icon("back"), "Meetings"),
      h("span.bar-end", {}, status, actions, themeButton())),
    h("div.body", {}, h("main.scroll", {}, h("article.note", {}, title, h("p.meta", {}, meta), content)), panel),
    dock);
  const ticking = setInterval(tickClock, 500);

  return {
    el,
    ready() {
      fit();
      document.fonts.ready.then(fit);
      window.addEventListener("resize", fit);
      redraw();
      if (draft && note.id) mine.editor.commands.focus("end");
      else if (draft) title.focus();
      if (record) start();
    },
    leave,
    destroy() {
      gone = true;
      clearTimeout(timer);
      clearInterval(ticking);
      window.removeEventListener("resize", fit);
      mine.editor.destroy();
      ai?.editor.destroy();
    },
    async on(event) {
      if (event.type === "levels") {
        // Speech peaks are small numbers; a square root makes them visible.
        for (const leg of ["mic", "system"]) bars[leg].style.transform = `scaleY(${Math.max(0.12, Math.sqrt(event[leg]))})`;
      } else if (event.type === "live") {
        if (isRecording()) drawPanel(event.from);
      } else if (event.type === "live-status") {
        if (isRecording() && !state.live.length) drawPanel();
      } else if (event.type === "recording") {
        drawActions();
        drawDock();
        if (!event.recording) await refreshJob();
        else if (drawn === null) drawPanel();
      } else if (event.type === "jobs") {
        await refreshJob();
      } else if (event.type === "finished" && draft && event.draft === note.id) {
        nav.open({ kind: "meeting", id: event.meeting });
      }
    },
    keys: {
      Escape: () => (isOpen() ? toggleTranscript(false) : nav.home()),
      transcript: () => toggleTranscript(),
      // Ctrl+R records here when this note can be recorded, else in a new note.
      record: () => { if (isRecording()) stop(); else if (draft && !note.audio && !state.recording) start(); else nav.record(); },
    },
  };
}
