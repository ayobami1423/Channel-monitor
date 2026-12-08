import asyncio
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta, timezone
import os
import random
import re
from threading import Thread
import traceback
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

# Personal alert chat ID for the separate 100%-sure 2-step alert
_raw_alert_chat_id = os.environ.get("ALERT_CHAT_ID", "6677697222").strip()
ALERT_CHAT_ID = int(_raw_alert_chat_id) if _raw_alert_chat_id else 6677697222

# Where regular range predictions go: "dest_channel", "alert_chat", "both", or "none"
PREDICTION_TARGET = os.environ.get("PREDICTION_TARGET", "dest_channel").strip().lower()

# "weighted" or "top" for regular range predictions
RANGE_MODE = os.environ.get("RANGE_MODE", "weighted").strip().lower()

# Deep history scan so the 100%-sure check has solid sample size
HISTORY_SCAN_LIMIT = int(os.environ.get("HISTORY_SCAN_LIMIT", "1000"))
MAX_HISTORY_WINDOW = int(os.environ.get("MAX_HISTORY_WINDOW", "1000"))

# Strict settings for the separate "100% Sure 2-Step Martingale" alert
SURE_ALERT_PERCENT = float(os.environ.get("SURE_ALERT_PERCENT", "100.0"))
MIN_EXACT_TRANSITIONS = int(os.environ.get("MIN_EXACT_TRANSITIONS", "8"))
SURE_STEP_WIDTH = 2  # Fixed 2-step window (e.g., DIRECT to M1, M1 to M2, M2 to M3)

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

channel_history: dict[int, deque[str]] = defaultdict(
    lambda: deque(maxlen=MAX_HISTORY_WINDOW)
)
chat_title_cache: dict[int, str] = {}
chat_username_cache: dict[int, str | None] = {}

client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
http_client = httpx.AsyncClient(timeout=10.0)


def parse_outcome(text: str) -> str | None:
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


def build_message_link(chat_id: int, username: str | None, message_id: int) -> str:
    if username:
        return f"https://t.me/{username}/{message_id}"
    clean_id = str(chat_id).replace("-100", "")
    return f"https://t.me/c/{clean_id}/{message_id}"


def format_outcome_name(code: str) -> str:
    return "DIRECT" if code == "DIRECT" else f"MARTINGALE {code[1:]}"


def format_range_label(start_idx: int, end_idx: int) -> str:
    start_name = format_outcome_name(OUTCOME_LABELS[start_idx])
    end_name = format_outcome_name(OUTCOME_LABELS[end_idx])
    if start_idx == end_idx:
        return start_name
    return f"{start_name} to {end_name}"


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


def compute_outcome_probabilities(chat_id: int) -> tuple[dict[str, float], int]:
    local_seq = list(channel_history[chat_id])
    last_outcome = local_seq[-1]

    local_probs = compute_transition_probs(local_seq, last_outcome)

    global_weighted: Counter[str] = Counter()
    total_global_samples = 0
    for _, hist in channel_history.items():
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
            raw_scores[label] = 0.75 * p_local + 0.25 * p_global
        else:
            raw_scores[label] = p_local

    total_score = sum(raw_scores.values()) or 1.0
    normalized = {
        label: round((raw_scores[label] / total_score) * 100, 1)
        for label in OUTCOME_LABELS
    }
    return normalized, len(local_seq)


def predict_next_range(
    chat_id: int,
) -> tuple[str, list[int], float, dict[str, float], int]:
    probs, sample_count = compute_outcome_probabilities(chat_id)
    n = len(OUTCOME_LABELS)

    width_factor = {
        1: 0.78,
        2: 1.00,
        3: 1.05,
        4: 0.88,
        5: 0.65,
        6: 0.40,
    }

    candidates: list[tuple[str, list[int], float, float]] = []
    for start in range(n):
        for end in range(start, n):
            span = end - start + 1
            raw_prob = round(
                sum(probs[OUTCOME_LABELS[i]] for i in range(start, end + 1)), 1
            )
            score = raw_prob * width_factor.get(span, 0.75)
            label = format_range_label(start, end)
            candidates.append((label, list(range(start, end + 1)), raw_prob, score))

    if RANGE_MODE == "top":
        best = max(candidates, key=lambda c: c[3])
    else:
        weights = [max(c[3], 0.01) for c in candidates]
        best = random.choices(candidates, weights=weights, k=1)[0]

    picked_label, indices, picked_prob, _ = best
    return picked_label, indices, picked_prob, probs, sample_count


def find_100_percent_two_step(chat_id: int) -> dict | None:
    """
    Checks if all historical outcomes immediately following `last_outcome` in this
    channel fall inside a single 2-step Martingale range (e.g. DIRECT to M1,
    M1 to M2, M2 to M3, M3 to M4, M4 to M5) with >= MIN_EXACT_TRANSITIONS samples.
    """
    seq = list(channel_history[chat_id])
    if len(seq) < MIN_EXACT_TRANSITIONS + 1:
        return None

    last_outcome = seq[-1]
    next_outcomes: list[str] = []
    for i in range(len(seq) - 1):
        if seq[i] == last_outcome:
            next_outcomes.append(seq[i + 1])

    total_matches = len(next_outcomes)
    if total_matches < MIN_EXACT_TRANSITIONS:
        return None

    counts = Counter(next_outcomes)
    best_pair = None

    for start in range(len(OUTCOME_LABELS) - SURE_STEP_WIDTH + 1):
        end = start + SURE_STEP_WIDTH - 1
        pair_labels = OUTCOME_LABELS[start : end + 1]
        hits = sum(counts[lbl] for lbl in pair_labels)
        pct = round((hits / total_matches) * 100, 1)

        if pct >= SURE_ALERT_PERCENT:
            # Prefer the pair where both steps actually contributed or higher hit split
            pair_name = format_range_label(start, end)
            split_str = " & ".join(
                f"{format_outcome_name(lbl)}: {counts[lbl]}/{total_matches}"
                for lbl in pair_labels
            )
            candidate = {
                "range_name": pair_name,
                "percent": pct,
                "hits": hits,
                "total": total_matches,
                "split": split_str,
                "last_outcome": last_outcome,
            }
            if best_pair is None or hits > best_pair["hits"]:
                best_pair = candidate

    return best_pair


