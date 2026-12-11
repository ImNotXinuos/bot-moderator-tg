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
ADMIN_MUTES_FILE = "admin_mutes.json"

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
# Виртуальные муты администраторов: ключ "chat_id:user_id", значение — Unix timestamp окончания.
admin_mutes = load_json(ADMIN_MUTES_FILE)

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

async def get_member_status(chat_id: int, user_id: int):
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status
    except Exception:
        return None

async def is_admin(chat_id: int, user_id: int) -> bool:
    # Замученный администратор не может выполнять команды модерации до размутa.
    if is_admin_muted(chat_id, user_id):
        return False
    return await get_member_status(chat_id, user_id) in ["administrator", "creator"]

def admin_mute_key(chat_id: int, user_id: int) -> str:
    return f"{chat_id}:{user_id}"

def set_admin_mute(chat_id: int, user_id: int, until_date: datetime):
    admin_mutes[admin_mute_key(chat_id, user_id)] = until_date.timestamp()
    save_json(ADMIN_MUTES_FILE, admin_mutes)

def clear_admin_mute(chat_id: int, user_id: int) -> bool:
    key = admin_mute_key(chat_id, user_id)
    existed = key in admin_mutes
    admin_mutes.pop(key, None)
    if existed:
        save_json(ADMIN_MUTES_FILE, admin_mutes)
    return existed

def is_admin_muted(chat_id: int, user_id: int) -> bool:
    key = admin_mute_key(chat_id, user_id)
    expires_at = admin_mutes.get(key)
    if expires_at is None:
        return False
    try:
        if float(expires_at) > datetime.now().timestamp():
            return True
    except (TypeError, ValueError):
        pass
    admin_mutes.pop(key, None)
    save_json(ADMIN_MUTES_FILE, admin_mutes)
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

START_MESSAGE = (
    "👋 <b>Привет! Я бот-модератор для групп и чатов.</b>\n\n"
    "⚡ <b>Мои основные возможности:</b>\n"
    "• <b>Защита от спама и рекламы:</b> мгновенное удаление ссылок (сайты, каналы, приглашения) и автоматический мут нарушителей.\n"
    "• <b>Управление участниками:</b> бан, разбан, временный мут на заданный срок (минуты, часы, дни, недели) и досрочный размут.\n"
    "• <b>Гибкость:</b> команды работают как ответом на сообщение, так и по @username или числовому ID, на русском и английском языках.\n\n"
    "⚙️ <b>Необходимые права администратора:</b>\n"
    "Для корректной работы добавьте бота в группу и выдайте ему следующие права:\n"
    "✅ <b>Удаление сообщений</b> (Delete messages) — чтобы удалять спам и ссылки.\n"
    "✅ <b>Блокировка / ограничение участников</b> (Ban / Restrict users) — чтобы бот мог банить и выдавать мут.\n\n"
    "📖 Чтобы посмотреть полный список команд и правила их использования, отправьте: <b>/help</b> или <b>/помощь</b>"
)

HELP_MESSAGE = (
    "📋 <b>Список команд модерации:</b>\n\n"
    "🔨 <b>Блокировка (Бан):</b>\n"
    "• <code>/ban</code> или <code>/бан</code> — заблокировать пользователя (ответом на сообщение, по <code>@username</code> или ID).\n"
    "• <code>/unban</code> или <code>/разбан</code> — снять блокировку с пользователя.\n\n"
    "🔇 <b>Ограничение (Мут):</b>\n"
    "• <code>/mute</code> или <code>/мут [время]</code> — замутить пользователя (ответом, по <code>@username</code> или ID).\n"
    "  <i>Примеры времени:</i>\n"
    "  - <code>/мут 30m</code> или <code>30м</code> — мут на 30 минут\n"
    "  - <code>/мут 2h</code> или <code>2ч</code> — мут на 2 часа\n"
    "  - <code>/мут 3d</code> или <code>3д</code> — мут на 3 дня\n"
    "  - <code>/мут 1w</code> или <code>1н</code> — мут на 1 неделю\n"
    "  - <code>/мут @username 2h</code>\n"
    "  <i>(Если время не указано, мут выдаётся на 15 минут).</i>\n"
    "  Мут администратора работает через удаление его сообщений на время мута.\n"
    "• <code>/unmute</code> или <code>/размут</code> — досрочно снять мут с пользователя.\n\n"
    "🔗 <b>Модерация ссылок:</b>\n"
    "• <code>/declinelinks</code> или <code>/запретитьссылки</code> — включить авто-удаление ссылок и мут нарушителя на 15 минут.\n"
    "• <code>/allowlinks</code> или <code>/разрешитьссылки</code> — разрешить участникам присылать ссылки.\n\n"
    "ℹ️ <code>/start</code> или <code>/старт</code> — информация о боте и настройке прав (в личных сообщениях с ботом)."
)

# /start и /help работают ТОЛЬКО в личных сообщениях с ботом (private)
@dp.message(F.chat.type == "private", Command("start", "старт"))
async def cmd_start_private(message: types.Message):
    await message.reply(START_MESSAGE, parse_mode="HTML")

@dp.message(F.chat.type == "private", Command("help", "помощь"))
async def cmd_help_private(message: types.Message):
    await message.reply(HELP_MESSAGE, parse_mode="HTML")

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
    target_status = await get_member_status(message.chat.id, user_id)
    if target_status in ["administrator", "creator"]:
        await message.reply("⛔ Нельзя заблокировать администратора или создателя чата.")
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
    target_status = await get_member_status(message.chat.id, user_id)

    if target_status == "creator":
        await message.reply("⛔ Создателя чата замутить нельзя.")
        return

    if target_status == "administrator":
        # Telegram не применяет обычный restrict_chat_member к администраторам.
        # Для них используем виртуальный мут: сообщения будут удаляться обработчиком.
        set_admin_mute(message.chat.id, user_id, until_date)
        await message.reply(
            f"🔇 Администратор {name} отправлен в мут на {duration_text}. "
            "Пока действует мут, бот будет удалять его сообщения."
        )
        return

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

    target_status = await get_member_status(message.chat.id, user_id)
    if clear_admin_mute(message.chat.id, user_id):
        await message.reply(f"🔊 С администратора {name} снят мут.")
        return
    if target_status == "creator":
        await message.reply("Создатель чата не находится под мутом этого бота.")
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

    # Виртуальный мут администраторов проверяется ДО исключения для админов.
    # Пока мут действует, сообщения замученного администратора удаляются.
    if message.from_user and is_admin_muted(message.chat.id, message.from_user.id):
        try:
            await message.delete()
        except Exception:
            pass
        return

    # Админам разрешено всё, если на них не наложен виртуальный мут.
    if message.from_user and await is_admin(message.chat.id, message.from_user.id):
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
