import os
import re
import json
import html
import asyncio
import time
import io
from urllib.parse import urlparse
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F, BaseMiddleware
from aiogram.filters import Command
from aiogram.types import ChatPermissions, InlineKeyboardMarkup, InlineKeyboardButton

try:
    import cv2
    import numpy as np
except ImportError:
    cv2 = None
    np = None

TOKEN = os.environ.get("BOT_TOKEN")
PORT = int(os.environ.get("PORT", 10000))
if not TOKEN:
    raise ValueError("BOT_TOKEN не задан в Environment Variables на Render!")

bot = Bot(token=TOKEN)
dp = Dispatcher()

# Храним JSON рядом с main.py, а не в текущей рабочей папке процесса.
# На некоторых хостингах cwd может отличаться между запусками.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

USERS_CACHE_FILE = os.path.join(BASE_DIR, "users_cache.json")
SETTINGS_FILE = os.path.join(BASE_DIR, "chat_settings.json")
CHATS_FILE = os.path.join(BASE_DIR, "known_chats.json")
ADMIN_MUTES_FILE = os.path.join(BASE_DIR, "admin_mutes.json")
REPUTATION_FILE = os.path.join(BASE_DIR, "reputation.json")
HELP_QUESTIONS_FILE = os.path.join(BASE_DIR, "help_questions.json")
REENTRY_FILE = os.path.join(BASE_DIR, "reentry_history.json")

LINK_REGEX = re.compile(
    r"(https?://\S+|t\.me/\S+|telegram\.me/\S+|"
    r"[a-zA-Z0-9.-]+\.(?:com|ru|org|net|io|me|ai|xyz|info|biz|top|online|site|club|pro|tech|store|app|link|dev|co)(?:/\S*)?)",
    re.IGNORECASE,
)


def load_json(filename):
    try:
        with open(filename, "r", encoding="utf-8") as file:
            data = json.load(file)
            if isinstance(data, dict):
                print(f"JSON загружен: {filename}; записей: {len(data)}", flush=True)
                return data
            print(f"JSON имеет неверный формат (ожидался объект): {filename}", flush=True)
            return {}
    except FileNotFoundError:
        print(f"JSON-файл пока отсутствует: {filename}", flush=True)
        return {}
    except json.JSONDecodeError as exc:
        print(f"JSON повреждён: {filename}; строка {exc.lineno}, столбец {exc.colno}: {exc.msg}", flush=True)
        return {}
    except OSError as exc:
        print(f"Не удалось прочитать JSON {filename}: {exc}", flush=True)
        return {}


def save_json(filename, data):
    temp_name = filename + ".tmp"
    try:
        os.makedirs(os.path.dirname(filename) or BASE_DIR, exist_ok=True)
        with open(temp_name, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp_name, filename)
        return True
    except (OSError, TypeError, ValueError) as exc:
        print(f"Не удалось сохранить {filename}: {type(exc).__name__}: {exc}", flush=True)
        try:
            if os.path.exists(temp_name):
                os.remove(temp_name)
        except OSError:
            pass
        return False


user_cache = load_json(USERS_CACHE_FILE)
chat_settings = load_json(SETTINGS_FILE)
known_chats = load_json(CHATS_FILE)
admin_mutes = load_json(ADMIN_MUTES_FILE)
reputation_data = load_json(REPUTATION_FILE)
help_questions = load_json(HELP_QUESTIONS_FILE)
reentry_data = load_json(REENTRY_FILE)

DEFAULT_SETTINGS = {
    "block_links": True,
    "antiflood": True,
    "anticaps": True,
    "antiraid": False,
    "verification": False,
    "antiscam": True,
    "antiphishing": True,
    "antqr": True,
    "reentry_protection": True,
    "context_moderation": True,
    "ad_detection": True,
    "moderator_assistant": True,
    "help_assistant": True,
    "reputation": True,
    "chat_control": {"mode": "open", "permissions": None, "expires_at": None},
    "rules": "Правила этого чата пока не добавлены. Администратор может установить их командой /правила текст правил.",
}

# Временные данные в памяти процесса.
message_history = defaultdict(lambda: deque(maxlen=30))
short_message_history = defaultdict(lambda: deque(maxlen=20))
message_burst_history = defaultdict(lambda: deque(maxlen=30))
join_history = defaultdict(lambda: deque(maxlen=30))
raid_until = defaultdict(float)
pending_verifications = {}
assistant_alert_cooldowns = {}


def settings_for(chat_id):
    cid = str(chat_id)
    if cid not in chat_settings or not isinstance(chat_settings[cid], dict):
        chat_settings[cid] = {}
    changed = False
    for key, value in DEFAULT_SETTINGS.items():
        if key not in chat_settings[cid]:
            chat_settings[cid][key] = value
            changed = True
    if changed:
        save_json(SETTINGS_FILE, chat_settings)
    return chat_settings[cid]


def update_setting(chat_id, key, value):
    settings_for(chat_id)[key] = value
    save_json(SETTINGS_FILE, chat_settings)


def remember_chat(chat):
    if chat and chat.type in ("group", "supergroup"):
        cid = str(chat.id)
        is_new = cid not in known_chats
        known_chats[cid] = {"id": chat.id, "title": chat.title or "Групповой чат", "type": chat.type}
        saved = save_json(CHATS_FILE, known_chats)
        print(
            f"{'Зарегистрирован' if is_new else 'Обновлён'} чат: {chat.title or cid} ({cid}); "
            f"известных чатов: {len(known_chats)}; запись на диск: {'OK' if saved else 'ОШИБКА'}; "
            f"файл: {CHATS_FILE}; существует: {os.path.exists(CHATS_FILE)}",
            flush=True,
        )
        settings_for(chat.id)


def remember_user(user):
    if user:
        if user.username:
            user_cache[user.username.lower().lstrip("@")] = user.id
            save_json(USERS_CACHE_FILE, user_cache)


async def is_admin(chat_id, user_id):
    if not user_id:
        return False
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ("administrator", "creator")
    except Exception:
        return False


async def require_admin(message):
    """General bot settings are reserved for the owner and chat managers."""
    if message.chat.type not in ("group", "supergroup"):
        await message.reply("Эту команду нужно использовать в группе.")
        return False
    if not message.from_user:
        return False
    try:
        member = await bot.get_chat_member(message.chat.id, message.from_user.id)
    except Exception:
        member = None
    if member and member.status == "creator":
        return True
    if member and member.status == "administrator":
        # Only the explicit "change group info" permission grants access
        # to bot configuration. Restriction/deletion/invite permissions alone
        # must never authorize changing the bot's rules or settings.
        if getattr(member, "can_change_info", False):
            return True
    await message.reply("Эта команда доступна владельцу группы и администраторам с отдельными правами управления чатом. Одного права блокировать участников недостаточно.")
    return False


async def require_moderator(message):
    """Ban/mute commands are available to admins explicitly granted restriction rights."""
    if message.chat.type not in ("group", "supergroup"):
        await message.reply("Эту команду нужно использовать в группе.")
        return False
    if not message.from_user:
        return False
    try:
        member = await bot.get_chat_member(message.chat.id, message.from_user.id)
    except Exception:
        member = None
    if member and member.status == "creator":
        return True
    if member and member.status == "administrator" and getattr(member, "can_restrict_members", False):
        return True
    await message.reply("Эта команда доступна только владельцу группы или модератору с правом блокировки участников.")
    return False


def increment_stat(chat_id, key, amount=1):
    stats = settings_for(chat_id).setdefault("stats", {})
    stats[key] = int(stats.get(key, 0)) + amount
    save_json(SETTINGS_FILE, chat_settings)


def is_link_message(message):
    entities = (message.entities or []) + (message.caption_entities or [])
    if any(entity.type in ("url", "text_link") for entity in entities):
        return True
    return bool(LINK_REGEX.search((message.text or "") + " " + (message.caption or "")))


def normalized_text(text):
    """Нормализует текст, повторяющиеся буквы, символы и emoji для анти-флуда."""
    text = (text or "").lower().strip()
    text = re.sub(r"https?://\S+|t\.me/\S+", " link ", text)
    text = re.sub(r"\s+", " ", text)

    # Схлопываем длинные серии: "аааааа", "!!!!!!", "😂😂😂😂".
    # Две копии оставляем, чтобы не терять смысл обычных слов.
    text = re.sub(r"(.)\1{2,}", r"\1\1", text, flags=re.DOTALL)

    # Обычный текст сравниваем без пунктуации.
    words = re.sub(r"[^\wа-яё]+", " ", text, flags=re.IGNORECASE)
    words = " ".join(words.split())
    if words:
        return "words:" + words

    # Сообщения только из знаков препинания считаем одним классом флуда:
    # например, ".", "........" и "!!!!!!".
    compact = re.sub(r"\s+", "", text)
    if compact and all(not char.isalnum() and not char.isspace() and not (ord(char) > 0x1F000) for char in compact):
        return "punctuation-only"

    # Emoji-only сообщения сохраняют сами emoji, но повторения уже схлопнуты.
    return "symbols:" + compact


def is_caps_message(text):
    letters = [char for char in (text or "") if char.isalpha()]
    if len(letters) < 10:
        return False
    upper = sum(char.isupper() for char in letters)
    return upper / len(letters) >= 0.70


