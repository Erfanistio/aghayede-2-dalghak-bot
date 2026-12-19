"""
Generate a Telegram MTProto session string locally.

Run this on YOUR OWN machine. It will prompt for your phone number/login code
in your terminal. Do NOT share the code or the resulting session string with
anyone.

Requires: TG_API_ID and TG_API_HASH in .env or environment.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from telethon.sync import TelegramClient
from telethon.sessions import StringSession


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

api_id = os.environ.get("TG_API_ID")
api_hash = os.environ.get("TG_API_HASH")
if not api_id or not api_hash:
    raise SystemExit("Set TG_API_ID and TG_API_HASH in .env or environment first.")

with TelegramClient(StringSession(), int(api_id), api_hash) as client:
    print("\nLogged in as:", client.get_me().username or client.get_me().id)
    print("\nYour session string (keep it private; put it in .env as TG_SESSION=...):\n")
    print(client.session.save())
