# Event Timer Bot

A Discord bot system for running timed event countdowns.
One **primary** bot drives a countdown timer from a button panel in a Discord text channel and plays callouts in a voice channel. Optional **auxiliary** bots can be turned on from the panel to play the same callouts in additional voice channels at the same time. Callouts can be routed per channel so each team gets unique notifications.

Everything is controlled from a persistent button panel, so leaders never have to type a command mid-event.

---

## Features

- **Button control panel**: Start, Stop, Start-at, +30s/-30s, Pause/Resume, all as buttons in a Discord text channel. No typing commands.
- **Per-channel routing**: Tag callouts as `team1`, `team2`, `team3`, or any tag you define.
- **Move primary between voice channels**: One button per voice channel; the active one is highlighted.
- **Optional aux bots**: Toggle additional bots on/off from the panel to cover more voice channels simultaneously.
- **On-demand special triggers**: Configurable buttons that fire callouts immediately (single message or sequence).
- **Pre-recorded lines + TTS fallback**: Use recorded audio for critical calls, TTS (gTTS or Edge neural) for everything else.
- **Live status panel**: Shows where each bot is connected and the current timer state.
- **Single-terminal launcher**: One `uv run` command starts all bots; auto-restarts crashed bots.
- **Self-cleaning**: The panel replaces itself on every startup so old panels don't pile up.
- **Weekend-friendly**: Designed to be run as needed. No need to run 24/7.

---

## Architecture

This is a bit unusual, so here's why it's set up this way.

A Discord bot can only be in **one voice channel per server at a time**.
If you want callouts playing simultaneously in multiple voice channels in the same server, you need multiple bots. This project runs:

- **1 primary bot** (required): hosts the button panel, runs the timer, **and** plays audio in its own voice channel. Also broadcasts events for any aux bots to pick up.
- **0..N aux bots** (optional): each logs in idle and waits to be assigned to a voice channel from the panel. When toggled on, an aux joins its assigned VC and plays the same callouts the primary does (filtered by tag).

If you only need *one* voice channel, just run the primary that's the minimum.

The primary and aux bots coordinate by posting JSON code blocks in a dedicated **log channel** (separate from the human-facing panel channel), so coordination chatter stays out of users' faces. No extra infrastructure required.

---

## Requirements

- **Python 3.12+**
- **uv** (package manager): https://docs.astral.sh/uv/
- **FFmpeg** on your system PATH (required by discord.py for audio playback)
- **A Discord server** where you have admin permissions
- **A Discord account** you'll use to create bot applications

---

## Installation

### 1. Install uv

**Windows (PowerShell):**
```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

**Linux / macOS:**
```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Close and reopen your terminal after installing so the PATH updates.

### 2. Install FFmpeg

FFmpeg is a system binary, not a Python package — you need it installed separately.

**Windows:**
- Easiest: `winget install ffmpeg` in PowerShell (Windows 10+)
- Or download from https://www.gyan.dev/ffmpeg/builds/ → "release essentials" → extract → add the `bin` folder to your PATH
- Verify: open a new terminal and run `ffmpeg -version`

**Linux (Debian/Ubuntu):**
```bash
sudo apt install ffmpeg
```

**macOS:**
```bash
brew install ffmpeg
```

### 3. Clone / download the project

```bash
git clone <your-repo-url> event-timer
cd event-timer
```

Or just copy the folder to wherever you want it.

### 4. Install Python dependencies

```bash
uv sync
```

This creates a `.venv/` folder and installs everything listed in `pyproject.toml`. If you want to use Edge TTS (much nicer voices than gTTS):

```bash
uv sync --extra edge
```

---

## Discord Developer Portal Setup

You need to create **one bot application per bot instance**. The minimum is 1 (primary only). If you want aux bots for additional voice channels, create one application per aux. Each gets its own token.

### Create the bot applications

For each bot you want (at minimum, the primary):

1. Go to https://discord.com/developers/applications
2. Click **New Application**. Name them clearly — e.g. `Event Timer Primary`, `Event Timer Aux 1`, etc.
3. In the left sidebar, click **Bot**
4. Click **Reset Token** and **copy the token immediately** — you'll only see it once. Paste it into a temporary note so you don't lose it.
5. Scroll down to **Privileged Gateway Intents** and enable:
   - **Message Content Intent** ✅ (required: aux bots watch the log channel for JSON commands from the primary)
   - (Server Members and Presence are NOT needed)
6. Save.

### Invite the bots to your server