def flood_content_key(message: types.Message):
    """Возвращает содержимое для анти-флуда: текст, стикер или повторяемое медиа."""
    text = message.text or message.caption or ""
    if text.strip():
        return "text:" + normalized_text(text)

    # Стикеры: одинаковые стикеры имеют один file_unique_id.
    if message.sticker:
        return "sticker:" + message.sticker.file_unique_id

    # Повторяющиеся медиафайлы. Уникальный ID одинакового файла стабилен.
    for field in ("animation", "video", "video_note", "voice", "audio", "document"):
        media = getattr(message, field, None)
        if media:
            return field + ":" + media.file_unique_id

    # Для фото Telegram может присылать несколько размеров одного изображения.
    if message.photo:
        return "photo:" + message.photo[-1].file_unique_id

    # Прочие повторяемые типы сообщений, у которых Telegram отдаёт file_unique_id.
    for field in ("sticker", "video", "animation", "voice", "audio", "document"):
        media = getattr(message, field, None)
        if media:
            return field + ":" + media.file_unique_id

    # Сообщения с геолокацией/контактом тоже учитываем по содержимому.
    if message.location:
        loc = message.location
        return f"location:{loc.latitude:.5f}:{loc.longitude:.5f}"
    if message.venue:
        loc = message.venue.location
        return f"venue:{loc.latitude:.5f}:{loc.longitude:.5f}:{message.venue.title}"
    if message.contact:
        contact = message.contact
        return f"contact:{contact.phone_number}:{contact.first_name}"

    # Остальные типы сообщений без стабильного идентификатора не сравниваем.
    return None


def is_short_message_flood(chat_id, user_id, text):
    """Detect rapid bursts of short text even when every message contains different letters."""
    compact = re.sub(r"\s+", "", text or "")
    if not compact or len(compact) > 3 or not any(char.isalnum() for char in compact):
        return False

    now = time.monotonic()
    history = short_message_history[(chat_id, user_id)]
    while history and now - history[0] > 10:
        history.popleft()
    history.append(now)
    return len(history) >= 5  # 5 short messages within 10 seconds


def is_message_burst(chat_id, user_id):
    """Detect rapid message spam regardless of whether message texts are identical."""
    now = time.monotonic()
    history = message_burst_history[(chat_id, user_id)]
    while history and now - history[0] > 8:
        history.popleft()
    history.append(now)
    return len(history) >= 7  # 7 messages of any content within 8 seconds


def similar_to_recent(chat_id, user_id, content_key):
    now = time.monotonic()
    normalized = content_key
    if not normalized:
        return False
    history = message_history[(chat_id, user_id)]
    while history and now - history[0][0] > 15:
        history.popleft()
    matches = 0
    for _, old_text in history:
        if normalized == old_text:
            matches += 1
            continue
        # Не сравниваем разные виды контента (например, стикер и текст).
        if normalized.split(":", 1)[0] != old_text.split(":", 1)[0]:
            continue
        ratio = SequenceMatcher(None, normalized, old_text).ratio()
        if ratio >= 0.78:
            matches += 1
    history.append((now, normalized))
    return matches >= 4  # пятое одинаковое/почти одинаковое сообщение за 15 секунд


def full_permissions():
    return ChatPermissions(
        can_send_messages=True,
        can_send_audios=True,
        can_send_documents=True,
        can_send_photos=True,
        can_send_videos=True,
        can_send_video_notes=True,
        can_send_voice_notes=True,
        can_send_polls=True,
        can_send_other_messages=True,
        can_add_web_page_previews=True,
    )


def no_send_permissions():
    return ChatPermissions(
        can_send_messages=False,
        can_send_audios=False,
        can_send_documents=False,
        can_send_photos=False,
        can_send_videos=False,
        can_send_video_notes=False,
        can_send_voice_notes=False,
        can_send_polls=False,
        can_send_other_messages=False,
        can_add_web_page_previews=False,
    )



CHAT_PERMISSION_FIELDS = (
    "can_send_messages", "can_send_audios", "can_send_documents",
    "can_send_photos", "can_send_videos", "can_send_video_notes",
    "can_send_voice_notes", "can_send_polls", "can_send_other_messages",
    "can_add_web_page_previews", "can_change_info", "can_invite_users",
    "can_pin_messages", "can_manage_topics",
)


def chat_permissions_snapshot(permissions):
    if not permissions:
        return {}
    return {
        field: getattr(permissions, field)
        for field in CHAT_PERMISSION_FIELDS
        if getattr(permissions, field, None) is not None
    }


async def lock_administrator(chat_id, user_id, control):
    """Temporarily demote and silence an admin so Telegram cannot bypass the chat lock."""
    key = f"{chat_id}:{user_id}"
    if key in admin_mutes:
        # An existing timed admin mute owns this user's restoration lifecycle.
        return
    member = await bot.get_chat_member(chat_id, user_id)
    if member.status == "creator" or member.status != "administrator":
        return
    if not getattr(member, "can_be_edited", False):
        raise RuntimeError(
            f"Бот не может ограничить администратора {user_id}: "
            "нужен более высокий уровень прав в группе."
        )
    locked = control.setdefault("locked_admins", {})
    if str(user_id) not in locked:
        locked[str(user_id)] = {
            "rights": admin_rights_snapshot(member),
            "custom_title": getattr(member, "custom_title", None),
        }
        save_json(SETTINGS_FILE, chat_settings)
    await bot.promote_chat_member(
        chat_id=chat_id,
        user_id=user_id,
        **{field: False for field in ADMIN_RIGHT_FIELDS},
    )
    await bot.restrict_chat_member(chat_id, user_id, permissions=no_send_permissions())


async def enforce_owner_only_lock(chat_id, control):
    """Lock regular members and every editable administrator except the chat creator."""
    await bot.set_chat_permissions(chat_id, permissions=no_send_permissions())
    admins = await bot.get_chat_administrators(chat_id)
    bot_user = await bot.get_me()
    errors = []
    for member in admins:
        if member.status == "creator" or member.user.id == bot_user.id:
            continue
        try:
            await lock_administrator(chat_id, member.user.id, control)
        except Exception as exc:
            errors.append(f"{member.user.id}: {exc}")
    save_json(SETTINGS_FILE, chat_settings)
    # Telegram may forbid demoting admins whose rank is equal to or above the bot.
    # The lock itself must still activate: all_messages_handler deletes their
    # messages while quiet/closed mode is active. Keep these as warnings only.
    if errors:
        print(
            f"[ChatLock] Не удалось демонтировать некоторых администраторов в чате {chat_id}; "
            f"их сообщения будут удаляться обработчиком: " + "; ".join(errors),
            flush=True,
        )
    return errors


async def set_chat_lock(chat_id, mode, duration=None):
    settings = settings_for(chat_id)
    control = settings.setdefault("chat_control", {"mode": "open", "permissions": None, "expires_at": None})
    if control.get("mode") == "open" or not control.get("permissions"):
        chat = await bot.get_chat(chat_id)
        control["permissions"] = chat_permissions_snapshot(chat.permissions)
    control["mode"] = mode
    control["expires_at"] = time.time() + duration.total_seconds() if duration else None
    control.setdefault("locked_admins", {})
    save_json(SETTINGS_FILE, chat_settings)
    warnings = await enforce_owner_only_lock(chat_id, control)
    return warnings


async def unlock_chat(chat_id, automatic=False):
    settings = settings_for(chat_id)
    control = settings.get("chat_control", {})
    if control.get("mode", "open") == "open":
        return False
    saved = control.get("permissions")
    permissions = ChatPermissions(**saved) if saved else full_permissions()
    await bot.set_chat_permissions(chat_id, permissions=permissions)
    locked_admins = dict(control.get("locked_admins", {}))
    for user_id_text, record in locked_admins.items():
        try:
            await restore_admin_rights(chat_id, int(user_id_text), record)
        except Exception as exc:
            print(f"Не удалось восстановить администратора {user_id_text} после блокировки чата: {exc}", flush=True)
    settings["chat_control"] = {"mode": "open", "permissions": None, "expires_at": None, "locked_admins": {}}
    save_json(SETTINGS_FILE, chat_settings)
    if automatic:
        try:
            await bot.send_message(chat_id, "🔊 Режим тишины завершён. Чат снова открыт для сообщений.")
        except Exception:
            pass
    return True


async def restore_expired_chat_controls():
    while True:
        now = time.time()
        for chat_id, settings in list(chat_settings.items()):
            control = settings.get("chat_control", {}) if isinstance(settings, dict) else {}
            if control.get("mode") == "quiet" and control.get("expires_at") and float(control["expires_at"]) <= now:
                try:
                    await unlock_chat(int(chat_id), automatic=True)
                except Exception as exc:
                    print(f"Не удалось автоматически открыть чат {chat_id}: {exc}")
        await asyncio.sleep(10)


SCAM_PATTERNS = (
    r"гарантированн\w*\s+(?:доход|прибыл|заработ)",
    r"(?:удвою|удвоим|умножу)\s+(?:деньги|депозит|сумм)",
    r"(?:введи|отправь|пришли)\s+(?:свою?\s+)?(?:seed phrase|сид[- ]?фраз|секретн\w* ключ)",
    r"(?:оплатить|оплати|внеси)\s+(?:комисс|налог)\s+(?:для|чтобы)\s+(?:вывод|получ)",
    r"(?:забери|получи)\s+(?:свой\s+)?(?:бесплатн\w*\s+)?(?:приз|подарок)\s+.{0,50}(?:перевод|оплат|кошел)",
)

