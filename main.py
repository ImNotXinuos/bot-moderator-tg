import os
import re
import json
import asyncio
import base64
from datetime import datetime, timedelta
import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import ChatPermissions
from aiogram import BaseMiddleware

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
CHATS_FILE = "known_chats.json"

# GitHub используется как удалённое хранилище резервных копий JSON.
# Секретный токен читается только из Environment Variables Render.
GH_TOKEN = os.environ.get("GH_TOKEN", "").strip()
GH_OWNER = os.environ.get("GH_OWNER", "").strip()
GH_REPO = os.environ.get("GH_REPO", "").strip()
GH_BRANCH = os.environ.get("GH_BRANCH", "main").strip() or "main"
GH_API = "https://api.github.com"
GH_DATA_FILES = (USERS_CACHE_FILE, SETTINGS_FILE, CHATS_FILE)
github_session = None
backup_tasks = {}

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
        schedule_github_backup(filename)
    except Exception as exc:
        print(f"Не удалось сохранить {filename}: {exc}")


def github_is_configured():
    return bool(GH_TOKEN and GH_OWNER and GH_REPO)


def schedule_github_backup(filename):
    """Планирует отправку изменённого JSON в GitHub с небольшой задержкой."""
    if filename not in GH_DATA_FILES or not github_is_configured():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    previous = backup_tasks.get(filename)
    if previous and not previous.done():
        previous.cancel()
    backup_tasks[filename] = loop.create_task(delayed_github_backup(filename))


async def delayed_github_backup(filename):
    try:
        # Объединяем частые изменения одного файла в одну отправку.
        await asyncio.sleep(2)
        await upload_json_to_github(filename)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"Резервная копия {filename} в GitHub не обновлена: {exc}")


