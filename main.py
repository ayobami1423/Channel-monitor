import asyncio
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

# Minimum Martingale step (2 upward) that counts toward the streak
MIN_MARTINGALE_STEP = int(os.environ.get("MIN_MARTINGALE_STEP", "2"))

# Consecutive Martingale 2+ wins required per cycle
TARGET_M2_STREAK = int(os.environ.get("TARGET_M2_STREAK", "2"))

# Numeric chat ID for Martingale 2+ streak alerts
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

WAT_TZ = timezone(timedelta(hours=1))  # Nigeria time (UTC+1)

# Per-source-channel tracking:
# {
#   "streak": int,
#   "waiting_for_reset": bool,    # True after completing a 2x M2+ pair until Direct or M1 arrives
#   "first_pair_seen": bool,      # False = Cycle 1 (skip 2x pair); True = Cycle 2 (alert on 2x pair)
# }
channel_m2_state: dict[int, dict] = {}

client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)


def get_channel_m2_state(chat_id: int) -> dict:
    if chat_id not in channel_m2_state:
        channel_m2_state[chat_id] = {
            "streak": 0,
            "waiting_for_reset": False,
            "first_pair_seen": False,
        }
    return channel_m2_state[chat_id]


def parse_win_kind(text: str) -> tuple[str, int | None] | None:
    """
    Ignore every message except result messages with WIN (DIRECT) or WIN (MARTINGALE <N>).
    """
    if "YOU WON!" not in text and "MEGA WIN!" not in text:
        return None
    if "Result:" not in text:
        return None
    if "(WIN (DIRECT))" in text:
        return ("direct", None)
    match = re.search(r"\(WIN \(MARTINGALE\s+(\d+)\)\)", text)
    if match:
        return ("martingale", int(match.group(1)))
    return None


def extract_result_multiplier(text: str) -> str:
    match = re.search(r"Result:\s*([0-9]+(?:\.[0-9]+)?x)", text)
    return match.group(1) if match else "N/A"


def build_message_link(chat, message_id: int) -> str:
    if getattr(chat, "username", None):
        return f"https://t.me/{chat.username}/{message_id}"
    clean_id = str(chat.id).replace("-100", "")
    return f"https://t.me/c/{clean_id}/{message_id}"


async def send_bot_notification(target_chat_id: int, text: str, label: str = "alert"):
    """Sends a formatted notification via the bot to target_chat_id."""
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


@client.on(events.NewMessage(chats=SOURCE_CHANNELS, incoming=None))
async def handle_message(event):
    message_text = (event.raw_text or "").strip()
    win_info = parse_win_kind(message_text)

    # Ignore every message except result messages
    if win_info is None:
        return

    chat = await event.get_chat()
    chat_id = event.chat_id
    chat_title = getattr(chat, "title", str(chat_id))
    msg_link = build_message_link(chat, event.id)
    now_wat = datetime.now(WAT_TZ).strftime("%I:%M %p")
    result_mult = extract_result_multiplier(message_text)
    win_type, mg_step = win_info
    state = get_channel_m2_state(chat_id)

    # Direct win or Martingale 1 resets streak and unlocks counting
    if win_type == "direct" or (mg_step is not None and mg_step < MIN_MARTINGALE_STEP):
        had_partial_cycle_two = state["first_pair_seen"] and state["streak"] > 0
        state["streak"] = 0
        state["waiting_for_reset"] = False
        if had_partial_cycle_two:
            # 2nd cycle had only partial M2+ streak before Direct/M1 -> restart from Cycle 1
            state["first_pair_seen"] = False
            print(
                f"[{chat_title} | {chat_id}] {win_type.upper()}{f' {mg_step}' if mg_step else ''} "
                f"({result_mult}) after partial 2nd-cycle streak -> reset to Cycle 1",
                flush=True,
            )
        else:
            print(
                f"[{chat_title} | {chat_id}] {win_type.upper()}{f' {mg_step}' if mg_step else ''} "
                f"({result_mult}) -> M2+ streak reset to 0 and unlocked (cycle={'2nd' if state['first_pair_seen'] else '1st'})",
                flush=True,
            )
        return

    # Martingale 2 or above: if already completed a pair in this window, wait for Direct or Martingale 1
    if state["waiting_for_reset"]:
        print(
            f"[{chat_title} | {chat_id}] MARTINGALE {mg_step} ({result_mult}) "
            f"-> waiting for a DIRECT win or MARTINGALE 1 before counting again",
            flush=True,
        )
        return

    state["streak"] += 1
    current_streak = state["streak"]
    print(
        f"[{chat_title} | {chat_id}] MARTINGALE {mg_step} ({result_mult}) "
        f"-> M2+ streak: {current_streak}/{TARGET_M2_STREAK} (cycle={'2nd' if state['first_pair_seen'] else '1st'})",
        flush=True,
    )

    if current_streak >= TARGET_M2_STREAK:
        state["streak"] = 0
        state["waiting_for_reset"] = True

        if not state["first_pair_seen"]:
            # 1st cycle pair complete: skip alert, wait for Direct/M1 reset, then enter 2nd cycle
            state["first_pair_seen"] = True
            print(
                f"[{chat_title} | {chat_id}] 1st-cycle {TARGET_M2_STREAK}x M2+ pair complete (no alert) "
                f"-> waiting for DIRECT/M1 reset",
                flush=True,
            )
        else:
            # 2nd cycle pair complete: send alert and restart from Cycle 1
            alert_text = (
                f"🚨 2ND-CYCLE {TARGET_M2_STREAK}x MARTINGALE {MIN_MARTINGALE_STEP}+ ALERT 🚨\n"
                f"Channel: {chat_title}\n"
                f"Time: {now_wat} WAT\n"
                f"Latest Win: MARTINGALE {mg_step} ({result_mult})\n"
                f"🔗 Source Link: {msg_link}"
            )
            print(alert_text, flush=True)
            await send_bot_notification(
                ALERT_CHAT_ID,
                alert_text,
                label=f"2nd-cycle M{MIN_MARTINGALE_STEP}+ pair alert",
            )
            state["first_pair_seen"] = False


async def main():
    print("Starting Telegram userbot...", flush=True)
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError(
            "SESSION_STRING is invalid or expired. Generate a new StringSession and redeploy."
        )
    print(
        f"Userbot authorized: tracking {TARGET_M2_STREAK}x M{MIN_MARTINGALE_STEP}+ cycles "
        f"(skip 1st -> alert on 2nd; partial 2nd followed by Direct/M1 resets to 1st) per source channel (WAT)...",
        flush=True,
    )
    await client.run_until_disconnected()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        print(f"Fatal startup error: {exc}", flush=True)
        raise