BRAND_DOMAINS = {
    "telegram": {"telegram.org", "t.me", "telegram.me"},
    "steam": {"steampowered.com", "steamcommunity.com", "steam.com"},
    "discord": {"discord.com", "discord.gg", "discordapp.com"},
    "google": {"google.com", "accounts.google.com"},
    "microsoft": {"microsoft.com", "live.com", "login.microsoftonline.com"},
}


def message_urls(message):
    found = []
    for entity in (message.entities or []) + (message.caption_entities or []):
        if entity.type == "text_link" and entity.url:
            found.append(entity.url)
        elif entity.type == "url":
            source = message.text or message.caption or ""
            found.append(source[entity.offset:entity.offset + entity.length])
    source = (message.text or "") + " " + (message.caption or "")
    found.extend(re.findall(r"(?:https?://|www\.)[^\s<>]+", source, flags=re.IGNORECASE))
    return list(dict.fromkeys(found))


def suspicious_phishing_url(url):
    candidate = url if "://" in url else "https://" + url
    try:
        host = (urlparse(candidate).hostname or "").lower().rstrip(".")
    except ValueError:
        return True
    if not host or host.startswith("xn--") or ".xn--" in host:
        return True
    labels = host.split(".")
    if len(labels) < 2:
        return False
    for brand, trusted in BRAND_DOMAINS.items():
        if brand in host and not any(host == domain or host.endswith("." + domain) for domain in trusted):
            return True
        if any(brand in label and label != brand for label in labels[:-1]):
            return True
    return False


def looks_like_scam(text):
    lowered = (text or "").lower()
    return any(re.search(pattern, lowered, flags=re.IGNORECASE) for pattern in SCAM_PATTERNS)


def looks_like_phishing(message):
    return any(suspicious_phishing_url(url) for url in message_urls(message))



# Дополнительные системы модерации.
CONTEXT_BAD_WORDS = ("тварь", "мразь", "ублюдок", "дебил", "идиот", "заткнись", "сдохни", "урод")
AD_PATTERNS = (
    r"\b(?:купить|заказать|продам|продаю|скидка|промокод|переходи|подписывайся)\b",
    r"\b(?:заработок|инвестиции|курс|магазин|реклама|партн[её]рство)\b",
    r"(?:пишите|пиши|за подробностями).{0,35}(?:личк|лс|директ)",
)


def reputation_key(chat_id, user_id):
    return f"{chat_id}:{user_id}"


def get_reputation(chat_id, user_id):
    return max(0, min(100, int(reputation_data.get(reputation_key(chat_id, user_id), {}).get("score", 50))))


def change_reputation(chat_id, user_id, delta, reason):
    key = reputation_key(chat_id, user_id)
    record = reputation_data.setdefault(key, {"score": 50, "events": []})
    record["score"] = max(0, min(100, int(record.get("score", 50)) + delta))
    record.setdefault("events", []).append({"at": int(time.time()), "delta": delta, "reason": reason})
    record["events"] = record["events"][-30:]
    save_json(REPUTATION_FILE, reputation_data)
    return record["score"]


def classify_contextual_abuse(text):
    lowered = (text or "").lower()
    hits = [word for word in CONTEXT_BAD_WORDS if word in lowered]
    directed = any(token in lowered for token in ("ты ", "тебя ", "тебе ", "@"))
    return bool(hits and directed), hits


def looks_like_ad(text):
    lowered = (text or "").lower()
    hits = sum(bool(re.search(pattern, lowered, re.IGNORECASE)) for pattern in AD_PATTERNS)
    return hits >= 2 or (hits >= 1 and bool(LINK_REGEX.search(lowered)))


def admin_report(chat_id, text):
    async def send():
        try:
            for admin in await bot.get_chat_administrators(chat_id):
                if not admin.user.is_bot:
                    try:
                        await bot.send_message(admin.user.id, text)
                    except Exception:
                        pass
        except Exception as exc:
            print(f"Не удалось отправить отчёт модераторам: {exc}")
    asyncio.create_task(send())

def moderator_suggestion(chat_id, user_id, category, details, cooldown=300):
    """Отправляет модераторам подсказку с ограничением частоты, без автоматического наказания."""
    key = (chat_id, user_id, category)
    now = time.monotonic()
    if now - assistant_alert_cooldowns.get(key, 0) < cooldown:
        return
    assistant_alert_cooldowns[key] = now
    admin_report(
        chat_id,
        f"🤖 <b>Помощник модератора · {html.escape(category)}</b>\n"
        f"Участник: <code>{user_id}</code>\n"
        f"{html.escape(details[:900])}\n"
        "Рекомендация: проверьте контекст и историю участника. Наказание автоматически не применяется.",
    )


async def scan_qr_image(file_id):
    if cv2 is None or np is None:
        return []
    try:
        stream = await bot.download(file_id)
        raw = stream.getvalue() if hasattr(stream, "getvalue") else stream.read()
        image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            return []
        detector = cv2.QRCodeDetector()
        try:
            ok, values, _, _ = detector.detectAndDecodeMulti(image)
            return list(dict.fromkeys(value for value in values if value)) if ok else []
        except Exception:
            value, _, _ = detector.detectAndDecode(image)
            return [value] if value else []
    except Exception as exc:
        print(f"Ошибка QR-проверки: {exc}")
        return []


async def check_bot_permissions(chat_id):
    me = await bot.get_me()
    member = await bot.get_chat_member(chat_id, me.id)
    if member.status not in ("administrator", "creator"):
        return ["Бот не является администратором."]
    required = {
        "can_delete_messages": "удаление сообщений",
        "can_restrict_members": "муты и баны",
        "can_invite_users": "приглашение участников",
    }
    return [label for field, label in required.items() if not getattr(member, field, False)]


@dp.message(Command("reputation", "репутация"))
async def reputation_handler(message: types.Message):
    if message.chat.type not in ("group", "supergroup"):
        await message.reply("Команда доступна в группе.")
        return
    target = message.reply_to_message.from_user.id if message.reply_to_message and message.reply_to_message.from_user else None
    if not target:
        args = (message.text or "").split()
        target = int(args[1]) if len(args) > 1 and args[1].isdigit() else (message.from_user.id if message.from_user else None)
    if not target:
        await message.reply("Ответь на сообщение пользователя или укажи его ID.")
        return
    score = get_reputation(message.chat.id, target)
    label = "Высокое доверие" if score >= 75 else "Обычная репутация" if score >= 40 else "Повышенный риск"
    await message.reply(f"🧭 Репутация <code>{target}</code>: <b>{score}/100</b>\n{label}", parse_mode="HTML")


@dp.message(Command("topreputation", "топрепутации"))
async def reputation_top_handler(message: types.Message):
    if message.chat.type not in ("group", "supergroup"):
        return
    prefix = f"{message.chat.id}:"
    rows = [(int(key[len(prefix):]), int(value.get("score", 50))) for key, value in reputation_data.items() if key.startswith(prefix)]
    rows.sort(key=lambda item: item[1], reverse=True)
    lines = ["🏆 <b>Топ репутации</b>"] + [f'{i}. <a href="tg://user?id={uid}">Участник {uid}</a> — {score}/100' for i, (uid, score) in enumerate(rows[:10], 1)]
    await message.reply("\n".join(lines), parse_mode="HTML")


@dp.message(Command("правабота", "botpermissions"))
async def bot_permissions_handler(message: types.Message):
    if not await require_admin(message):
        return
    remember_chat(message.chat)
    try:
        missing = await check_bot_permissions(message.chat.id)
        await message.reply("⚠️ Не хватает прав:\n• " + "\n• ".join(missing) if missing else "✅ Основные права бота на модерацию проверены.")
    except Exception as exc:
        await message.reply(f"Не удалось проверить права бота: {exc}")


# Сохраняем исходные права администраторов, временно разжалованных из-за мута.
ADMIN_RIGHT_FIELDS = (
    "is_anonymous",
    "can_manage_chat",
    "can_delete_messages",
    "can_manage_video_chats",
    "can_restrict_members",
    "can_promote_members",
    "can_change_info",
    "can_invite_users",
    "can_post_messages",
    "can_edit_messages",
    "can_pin_messages",
    "can_manage_topics",
)


def save_admin_mutes():
    save_json(ADMIN_MUTES_FILE, admin_mutes)


def admin_rights_snapshot(member):
    return {field: bool(getattr(member, field, False)) for field in ADMIN_RIGHT_FIELDS}


async def restore_admin_rights(chat_id, user_id, record):
    """Возвращает прежние права, не перезаписывая уже изменённую админку."""
    member = await bot.get_chat_member(chat_id, user_id)
    if member.status == "administrator":
        # Права уже восстановлены вручную — не трогаем их.
        return True
    if member.status not in ("member", "restricted"):
        # Пользователь вышел или был удалён из чата.
        return True

    await bot.promote_chat_member(
        chat_id=chat_id,
        user_id=user_id,
        **record["rights"],
    )
    custom_title = record.get("custom_title")
    if custom_title:
        await bot.set_chat_administrator_custom_title(
            chat_id=chat_id,
            user_id=user_id,
            custom_title=custom_title,
        )
    return True


