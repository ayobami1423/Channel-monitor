import asyncio
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta, timezone
import os
import re
from threading import Thread
from flask import Flask
import httpx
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

BOT_TOKEN = os.environ.get("BOT_TOKEN", "5821223676:AAFNcEr4xSk6Iv1TPFfPcqOUfFsYKhB8-NA")

# Number of past messages to scan per source channel on startup
HISTORY_SCAN_LIMIT = int(os.environ.get("HISTORY_SCAN_LIMIT", "300"))

# Rolling window of recent win outcomes kept per channel
MAX_HISTORY_WINDOW = int(os.environ.get("MAX_HISTORY_WINDOW", "500"))

# Where predictions are sent ("alert_chat", "dest_channel", or "both")
PREDICTION_TARGET = os.environ.get("PREDICTION_TARGET", "alert_chat").strip().lower()

_raw_alert_chat_id = os.environ.get("ALERT_CHAT_ID", "6677697222").strip()
ALERT_CHAT_ID = int(_raw_alert_chat_id) if _raw_alert_chat_id else 6677697222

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
    if not text:
        return None
    if "YOU WON!" not in text and "MEGA WIN!" not in text:
        return None
    if "(WIN (DIRECT))" in text:
        return "DIRECT"
    match = re.search(r"\(WIN \(MARTINGALE\s+([1-5])\)\)", text)
    if match:
        return f"M{match.group(1)}"
    return None


def extract_result_multiplier(text: str) -> str:
    match = re.search(r"Result:\s*([0-9]+(?:\.[0-9]+)?x)", text)
    return match.group(1) if match else "N/A"


def build_message_link(chat, message_id: int) -> str:
    if getattr(chat, "username", None):
        return f"https://t.me/{chat.username}/{message_id}"
    clean_id = str(chat.id).replace("-100", "")
    return f"https://t.me/c/{clean_id}/{message_id}"


def compute_transition_probs(seq: list[str], last_outcome: str) -> dict[str, float]:
    """
    Computes P(next_outcome | last_outcome) with Laplace smoothing across OUTCOME_LABELS.
    Falls back to overall outcome frequency if last_outcome has few transitions.
    """
    trans_counts: Counter[str] = Counter()
    overall_counts: Counter[str] = Counter(seq)

    for i in range(len(seq) - 1):
        if seq[i] == last_outcome:
            trans_counts[seq[i + 1]] += 1

    total_trans = sum(trans_counts.values())
    total_overall = sum(overall_counts.values())
    k = len(OUTCOME_LABELS)

    probs: dict[str, float] = {}
    for label in OUTCOME_LABELS:
        p_trans = (trans_counts[label] + 0.5) / (total_trans + 0.5 * k)
        p_overall = (overall_counts[label] + 0.5) / (total_overall + 0.5 * k)
        # Weight transition history more heavily as sample count grows
        alpha = min(0.85, total_trans / (total_trans + 10.0))
        probs[label] = alpha * p_trans + (1.0 - alpha) * p_overall

    return probs


def compute_overdue_multipliers(seq: list[str]) -> dict[str, float]:
    """
    Computes a mild boost (0.85x to 1.25x) based on how many wins ago each outcome
    last appeared relative to its average interval in seq.
    """
    n = len(seq)
    if n < 10:
        return {label: 1.0 for label in OUTCOME_LABELS}

    counts = Counter(seq)
    multipliers: dict[str, float] = {}
    for label in OUTCOME_LABELS:
        freq = counts[label]
        if freq == 0:
            multipliers[label] = 1.05
            continue
        expected_gap = n / freq
        # Distance since last occurrence
        gap = 0
        for item in reversed(seq):
            if item == label:
                break
            gap += 1
        ratio = gap / max(expected_gap, 1.0)
        # Clamp boost so rare outcomes (M4/M5) don't unrealistically dominate DIRECT/M1
        multipliers[label] = max(0.85, min(1.25, 0.90 + 0.15 * ratio))

    return multipliers


def predict_next_outcome(chat_id: int) -> tuple[str, dict[str, float], int]:
    """
    Blends this channel's transition + gap probabilities (70%) with all 10 source
    channels combined (30%) to predict the next win outcome.
    """
    local_seq = list(channel_history[chat_id])
    last_outcome = local_seq[-1]

    local_probs = compute_transition_probs(local_seq, last_outcome)
    local_gap = compute_overdue_multipliers(local_seq)

    # Global transition pool across all 10 source channels
    global_weighted: Counter[str] = Counter()
    total_global_samples = 0
    for cid, hist in channel_history.items():
        seq = list(hist)
        if len(seq) < 2:
            continue
        g_probs = compute_transition_probs(seq, last_outcome)
        weight = len(seq)
        for label in OUTCOME_LABELS:
            global_weighted[label] += g_probs[label] * weight
        total_global_samples += weight

    raw_scores: dict[str, float] = {}
    for label in OUTCOME_LABELS:
        p_local = local_probs[label] * local_gap[label]
        if total_global_samples > 0:
            p_global = global_weighted[label] / total_global_samples
            combined = 0.70 * p_local + 0.30 * p_global
        else:
            combined = p_local
        raw_scores[label] = combined

    total_score = sum(raw_scores.values()) or 1.0
    normalized = {
        label: round((raw_scores[label] / total_score) * 100, 1)
        for label in OUTCOME_LABELS
    }
    best_label = max(normalized, key=lambda k: normalized[k])
    return best_label, normalized, len(local_seq)


def format_outcome_name(code: str) -> str:
    return "DIRECT" if code == "DIRECT" else f"MARTINGALE {code[1:]}"


async def send_bot_notification(target_chat_id: int, text: str, label: str = "prediction"):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": target_chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    async with httpx.AsyncClient(timeout=15.0) as http_client:
        try:
            resp = await http_client.post(url, json=payload)
            resp.raise_for_status()
            print(f"Sent {label} to {target_chat_id}", flush=True)
        except Exception as e:
            print(f"Failed to send {label} to {target_chat_id}: {e}", flush=True)


async def preload_channel_histories():
    """Fetches older win messages from all 10 source channels before live tracking starts."""
    print(
        f"Scanning up to {HISTORY_SCAN_LIMIT} past messages per source channel...",
        flush=True,
    )
    for chat_id in SOURCE_CHANNELS:
        loaded: list[str] = []
        try:
            async for msg in client.iter_messages(chat_id, limit=HISTORY_SCAN_LIMIT):
                outcome = parse_outcome(msg.raw_text or "")
                if outcome:
                    loaded.append(outcome)
            # iter_messages yields newest -> oldest; reverse to chronological order
            loaded.reverse()
            channel_history[chat_id].extend(loaded)
            print(
                f"Preloaded {len(loaded)} historical wins for channel {chat_id}",
                flush=True,
            )
        except Exception as e:
            print(f"Could not preload history for {chat_id}: {e}", flush=True)


@client.on(events.NewMessage(chats=SOURCE_CHANNELS, incoming=None))
async def handle_message(event):
    message_text = (event.raw_text or "").strip()
    outcome = parse_outcome(message_text)

    # Ignore every message
