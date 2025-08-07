import logging
import re
import asyncio
import threading
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from aiogram.types import Message
from aiogram.client.default import DefaultBotProperties
from aiogram.methods import GetChatMember
import os

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("No BOT_TOKEN found in environment variables")

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()

scan_sessions = {}
name_handle_data = {}
list_storage = {}
collected_message_ids = {}

async def is_admin(message: Message) -> bool:
    chat_id = message.chat.id
    user_id = message.from_user.id
    try:
        member = await bot(GetChatMember(chat_id=chat_id, user_id=user_id))
        return member.status in ["administrator", "creator"]
    except Exception as e:
        logging.error(f"Admin check failed: {e}")
        return False

def extract_name_handle_pairs(text):
    return re.findall(r"Name:\s*(.*?)\s*Engaging With:\s*(@[\w_]+)", text, re.IGNORECASE)

def extract_from_list_format(text):
    return re.findall(r"\d+\.\s*(.*?)\s*\(@([\w_]+)\)", text)

def normalize_handle(handle):
    return re.sub(r"[^a-z]", "", handle.lower().lstrip("@"))

def normalize_text(text):
    return re.sub(r"[^a-z]", "", text.lower())

@dp.message(Command("start"))
async def cmd_start(message: Message):
    await message.answer("Bot is online. Use /scan to start scan mode.")

@dp.message(Command("scan"))
async def handle_scan(message: Message):
    if not await is_admin(message):
        await message.reply("Only group admins can use this command.")
        return

    if not message.reply_to_message or not message.reply_to_message.text:
        await message.reply("❗ Please reply to the Name + Handle list.")
        return

    raw_text = message.reply_to_message.text
    pairs = extract_name_handle_pairs(raw_text)
    if not pairs:
        await message.reply("❌ No valid entries found. Use format:\nName: Alice\nEngaging With: @handle")
        return

    handle_dict = {normalize_handle(handle): (name.strip(), handle.strip()) for name, handle in pairs}
    name_handle_data[message.chat.id] = {
        "handles": handle_dict,
        "collected_text": "",
        "source_msg_id": message.reply_to_message.message_id
    }
    scan_sessions[message.chat.id] = True
    collected_message_ids.pop(message.chat.id, None)
    await message.reply("✅ Engagement list saved. Now send messages or images. Use /done when ready.")

@dp.message(Command("done"))
async def handle_done(message: Message):
    if not await is_admin(message):
        await message.reply("Only group admins can use this command.")
        return

    session = name_handle_data.get(message.chat.id)
    if not session:
        await message.reply("⚠️ No active session found. Use /scan first.")
        return

    normalized = normalize_text(session["collected_text"])
    found, not_found = [], []

    for core, (name, handle) in session["handles"].items():
        (found if core in normalized else not_found).append((name, handle))

    if found:
        await message.reply("✅ Found:\n" + "\n".join(f"{i+1}. {n} ({h})" for i, (n, h) in enumerate(found)))
    if not_found:
        await message.reply("❌ Not Found:\n" + "\n".join(f"{i+1}. {n} ({h})" for i, (n, h) in enumerate(not_found)))

    for msg_id in collected_message_ids.get(message.chat.id, []):
        try:
            await bot.delete_message(message.chat.id, msg_id)
        except Exception as e:
            logging.warning(f"Failed to delete message {msg_id}: {e}")

    scan_sessions.pop(message.chat.id, None)
    name_handle_data.pop(message.chat.id, None)
    collected_message_ids.pop(message.chat.id, None)

@dp.message(F.text.regexp(r"^/list\d+$"))
async def handle_listX(message: Message):
    if not await is_admin(message):
        await message.reply("❌ Only admins can use this command.")
        return

    if not message.reply_to_message or not message.reply_to_message.text:
        await message.reply("❌ Please reply to the list message.")
        return

    list_key = message.text.strip()
    raw_text = message.reply_to_message.text
    entries = extract_from_list_format(raw_text)
    if not entries:
        await message.reply("❌ No valid entries found in list.")
        return

    handle_dict = {normalize_handle(handle): (name.strip(), f"@{handle.strip()}") for name, handle in entries}
    list_storage.setdefault(message.chat.id, {})[list_key] = handle_dict
    await message.reply(f"✅ {list_key} saved with {len(handle_dict)} handles.")

@dp.message(Command("common"))
async def handle_common(message: Message):
    if not await is_admin(message):
        await message.reply("❌ Only admins can use this command.")
        return

    chat_lists = list_storage.get(message.chat.id, {})
    if len(chat_lists) < 2:
        await message.reply("❗ You need at least two /listX sets to compare.")
        return

    all_sets = list(chat_lists.values())
    handle_count = {}
    for handle_dict in all_sets:
        for core_handle in handle_dict:
            handle_count[core_handle] = handle_count.get(core_handle, 0) + 1

    common_handles = {h for h, count in handle_count.items() if count >= 2}
    if not common_handles:
        await message.reply("❗ No common accounts found in 2 or more lists.")
        return

    def get_entry_text(core_handle):
        for handle_dict in all_sets:
            if core_handle in handle_dict:
                name, handle = handle_dict[core_handle]
                return f"{name} ({handle})"
        return f"Unknown (@{core_handle})"

    msg_common = "✅ Accounts common to 2 or more lists:\n" + "\n".join(
        f"{i+1}. {get_entry_text(h)}" for i, h in enumerate(sorted(common_handles))
    )
    await message.reply(msg_common)

@dp.message()
async def collect_message_text(message: Message):
    if not scan_sessions.get(message.chat.id):
        return
    content = message.text or message.caption or ""
    if not content:
        return
    if message.chat.id in name_handle_data:
        name_handle_data[message.chat.id]["collected_text"] += content + "\n"
    collected_message_ids.setdefault(message.chat.id, set()).add(message.message_id)

# ---- Modified HTTP server run inside thread ----
async def handle_health_check(request):
    return web.Response(text="Bot is alive")

def run_http_server():
    async def _run():
        app = web.Application()
        app.router.add_get("/", handle_health_check)
        runner = web.AppRunner(app)
        await runner.setup()
        port = int(os.getenv("PORT", 10000))
        site = web.TCPSite(runner, '0.0.0.0', port)
        await site.start()
        logging.info(f"HTTP server running on port {port}")

        # Keep the server running forever
        while True:
            await asyncio.sleep(3600)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(_run())

# ---- Run HTTP server + Bot together ----
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    threading.Thread(target=run_http_server, daemon=True).start()
    asyncio.run(dp.start_polling(bot))