async def restore_expired_admin_mutes():
    """Периодически восстанавливает админов после окончания временного мута."""
    while True:
        now = time.time()
        for key, record in list(admin_mutes.items()):
            if float(record.get("expires_at", 0)) > now:
                continue
            try:
                chat_id = int(record["chat_id"])
                user_id = int(record["user_id"])
                control = settings_for(chat_id).get("chat_control", {})
                if control.get("mode") != "open":
                    # Keep timed admin mutes pending until the chat is reopened.
                    continue
                await restore_admin_rights(chat_id, user_id, record)
                admin_mutes.pop(key, None)
                save_admin_mutes()
                try:
                    await bot.send_message(
                        chat_id,
                        f"🔊 Мут пользователя <a href=\"tg://user?id={user_id}\">снят</a>. Прежние права администратора восстановлены.",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
            except Exception as exc:
                # Не удаляем запись: повторим попытку на следующем цикле.
                print(f"Не удалось восстановить права администратора ({key}): {exc}")
        await asyncio.sleep(10)


async def mute_administrator(chat_id, user_id, duration):
    """Снимает админку, выдаёт мут и планирует возврат исходных прав."""
    key = f"{chat_id}:{user_id}"
    until = datetime.now(timezone.utc) + duration
    expires_at = until.timestamp()

    existing = admin_mutes.get(key)
    if existing:
        # Повторный мут продлевает срок, не теряя первоначальные права.
        existing["expires_at"] = expires_at
        save_admin_mutes()
        await bot.restrict_chat_member(
            chat_id,
            user_id,
            permissions=no_send_permissions(),
            until_date=until,
        )
        return

    member = await bot.get_chat_member(chat_id, user_id)
    if member.status == "creator":
        raise RuntimeError("Нельзя временно разжаловать владельца чата.")
    if member.status != "administrator":
        await bot.restrict_chat_member(
            chat_id,
            user_id,
            permissions=no_send_permissions(),
            until_date=until,
        )
        return
    if not getattr(member, "can_be_edited", False):
        raise RuntimeError(
            "Telegram не разрешает боту изменять права этого администратора. "
            "Проверь, что бот имеет достаточный уровень прав."
        )

    record = {
        "chat_id": chat_id,
        "user_id": user_id,
        "expires_at": expires_at,
        "rights": admin_rights_snapshot(member),
        "custom_title": getattr(member, "custom_title", None),
    }
    admin_mutes[key] = record
    save_admin_mutes()

    try:
        # Сначала разжаловываем, иначе Telegram не даст наложить ограничения.
        await bot.promote_chat_member(
            chat_id=chat_id,
            user_id=user_id,
            **{field: False for field in ADMIN_RIGHT_FIELDS},
        )
        await bot.restrict_chat_member(
            chat_id,
            user_id,
            permissions=no_send_permissions(),
            until_date=until,
        )
    except Exception:
        # Если выдача мута не удалась, пытаемся вернуть исходную админку.
        try:
            await restore_admin_rights(chat_id, user_id, record)
            admin_mutes.pop(key, None)
            save_admin_mutes()
        except Exception as restore_exc:
            print(f"Не удалось вернуть админку после ошибки мута ({key}): {restore_exc}")
        raise


async def apply_mute(chat_id, user_id, minutes=15):
    until = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    await bot.restrict_chat_member(chat_id, user_id, permissions=no_send_permissions(), until_date=until)
    increment_stat(chat_id, "mutes")


async def send_verification(chat_id, user):
    key = f"{chat_id}:{user.id}"
    try:
        await bot.restrict_chat_member(chat_id, user.id, permissions=no_send_permissions())
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Подтвердить, что я не бот", callback_data=f"verify:{chat_id}:{user.id}")]
        ])
        sent = await bot.send_message(
            chat_id,
            f"👋 Добро пожаловать, {user.full_name}! Нажми кнопку подтверждения в течение 2 минут, иначе бот удалит тебя из чата.",
            reply_markup=keyboard,
        )
        pending_verifications[key] = {"chat_id": chat_id, "user_id": user.id, "message_id": sent.message_id}
        asyncio.create_task(verification_timeout(key))
    except Exception as exc:
        print(f"Ошибка проверки новичка {user.id} в {chat_id}: {exc}")


async def verification_timeout(key):
    await asyncio.sleep(120)
    item = pending_verifications.pop(key, None)
    if not item:
        return
    try:
        await bot.ban_chat_member(item["chat_id"], item["user_id"])
        await bot.unban_chat_member(item["chat_id"], item["user_id"])
        increment_stat(item["chat_id"], "verification_removed")
        await bot.send_message(item["chat_id"], "⛔ Новый участник удалён: он не прошёл проверку за 2 минуты.")
    except Exception as exc:
        print(f"Не удалось удалить непроверенного участника: {exc}")
    try:
        await bot.delete_message(item["chat_id"], item["message_id"])
    except Exception:
        pass


@dp.callback_query(F.data.startswith("verify:"))
async def verify_callback(callback: types.CallbackQuery):
    try:
        _, chat_id_text, user_id_text = callback.data.split(":", 2)
        chat_id, user_id = int(chat_id_text), int(user_id_text)
    except (ValueError, AttributeError):
        await callback.answer("Ошибка проверки.", show_alert=True)
        return
    if not callback.from_user or callback.from_user.id != user_id:
        await callback.answer("Эта кнопка предназначена другому участнику.", show_alert=True)
        return
    key = f"{chat_id}:{user_id}"
    if key not in pending_verifications:
        await callback.answer("Время проверки истекло или проверка уже пройдена.", show_alert=True)
        return
    try:
        await bot.restrict_chat_member(chat_id, user_id, permissions=full_permissions())
        item = pending_verifications.pop(key)
        increment_stat(chat_id, "verified_users")
        try:
            await bot.delete_message(chat_id, item["message_id"])
        except Exception:
            pass
        await callback.answer("Проверка пройдена! Добро пожаловать.")
        await bot.send_message(chat_id, f"✅ {callback.from_user.full_name} прошёл проверку.")
    except Exception as exc:
        await callback.answer("Не удалось снять ограничения. Проверь права бота.", show_alert=True)
        print(f"Ошибка завершения проверки: {exc}")


async def on_new_member(event: types.ChatMemberUpdated):
    chat = event.chat
    if chat.type not in ("group", "supergroup"):
        return
    old_status = event.old_chat_member.status
    new_status = event.new_chat_member.status
    if new_status not in ("member", "restricted") or old_status in ("member", "administrator", "creator", "restricted"):
        return
    user = event.new_chat_member.user
    remember_chat(chat)
    reentry_key = f"{chat.id}:{user.id}"
    prior = reentry_data.get(reentry_key, {})
    if settings_for(chat.id).get("reentry_protection", True) and prior.get("banned"):
        try:
            await bot.ban_chat_member(chat.id, user.id)
            admin_report(chat.id, f"🛡 Повторный вход заблокирован: ранее забаненный аккаунт {user.id} снова появился.")
            return
        except Exception as exc:
            print(f"Не удалось повторно заблокировать {user.id}: {exc}")
    if settings_for(chat.id).get("reentry_protection", True) and prior.get("left_at") and time.time() - float(prior["left_at"]) < 3600:
        admin_report(chat.id, f"⚠️ Пользователь {user.id} вернулся менее чем через час после выхода.")
    remember_user(user)
    increment_stat(chat.id, "new_members")

    now = time.monotonic()
    joins = join_history[chat.id]
    while joins and now - joins[0] > 20:
        joins.popleft()
    joins.append(now)
    settings = settings_for(chat.id)
    if settings.get("antiraid") and len(joins) >= 5:
        raid_until[chat.id] = now + 600
        if len(joins) == 5:
            await bot.send_message(chat.id, "🚨 Обнаружен массовый вход участников! На 10 минут включена усиленная проверка новичков.")
            increment_stat(chat.id, "antiraid_triggers")

    need_verify = settings.get("verification") or (settings.get("antiraid") and now < raid_until[chat.id])
    if need_verify:
        await send_verification(chat.id, user)


@dp.chat_member()
async def chat_member_handler(event: types.ChatMemberUpdated):
    await on_new_member(event)


@dp.chat_member()
async def record_member_leave(event: types.ChatMemberUpdated):
    old_status = event.old_chat_member.status
    new_status = event.new_chat_member.status
    if old_status in ("member", "restricted") and new_status in ("left", "kicked"):
        uid = event.new_chat_member.user.id
        key = f"{event.chat.id}:{uid}"
        record = reentry_data.setdefault(key, {})
        record["left_at"] = int(time.time())
        if new_status == "kicked":
            record["banned"] = True
        save_json(REENTRY_FILE, reentry_data)


@dp.my_chat_member()
async def my_chat_member_handler(event: types.ChatMemberUpdated):
    if event.chat.type in ("group", "supergroup") and event.new_chat_member.status not in ("left", "kicked"):
        remember_chat(event.chat)


async def resolve_target(message):
    if message.reply_to_message and message.reply_to_message.from_user:
        user = message.reply_to_message.from_user
        remember_user(user)
        return user.id, user.full_name
    if message.entities:
        for entity in message.entities:
            if entity.type == "text_mention" and entity.user:
                remember_user(entity.user)
                return entity.user.id, entity.user.full_name
    args = (message.text or "").split()
    for arg in args[1:]:
        clean = arg.lstrip("@").lower()
        if clean.isdigit():
            return int(clean), f"ID:{clean}"
        if clean in user_cache:
            return int(user_cache[clean]), f"@{clean}"
    return None, None


def parse_duration(value):
    match = re.fullmatch(r"(\d+)([smhdwсчднм]?)", value.lower())
    if not match:
        return None, ""
    amount = int(match.group(1))
    unit = match.group(2) or "m"
    units = {"s": ("seconds", "сек."), "с": ("seconds", "сек."),
             "m": ("minutes", "мин."), "м": ("minutes", "мин."),
             "h": ("hours", "ч."), "ч": ("hours", "ч."),
             "d": ("days", "дн."), "д": ("days", "дн."),
             "w": ("weeks", "нед."), "н": ("weeks", "нед.")}
    if unit not in units:
        return None, ""
    key, label = units[unit]
    return timedelta(**{key: amount}), f"{amount} {label}"


