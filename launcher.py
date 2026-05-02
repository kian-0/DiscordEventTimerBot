"""
launcher.py
-----------
Starts the primary bot and any auxiliary bots in a single terminal.

Usage:
    uv run python launcher.py

Reads tokens from .env and bot layout from config.yaml.

Bot layout:
  - 1 primary bot. Hosts the control panel AND plays audio in a voice
    channel. Required.
  - 0..N aux bots. Optional. Logged in but idle until you turn them on
    from the control panel. Each aux that's listed in .env is launched.
"""

import os
import sys
import time
import threading
import subprocess
from pathlib import Path

try:
    import yaml
except ImportError:
    print("[Launcher] PyYAML is not installed. Run: uv sync")
    sys.exit(1)

try:
    from dotenv import load_dotenv
except ImportError:
    print("[Launcher] python-dotenv is not installed. Run: uv sync")
    sys.exit(1)


HERE = Path(__file__).parent

env_path = HERE / ".env"
if not env_path.exists():
    print(f"[Launcher] .env not found at {env_path}")
    print(f"[Launcher] Copy .env.example to .env and fill in your tokens.")
    sys.exit(1)

load_dotenv(env_path)

config_path = HERE / "config.yaml"
if not config_path.exists():
    print(f"[Launcher] config.yaml not found at {config_path}")
    sys.exit(1)

with open(config_path, "r", encoding="utf-8") as f:
    config = yaml.safe_load(f)


def require_env(key: str) -> str:
    val = os.getenv(key, "").strip()
    if not val or val.startswith("YOUR_"):
        print(f"[Launcher] Missing or unfilled env variable: {key}")
        print(f"[Launcher] Please set {key} in your .env file.")
        sys.exit(1)
    return val


def optional_env(key: str) -> str:
    val = os.getenv(key, "").strip()
    if not val or val.startswith("YOUR_"):
        return ""
    return val


PANEL_CHANNEL_ID = require_env("PANEL_CHANNEL_ID")
LOG_CHANNEL_ID = require_env("LOG_CHANNEL_ID")
TOKEN_PRIMARY = require_env("TOKEN_PRIMARY")

# Discover aux tokens. Anything matching TOKEN_AUX_<id> with a real value
# will be launched. The <id> becomes the aux's identifier on the panel.
aux_entries = []
for key, val in os.environ.items():
    if not key.startswith("TOKEN_AUX_"):
        continue
    aux_id = key[len("TOKEN_AUX_"):]
    if not aux_id:
        continue
    val = val.strip()
    if not val or val.startswith("YOUR_"):
        continue
    aux_entries.append((aux_id, val))

aux_entries.sort(key=lambda x: x[0])
expected_aux_ids = ",".join(aid for aid, _ in aux_entries)

BOT_CONFIGS = [
    {
        "label": "Primary",
        "BOT_MODE": "primary",
        "DISCORD_BOT_TOKEN": TOKEN_PRIMARY,
        "AUX_ID": "",
        "EXPECTED_AUX_IDS": expected_aux_ids,
    }
]
for aux_id, token in aux_entries:
    BOT_CONFIGS.append({
        "label": f"Aux-{aux_id}",
        "BOT_MODE": "aux",
        "DISCORD_BOT_TOKEN": token,
        "AUX_ID": aux_id,
        "EXPECTED_AUX_IDS": "",
    })


BOT_SCRIPT = HERE / "bot.py"
if not BOT_SCRIPT.exists():
    print(f"[Launcher] bot.py not found at {BOT_SCRIPT}")
    sys.exit(1)

RESTART_DELAY = 5
_stop_event = threading.Event()


def run_bot(cfg: dict):
    label = cfg["label"]
    env = os.environ.copy()
    env["PANEL_CHANNEL_ID"] = PANEL_CHANNEL_ID
    env["LOG_CHANNEL_ID"] = LOG_CHANNEL_ID
    env["BOT_MODE"] = cfg["BOT_MODE"]
    env["DISCORD_BOT_TOKEN"] = cfg["DISCORD_BOT_TOKEN"]
    env["AUX_ID"] = cfg["AUX_ID"]
    env["EXPECTED_AUX_IDS"] = cfg["EXPECTED_AUX_IDS"]
    env["PYTHONUNBUFFERED"] = "1"

    while not _stop_event.is_set():
        print(f"[Launcher] Starting {label}...")
        try:
            proc = subprocess.Popen(
                [sys.executable, "-u", str(BOT_SCRIPT)],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            for line in proc.stdout:
                print(f"[{label}] {line}", end="")
            proc.wait()
            exit_code = proc.returncode
        except Exception as e:
            print(f"[Launcher] {label} raised an exception: {e}")
            exit_code = -1

        if _stop_event.is_set():
            break
        print(f"[Launcher] {label} exited (code {exit_code}). Restarting in {RESTART_DELAY}s...")
        time.sleep(RESTART_DELAY)

    print(f"[Launcher] {label} stopped.")


if __name__ == "__main__":
    print("=" * 60)
    print("Event Timer Bot Launcher")
    n_aux = len(BOT_CONFIGS) - 1
    if n_aux == 0:
        print("Starting 1 bot (primary only — no aux tokens found in .env)")
    else:
        print(f"Starting {len(BOT_CONFIGS)} bots (1 primary + {n_aux} aux)")
    print("Press Ctrl+C to stop all bots.")
    print("=" * 60)

    threads = [
        threading.Thread(target=run_bot, args=(cfg,), name=cfg["label"], daemon=True)
        for cfg in BOT_CONFIGS
    ]
    for t in threads:
        t.start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[Launcher] Ctrl+C received, shutting down...")
        _stop_event.set()
        for t in threads:
            t.join(timeout=8)
        print("[Launcher] All bots stopped. Goodbye.")