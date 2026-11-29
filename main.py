import asyncio
from datetime import datetime, timedelta, timezone
import os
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

# Minimum previous streak (1 upward) required for a cancellation to count toward the alert
MIN_STREAK_VALUE = int(os.environ.get("MIN_STREAK_VALUE", "1"))

# Number of qualifying cancellations in a row required to trigger the alert
TARGET_CANCEL_COUNT = int(os.environ.get("TARGET_CANCEL_COUNT", "7"))

# Numeric chat ID for the streak-count alert
_raw_alert_chat_id = os.environ.get("ALERT_CHAT_ID", "6677697222").strip()
ALERT_CHAT_ID = int(_raw_alert_chat_id) if _raw_alert_chat_id else 6677697222

# Map each of the 10 monitored channels to its own destination channel ID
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

PREPARING_BLOCK = """🚨 ATTENTION! SIGNAL PREPARING 🚨

⏰ Entry opportunity approaching...
🔍 Waiting for confirmation...

🎁 PROMO CODE: LUX10
💰 Use code to earn bonus!"""

CANCELLED_BLOCK = """❌ SIGNAL CANCELLED

🔄 Analysis continuing...
⏳ Waiting for new signal..."""

CONFIRMED_HEADER = "✅ SIGNAL CONFIRMED! 🚀"
CONFIRMED_FOOTER = "⚠️ MAXIMUM 5 MARTINGALES"

WAT_TZ = timezone(timedelta(hours=1))  # Nigeria time (UTC+1)

# Per-channel state:
# {
#   "streak": int,
#   "pending_preparing": bool,
#   "cancel_run_count": int,
# }
channel_states = {}

client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)


def get_channel_state(chat_id: int) -> dict:
    if chat_id not in channel_states:
        channel_states[chat_id] = {
            "streak": 0,
            "pending_preparing": False,
            "cancel_run_count": 0,
        }
    return channel_states[chat_id]


def classify_message(text: str) -> str | None:
    """Returns 'preparing', 'confirmed', 'cancelled', or None for any other message."""
    if PREPARING_BLOCK in text:
        return "preparing"
    if CANCELLED_BLOCK in text:
        return "cancelled"
    if CONFIRMED_HEADER in text and CONFIRMED_FOOTER in text:
        return "confirmed"
    return None


def build_destination_link(sent_result: dict | None, fallback_chat_id: int) -> str | None:
    """Builds a Telegram link from a Bot API sendMessage result object."""
    if not isinstance(sent_result, dict):
        return None
    message_id = sent_result.get("message_id")
    if not message_id:
        return None
    chat_info = sent_result.get("chat") or {}
    username = chat_info.get("username")
    if username:
        return f"https://t.me/{username}/{message_id}"
    raw_id = str(chat_info.get("id") or fallback_chat_id)
    if raw_id.startswith("-100"):
        clean_id = raw_id[4:]
        return f"https://t.me/c/{clean_id}/{message_id}"
    return None


async def send_bot_notification(
    target_chat_id: int, text: str, label: str = "reset alert"
) -> dict | None:
    """Sends a formatted notification via the bot to target_chat_id and returns result."""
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
            data = resp.json()
            print(f"Sent {label} to destination {target_chat_id}", flush=True)
            return data.get("result") if isinstance(data, dict) else None
        except Exception as e:
            print(
                f"Failed to send {label} to {target_chat_id}: {e}",
                flush=True,
            )
            return None