async def command_start(message):
    await message.reply(
        "👋 Я бот-модератор. Добавь меня в группу и выдай права администратора: удаление сообщений, блокировка участников и ограничение участников.\n\n"
        "Команды: /help — помощь, /rules — правила чата, /статистика — статистика."
    )



HELP_QUESTION_HINTS = (
    "как ", "почему ", "зачем ", "что делать", "кто знает", "подскажите",
    "помогите", "не работает", "не получается", "как исправить", "в чем проблема",
    "что означает", "кто может объяснить", "есть решение",
)
HELP_STOP_WORDS = {
    "это", "как", "что", "где", "когда", "почему", "зачем", "кто", "может",
    "мне", "меня", "уже", "или", "для", "при", "под", "над", "если", "есть",
    "так", "вот", "там", "тут", "просто", "пожалуйста", "ребят", "ребята",
    "подскажите", "помогите", "сделать", "делать", "будет", "чтобы", "чем",
}


def help_tokens(value):
    words = re.findall(r"[a-zа-яё0-9_]{3,}", (value or "").lower())
    return {word for word in words if word not in HELP_STOP_WORDS}


def is_help_question(text):
    lowered = re.sub(r"^[^a-zа-яё0-9]+", "", (text or "").strip().lower())
    if len(lowered) < 12 or lowered.startswith("/"):
        return False
    # Не считаем любое вхождение "как/помогите" вопросом: это часто встречается в ответах.
    explicit_starts = (
        "подскажите", "помогите", "кто знает", "кто может объяснить",
        "не работает", "не получается", "что делать", "в чем проблема",
        "в чём проблема", "есть решение",
    )
    if lowered.startswith(explicit_starts):
        return True
    return "?" in lowered and bool(re.search(
        r"\\b(как|почему|зачем|что|где|когда|кто|какой|какая|какие|сколько|можно|ли)\\b",
        lowered,
    ))


def persist_help_questions():
    # Не даём файлу бесконечно расти: храним последние 100 вопросов.
    if len(help_questions) > 100:
        ordered = sorted(
            help_questions.items(),
            key=lambda item: int(item[1].get("created_at", 0)),
            reverse=True,
        )[:100]
        help_questions.clear()
        help_questions.update(dict(ordered))
    save_json(HELP_QUESTIONS_FILE, help_questions)


async def remind_unanswered_question(key):
    await asyncio.sleep(600)
    item = help_questions.get(key)
    if not item or item.get("answered") or item.get("candidate_answer_id") or item.get("reminded"):
        return
    try:
        sent = await bot.send_message(
            int(item["chat_id"]),
            "⏳ На этот вопрос пока не нашли подходящий ответ. Если знаете решение — ответьте на исходное сообщение.",
            reply_to_message_id=int(item["message_id"]),
        )
        item["reminded"] = True
        item["reminder_message_id"] = sent.message_id
        persist_help_questions()
    except Exception as exc:
        print(f"Не удалось напомнить о вопросе {key}: {exc}")


async def track_help_message(message: types.Message):
    if not message.from_user or message.from_user.is_bot:
        return
    text = message.text or message.caption or ""
    if not text.strip() or text.startswith("/"):
        return
    settings = settings_for(message.chat.id)
    if not settings.get("help_assistant", True):
        return

    # Ищем свежий открытый вопрос в этом чате.
    now = int(time.time())
    candidates = []
    for key, question in list(help_questions.items()):
        if int(question.get("chat_id", 0)) != message.chat.id:
            continue
        if question.get("answered") or now - int(question.get("created_at", 0)) > 1800:
            continue
        if int(question.get("author_id", 0)) == message.from_user.id:
            continue
        score = 0
        replied_to = message.reply_to_message
        if replied_to and replied_to.message_id == int(question.get("message_id", -1)):
            score = 10
        else:
            q_tokens = set(question.get("tokens", []))
            a_tokens = help_tokens(text)
            overlap = q_tokens & a_tokens
            if len(overlap) >= 2:
                score = len(overlap) / max(1, min(len(q_tokens), len(a_tokens)))
        if score >= 0.30:
            candidates.append((score, key, question))

    if not candidates:
        # После поиска ответа регистрируем новое сообщение как вопрос.
        if is_help_question(text):
            key = f"{message.chat.id}:{message.message_id}"
            help_questions[key] = {
                "chat_id": message.chat.id,
                "message_id": message.message_id,
                "author_id": message.from_user.id,
                "author_name": message.from_user.full_name,
                "text": text[:1200],
                "tokens": sorted(help_tokens(text)),
                "created_at": int(time.time()),
                "answered": False,
                "reminded": False,
                "votes": [],
            }
            persist_help_questions()
            print(f"[HELP] Новый вопрос: chat={message.chat.id}, message={message.message_id}, user={message.from_user.id}", flush=True)
            asyncio.create_task(remind_unanswered_question(key))
        return
    candidates.sort(key=lambda item: item[0], reverse=True)
    score, key, question = candidates[0]
    # Для автоматического сопоставления без Reply требуем более высокий порог.
    if score < 0.45:
        return

    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="👍 Помогло",
            callback_data=f"help_yes:{question['chat_id']}:{question['message_id']}:{message.message_id}",
        ),
        InlineKeyboardButton(
            text="👎 Не помогло",
            callback_data=f"help_no:{question['chat_id']}:{question['message_id']}:{message.message_id}",
        ),
    ]])
    try:
        await message.reply(
            "💡 Возможно, это ответ на вопрос выше. Автор вопроса может подтвердить, помогло ли решение.",
            reply_markup=keyboard,
        )
        question["candidate_answer_id"] = message.message_id
        question["candidate_user_id"] = message.from_user.id
        question["candidate_score"] = round(score, 2)
        question["candidate_seen_at"] = now
        persist_help_questions()
        print(f"[HELP] Найден возможный ответ: chat={message.chat.id}, question={question['message_id']}, answer={message.message_id}, reply={bool(message.reply_to_message)}", flush=True)
    except Exception as exc:
        print(f"Не удалось предложить оценить ответ: {exc}")


@dp.callback_query(F.data.startswith("help_yes:"))
async def help_answer_yes_callback(callback: types.CallbackQuery):
    try:
        _, chat_text, question_text, answer_text = callback.data.split(":", 3)
        chat_id, question_id, answer_id = int(chat_text), int(question_text), int(answer_text)
    except (ValueError, AttributeError):
        await callback.answer("Не удалось распознать ответ.", show_alert=True)
        return
    key = f"{chat_id}:{question_id}"
    question = help_questions.get(key)
    if not question or callback.from_user.id != int(question.get("author_id", 0)):
        await callback.answer("Подтвердить ответ может только автор вопроса.", show_alert=True)
        return
    if question.get("answered"):
        await callback.answer("Ответ уже оценён.")
        return
    if int(question.get("candidate_answer_id", -1)) != answer_id:
        await callback.answer("Этот ответ больше не активен.", show_alert=True)
        return
    helper_id = int(question.get("candidate_user_id", 0))
    if helper_id == callback.from_user.id or helper_id <= 0:
        await callback.answer("Нельзя оценить собственный ответ.", show_alert=True)
        return
    question["answered"] = True
    question["accepted_answer_id"] = answer_id
    question["accepted_by"] = callback.from_user.id
    question["accepted_at"] = int(time.time())
    change_reputation(chat_id, helper_id, 2, "helpful_answer")
    persist_help_questions()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.answer("Спасибо! Автор ответа получил +2 к репутации.")
    try:
        await bot.send_message(chat_id, "✅ Ответ отмечен как полезный. Автор ответа получил +2 к репутации.")
    except Exception:
        pass


@dp.callback_query(F.data.startswith("help_no:"))
async def help_answer_no_callback(callback: types.CallbackQuery):
    try:
        _, chat_text, question_text, answer_text = callback.data.split(":", 3)
        chat_id, question_id, answer_id = int(chat_text), int(question_text), int(answer_text)
    except (ValueError, AttributeError):
        await callback.answer("Не удалось распознать ответ.", show_alert=True)
        return
    key = f"{chat_id}:{question_id}"
    question = help_questions.get(key)
    if not question or callback.from_user.id != int(question.get("author_id", 0)):
        await callback.answer("Оценить ответ может только автор вопроса.", show_alert=True)
        return
    if int(question.get("candidate_answer_id", -1)) != answer_id:
        await callback.answer("Этот ответ больше не активен.", show_alert=True)
        return
    question.pop("candidate_answer_id", None)
    question.pop("candidate_user_id", None)
    question.pop("candidate_score", None)
    persist_help_questions()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.answer("Понял. Этот ответ не будет засчитан.")


