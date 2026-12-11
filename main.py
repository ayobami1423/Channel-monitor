import asyncio
from collections import defaultdict, deque
import os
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

_raw_alert_chat_id = os.environ.get("ALERT_CHAT_ID", "6677697222").strip()
ALERT_CHAT_ID = int(_raw_alert_chat_id) if _raw_alert_chat_id else 6677697222

# Where streak/reset channel updates go: "dest_channel" (each mapped destination), "alert_chat", or "both"
REPORT_TARGET = os.environ.get("REPORT_TARGET", "dest_channel").strip().lower()

HISTORY_SCAN_LIMIT = int(os.environ.get("HISTORY_SCAN_LIMIT", "1000"))
MAX_HISTORY_WINDOW = int(os.environ.get("MAX_HISTORY_WINDOW", "1000"))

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
DEST_CHANNELS = set(CHANNEL_MAP.values())
DEST_TO_SOURCE = {dest_id: src_id for src_id, dest_id in CHANNEL_MAP.items()}

channel_history: dict[int, deque[str]] = defaultdict(
    lambda: deque(maxlen=MAX_HISTORY_WINDOW)
)
channel_streak: dict[int, int] = defaultdict(int)
channel_consecutive_directs: dict[int, int] = defaultdict(int)
# Armed when a streak occurs; fires once on the first reset after that streak, then disarms
channel_armed_for_first_reset: dict[int, bool] = defaultdict(bool)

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


def record_outcome_and_streak(
    chat_id: int, outcome: str
) -> tuple[bool, bool, bool, int]:
    """
    Updates history, consecutive DIRECTs, and streak.
    Returns: (did_reset, counted_streak_now, is_first_reset_after_streak, current_streak)
    """
    channel_history[chat_id].append(outcome)

    did_reset = False
    counted_streak = False
    first_reset_after_streak = False

    if outcome == "DIRECT":
        channel_consecutive_directs[chat_id] += 1
        if channel_consecutive_directs[chat_id] >= 2:
            did_reset = True
            channel_streak[chat_id] = 0
            if channel_armed_for_first_reset[chat_id]:
                first_reset_after_streak = True
                channel_armed_for_first_reset[chat_id] = False
    else:
        if channel_consecutive_directs[chat_id] == 1:
            channel_streak[chat_id] += 1
            counted_streak = True
            channel_armed_for_first_reset[chat_id] = True
        channel_consecutive_directs[chat_id] = 0

    return (
        did_reset,
        counted_streak,
        first_reset_after_streak,
        channel_streak[chat_id],
    )


async def send_as_bot(target_chat_id: int, text: str, label: str = "update"):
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
            for item in loaded:
                record_outcome_and_streak(chat_id, item)
            print(
                f"Preloaded {len(loaded)} wins for [{chat_title_cache[chat_id]} | {chat_id}] "
                f"(streak={channel_streak[chat_id]}, armed_reset={channel_armed_for_first_reset[chat_id]})",
                flush=True,
            )
        except Exception as e:
            chat_title_cache.setdefault(chat_id, str(chat_id))
            chat_username_cache.setdefault(chat_id, None)
            print(f"Could not preload history for {chat_id}: {e}", flush=True)
        await asyncio.sleep(0.15)


@client.on(events.NewMessage(chats=DEST_CHANNELS, incoming=None))
async def monitor_destination_channel(event):
    """
    Monitors destination channels for reset messages posted after a streak and
    alerts ALERT_CHAT_ID only on the first reset after a streak.
    """
    try:
        text = (event.raw_text or "").strip()
        if "🔄 RESET" not in text:
            return

        dest_id = event.chat_id
        src_id = DEST_TO_SOURCE.get(dest_id)
        if src_id is None:
            return

        if not channel_armed_for_first_reset[src_id]:
            return

        channel_armed_for_first_reset[src_id] = False
        src_title = chat_title_cache.get(src_id) or str(src_id)
        dest_username = chat_username_cache.get(dest_id)
        dest_link = build_message_link(dest_id, dest_username, event.id)

        alert_text = (
            f"🚨 FIRST RESET AFTER STREAK\n"
            f"📌 Channel: {src_title}\n"
            f"🔄 Reset Message: {text.splitlines()[0]}\n"
            f"🔗 Destination Link: {dest_link}"
        )
        await send_as_bot(ALERT_CHAT_ID, alert_text, label="first-reset alert")
    except Exception:
        print("Error monitoring destination channel:", flush=True)
        traceback.print_exc()


@client.on(events.NewMessage(chats=SOURCE_CHANNELS, incoming=None))
async def handle_message(event):
    try:
        message_text = (event.raw_text or "").strip()
        outcome = parse_outcome(message_text)

        if outcome is None:
            return

        chat_id = event.chat_id
        dest_chat_id = CHANNEL_MAP.get(chat_id)
        chat_title = chat_title_cache.get(chat_id) or str(chat_id)
        username = chat_username_cache.get(chat_id)
        msg_link = build_message_link(chat_id, username, event.id)
        result_mult = extract_result_multiplier(message_text)

        did_reset, counted_streak, first_reset_after_streak, streak_val = (
            record_outcome_and_streak(chat_id, outcome)
        )

        if not did_reset and not counted_streak:
            return

        if did_reset:
            status_line = "🔄 RESET → Streak: 0"
        else:
            status_line = f"🔥 STREAK #{streak_val}"

        report_text = (
            f"📌 Channel: {chat_title}\n"
            f"🏆 Result: {format_outcome_name(outcome)} ({result_mult})\n"
            f"{status_line}\n"
            f"🔗 Source Link: {msg_link}"
        )

        print(f"[{chat_title}] {status_line}", flush=True)

        tasks = []
        if REPORT_TARGET in ("dest_channel", "both") and dest_chat_id:
            tasks.append(send_as_bot(dest_chat_id, report_text, label="channel update"))
        if REPORT_TARGET in ("alert_chat", "both"):
            tasks.append(send_as_bot(ALERT_CHAT_ID, report_text, label="channel update"))

        if first_reset_after_streak:
            channel_armed_for_first_reset[chat_id] = False
            reset_alert = (
                f"🚨 FIRST RESET AFTER STREAK\n"
                f"📌 Channel: {chat_title}\n"
                f"🏆 Result: {format_outcome_name(outcome)} ({result_mult})\n"
                f"🔄 RESET → Streak: 0\n"
                f"🔗 Source Link: {msg_link}"
            )
            tasks.append(
                send_as_bot(ALERT_CHAT_ID, reset_alert, label="first-reset alert")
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
    print(f"Userbot ready (target={REPORT_TARGET}, alert_chat={ALERT_CHAT_ID})...", flush=True)
    await client.run_until_disconnected()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        print(f"Fatal startup error: {exc}", flush=True)
        traceback.print_exc()
        raise