For each application, go to **OAuth2 → URL Generator** in the sidebar.

- **Scopes:** check `bot` and `applications.commands`
- **Bot Permissions:** check the following
  - View Channels
  - Send Messages
  - Embed Links
  - Read Message History
  - Manage Messages (so the primary can delete old panels)
  - Connect
  - Speak
  - Use Voice Activity

Copy the generated URL at the bottom, open it in a browser, select your server, and authorize. Repeat for every bot application.

After this step, all your bots should appear in your server's member list (offline is fine — they're offline until you run them).

### Get your channel IDs

First, enable Developer Mode in Discord: **User Settings → Advanced → Developer Mode: On**

Then:
- **Panel channel** — right-click the text channel where you want the control panel → **Copy Channel ID**
- **Log channel** — right-click the (separate) text channel where bots will post JSON coordination messages → **Copy Channel ID**. This can be a hidden/admin-only channel; users don't need to see it.
- **Voice channels** — right-click each voice channel you want a bot in → **Copy Channel ID**

> **Tip:** Make the log channel private (visible only to admins/bots). It will fill up with JSON code blocks, which is noise for normal users.

---

## Configuration

### 1. Set up `.env`

Copy the example and fill in your values:

```bash
cp .env.example .env
```

Open `.env` and paste in your channel IDs and tokens:

```
PANEL_CHANNEL_ID=1234567890123456789
LOG_CHANNEL_ID=1234567890123456789

TOKEN_PRIMARY=MTAxxx...
# TOKEN_AUX_1=MTAxxx...
# TOKEN_AUX_2=MTAxxx...
```

**Aux bots are entirely optional.** Uncomment and fill in `TOKEN_AUX_<id>` lines for as many aux bots as you want to run. The launcher discovers them automatically — anything matching `TOKEN_AUX_<id>` with a real token gets launched, and the `<id>` (e.g. `1`, `2`, or even `alpha`) becomes the aux's identifier on the panel.

**Never commit this file to git.** It's already in `.gitignore`.

### 2. Edit `config.yaml`

Open `config.yaml` and fill in your voice channel IDs. The file is heavily commented and explains every field.

Key things you might want to tweak:

- **voice_channels**: list every voice channel the system might use, with a friendly label and tag list. The primary defaults to the first entry; aux bots can be sent to any of them from the panel.
- **primary_default_voice_channel_id** *(optional)*: override which VC the primary joins on startup.
- **events**: the list of timed callouts. Use `tag: team1` (etc.) to route a callout to specific channels only, or `tag: all` for everything.
- **special_triggers**: configurable on-demand buttons that appear on the panel. Each can fire a single callout or a sequence with timed intervals.
- **audio.backend**: `gtts` (default), `edge_tts`, or `prerecorded_only`
- **audio.prerecorded**: map specific callout messages to audio files for recorded voice on the important ones
- **permissions.allowed_role_id**: set to a role ID to restrict who can press panel buttons; leave `null` for testing

---

## Running

From the project folder:

```bash
uv run python launcher.py
```

You should see output like:

```
============================================================
Event Timer Bot Launcher
Starting 3 bots (1 primary + 2 aux)
Press Ctrl+C to stop all bots.
============================================================
[Launcher] Starting Primary...
[Launcher] Starting Aux-1...
[Launcher] Starting Aux-2...
[Primary] Logged in as Event Timer Primary#1234
[Panel] posted control panel
[Aux 1] Logged in as Event Timer Aux 1#5678
...
```

Head to your panel channel in Discord. You should see a fresh panel with buttons and status indicators. The primary shows ✅ once connected to its voice channel; aux bots show ⏳ (offline) → 💤 (online but idle) → 🔊 (in a VC) as their state changes.

If a bot crashes, the launcher will restart it automatically after 5 seconds.

To stop everything, press **Ctrl+C** in the terminal. All bots will shut down cleanly.

---

## Using the panel

**Row 0 — timer controls:**
- **Start**: starts the full countdown (length set by `max_seconds` in config)
- **Start at…**: opens a text input; type `33:30` (or whatever) to start partway through
- **Stop**: halts the timer and resets to idle

**Row 1 — adjust:**
- **Pause / Resume**: freeze the countdown, then unfreeze it exactly where it was
- **+30s / −30s**: nudge the current timer up or down

**Row 2 — move primary:** one button per voice channel from your config. The button for the channel the primary is currently in is green and disabled. Click another to move the primary there.

**Row 3 — aux toggles:** one button per aux bot you launched. Click to send that aux to the next available voice channel; click again to disconnect it.