async def command_help(message):
    await message.reply(
        "📋 <b>Справка по командам бота</b>\n\n"
        "<b>🛡 Модерация участников</b>\n"
        "/ban — заблокировать участника; /unban — разблокировать.\n"
        "/mute 15m — выдать мут; /unmute — снять мут. Команды можно применять ответом на сообщение.\n\n"
        "<b>🔗 Защита от ссылок</b>\n"
        "/запретитьссылки — запретить ссылки.\n"
        "/разрешитьссылки — разрешить ссылки.\n\n"
        "<b>🚨 Анти-рейд</b>\n"
        "Защищает чат при массовом появлении новых участников.\n"
        "/включитьантирейд или /onraid — включить.\n"
        "/выключитьантирейд или /offraid — выключить.\n\n"
        "<b>💬 Анти-флуд и анти-капс</b>\n"
        "Анти-флуд ограничивает слишком частые сообщения, анти-капс реагирует на сообщения с чрезмерным количеством заглавных букв.\n"
        "/включитьантифлуд или /onflood; /выключитьантифлуд или /offflood.\n"
        "/включитькапс или /oncaps; /выключитькапс или /offcaps.\n\n"
        "<b>🔒 Управление чатом</b>\n"
        "/тишина 10m — временно закрыть чат для обычных участников. Можно указать другую длительность.\n"
        "/закрытьчат — закрыть чат до ручного открытия.\n"
        "/открытьчат — открыть чат и восстановить прежние разрешения.\n\n"
        "<b>🕵️ Анти-скам и анти-фишинг</b>\n"
        "Выявляют подозрительные сообщения, мошеннические ссылки и попытки фишинга.\n"
        "/включитьантискам; /выключитьантискам.\n"
        "/включитьантифишинг; /выключитьантифишинг.\n\n"
        "<b>📷 Защита от QR-фишинга</b>\n"
        "Проверяет QR-коды на изображениях и выявляет подозрительные ссылки.\n"
        "/включитьqrзащиту или /onqr — включить.\n"
        "/выключитьqrзащиту или /offqr — выключить.\n\n"
        "<b>🔁 Защита от повторного входа</b>\n"
        "Отслеживает повторный вход участника, ранее заблокированного в этом чате.\n"
        "/включитьповторныйвход или /onreentry — включить.\n"
        "/выключитьповторныйвход или /offreentry — выключить.\n\n"
        "<b>🧠 Контекстная модерация</b>\n"
        "Анализирует контекст переписки и сообщает модераторам о возможной травле. Не выносит наказания автоматически.\n"
        "/включитьконтекст или /oncontext — включить.\n"
        "/выключитьконтекст или /offcontext — выключить.\n\n"
        "<b>📢 Определение рекламы</b>\n"
        "Ищет сообщения, похожие на рекламные, и уведомляет модераторов.\n"
        "/включитьрекламу или /onads — включить.\n"
        "/выключитьрекламу или /offads — выключить.\n\n"
        "<b>🤖 Помощник модератора</b>\n"
        "Анализирует подозрительные ситуации и предлагает модераторам варианты действий. Самостоятельно не наказывает.\n"
        "/включитьпомощника или /onassistant — включить.\n"
        "/выключитьпомощника или /offassistant — выключить.\n\n"
        "<b>❓ Помощь участникам</b>\n"
        "Находит вопросы в чате, пытается сопоставить с ними ответы и предлагает автору вопроса оценить, помог ли ответ.\n"
        "/включитьпомощь или /onhelp — включить.\n"
        "/выключитьпомощь или /offhelp — выключить.\n\n"
        "<b>⭐ Репутация</b>\n"
        "/репутация — посмотреть репутацию.\n"
        "/топрепутации — рейтинг участников.\n"
        "/включитьрепутацию или /onreputation — включить систему.\n"
        "/выключитьрепутацию или /offreputation — выключить систему.\n\n"
        "<b>👋 Проверка новичков</b>\n"
        "/включитьпроверку или /onverify — включить.\n"
        "/выключитьпроверку или /offverify — выключить.\n\n"
        "<b>📜 Правила и статистика</b>\n"
        "/правила или /rules — показать правила.\n"
        "/правила текст — установить правила (только для администраторов).\n"
        "/статистика или /stats — статистика чата.\n"
        "/правабота — проверить основные разрешения бота.\n\n"
        "Команды включения и выключения доступны администраторам. Для модерации боту нужны соответствующие права в группе.",
        parse_mode="HTML",
    )


@dp.message(Command("start", "старт"))
async def start_handler(message: types.Message):
    await command_start(message)


@dp.message(Command("help", "помощь"))
async def help_handler(message: types.Message):
    await command_help(message)


async def toggle_handler(message, feature, enabled, title):
    if not await require_admin(message):
        return
    update_setting(message.chat.id, feature, enabled)
    state = "включена" if enabled else "выключена"
    await message.reply(f"✅ Система «{title}» {state} в этом чате.")


def register_toggle(names, feature, enabled, title):
    async def handler(message: types.Message):
        await toggle_handler(message, feature, enabled, title)
    dp.message.register(handler, Command(*names))


register_toggle(["включитьантирейд", "onraid"], "antiraid", True, "анти-рейд")
register_toggle(["выключитьантирейд", "offraid"], "antiraid", False, "анти-рейд")
register_toggle(["включитьантифлуд", "onflood"], "antiflood", True, "анти-флуд")
register_toggle(["выключитьантифлуд", "offflood"], "antiflood", False, "анти-флуд")
register_toggle(["включитькапс", "oncaps"], "anticaps", True, "капс-контроль")
register_toggle(["выключитькапс", "offcaps"], "anticaps", False, "капс-контроль")
register_toggle(["включитьпроверку", "onverify"], "verification", True, "проверка новичков")
register_toggle(["выключитьпроверку", "offverify"], "verification", False, "проверка новичков")
register_toggle(["включитьантискам", "onscam"], "antiscam", True, "анти-скам")
register_toggle(["выключитьантискам", "offscam"], "antiscam", False, "анти-скам")
register_toggle(["включитьантифишинг", "onphishing"], "antiphishing", True, "анти-фишинг")
register_toggle(["выключитьантифишинг", "offphishing"], "antiphishing", False, "анти-фишинг")
register_toggle(["включитьqrзащиту", "onqr"], "antqr", True, "анти-QR-фишинг")
register_toggle(["выключитьqrзащиту", "offqr"], "antqr", False, "анти-QR-фишинг")
register_toggle(["включитьповторныйвход", "onreentry"], "reentry_protection", True, "защита от повторного входа")
register_toggle(["выключитьповторныйвход", "offreentry"], "reentry_protection", False, "защита от повторного входа")
register_toggle(["включитьконтекст", "oncontext"], "context_moderation", True, "контекстная модерация")
register_toggle(["выключитьконтекст", "offcontext"], "context_moderation", False, "контекстная модерация")
register_toggle(["включитьрекламу", "onads"], "ad_detection", True, "определение рекламы")
register_toggle(["выключитьрекламу", "offads"], "ad_detection", False, "определение рекламы")
register_toggle(["включитьпомощника", "onassistant"], "moderator_assistant", True, "помощник модератора")
register_toggle(["выключитьпомощника", "offassistant"], "moderator_assistant", False, "помощник модератора")
register_toggle(["включитьпомощь", "onhelp"], "help_assistant", True, "поиск вопросов и ответов")
register_toggle(["выключитьпомощь", "offhelp"], "help_assistant", False, "поиск вопросов и ответов")
register_toggle(["включитьрепутацию", "onreputation"], "reputation", True, "система репутации")
register_toggle(["выключитьрепутацию", "offreputation"], "reputation", False, "система репутации")


@dp.message(Command("тишина", "quiet"))
async def quiet_handler(message: types.Message):
    if not await require_admin(message):
        return
    duration = timedelta(minutes=10)
    label = "10 мин."
    for part in (message.text or "").split()[1:]:
        parsed, parsed_label = parse_duration(part)
        if parsed:
            duration, label = parsed, parsed_label
            break
    if duration.total_seconds() < 30:
        await message.reply("Минимальная длительность режима тишины — 30 секунд.")
        return
    try:
        warnings = await set_chat_lock(message.chat.id, "quiet", duration)
        warning_text = (
            f"\n⚠️ Не удалось понизить права {len(warnings)} администраторов. "
            "Их сообщения будут автоматически удаляться; для полного запрета речи проверь, "
            "что у бота есть право удалять сообщения."
            if warnings else ""
        )
        await message.reply(f"🤫 Режим тишины включён на {label}. Писать может только владелец группы.{warning_text}")
    except Exception as exc:
        await message.reply(f"Не удалось включить режим тишины: {exc}")


@dp.message(Command("закрытьчат", "closechat"))
async def close_chat_handler(message: types.Message):
    if not await require_admin(message):
        return
    try:
        warnings = await set_chat_lock(message.chat.id, "closed")
        warning_text = (
            f"\n⚠️ Не удалось понизить права {len(warnings)} администраторов. "
            "Их сообщения будут автоматически удаляться; для этого у бота должно быть право удалять сообщения."
            if warnings else ""
        )
        await message.reply(f"🔒 Чат закрыт. Писать может только владелец группы. Чтобы открыть чат, используй /открытьчат.{warning_text}")
    except Exception as exc:
        await message.reply(f"Не удалось закрыть чат: {exc}")


@dp.message(Command("открытьчат", "openchat"))
async def open_chat_handler(message: types.Message):
    if message.chat.type not in ("group", "supergroup"):
        await message.reply("Эту команду нужно использовать в группе.")
        return
    if not message.from_user:
        return
    try:
        member = await bot.get_chat_member(message.chat.id, message.from_user.id)
    except Exception:
        await message.reply("Не удалось проверить владельца чата.")
        return
    if member.status != "creator":
        await message.reply("Открыть чат после режима тишины или блокировки может только владелец группы.")
        return
    try:
        if await unlock_chat(message.chat.id):
            await message.reply("🔓 Чат открыт. Исходные разрешения восстановлены.")
        else:
            await message.reply("Чат уже открыт.")
    except Exception as exc:
        await message.reply(f"Не удалось открыть чат: {exc}")


