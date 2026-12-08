# Omascribe

Meeting notes for Linux. Omascribe records your meeting, transcribes it, and writes up the notes, starting from whatever you typed while it was going on. Everything is saved as plain Markdown files, so it works well with Obsidian.

There's a **desktop window** and a **terminal app**. They share the same settings, notes and recordings, so use whichever you like. Omascribe works on its own, and has extra integration for [Omarchy](https://omarchy.org/).

![The list of meetings](screenshots/home.png)

| While recording | Afterwards |
|---|---|
| ![Writing notes next to a live transcript](screenshots/recording.png) | ![The finished note, with its transcript](screenshots/meeting.png) |

## What it does

- **Records any call.** It captures your microphone and your computer's sound, so it works with Zoom, Meet, Teams or anything else. No bot joins the meeting.
- **Transcribes on your computer** with Whisper, or in the cloud with AssemblyAI if you want speaker labels.
- **Writes the notes** with the AI you choose: Claude Code, Anthropic, OpenAI, OpenRouter, AssemblyAI, DeepInfra, GitHub Copilot, or Ollama on your own machine. You can also turn summaries off.
- **Shows a live transcript** while you record, free and offline.
- **Stops by itself** after a long silence, if you want it to.

## What leaves your computer

| | Stays on your computer | Sent to a service |
|---|---|---|
| Recordings | Always, unless you choose AssemblyAI | AssemblyAI gets the audio |
| Transcript | Made locally with Whisper (default) | |
| Live transcript | Made locally (default engine) | AssemblyAI gets the audio |
| Summary | With Ollama, or with summaries off (default) | Every other AI gets the transcript and your notes |

Recording people without telling them is illegal in some places. Ask first.

## Install

You need Linux with PipeWire or PulseAudio, and Python 3.10 or newer. Omascribe is developed and tested on Omarchy (Arch Linux). Other distributions should work, but are tested less.

**1. Install the system packages.**

```bash
# Arch / Omarchy
sudo pacman -S --needed git python ffmpeg libpulse webkit2gtk-4.1 base-devel

# Ubuntu / Debian (terminal app; see below for the desktop window)
sudo apt install git python3-venv ffmpeg pulseaudio-utils

# Fedora (terminal app; see below for the desktop window)
sudo dnf install git python3 ffmpeg-free pulseaudio-utils pipewire-utils
```

