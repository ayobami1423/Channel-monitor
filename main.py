import asyncio
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta, timezone
import os
import random
import re
from threading import Thread
import traceback
from flask import Flask
from telethon import TelegramClient, events
from telethon.sessions import StringSession

# --- 1. DUMMY WEB SERVER TO KEEP RENDER AWAKE ---
app = Flask(__name__)


@app.route("/")
def home():
    return "Bot is alive and running!", 200


def run_flask():
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, use_reloader=False)


Thread(target=run_flask, daemon=True).start()

# --- 2. CONFIGURATION & CREDENTIALS ---
API_ID = int(os.environ.get("API_ID", "36958065"))
API_HASH = os.environ.get("API_HASH", "5fa9f963c45b1bd24f1944f83ed70a1f")

SESSION_STRING = os.environ.get(
    "SESSION_STRING",
    "1BJWap1sBu1pGpyWbxEuPvpEDGQRfxUEK8tHampQFUJIY41b0tWFhKEvFsrd1JgLxIdM97rIOYAhbATkTH3l0Y0yi0_3Q-4V1CPNHm1OhBChrmsSrxFViSmjIeGl59nAxshF_ej8W66V8Hr_67sz39hxXSv1NGY3zD_gl36oYd7R2VPpKQBhgtwrSJ_YSI9Fb03SFRF80X6bWjeysARtKpHu_w0S1x3x3cnHoU8CXM4gM6G4djycoo1TMQue4p-FUTS2oYm5fhYVKhJE2hvk_77NFDn5OfNZM4ROB066cj0emQFCMYQwYtavITErNo0-vgSCViGkY7anoFvGj1pZt3klwEqGj4Y8=",
)

# Number of past messages to scan per source channel on startup
HISTORY_SCAN_LIMIT = int(os.environ.get("HISTORY_SCAN_LIMIT", "300"))

# Rolling window of recent win outcomes kept per channel
MAX_HISTORY_WINDOW = int(os.environ.get("MAX_HISTORY_WINDOW", "500"))

# "weighted" (probability-weighted pick) or "top" (highest probability pick)
PREDICTION_MODE = os.environ.get("PREDICTION_MODE", "weighted").strip().lower()

# Map each of the 10 monitored source channels to its destination channel ID
CHANNEL_MAP = {
    -1003955016580: -1004317753374,
    -1004323860533: -1004495186035,
    -1003749032282: -1004303677627,
    -1003984618284: -1003921471236,
    -1004429521400: -1004380446358,
    -1004473788210: -1004450370683,
    -1003511130962: -1004343879029,
    -1004430225885: -1004474148064,
    -1003980795890: -1004337452147,
    -1003840464649: -1003924342182,
}

SOURCE_CHANNELS = list(CHANNEL_MAP.keys())
OUTCOME_LABELS = ["DIRECT", "M1", "M2", "M3", "M4", "M5"]

WAT_TZ = timezone(timedelta(hours=1))  # Nigeria time (UTC+1)

# Rolling outcome history per source channel (oldest -> newest)
channel_history: dict[int, deque[str]] = defaultdict(
    lambda: deque(maxlen=MAX_HISTORY_WINDOW)
)

client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)


def parse_outcome(text: str) -> str | None:
    """
    Extracts win outcome ('DIRECT', 'M1'..'M5') from result messages.
    Ignores all non-win messages.
    """
    