@dp.message(Command("rules", "правила"))
async def rules_handler(message: types.Message):
    remember_chat(message.chat)
    if message.chat.type not in ("group", "supergroup"):
        await message.reply("Команду /правила нужно использовать в группе.")
        return
    raw = (message.text or "").split(maxsplit=1)
    if len(raw) > 1 and raw[1].strip():
        if not await require_admin(message):
            return
        rules_text = raw[1].strip()
        if len(rules_text) > 3500:
            await message.reply("Правила слишком длинные. Максимум — 3500 символов.")
            return
        update_setting(message.chat.id, "rules", rules_text)
        await message.reply("✅ Правила этого чата сохранены. Участники могут посмотреть их командой /правила или /rules.")
    else:
        rules_text = settings_for(message.chat.id).get("rules", DEFAULT_SETTINGS["rules"])
        await message.reply(f"📜 <b>Правила чата</b>\n\n{html.escape(rules_text)}", parse_mode="HTML")


@dp.message(Command("stats", "статистика"))
async def stats_handler(message: types.Message):
    if message.chat.type not in ("group", "supergroup"):
        await message.reply("Статистика доступна в группе.")
        return
    stats = settings_for(message.chat.id).get("stats", {})
    await message.reply(
        "📊 <b>Статистика этого чата</b>\n"
        f"👥 Новых участников: {stats.get('new_members', 0)}\n"
        f"🗑 Удалено сообщений: {stats.get('deletions', 0)}\n"
        f"🔇 Мутов: {stats.get('mutes', 0)}\n"
        f"⛔ Банoв: {stats.get('bans', 0)}\n"
        f"🛡 Срабатываний анти-флуда: {stats.get('antiflood_triggers', 0)}\n"
        f"🔠 Срабатываний анти-капса: {stats.get('anticaps_triggers', 0)}\n"
        f"🔗 Срабатываний защиты ссылок: {stats.get('link_triggers', 0)}\n"
        f"🚨 Срабатываний анти-рейда: {stats.get('antiraid_triggers', 0)}\n"
        f"🚨 Анти-скам: {stats.get('antiscam_triggers', 0)}\n"
        f"🎣 Анти-фишинг: {stats.get('antiphishing_triggers', 0)}\n"
        f"✅ Прошли проверку: {stats.get('verified_users', 0)}\n"
        f"🚪 Удалено за непрохождение проверки: {stats.get('verification_removed', 0)}",
        parse_mode="HTML",
    )


@dp.message(Command("declinelinks", "запретитьссылки"))
async def decline_links_handler(message: types.Message):
    if await require_admin(message):
        update_setting(message.chat.id, "block_links", True)
        await message.reply("🛡 Запрет ссылок включён.")


@dp.message(Command("allowlinks", "разрешитьссылки"))
async def allow_links_handler(message: types.Message):
    if await require_admin(message):
        update_setting(message.chat.id, "block_links", False)
        await message.reply("🔓 Ссылки разрешены.")



async def change_member_role(message, role):
    """Выдаёт или снимает админские права; команды доступны только создателю чата."""
    if message.chat.type not in ("group", "supergroup"):
        await message.reply("Эту команду нужно использовать в группе.")
        return
    if not message.from_user:
        return
    try:
        actor = await bot.get_chat_member(message.chat.id, message.from_user.id)
        bot_member = await bot.get_chat_member(message.chat.id, (await bot.get_me()).id)
    except Exception as exc:
        await message.reply(f"Не удалось проверить права: {exc}")
        return
    if actor.status != "creator":
        await message.reply("Выдавать и снимать администраторские права этой командой может только владелец группы.")
        return
    if bot_member.status != "administrator" or not getattr(bot_member, "can_promote_members", False):
        await message.reply("Боту нужно выдать право «Добавление администраторов».")
        return

    user_id, name = await resolve_target(message)
    if not user_id:
        await message.reply("Ответь командой на сообщение участника или укажи его @username (пользователь должен быть ранее замечен ботом) либо ID.")
        return
    if user_id == message.from_user.id:
        await message.reply("Нельзя менять собственные права этой командой.")
        return
    try:
        target = await bot.get_chat_member(message.chat.id, user_id)
        if target.status == "creator":
            await message.reply("Нельзя изменить права владельца группы.")
            return
        if target.status == "left" or target.status == "kicked":
            await message.reply("Этот пользователь не состоит в группе.")
            return
        if not getattr(target, "can_be_edited", False) and target.status == "administrator":
            await message.reply("⚠️ Telegram не разрешает боту изменять права этого администратора (can_be_edited=False). Порядок в списке администраторов это не исправит. Попроси владельца группы снять ему права вручную, после этого выдай нужную роль командой /модер или /админ.")
            return

        if role == "remove":
            if target.status != "administrator":
                await message.reply("У пользователя нет администраторских прав.")
                return
            await bot.promote_chat_member(
                chat_id=message.chat.id,
                user_id=user_id,
                **{field: False for field in ADMIN_RIGHT_FIELDS},
            )
            await message.reply(f"✅ С пользователя {name} сняты права администратора.")
            return

        rights = {
            "is_anonymous": False,
            "can_manage_chat": role == "admin",
            "can_delete_messages": True,
            "can_manage_video_chats": False,
            "can_restrict_members": True,
            "can_promote_members": False,
            "can_change_info": role == "admin",
            "can_invite_users": role == "admin",
            "can_post_messages": False,
            "can_edit_messages": False,
            "can_pin_messages": role == "admin",
            "can_manage_topics": role == "admin",
        }
        await bot.promote_chat_member(chat_id=message.chat.id, user_id=user_id, **rights)
        title = "Админ" if role == "admin" else "Модер"
        await bot.set_chat_administrator_custom_title(
            chat_id=message.chat.id,
            user_id=user_id,
            custom_title=title,
        )
        await message.reply(f"✅ Пользователю {name} выданы права {'администратора' if role == 'admin' else 'модератора'}. Звание в Telegram: «{title}».")
    except Exception as exc:
        await message.reply(f"Не удалось изменить права пользователя: {exc}")


@dp.message(Command("модер"))
async def grant_moderator_handler(message: types.Message):
    await change_member_role(message, "moderator")


@dp.message(Command("админ"))
async def grant_admin_handler(message: types.Message):
    await change_member_role(message, "admin")


@dp.message(Command("снятьмодер", "снятьадмин"))
async def remove_admin_role_handler(message: types.Message):
    await change_member_role(message, "remove")


@dp.message(Command("ban", "бан"))
async def ban_handler(message: types.Message):
    if not await require_moderator(message):
        return
    user_id, name = await resolve_target(message)
    if not user_id:
        await message.reply("Не удалось найти пользователя. Ответь командой на его сообщение или укажи его ID/@username (пользователь должен быть ранее замечен ботом).")
        return
    try:
        await bot.ban_chat_member(message.chat.id, user_id)
        reentry_data[f"{message.chat.id}:{user_id}"] = {"banned": True, "at": int(time.time())}
        save_json(REENTRY_FILE, reentry_data)
        increment_stat(message.chat.id, "bans")
        await message.reply(f"⛔ Пользователь {name} заблокирован.")
    except Exception as exc:
        await message.reply(f"Не удалось заблокировать пользователя: {exc}")


@dp.message(Command("unban", "разбан"))
async def unban_handler(message: types.Message):
    if not await require_moderator(message):
        return
    user_id, name = await resolve_target(message)
    if not user_id:
        await message.reply("Укажи ID/@username пользователя или ответь на его сообщение.")
        return
    try:
        await bot.unban_chat_member(message.chat.id, user_id, only_if_banned=True)
        reentry_data.pop(f"{message.chat.id}:{user_id}", None)
        save_json(REENTRY_FILE, reentry_data)
        await message.reply(f"✅ Пользователь {name} разблокирован.")
    except Exception as exc:
        await message.reply(f"Не удалось разблокировать пользователя: {exc}")


@dp.message(Command("mute", "мут"))
async def mute_handler(message: types.Message):
    if not await require_moderator(message):
        return
    user_id, name = await resolve_target(message)
    if not user_id:
        await message.reply("Ответь на сообщение пользователя командой /мут 15m или укажи его ID/@username.")
        return
    duration = timedelta(minutes=15)
    label = "15 мин."
    for part in (message.text or "").split()[1:]:
        parsed, parsed_label = parse_duration(part)
        if parsed:
            duration, label = parsed, parsed_label
            break
    if duration.total_seconds() < 30:
        await message.reply("Минимальная длительность мута — 30 секунд.")
        return
    try:
        # Проверяем, что ID действительно относится к участнику этой группы.
        # Username-кэш может быть устаревшим, а Telegram для отсутствующих
        # или некорректных участников часто возвращает PARTICIPANT_ID_INVALID.
        member = await bot.get_chat_member(message.chat.id, user_id)
        if member.status in ("left", "kicked"):
            await message.reply("❌ Этот пользователь сейчас не состоит в чате. Укажи его актуальный ID или ответь на его сообщение в группе.")
            return
        if member.status == "creator":
            await message.reply("❌ Нельзя выдать мут владельцу чата.")
            return

        bot_member = await bot.get_chat_member(message.chat.id, (await bot.get_me()).id)
        if bot_member.status != "administrator" or not getattr(bot_member, "can_restrict_members", False):
            await message.reply("❌ У бота нет права «Блокировка участников / Ограничение участников».")
            return

        await mute_administrator(message.chat.id, user_id, duration)
        increment_stat(message.chat.id, "mutes")
        await message.reply(
            f"🔇 Пользователь {name} отправлен в мут на {label}."
            " Если это был администратор, его прежние права будут автоматически восстановлены после окончания мута."
        )
    except Exception as exc:
        error = str(exc)
        if "PARTICIPANT_ID_INVALID" in error:
            await message.reply("❌ Telegram не нашёл этого пользователя среди участников чата. Возможно, ID/@username устарел или человек уже вышел. Ответь командой на его свежее сообщение в группе.")
        else:
            await message.reply(f"Не удалось выдать мут: {error}")


