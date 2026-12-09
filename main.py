import os
import re
import json
import asyncio
from datetime import datetime, timedelta
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import ChatPermissions

token_env = os.environ.get("BOT_TOKEN")
port_env = int(os.environ.get("PORT", 10000))

bot = Bot(token=token_env)
dp = Dispatcher()

# Регулярка для ссылок: http/https, t.me, telegram.me, любые домены вида xxx.yyy
LINK_REGEX = re.compile(
    r"(https?://\S+|t\.me/\S+|telegram\.me/\S+|[a-zA-Z0-9.-]+\.(?:com|ru|org|net|io|me|ai|xyz|info|biz|top|online|site|club|pro|tech|store|app|link|dev|co)(?:/\S*)?)",
    re.IGNORECASE
)

USERS_CACHE_FILE = "users_cache.json"
SETTINGS_FILE = "chat_settings.json"

def load_json(filename):
    if os.path.exists(filename):
        try:
            with open(filename, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_json(filename, data):
    try:
        with open(filename, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception:
        pass

user_cache = load_json(USERS_CACHE_FILE)
# settings: { str(chat_id): {"block_links": True} }
chat_settings = load_json(SETTINGS_FILE)

def is_links_blocked(chat_id: int) -> bool:
    cid = str(chat_id)
    # По умолчанию защита от ссылок включена (True)
    return chat_settings.get(cid, {}).get("block_links", True)

def set_links_blocked(chat_id: int, blocked: bool):
    cid = str(chat_id)
    if cid not in chat_settings:
        chat_settings[cid] = {}
    chat_settings[cid]["block_links"] = blocked
    save_json(SETTINGS_FILE, chat_settings)

def remember_user(user: types.User):
    if not user:
        return
    changed = False
    if user.username:
        uname = user.username.lower().lstrip("@")
        if user_cache.get(uname) != user.id:
            user_cache[uname] = user.id
            changed = True
    if changed:
        save_json(USERS_CACHE_FILE, user_cache)

async def is_admin(chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ["administrator", "creator"]
    except Exception:
        return False

def parse_time_duration(time_str: str):
    if not time_str:
        return None, ""
    match = re.match(r"^(\d+)([smhdwсчдн]?)$", time_str.lower())
    if not match:
        return None, ""
    amount = int(match.group(1))
    unit = match.group(2) or "m"

    if unit in ["s", "с"]:
        return timedelta(seconds=amount), f"{amount} сек."
    elif unit in ["m", "м"]:
        return timedelta(minutes=amount), f"{amount} мин."
    elif unit in ["h", "ч"]:
        return timedelta(hours=amount), f"{amount} ч."
    elif unit in ["d", "д"]:
        return timedelta(days=amount), f"{amount} дн."
    elif unit in ["w", "н"]:
        return timedelta(weeks=amount), f"{amount} нед."
    return None, ""

async def resolve_target(message: types.Message):
    if message.reply_to_message and message.reply_to_message.from_user:
        u = message.reply_to_message.from_user
        remember_user(u)
        return u.id, u.full_name

    if message.entities:
        for entity in message.entities:
            if entity.type == "text_mention" and entity.user:
                u = entity.user
                remember_user(u)
                return u.id, u.full_name

    args = message.text.split() if message.text else []
    for arg in args[1:]:
        clean = arg.lstrip("@").lower()
        if clean.isdigit():
            uid = int(clean)
            return uid, f"ID:{uid}"
        if clean in user_cache:
            uid = user_cache[clean]
            return uid, f"@{clean}"

    return None, None

def has_links(message: types.Message) -> bool:
    all_entities = (message.entities or []) + (message.caption_entities or [])
    for ent in all_entities:
        if ent.type in ["url", "text_link"]:
            return True

    text_to_check = (message.text or "") + " " + (message.caption or "")
    if text_to_check.strip() and LINK_REGEX.search(text_to_check):
        return True

    return False

@dp.message(Command("start", "старт"))
async def cmd_start(message: types.Message):
    await message.reply(
        "Привет! Я бот-модератор.\n"
        "Добавь меня в группу и выдай права администратора (удаление сообщений, блокировка участников).\n\n"
        "Команды управления ссылками:\n"
        "• /declinelinks или /запретитьссылки — включить удаление ссылок и мут\n"
        "• /allowlinks или /разрешитьссылки — разрешить ссылки в чате"
    )

@dp.message(Command("declinelinks", "запретитьссылки"))
async def cmd_decline_links(message: types.Message):
    if not await is_admin(message.chat.id, message.from_user.id):
        return
    set_links_blocked(message.chat.id, True)
    await message.reply("🛡️ Запрет ссылок включён! Любые ссылки от участников будут удаляться, а нарушители — отправляться в мут.")

@dp.message(Command("allowlinks", "разрешитьссылки"))
async def cmd_allow_links(message: types.Message):
    if not await is_admin(message.chat.id, message.from_user.id):
        return
    set_links_blocked(message.chat.id, False)
    await message.reply("🔓 Ссылки разрешены. Бот не будет удалять сообщения со ссылками.")

@dp.message(Command("ban", "бан"))
async def cmd_ban(message: types.Message):
    if not await is_admin(message.chat.id, message.from_user.id):
        return
    user_id, name = await resolve_target(message)
    if not user_id:
        await message.reply("Не удалось найти пользователя. Подожди пока он напишет в чат или ответь на его сообщение.")
        return
    try:
        await bot.ban_chat_member(message.chat.id, user_id)
        await message.reply(f"Пользователь {name} заблокирован.")
    except Exception as e:
        await message.reply(f"Ошибка при блокировке: {e}")

@dp.message(Command("unban", "разбан"))
async def cmd_unban(message: types.Message):
    if not await is_admin(message.chat.id, message.from_user.id):
        return
    user_id, name = await resolve_target(message)
    if not user_id:
        await message.reply("Не удалось найти пользователя. Подожди пока он напишет в чат или ответь на его сообщение.")
        return
    try:
        await bot.unban_chat_member(message.chat.id, user_id, only_if_banned=True)
        await message.reply(f"Пользователь {name} разблокирован.")
    except Exception as e:
        await message.reply(f"Ошибка при разбане: {e}")

@dp.message(Command("mute", "мут"))
async def cmd_mute(message: types.Message):
    if not await is_admin(message.chat.id, message.from_user.id):
        return
    user_id, name = await resolve_target(message)
    if not user_id:
        await message.reply("Не удалось найти пользователя. Подожди пока он напишет в чат или ответь на его сообщение.")
        return

    args = message.text.split() if message.text else []
    duration_delta = timedelta(minutes=15)
    duration_text = "15 мин."

    for arg in args[1:]:
        delta, txt = parse_time_duration(arg)
        if delta:
            duration_delta = delta
            duration_text = txt
            break

    if duration_delta.total_seconds() < 30:
        await message.reply("Минимальное время мута в Telegram — 30 секунд.")
        return

    until_date = datetime.now() + duration_delta
    permissions = ChatPermissions(can_send_messages=False)
    try:
        await bot.restrict_chat_member(
            chat_id=message.chat.id,
            user_id=user_id,
            permissions=permissions,
            until_date=until_date
        )
        await message.reply(f"Пользователь {name} отправлен в мут на {duration_text}")
    except Exception as e:
        await message.reply(f"Ошибка при муте: {e}")

@dp.message(Command("unmute", "размут"))
async def cmd_unmute(message: types.Message):
    if not await is_admin(message.chat.id, message.from_user.id):
        return
    user_id, name = await resolve_target(message)
    if not user_id:
        await message.reply("Не удалось найти пользователя. Подожди пока он напишет в чат или ответь на его сообщение.")
        return

    permissions = ChatPermissions(
        can_send_messages=True,
        can_send_media_messages=True,
        can_send_other_messages=True,
        can_add_web_page_previews=True
    )
    try:
        await bot.restrict_chat_member(chat_id=message.chat.id, user_id=user_id, permissions=permissions)
        await message.reply(f"С пользователя {name} сняты ограничения.")
    except Exception as e:
        await message.reply(f"Ошибка при размуте: {e}")

@dp.message()
async def handle_all_messages(message: types.Message):
    if message.from_user:
        remember_user(message.from_user)
    if message.reply_to_message and message.reply_to_message.from_user:
        remember_user(message.reply_to_message.from_user)

    if message.chat.type == "private":
        return

    if await is_admin(message.chat.id, message.from_user.id):
        return

    if not is_links_blocked(message.chat.id):
        return

    if has_links(message):
        user_name = message.from_user.first_name if message.from_user else "Участник"
        user_id = message.from_user.id if message.from_user else None

        try:
            await message.delete()
        except Exception:
            pass

        muted = False
        if user_id:
            try:
                until_date = datetime.now() + timedelta(minutes=15)
                permissions = ChatPermissions(can_send_messages=False)
                await bot.restrict_chat_member(
                    chat_id=message.chat.id,
                    user_id=user_id,
                    permissions=permissions,
                    until_date=until_date
                )
                muted = True
            except Exception:
                muted = False

        if muted:
            await message.answer(f"🚫 {user_name}, отправка ссылок запрещена! Вы получили мут на 15 минут.")
        else:
            await message.answer(f"🚫 {user_name}, отправка ссылок запрещена!")

async def handle_ping(request):
    return web.Response(text="Bot is alive and running!")

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", handle_ping)
    app.router.add_get("/healthz", handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port_env)
    await site.start()

async def main():
    if not token_env:
        raise ValueError("BOT_TOKEN не задан в Environment Variables на Render!")
    await start_web_server()
    print(f"Web server started on port {port_env}")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