async def send_as_bot(target_chat_id: int, text: str, label: str = "prediction"):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": target_chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    try:
        resp = await http_client.post(url, json=payload)
        if resp.status_code != 200:
            print(
                f"Bot API rejected {label} to {target_chat_id} ({resp.status_code}): {resp.text}",
                flush=True,
            )
        else:
            print(f"Bot sent {label} to {target_chat_id}", flush=True)
    except Exception as e:
        print(f"Failed bot {label} to {target_chat_id}: {e}", flush=True)


async def preload_channel_histories():
    print(
        f"Scanning up to {HISTORY_SCAN_LIMIT} past messages per source channel...",
        flush=True,
    )
    for chat_id in SOURCE_CHANNELS:
        loaded: list[str] = []
        try:
            entity = await client.get_entity(chat_id)
            chat_title_cache[chat_id] = getattr(entity, "title", str(chat_id))
            chat_username_cache[chat_id] = getattr(entity, "username", None)
            async for msg in client.iter_messages(entity, limit=HISTORY_SCAN_LIMIT):
                outcome = parse_outcome(msg.raw_text or "")
                if outcome:
                    loaded.append(outcome)
            loaded.reverse()
            channel_history[chat_id].extend(loaded)
            print(
                f"Preloaded {len(loaded)} wins for [{chat_title_cache[chat_id]} | {chat_id}]",
                flush=True,
            )
        except Exception as e:
            chat_title_cache.setdefault(chat_id, str(chat_id))
            chat_username_cache.setdefault(chat_id, None)
            print(f"Could not preload history for {chat_id}: {e}", flush=True)
        await asyncio.sleep(0.15)


@client.on(events.NewMessage(chats=SOURCE_CHANNELS, incoming=None))
async def handle_message(event):
    try:
        message_text = (event.raw_text or "").strip()
        outcome = parse_outcome(message_text)

        if outcome is None:
            return

        chat_id = event.chat_id
        chat_title = chat_title_cache.get(chat_id) or str(chat_id)
        username = chat_username_cache.get(chat_id)
        msg_link = build_message_link(chat_id, username, event.id)
        now_wat = datetime.now(WAT_TZ).strftime("%I:%M %p")
        result_mult = extract_result_multiplier(message_text)

        channel_history[chat_id].append(outcome)

        # 1. Check for the separate 100%-sure 2-step Martingale alert
        sure_match = find_100_percent_two_step(chat_id)
        if sure_match:
            sure_text = (
                f"🔥 100% SURE 2-STEP MARTINGALE ALERT 🔥\n"
                f"Channel: {chat_title}\n"
                f"Time: {now_wat} WAT\n"
                f"Trigger Win: {format_outcome_name(outcome)} ({result_mult})\n"
                f"🎯 Guaranteed 2-Step Zone: {sure_match['range_name']}\n"
                f"✅ Historical Accuracy: {sure_match['percent']}% ({sure_match['hits']}/{sure_match['total']} times after {format_outcome_name(sure_match['last_outcome'])})\n"
                f"📌 Step Split: {sure_match['split']}\n"
                f"🔗 Source Link: {msg_link}"
            )
            print(sure_text, flush=True)
            await send_as_bot(
                ALERT_CHAT_ID, sure_text, label="100% sure 2-step alert"
            )

        # 2. Regular range prediction to destination channels
        range_label, _, range_prob, probs, sample_count = predict_next_range(chat_id)
        print(
            f"[{chat_title} | {chat_id}] Win={outcome} ({result_mult}) -> "
            f"Range: {range_label} ({range_prob}%)",
            flush=True,
        )

        breakdown_lines = " | ".join(
            f"{k}: {probs[k]}%" for k in OUTCOME_LABELS
        )
        recent_5 = " → ".join(list(channel_history[chat_id])[-5:])

        prediction_text = (
            f"🎯 PREDICTED NEXT RANGE: {range_label} ({range_prob}%)\n"
            f"Channel: {chat_title}\n"
            f"Time: {now_wat} WAT\n"
            f"Latest Win: {format_outcome_name(outcome)} ({result_mult})\n"
            f"Recent 5: {recent_5}\n"
            f"📊 Single Odds ({sample_count} wins):\n"
            f"{breakdown_lines}\n"
            f"🔗 Source Link: {msg_link}"
        )

        dest_chat_id = CHANNEL_MAP.get(chat_id)
        tasks = []
        if PREDICTION_TARGET in ("dest_channel", "both") and dest_chat_id:
            tasks.append(
                send_as_bot(dest_chat_id, prediction_text, label="range prediction")
            )
        if PREDICTION_TARGET in ("alert_chat", "both"):
            tasks.append(
                send_as_bot(ALERT_CHAT_ID, prediction_text, label="range prediction")
            )
        if tasks:
            await asyncio.gather(*tasks)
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
    print("Userbot authorized. Loading dialogs...", flush=True)
    await client.get_dialogs(limit=100)
    await preload_channel_histories()
    print(
        f"Userbot ready: 2-step {SURE_ALERT_PERCENT}% alert -> {ALERT_CHAT_ID} "
        f"(min {MIN_EXACT_TRANSITIONS} samples); range predictions -> {PREDICTION_TARGET}...",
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