@dp.message(Command("unmute", "размут"))
async def unmute_handler(message: types.Message):
    if not await require_moderator(message):
        return
    user_id, name = await resolve_target(message)
    if not user_id:
        await message.reply("Ответь на сообщение пользователя командой /размут или укажи его ID/@username.")
        return
    try:
        await bot.restrict_chat_member(message.chat.id, user_id, permissions=full_permissions())
        key = f"{message.chat.id}:{user_id}"
        record = admin_mutes.get(key)
        if record:
            await restore_admin_rights(message.chat.id, user_id, record)
            admin_mutes.pop(key, None)
            save_admin_mutes()
            await message.reply(f"✅ С пользователя {name} снят мут, прежние права администратора восстановлены.")
        else:
            await message.reply(f"✅ С пользователя {name} снят мут.")
    except Exception as exc:
        await message.reply(f"Не удалось снять мут или восстановить права администратора: {exc}")


@dp.message()
async def all_messages_handler(message: types.Message):
    if message.chat.type not in ("group", "supergroup"):
        return
    remember_chat(message.chat)
    remember_user(message.from_user)
    await track_help_message(message)
    if not message.from_user or message.from_user.is_bot:
        return
    sender_is_admin = await is_admin(message.chat.id, message.from_user.id)
    text = message.text or message.caption or ""
    settings = settings_for(message.chat.id)
    user_id = message.from_user.id

    # In quiet/closed mode only the actual chat creator may speak.
    control = settings.get("chat_control", {})
    if control.get("mode") in ("quiet", "closed"):
        try:
            member = await bot.get_chat_member(message.chat.id, user_id)
            if member.status != "creator":
                await message.delete()
                if member.status == "administrator":
                    try:
                        await lock_administrator(message.chat.id, user_id, control)
                    except Exception as exc:
                        print(f"Не удалось дополнительно ограничить администратора {user_id} во время блокировки: {exc}", flush=True)
                return
        except Exception as exc:
            print(f"Не удалось проверить автора сообщения во время блокировки чата: {exc}", flush=True)
            try:
                await message.delete()
            except Exception:
                pass
            return

    if text.startswith("/"):
        return

    if settings.get("antqr", True) and message.photo:
        qr_values = await scan_qr_image(message.photo[-1].file_id)
        risky = [value for value in qr_values if value.lower().startswith(("http://", "https://", "www.")) and suspicious_phishing_url(value)]
        if risky:
            try:
                await message.delete()
            except Exception:
                pass
            increment_stat(message.chat.id, "qr_phishing_triggers")
            change_reputation(message.chat.id, user_id, -20, "qr_phishing")
            await message.answer("🚨 QR-код содержит ссылку, похожую на фишинговую. Изображение удалено.")
            return

    # Администраторы пропускают обычные модерационные проверки.
    if sender_is_admin:
        return

    if settings.get("antiphishing", True) and looks_like_phishing(message):
        try:
            await message.delete()
            increment_stat(message.chat.id, "deletions")
            increment_stat(message.chat.id, "antiphishing_triggers")
            await message.answer("🛡 Удалена подозрительная ссылка: возможна подмена известного сайта или фишинговый домен.")
        except Exception as exc:
            print(f"Ошибка анти-фишинга: {exc}")
        return

    if settings.get("antiscam", True) and looks_like_scam(text):
        try:
            await message.delete()
            increment_stat(message.chat.id, "deletions")
            increment_stat(message.chat.id, "antiscam_triggers")
            await message.answer("🚨 Сообщение похоже на мошенническое предложение и удалено. Если это ошибка, обратись к администратору.")
        except Exception as exc:
            print(f"Ошибка анти-скама: {exc}")
        return

    if settings.get("block_links", True) and is_link_message(message):
        try:
            await message.delete()
            increment_stat(message.chat.id, "deletions")
        except Exception as exc:
            print(f"Не удалось удалить ссылку: {exc}")
        increment_stat(message.chat.id, "link_triggers")
        try:
            await apply_mute(message.chat.id, user_id, 15)
            await message.answer(f"🚫 {message.from_user.full_name}, ссылки запрещены. Выдан мут на 15 минут.")
        except Exception:
            await message.answer("🚫 Ссылки запрещены. Бот не смог выдать мут — проверь его права администратора.")
        return

    if settings.get("context_moderation", True):
        abusive, matched_terms = classify_contextual_abuse(text)
        if abusive:
            moderator_suggestion(
                message.chat.id,
                user_id,
                "возможная травля",
                f"Совпавшие выражения: {', '.join(matched_terms)}. Сообщение: {text[:500]}",
            )
            increment_stat(message.chat.id, "context_flags")

    if settings.get("ad_detection", True) and looks_like_ad(text):
        moderator_suggestion(
            message.chat.id,
            user_id,
            "возможная реклама",
            f"Сообщение: {text[:700]}",
        )
        increment_stat(message.chat.id, "ad_flags")

    if settings.get("moderator_assistant", True) and get_reputation(message.chat.id, user_id) < 25:
        moderator_suggestion(
            message.chat.id,
            user_id,
            "низкая репутация",
            f"Текущий рейтинг: {get_reputation(message.chat.id, user_id)}/100. Проверьте историю нарушений.",
        )

    if settings.get("antiflood", True):
        flood_key = flood_content_key(message)
        short_flood = is_short_message_flood(message.chat.id, user_id, text)
        burst_flood = is_message_burst(message.chat.id, user_id)
        repeated_flood = bool(flood_key and similar_to_recent(message.chat.id, user_id, flood_key))
    else:
        short_flood = False
        burst_flood = False
        repeated_flood = False

    if short_flood or burst_flood or repeated_flood:
        try:
            await message.delete()
            increment_stat(message.chat.id, "deletions")
        except Exception:
            pass
        increment_stat(message.chat.id, "antiflood_triggers")
        print(
            f"[AntiFlood] Triggered: chat={message.chat.id}, user={user_id}, "
            f"reason={'short-message burst' if short_flood else 'message-rate burst' if burst_flood else 'repeated content'}",
            flush=True,
        )
        try:
            await apply_mute(message.chat.id, user_id, 5)
            await message.answer(f"🔇 {message.from_user.full_name}, обнаружен флуд. Мут на 5 минут.")
        except Exception:
            await message.answer("⚠️ Обнаружен флуд, но бот не смог выдать мут. Проверь права.")
        return

    if settings.get("anticaps", True) and is_caps_message(text):
        try:
            await message.delete()
            increment_stat(message.chat.id, "deletions")
            increment_stat(message.chat.id, "anticaps_triggers")
        except Exception as exc:
            print(f"Не удалось удалить капс: {exc}")
        return


@dp.message()
async def remember_other_messages(message: types.Message):
    if message.chat.type in ("group", "supergroup"):
        remember_chat(message.chat)
        remember_user(message.from_user)


async def notify_chats_about_restart():
    notice = (
        "🔄 <b>Бот был перезапущен.</b>\n\n"
        "Пожалуйста, подождите до 5 минут — все системы снова заработают в штатном режиме."
    )
    sent = failed = 0
    for chat_id in list(known_chats.keys()):
        try:
            await bot.send_message(int(chat_id), notice, parse_mode="HTML")
            sent += 1
        except Exception as exc:
            failed += 1
            print(f"Не удалось отправить уведомление в чат {chat_id}: {exc}")
    print(f"Уведомления: отправлено {sent}, ошибок {failed}.")


async def ping(request):
    return web.Response(text="Bot is alive and running!")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", ping)
    app.router.add_get("/healthz", ping)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()


async def main():
    dp.message.outer_middleware(ChatTrackerMiddleware())
    print("Запуск бота: инициализация...", flush=True)
    await start_web_server()
    print(f"Web server started on port {PORT}", flush=True)
    print("Бот запущен. Новые системы модерации активны согласно настройкам каждого чата.", flush=True)
    print(
        f"Папка скрипта: {BASE_DIR}; текущая рабочая папка: {os.getcwd()}; "
        f"файл чатов: {CHATS_FILE}; существует: {os.path.exists(CHATS_FILE)}; "
        f"размер: {os.path.getsize(CHATS_FILE) if os.path.exists(CHATS_FILE) else 0} байт; "
        f"загружено чатов: {len(known_chats)}",
        flush=True,
    )
    asyncio.create_task(restore_expired_admin_mutes())
    asyncio.create_task(restore_expired_chat_controls())
    print(f"Известных чатов для уведомления: {len(known_chats)}", flush=True)
    await notify_chats_about_restart()
    print("Запускаю Telegram polling...", flush=True)
    await dp.start_polling(bot)


class ChatTrackerMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        chat = getattr(event, "chat", None)
        if chat and chat.type in ("group", "supergroup"):
            remember_chat(chat)
        return await handler(event, data)


if __name__ == "__main__":
    asyncio.run(main())