On Ubuntu, Debian and Fedora, the desktop window also needs GTK 3, WebKitGTK 4.1 (2.40 or newer) with its GObject introspection data, and what [PyGObject](https://pygobject.gnome.org/getting_started.html) needs to build: a C compiler and the Python, cairo and GObject introspection development packages.

**2. Download and set up Omascribe.**

```bash
git clone https://github.com/mistryb/omascribe.git
cd omascribe
./setup.sh
```

Setup creates a Python environment inside the folder, so keep the folder where it is afterwards. The download is several gigabytes, mostly PyTorch for Whisper. It then asks which AI should write your summaries. To use **Claude Code**, choose "Skip AI setup" and pick it in the app's settings.

If the desktop window can't run on your system, setup says why and installs the terminal app. Once you've added what's missing, run `integrations/desktop/install.sh`, followed on Omarchy by `integrations/omarchy/install.sh`.

On Omarchy, setup also adds `SUPER+M` to open Omascribe, and a bar widget with the recording timer, quick actions and recent meetings. It backs up your key bindings and bar layout before changing them.

**3. Check that it hears you.** Open **Omascribe** from your app launcher, or run `omascribe-desktop`. Play a video, click **Record**, say a few words and click **Stop**. The first time, it downloads the Whisper model (about 140 MB), then your note appears.

If `omascribe-desktop` isn't found, add `~/.local/bin` to your `PATH`.

### Choose where your notes go

Set your folders in **Settings → Folders**, for example to a folder in your Obsidian vault. Until you do, the desktop window uses `notes`, `recordings` and `transcripts` in your home folder, while the terminal app uses folders with those names wherever you start it.

Recordings are kept until you delete them. They're uncompressed, so expect several hundred megabytes an hour.

## The desktop window

Click **Record**, write what matters while people talk, and click **Stop**. Your notes and the transcript become a meeting in your notes folder.

| Key | Action |
|-----|--------|
| `Ctrl+R` | Record, or stop |
| `Ctrl+N` | New note |
| `Ctrl+T` | Show the transcript |
| `/` | Search |
| `Delete` | Delete the selected meeting |
| `Ctrl+,` | Settings |
| `Esc` | Back |
| `Ctrl+Q` | Close |

- **You don't have to wait.** While a meeting is being written up, you can keep typing in it or click **Record next meeting** (or press `Ctrl+R`). Meetings are processed one after another. If you close the window, it finishes in the background. The terminal app queues them the same way.
- **Saved meetings can be edited.** Only the part you edit changes in the Markdown file, and the first edit keeps a copy of the original in `~/.local/share/omascribe/originals`. If the file was changed elsewhere, such as in Obsidian, Omascribe won't overwrite it. Parts with formatting the editor can't keep, such as tables, are shown but can't be edited.
- **Deleted meetings go to the Trash**, with their transcript. The recording stays in your recordings folder.
- **Notes that aren't meetings yet** are in `~/.local/share/omascribe/drafts`.
- **For scripts and key bindings:** `omascribe-desktop --record`, `--settings` or `--open NOTE.md`. If the window is already open, it goes there.

## Reminders to record

Omascribe can offer to record when a meeting seems to begin. Turn these on in **Settings → Meetings**:

- **Ask to record when your camera turns on.** Video calls turn the camera on, so this catches meetings that aren't in a calendar.
- **Calendars.** Paste a calendar's secret address in iCal format (`.ics`). In Google Calendar it's under *Settings → your calendar → Integrate calendar*; in Outlook, under *Settings → Calendar → Shared calendars → Publish a calendar*. Today's meetings then show on the home page, with **Record** and **Join** buttons, and Omascribe offers to record each one a minute before it starts (you can change when). The note is named after the meeting.

Each offer is a notification with a **Record** button. Omascribe never records by itself, and stays quiet while it's already recording. A small background service, `omascribe-watch`, does the watching. It runs only while one of these is on, and `integrations/desktop/install.sh` installs it.

The calendar address lets anyone who has it read your calendar, so it's kept only in your settings file. Omascribe reads it every 10 minutes and sends nothing else anywhere.

## The terminal app

Run `omascribe`.

| Key | Action |
|-----|--------|
| `r` | Start recording |
| `i` | Import existing audio file (Zoom / Teams / voice memo) |
| `s` | Stop and process |
| `x` | Cancel recording |
| `o` | Open in editor |
| `e` | Edit title |
| `t` | View transcript |
| `T` | Manage tags |
| `d` | Delete |
| `R` | Retry an interrupted / failed transcription |
| `,` | Settings |
| `A` | Audio test |
| `q` | Quit |
| `j/k` or `↑↓` | Navigate |
| `/` | Search |
| `1` / `2` | Focus Meetings / Note pane |

While recording, write notes in the text area; the AI uses them as extra context.

Recordings being transcribed are listed at the top of the Meetings pane. If Omascribe is closed before one is finished, it stays listed as **Interrupted**: press `R` to transcribe it again, or `d` to dismiss it (the audio file is kept).

## Summaries

Pick the AI in **Settings → Summary** (in the terminal app: `,` → AI). An API key can be pasted there or set as an environment variable, such as `ANTHROPIC_API_KEY`. `./setup_cloud.sh` does the same from the command line.

For free, private summaries, install [Ollama](https://ollama.com/download/linux), run `ollama pull llama3.2:3b`, and pick Ollama. It's slower, and needs a fairly capable computer for long meetings.

These run Claude, with `ai_model: haiku | sonnet | opus`:

| `ai_provider` | Key | Notes |
|---|---|---|
| `assemblyai` | `ASSEMBLYAI_API_KEY` | AssemblyAI's LLM Gateway; the same key as cloud transcription below. Model access is enabled per account. |
| `deepinfra` | `DEEPINFRA_API_KEY` | DeepInfra's OpenAI-compatible API. |
| `claude-code` | none | Runs Claude Code headless (`claude -p`) with whatever account the local `claude` CLI is logged into — e.g. your Claude Pro/Max subscription. No tools, no MCP servers, no settings/hooks, nothing saved to session history. Also suggests a title (when you didn't type one) and adds a topic-by-topic **Discussion** section to the note. |

The first two are small subclasses of `OpenAICompatibleSummarizer` (a base URL, an env
var and a tier → model-id table), so another OpenAI-compatible host is a few
lines.

## Transcription

Whisper runs on your computer by default. Bigger models are more accurate and slower; change the model in Settings.

[AssemblyAI](https://www.assemblyai.com/) is faster and labels the speakers (`Speaker A:`, `Speaker B:`), which also helps the summary say who agreed to do what. It's a paid service, and your audio is uploaded to it. Choose it in Settings, with a key from your AssemblyAI account.

### Live transcript while recording

```yaml
live_transcription: true      # default false
live_engine: local            # local (default) | assemblyai
live_local_model: small       # small (~100 MB) | large (~440 MB)
```

Shows the transcript as the meeting happens, in a panel under your notes
(Settings → Live transcript). In combined mode the mic and system legs
are transcribed apart, so lines are labelled **You** and **Them**. The
recording is never affected if live transcription has a problem.

- **local** (free): runs NVIDIA streaming speech models on your CPU with
  [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx). No key, no torch, and
  audio never leaves the machine. The model downloads once (in the background,
  when you save the setting) to `~/.local/share/omascribe/models`. `small`
  uses about a tenth of a CPU core per leg; `large` about a third, and adds
  some punctuation. Needs the `live` extra (`setup.sh` installs it).
- **assemblyai**: streams audio to AssemblyAI's real-time API with the same
  AssemblyAI key, billed separately from the transcript made after you stop.
  Reconnects by itself if the connection drops.

It is a preview: the notes are still built from the full transcript made after
you stop. Finished lines are also saved next to the recording as
`<recording>.live.md`, so they survive a crash mid-meeting.

### Stop automatically after silence

```yaml
auto_stop_minutes: 10         # 0 (default) = never
```

Ends the recording by itself once neither the mic nor the system audio has
had sound for that long (Settings → Recording). A minute before stopping, the
recording view shows a countdown and a desktop notification; press **K**, or click **Keep recording** in the desktop window, to
keep recording. The meeting is then processed as usual, with the trailing
silence cut off first, so there are no minutes of nothing to upload or
transcribe. (Whisper also tends to invent text in long silence.)

Sound is judged against each leg's own background noise, so a fan or a quiet
hum still counts as silence, but a single click doesn't count as sound.
Typing or a noisy room can keep the recording going. Real meetings can have
quiet breaks of several minutes, so very short timeouts risk ending a meeting
early.

## What a note looks like

```markdown
---
title: "Sprint Planning"
date: 2026-08-18
duration_seconds: 1860
word_count: 4230
tags: [meeting, auto-generated]
---

# Sprint Planning

**Date:** August 18, 2026 at 2:30 PM  
**Duration:** 31 minutes  
**Words:** 4,230

## AI Summary
...

### Action Items
- Sarah to send preview link by tomorrow morning
```

Transcripts with timestamps are saved separately, in the transcripts folder.

## If something goes wrong

- **The other people are missing from the transcript.** Their sound is probably playing through a different output from the one being recorded. Omascribe warns you when it notices this. In Settings, set "Computer sound from" to "Whichever output is playing", and start the call before you start recording. The terminal app's **Audio Test** (`A`) records five seconds and tells you what it hears.
- **You're missing from the transcript.** Choose your microphone in Settings instead of the system default.
- **A meeting couldn't be processed.** The audio is safe. Open the note and click **Try again**.
- **Anything else:** look in `~/.config/omascribe/errors.log`. Meeting titles and file names can appear in the logs, so check before sharing them.

## Update or remove

To update, close Omascribe, then run this in its folder:

```bash
git pull
venv/bin/pip install -e ".[all]"
integrations/desktop/install.sh
integrations/omarchy/install.sh    # on Omarchy
```

To remove it, delete the folder and:

```bash
rm ~/.local/bin/omascribe ~/.local/bin/omascribe-{desktop,panel,status}
rm ~/.local/share/applications/*omascribe*.desktop
rm ~/.local/share/icons/hicolor/scalable/apps/org.omascribe.Omascribe.svg
```

On Omarchy, also remove the `omascribe` lines from `~/.config/hypr/bindings.lua`, the `omascribe.control` entry from `~/.config/omarchy/shell.json`, and `~/.config/omarchy/plugins/omascribe.control`. Your settings are in `~/.config/omascribe`, and drafts and speech models in `~/.local/share/omascribe`. Your notes, recordings and transcripts stay where they are.

## Configuration file

Both apps save their settings in `~/.config/omascribe/config.yaml`, which you can also edit by hand:

```yaml
ai_provider: anthropic        # none | openai | anthropic | openrouter | assemblyai | deepinfra | copilot | claude-code | local
ai_model: haiku               # haiku/sonnet | mini/standard | cheap/balanced/premium
whisper_model: base           # tiny | base | small | medium | large
whisper_device: cpu           # cpu | cuda | auto
recording_mode: combined      # mic | system | combined
editor: nvim
notes_dir: notes
transcripts_dir: transcripts
transcriber: whisper          # whisper | assemblyai
live_transcription: false     # live transcript while recording
live_engine: local            # local | assemblyai
live_local_model: small       # small | large
auto_stop_minutes: 0          # stop after this many silent minutes (0 = never)
```

## Development

```bash
python -m venv venv
venv/bin/pip install -e ".[all,desktop,dev]"
venv/bin/pytest
venv/bin/ruff check omascribe/ tests/
```

To skip the large Whisper download, use `.[assemblyai,live,cloud,desktop,dev]` instead.

- `omascribe/session.py` (recording) and `omascribe/pipeline.py` (transcript and summary) are shared by both apps.
- `omascribe/app.py` is the terminal app, built with Textual.
- `omascribe/gui/` is the desktop window. Its interface is in `ui/`; after changing that, run `npm ci && npm run build` there and commit the result in `omascribe/gui/web`, so that installing never needs Node.

## Credits

Omascribe was created by [James Pember](https://github.com/jamespember/omascribe), with contributions from others. This fork adds the desktop window, the live transcript and stopping after silence.

## License

MIT. The desktop window includes other open-source software, listed in `omascribe/gui/web/LICENSES.txt`.