async def github_request(method, path, **kwargs):
    if not github_session:
        raise RuntimeError("GitHub-сессия ещё не запущена")
    url = f"{GH_API}{path}"
    headers = {
        "Authorization": f"Bearer {GH_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if "headers" in kwargs:
        headers.update(kwargs.pop("headers"))
    async with github_session.request(method, url, headers=headers, **kwargs) as response:
        body = await response.text()
        if response.status >= 400 and response.status != 404:
            # Не выводим заголовки авторизации или сам токен в журнал.
            raise RuntimeError(f"GitHub API вернул HTTP {response.status}: {body[:300]}")
        if response.status == 404:
            return 404, None
        try:
            return response.status, json.loads(body) if body else {}
        except json.JSONDecodeError:
            raise RuntimeError("GitHub API вернул некорректный JSON")


async def download_json_from_github(filename):
    path = f"/repos/{GH_OWNER}/{GH_REPO}/contents/data/{filename}?ref={GH_BRANCH}"
    status, result = await github_request("GET", path)
    if status == 404:
        return False
    if not isinstance(result, dict) or "content" not in result:
        raise RuntimeError(f"В GitHub не найдено содержимое файла {filename}")
    encoded = result["content"].replace("\n", "")
    raw = base64.b64decode(encoded)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(f"Файл {filename} должен содержать JSON-объект")
    with open(filename, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    return True


async def upload_json_to_github(filename):
    if not github_is_configured():
        return
    with open(filename, "rb") as f:
        raw = f.read()
    # Проверяем, что локальный файл содержит корректный JSON перед отправкой.
    json.loads(raw.decode("utf-8"))
    encoded = base64.b64encode(raw).decode("ascii")
    path = f"/repos/{GH_OWNER}/{GH_REPO}/contents/data/{filename}"
    status, current = await github_request("GET", path + f"?ref={GH_BRANCH}")
    payload = {
        "message": f"Backup {filename}",
        "content": encoded,
        "branch": GH_BRANCH,
    }
    if status == 200 and isinstance(current, dict) and current.get("sha"):
        payload["sha"] = current["sha"]
    await github_request("PUT", path, json=payload)
    print(f"Резервная копия {filename} сохранена в GitHub.")


async def restore_json_files_from_github():
    """Восстанавливает удалённые копии до начала обработки сообщений."""
    if not github_is_configured():
        print("GitHub backup не настроен: проверьте GH_TOKEN, GH_OWNER и GH_REPO.")
        return

    targets = {
        USERS_CACHE_FILE: user_cache,
        SETTINGS_FILE: chat_settings,
        CHATS_FILE: known_chats,
    }
    for filename, target in targets.items():
        try:
            restored = await download_json_from_github(filename)
            if restored:
                loaded = load_json(filename)
                target.clear()
                target.update(loaded)
                print(f"{filename} восстановлен из GitHub.")
            else:
                # При первом запуске создаём удалённую копию локального файла.
                await upload_json_to_github(filename)
        except Exception as exc:
            # При временной ошибке GitHub бот продолжит работу с локальными файлами.
            print(f"Не удалось восстановить {filename} из GitHub: {exc}")

user_cache = load_json(USERS_CACHE_FILE)
# settings: { str(chat_id): {"block_links": True} }
chat_settings = load_json(SETTINGS_FILE)
known_chats = load_json(CHATS_FILE)


class ChatTrackerMiddleware(BaseMiddleware):
    """Сохраняет группы, в которых бот получает сообщения."""
    async def __call__(self, handler, event, data):
        chat = getattr(event, "chat", None)
        if chat and chat.type in ("group", "supergroup"):
            cid = str(chat.id)
            entry = {"id": chat.id, "title": chat.title or "Групповой чат", "type": chat.type}
            if known_chats.get(cid) != entry:
                known_chats[cid] = entry
                save_json(CHATS_FILE, known_chats)
        return await handler(event, data)


def remember_chat(chat: types.Chat):
    if not chat or chat.type not in ("group", "supergroup"):
        return
    cid = str(chat.id)
    known_chats[cid] = {"id": chat.id, "title": chat.title or "Групповой чат", "type": chat.type}
    save_json(CHATS_FILE, known_chats)


async def notify_chats_about_restart():
    """Отправляет список изменений во все ранее сохранённые группы."""
    text = (
        "🔄 <b>Бот перезапущен после обновления!</b>\n\n"
        "<b>Что изменилось:</b>\n"
        "• Обновлена система модерации ссылок и рекламы.\n"
        "• Доступны команды блокировки и разблокировки участников.\n"
        "• Доступны временный мут и досрочное снятие ограничений.\n"
        "• Команды управления доступны администраторам чата.\n\n"
        "🤖 Бот снова работает. Спасибо, что используете его!"
    )
    sent = failed = 0
    for cid, info in list(known_chats.items()):
        try:
            await bot.send_message(int(info.get("id", cid)), text, parse_mode="HTML")
            sent += 1
        except Exception as exc:
            failed += 1
            print(f"Не удалось отправить уведомление в чат {cid}: {exc}")
    print(f"Уведомления после обновления: отправлено {sent}, ошибок {failed}.")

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
    remember_chat(message.chat)
    if message.from_user:
        remember_user(message.from_user)
    if message.reply_to_message and message.reply_to_message.from_user:
        remember_user(message.reply_to_message.from_user)

    if message.chat.type == "private":
        return

    # Админам разрешено всё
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


@dp.my_chat_member()
async def track_bot_membership(event: types.ChatMemberUpdated):
    if event.chat.type in ("group", "supergroup") and event.new_chat_member.status not in ("left", "kicked"):
        remember_chat(event.chat)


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
    global github_session
    if not token_env:
        raise ValueError("BOT_TOKEN не задан в Environment Variables на Render!")

    if github_is_configured():
        github_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        await restore_json_files_from_github()
    else:
        print("GitHub backup отключён: добавьте GH_TOKEN, GH_OWNER и GH_REPO в Render.")

    dp.message.outer_middleware(ChatTrackerMiddleware())
    await start_web_server()
    print(f"Web server started on port {port_env}")
    # Рассылка выполняется один раз при каждом запуске процесса.
    await notify_chats_about_restart()
    try:
        await dp.start_polling(bot)
    finally:
        # Пытаемся отправить оставшиеся изменения перед штатным завершением.
        pending = [task for task in backup_tasks.values() if not task.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if github_session:
            await github_session.close()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
