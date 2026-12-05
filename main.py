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
        alpha = min(0.85, total_trans / (total_trans + 10.0))
        probs[label] = alpha * p_trans + (1.0 - alpha) * p_overall

    return probs


def predict_next_outcome(chat_id: int) -> tuple[str, dict[str, float], int]:
    local_seq = list(channel_history[chat_id])
    last_outcome = local_seq[-1]

    local_probs = compute_transition_probs(local_seq, last_outcome)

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
        p_local = local_probs[label]
        if total_global_samples > 0:
            p_global = global_weighted[label] / total_global_samples
            combined = 0.75 * p_local + 0.25 * p_global
        else:
            combined = p_local
        raw_scores[label] = combined

    total_score = sum(raw_scores.values()) or 1.0
    normalized = {
        label: round((raw_scores[label] / total_score) * 100, 1)
        for label in OUTCOME_LABELS
    }

    if PREDICTION_MODE == "top":
        picked_label = max(normalized, key=lambda k: normalized[k])
    else:
        weights = [max(raw_scores[label], 0.0) for label in OUTCOME_LABELS]
        picked_label = random.choices(OUTCOME_LABELS, weights=weights, k=1)[0]

    return picked_label, normalized, len(local_seq)


def format_outcome_name(code: str) -> str:
    return "DIRECT" if code == "DIRECT" else f"MARTINGALE {code[1:]}"


async def send_to_destination(dest_chat_id: int, text: str):
    try:
        dest_entity = await client.get_entity(dest_chat_id)
        await client.send_message(dest_entity, text, link_preview=False)
        print(f"Sent DIRECT prediction to destination {dest_chat_id}", flush=True)
    except Exception as e:
        print(f"Failed to send to destination {dest_chat_id}: {e}", flush=True)


async def preload_channel_histories():
    """Fetches older win messages from all 10 source channels before live tracking starts."""
    print(
        f"Scanning up to {HISTORY_SCAN_LIMIT} past messages per source channel...",
        flush=True,
    )
    for chat_id in SOURCE_CHANNELS:
        loaded: list[str] = []
        try:
            entity = await client.get_entity(chat_id)
            async for msg in client.iter_messages(entity, limit=HISTORY_SCAN_LIMIT):
                outcome = parse_outcome(msg.raw_text or "")
                if outcome:
                    loaded.append(outcome)
            loaded.reverse()
            channel_history[chat_id].extend(loaded)
            print(
                f"Preloaded {len(loaded)} historical wins for channel {chat_id}",
                flush=True,
            )
        except Exception as e:
            print(f"Could not preload history for {chat_id}: {e}", flush=True)
        await asyncio.sleep(0.3)


@client.on(events.NewMessage(chats=SOURCE_CHANNELS, incoming=None))
async def handle_message(event):
    try:
        message_text = (event.raw_text or "").strip()
        outcome = parse_outcome(message_text)

        if outcome is None:
            return

        chat = await event.get_chat()
        chat_id = event.chat_id
        chat_title = getattr(chat, "title", str(chat_id))
        msg_link = build_message_link(chat, event.id)
        now_wat = datetime.now(WAT_TZ).strftime("%I:%M %p")
        result_mult = extract_result_multiplier(message_text)

        channel_history[chat_id].append(outcome)
        best_code, probs, sample_count = predict_next_outcome(chat_id)

        print(
            f"[{chat_title} | {chat_id}] Win={outcome} ({result_mult}) -> "
            f"Picked prediction: {best_code} ({probs[best_code]}%)",
            flush=True,
        )

        # Only post to the destination channel when the picked prediction is DIRECT
        if best_code != "DIRECT":
            return

        dest_chat_id = CHANNEL_MAP.get(chat_id)
        if not dest_chat_id:
            return

        sorted_probs = sorted(probs.items(), key=lambda x: x[1], reverse=True)
        breakdown_lines = " | ".join(
            f"{format_outcome_name(k)}: {v}%" for k, v in sorted_probs
        )
        recent_5 = " → ".join(list(channel_history[chat_id])[-5:])

        prediction_text = (
            f"🎯 PREDICTED NEXT WIN: DIRECT ({probs['DIRECT']}%)\n"
            f"Channel: {chat_title}\n"
            f"Time: {now_wat} WAT\n"
            f"Latest Win: {format_outcome_name(outcome)} ({result_mult})\n"
            f"Recent 5: {recent_5}\n"
            f"📊 Odds Breakdown ({sample_count} wins analyzed):\n"
            f"{breakdown_lines}\n"
            f"🔗 Source Link: {msg_link}"
        )
        print(prediction_text, flush=True)
        await send_to_destination(dest_chat_id, prediction_text)
    except Exception:
        print("Error handling incoming message:", flush=True)
        traceback.print_exc()


async def main():
    print("Starting Telegram userbot...", flush=True)
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError(
            "SESSION_STRING is invalid or expired. Generate a new StringSession and redeploy."
        )
    print("Userbot authorized. Loading dialogs to warm up channel cache...", flush=True)
    await client.get_dialogs(limit=100)
    await preload_channel_histories()
    print(
        f"Userbot ready (mode={PREDICTION_MODE}): posting DIRECT predictions to each mapped destination channel (WAT)...",
        flush=True,
    )
    await client.run_until_disconnected()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        print(f"Fatal startup error: {exc}", flush=True)
        traceback.print_exc()
        raise