@client.on(events.NewMessage(chats=SOURCE_CHANNELS, incoming=None))
async def handle_message(event):
    message_text = (event.raw_text or "").strip()
    msg_type = classify_message(message_text)

    # Ignore every message except PREPARING, CONFIRMED, and CANCELLED
    if msg_type is None:
        return

    chat = await event.get_chat()
    chat_id = event.chat_id
    chat_title = getattr(chat, "title", str(chat_id))
    dest_chat_id = CHANNEL_MAP.get(chat_id)
    now_wat = datetime.now(WAT_TZ).strftime("%I:%M %p")
    state = get_channel_state(chat_id)

    if msg_type == "preparing":
        state["pending_preparing"] = True
        print(
            f"[{chat_title} | {chat_id}] SIGNAL PREPARING recorded (Current Streak: {state['streak']})",
            flush=True,
        )

    elif msg_type == "confirmed":
        if state["pending_preparing"]:
            state["streak"] += 1
            state["pending_preparing"] = False
            print(
                f"[{chat_title} | {chat_id}] SIGNAL CONFIRMED -> Streak is now {state['streak']} (no alert sent)",
                flush=True,
            )

    elif msg_type == "cancelled":
        prev_streak = state["streak"]
        state["streak"] = 0
        state["pending_preparing"] = False

        dest_msg_link = "N/A"
        if dest_chat_id is not None:
            initial_alert = (
                f"🛑 SIGNAL CANCELLED — STREAK RESET TO 0 🛑\n"
                f"Channel: {chat_title}\n"
                f"Time: {now_wat} WAT\n"
                f"Previous Streak: {prev_streak} → 0\n"
                f"🔗 Preparing Link: N/A\n"
                f"🔗 Cancelled Link: N/A"
            )
            print(initial_alert, flush=True)
            sent_result = await send_bot_notification(
                dest_chat_id, initial_alert, label="reset alert"
            )
            built_link = build_destination_link(sent_result, dest_chat_id)
            if built_link:
                dest_msg_link = built_link
                updated_alert = (
                    f"🛑 SIGNAL CANCELLED — STREAK RESET TO 0 🛑\n"
                    f"Channel: {chat_title}\n"
                    f"Time: {now_wat} WAT\n"
                    f"Previous Streak: {prev_streak} → 0\n"
                    f"🔗 Preparing Link: N/A\n"
                    f"🔗 Cancelled Link: {dest_msg_link}"
                )
                edit_url = f"https://api.telegram.org/bot{BOT_TOKEN}/editMessageText"
                async with httpx.AsyncClient(timeout=15.0) as http_client:
                    try:
                        edit_resp = await http_client.post(
                            edit_url,
                            json={
                                "chat_id": dest_chat_id,
                                "message_id": sent_result["message_id"],
                                "text": updated_alert,
                                "disable_web_page_preview": True,
                            },
                        )
                        edit_resp.raise_for_status()
                    except Exception as e:
                        print(
                            f"Failed to update destination link for {dest_chat_id}: {e}",
                            flush=True,
                        )
        else:
            print(
                f"[{chat_title} | {chat_id}] CANCELLED seen, but chat_id not found in CHANNEL_MAP",
                flush=True,
            )

        if prev_streak >= MIN_STREAK_VALUE:
            state["cancel_run_count"] += 1
            print(
                f"[{chat_title} | {chat_id}] Qualifying cancel count (1 upward): {state['cancel_run_count']}/{TARGET_CANCEL_COUNT}",
                flush=True,
            )
            if state["cancel_run_count"] >= TARGET_CANCEL_COUNT:
                count_alert = (
                    f"🚨 STREAK CANCEL COUNT REACHED {TARGET_CANCEL_COUNT} 🚨\n"
                    f"Channel: {chat_title}\n"
                    f"Time: {now_wat} WAT\n"
                    f"Previous Streak: {prev_streak} → 0\n"
                    f"🔗 Preparing Link: N/A\n"
                    f"🔗 Cancelled Link: {dest_msg_link}"
                )
                print(count_alert, flush=True)
                await send_bot_notification(
                    ALERT_CHAT_ID,
                    count_alert,
                    label=f"cancel-count-{TARGET_CANCEL_COUNT} alert",
                )
                state["cancel_run_count"] = 0
        else:
            state["cancel_run_count"] = 0


async def main():
    print("Starting Telegram userbot...", flush=True)
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError(
            "SESSION_STRING is invalid or expired. Generate a new StringSession and redeploy."
        )
    print(
        "Userbot authorized: tracking streaks silently and routing reset alerts per channel (WAT)...",
        flush=True,
    )
    await client.run_until_disconnected()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        print(f"Fatal startup error: {exc}", flush=True)
        raise
