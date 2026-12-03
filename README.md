# Omascribe

A keyboard-driven TUI for recording, transcribing, and summarising meetings on Linux.

Built specifically for [Omarchy Quattro](https://omarchy.org/) — integrates natively with the Quickshell bar, desktop notifications, and `SUPER+M` keybinding.

![TUI screenshot](docs/screenshot.png)

## Features

- **Record** — mic + system audio (PipeWire/PulseAudio)
- **Transcribe** — local Whisper (CPU, privacy-first), or AssemblyAI in the cloud with speaker labels
- **Summarise** — cloud LLM (OpenAI, Anthropic, OpenRouter, Copilot) or local Ollama
- **Write notes** — add your own context during recording for better AI summaries
- **Keyboard-driven** — Lazygit-inspired layout, no mouse required
- **Omarchy-native** — bar status, notifications, app menu, and `SUPER+M` out of the box

## Quick Start

```bash
git clone https://github.com/jamespember/omascribe.git
cd omascribe
./setup.sh
```

On Omarchy Quattro this adds:

- `SUPER + M` — launch or focus the desktop window (the terminal app where the window can't run)
- Apps menu entry
- **Omascribe control panel** — bar widget with live recording status, quick actions, and recent meetings
- Desktop notifications for recording events

The control panel plugin lives at `integrations/omarchy/omascribe-control/` and
is installed by `./setup.sh` into `~/.config/omarchy/plugins/`.

## Usage

```
omascribe
```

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

During recording, write notes in the text area — they're fed to the AI as extra context.

Recordings being transcribed are listed at the top of the Meetings pane with their current stage and elapsed time — including ones running in another Omascribe window. If Omascribe is closed mid-transcription, the recording stays listed as **Interrupted**: press `R` to transcribe it again or `d` to dismiss it (the audio file is kept).

## AI Setup

Cloud (fast, recommended):
```bash
./setup_cloud.sh
# or press `,` in the app and pick a provider
```

Local (free, private, slower):
```bash
curl -fsSL https://ollama.com/install.sh | sh
ollama pull llama3.2:3b
```

Or skip AI entirely — set `ai_provider: none` in settings for transcription-only.

Claude through an OpenAI-compatible endpoint — `ai_model: haiku | sonnet | opus`:

| `ai_provider` | Key | Notes |
|---|---|---|
| `assemblyai` | `ASSEMBLYAI_API_KEY` | AssemblyAI's LLM Gateway; the same key as cloud transcription below. Model access is enabled per account. |
| `deepinfra` | `DEEPINFRA_API_KEY` | DeepInfra's OpenAI-compatible API. |
| `claude-code` | none | Runs Claude Code headless (`claude -p`) with whatever account the local `claude` CLI is logged into — e.g. your Claude Pro/Max subscription. No tools, no MCP servers, no settings/hooks, nothing saved to session history. Also suggests a title (when you didn't type one) and adds a topic-by-topic **Discussion** section to the note. |

Both are small subclasses of `OpenAICompatibleSummarizer` (a base URL, an env
var and a tier → model-id table), so another OpenAI-compatible host is a few
lines.

## Cloud transcription (optional)

Local Whisper is the default. For faster transcription with **speaker
labels** (`Speaker A:` / `Speaker B:`, which also lets the summary name who
owns each action item), switch to [AssemblyAI](https://www.assemblyai.com/):

```yaml
transcriber: assemblyai       # whisper (default) | assemblyai
```

Set `ASSEMBLYAI_API_KEY` in the environment (or `assemblyai_api_key` in the
config, or Settings → AI → Transcription). The recording is uploaded as 16 kHz
mono FLAC — lossless for speech recognition and about a tenth of the WAV's
size — with retries if the connection drops. Audio leaves your machine in this
mode; use Whisper for meetings that must not.

Whisper is an install extra, so a cloud-only install needs no torch:

```bash
pip install -e ".[assemblyai]"     # cloud transcription only
pip install -e ".[live]"           # free local live transcript
pip install -e ".[all]"            # everything, including Whisper (what setup.sh installs)
```

### Desktop window

A desktop version that works alongside the terminal app, with the same settings, notes and recordings folders. You can record a meeting while writing notes on its page, follow the live transcript in a side panel, and go back to edit any saved meeting.

- **Recording** belongs to a note. When you stop, your notes and the transcript become a meeting in your notes folder. You can keep typing, or record the next meeting, while that happens. If you close the window, it finishes in the background.
- **Editing** a saved meeting changes only the part you edited in its Markdown file. The first time, the original is copied to `~/.local/share/omascribe/originals`. If the file was changed elsewhere, such as in Obsidian, Omascribe asks before loading the newer version and never overwrites it. A part with formatting the editor can't keep, such as a table, is shown but can't be edited.
- **Deleting** a note, from its page or with the `Delete` key in the list, moves it and its transcript to the Trash. The recording stays.
- **Notes that aren't meetings yet** are kept in `~/.local/share/omascribe/drafts`.
- **Keys:** `Ctrl+R` record or stop, `Ctrl+N` new note, `Ctrl+T` transcript, `/` search, `Ctrl+,` settings, `Esc` back, `Ctrl+Q` close.
- **From scripts and key bindings:** `omascribe-desktop --record`, `--settings` or `--open NOTE.md`. If the window is already open, it goes there.

`./setup.sh` installs it and adds it to your app launcher. It needs GTK 3 and WebKitGTK 4.1 (`webkit2gtk-4.1` on Arch). If you add those later, run `integrations/desktop/install.sh`, then `integrations/omarchy/install.sh` on Omarchy.

The interface is in `ui/`. After changing it, run `npm ci && npm run build` there and commit the result in `omascribe/gui/web`.

### Live transcript while recording

```yaml
live_transcription: true      # default false
live_engine: local            # local (default) | assemblyai
live_local_model: small       # small (~100 MB) | large (~440 MB)
```

Shows the transcript as the meeting happens, in a panel under your notes
(Settings → AI → Live transcript). In combined mode the mic and system legs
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
had sound for that long (Settings → Audio). A minute before stopping, the
recording view shows a countdown and a desktop notification; press **K** to
keep recording. The meeting is then processed as usual, with the trailing
silence cut off first, so there are no minutes of nothing to upload or
transcribe. (Whisper also tends to invent text in long silence.)

Sound is judged against each leg's own background noise, so a fan or a quiet
hum still counts as silence, but a single click doesn't count as sound.
Typing or a noisy room can keep the recording going. Real meetings can have
quiet breaks of several minutes, so very short timeouts risk ending a meeting
early.

## Output

Notes are saved as markdown in `notes/`:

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

Full transcripts with timestamps are saved separately in `transcripts/`.

## Audio

**Recording modes:** `combined` (mic + system, default), `mic`, `system`

**Device selection:** Pick specific mic and output devices in Settings → Audio, or use system default.

**Audio Test** (`A` from main view) records a 5-second clip and diagnoses whether your meeting app's audio is actually hitting the captured sink. Catches common traps like Zoom routing to a different output.

## Configuration

Settings are stored in `~/.config/omascribe/config.yaml`:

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
source venv/bin/activate
pip install -e ".[all,dev]"
pytest          # 127 tests
ruff check omascribe/ tests/
```

## License

MIT