**Row 4+ — special triggers:** any buttons you defined under `special_triggers` in `config.yaml`. These fire callouts on demand without affecting the timer.

Button presses show a small private confirmation only you can see, so you always know your press landed.

---

## Editing callouts without touching code

All callouts live in `config.yaml` under `events:`. To add, remove, or change one:

```yaml
events:
  - at: "15:00"
    message: "Half way point"
    tag: all
```

- `at`: when it fires, counting down from start (MM:SS)
- `message`: what the bot says AND the lookup key for pre-recorded files
- `tag`: `all`, or any tag that appears in your `voice_channels` config (e.g. `team1`)

After editing, restart the bots (Ctrl+C → `uv run python launcher.py`).

---

## Adding special trigger buttons

To add an on-demand button that fires a callout immediately, add an entry under `special_triggers` in `config.yaml`:

```yaml
special_triggers:
  # Single callout
  - id: rally
    label: "Rally!"
    style: success     # primary | success | danger | secondary
    type: single
    message: "Rally up!"
    tag: all

  # Sequence of callouts with a delay between each
  - id: countdown_5
    label: "5-count"
    style: danger
    type: sequence
    messages: ["5", "4", "3", "2", "1", "Go"]
    interval: 1.0
    tag: all
```

Each `id` must be unique. Restart the bots after editing.

---

## Using pre-recorded audio

TTS is fine but recorded voice is clearer for critical calls. To use a pre-recorded file:

1. Create an `audio/` folder in the project
2. Put your `.mp3` files in there
3. In `config.yaml`, map the callout message to the file path:

```yaml
audio:
  backend: gtts
  prerecorded:
    "30 seconds left": "audio/30_seconds.mp3"
```

The message key must match the `events` (or `special_triggers`) entry **exactly** (case-sensitive). Anything not listed falls back to TTS.

---

## Troubleshooting

**"Panel doesn't appear in the panel channel"**
- Check that `PANEL_CHANNEL_ID` in `.env` is correct
- Check that the primary bot has permission to view, send messages, and manage messages (for self-cleanup) in that channel
- Check the launcher terminal for errors

**"Aux bot button never lights up / aux shows ⏳ forever"**
- The aux bot probably failed to log in. Check the launcher terminal for that aux's errors.
- Check that its token in `.env` is correct and the bot is invited to the server.
- Aux status updates flow through the **log channel**, not the panel channel — make sure both bots can see the log channel and that its ID is correct.

**"Aux joined a voice channel but no audio plays"**
- FFmpeg isn't installed or not on PATH. Run `ffmpeg -version` in a terminal. If it errors, install FFmpeg (see above).
- Check the callout's tag actually routes to that VC — the aux only plays callouts whose tag matches its current VC's tag list (or `all`).
- Check the launcher output for TTS errors (gTTS requires internet; if you're offline, try `edge_tts` or pre-recorded).

**"Aux toggle button says 'No free voice channel available'"**
- All voice channels in your config are already occupied (by the primary or another aux). Move the primary or toggle off another aux first.

**"Robot voice is hard to understand"**
- Switch `audio.backend` to `edge_tts` for much nicer neural voices (`uv sync --extra edge` first)
- Or record the important calls yourself and map them in `audio.prerecorded`

**"I keep hitting Discord rate limits"**
- You probably have too many events firing within a few seconds of each other
- Spread out callouts that are clustered, or reduce the number of aux bots running

**"Buttons say 'This interaction failed'"**
- The primary bot crashed — check the terminal. The launcher will restart it; the panel should work again on next post.
- Or the panel message was deleted and the view is stale — Stop/restart the launcher.

**"The same bot can't be in two voice channels at once"**
- Correct, that's the whole reason aux bots exist. Each bot = one VC max.

---

## Security notes

- **Bot tokens are credentials.** Anyone with a token can control the bot as if they were the bot. Never share, never commit to git, never paste in Discord.
- **Rotate tokens if exposed.** In the Developer Portal → Bot → Reset Token. The old one stops working immediately.
- **Don't reuse tokens from other people.** If you're taking over this bot from someone else, create fresh applications and tokens. You have no way to know where old tokens have been.
- **Lock down both channels before production.** Set `permissions.allowed_role_id` in `config.yaml` to an officer role ID, AND restrict the panel channel itself to leaders via Discord's channel permissions. Make the log channel admin-only too — its contents are noise for users and could leak event timing. Defense in depth.

---

## License

Do whatever you want with this. No warranty.