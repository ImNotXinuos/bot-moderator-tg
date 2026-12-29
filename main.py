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
VIRUSTOTAL_API_KEY = os.environ.get("VIRUSTOTAL_API_KEY", "").strip()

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
    "antimalware": True,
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
    if message.chat.type not in ("group", "supergroup"):
        await message.reply("Эту команду нужно использовать в группе.")
        return False
    if not message.from_user or not await is_admin(message.chat.id, message.from_user.id):
        await message.reply("Эта команда доступна только администраторам группы.")
        return False
    return True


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


async def set_chat_lock(chat_id, mode, duration=None):
    settings = settings_for(chat_id)
    control = settings.setdefault("chat_control", {"mode": "open", "permissions": None, "expires_at": None})
    if control.get("mode") == "open" or not control.get("permissions"):
        chat = await bot.get_chat(chat_id)
        control["permissions"] = chat_permissions_snapshot(chat.permissions)
    control["mode"] = mode
    control["expires_at"] = time.time() + duration.total_seconds() if duration else None
    save_json(SETTINGS_FILE, chat_settings)
    await bot.set_chat_permissions(chat_id, permissions=no_send_permissions())


async def unlock_chat(chat_id, automatic=False):
    settings = settings_for(chat_id)
    control = settings.get("chat_control", {})
    if control.get("mode", "open") == "open":
        return False
    saved = control.get("permissions")
    permissions = ChatPermissions(**saved) if saved else full_permissions()
    await bot.set_chat_permissions(chat_id, permissions=permissions)
    settings["chat_control"] = {"mode": "open", "permissions": None, "expires_at": None}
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


async def scan_file_with_virustotal(file_id, file_name):
    if not VIRUSTOTAL_API_KEY:
        return "not_configured"
    try:
        import hashlib

        stream = await bot.download(file_id)
        file_content = stream.getvalue() if hasattr(stream, "getvalue") else stream.read()
        if len(file_content) > 32 * 1024 * 1024:
            print(f"[VirusTotal] File too large: {file_name}, size={len(file_content)}", flush=True)
            return "too_large"
        file_hash = hashlib.sha256(file_content).hexdigest()
        print(f"[VirusTotal] Starting scan: file={file_name or 'upload.bin'}, size={len(file_content)}, key_configured=True", flush=True)
        form = aiohttp.FormData()
        form.add_field("file", file_content, filename=file_name or "upload.bin", content_type="application/octet-stream")
        headers = {"x-apikey": VIRUSTOTAL_API_KEY}
        # Даём анализу до 5 минут; при таймауте дополнительно проверим свежесть отчёта файла.
        timeout = aiohttp.ClientTimeout(total=360, connect=30, sock_read=60)
        scan_requested_at = int(time.time())
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post("https://www.virustotal.com/api/v3/files", headers=headers, data=form) as response:
                if response.status in (200, 201):
                    payload = await response.json()
                    analysis_id = payload.get("data", {}).get("id")
                elif response.status == 409:
                    details = (await response.text())[:500]
                    print(
                        f"[VirusTotal] File already exists (HTTP 409): file={file_name or 'upload.bin'}, "
                        f"sha256={file_hash}, details={details}. Requesting re-analysis.",
                        flush=True,
                    )
                    scan_requested_at = int(time.time())
                    async with session.post(
                        f"https://www.virustotal.com/api/v3/files/{file_hash}/analyse",
                        headers=headers,
                    ) as rescan_response:
                        if rescan_response.status not in (200, 201):
                            rescan_details = (await rescan_response.text())[:500]
                            print(
                                f"[VirusTotal] Re-analysis request failed: HTTP {rescan_response.status}: "
                                f"{rescan_details}",
                                flush=True,
                            )
                            return f"error_rescan_{rescan_response.status}"
                        payload = await rescan_response.json()
                        analysis_id = payload.get("data", {}).get("id")
                        print(
                            f"[VirusTotal] Re-analysis requested successfully: sha256={file_hash}, "
                            f"analysis_id={analysis_id}",
                            flush=True,
                        )
                else:
                    details = (await response.text())[:500]
                    print(f"[VirusTotal] Upload failed: HTTP {response.status}: {details}", flush=True)
                    return f"error_{response.status}"

            if not analysis_id:
                print(f"[VirusTotal] Upload/re-analysis response has no analysis ID: {str(payload)[:500]}", flush=True)
                return "unknown"

            analysis_url = f"https://www.virustotal.com/api/v3/analyses/{analysis_id}"
            for attempt in range(1, 61):
                await asyncio.sleep(5)
                async with session.get(analysis_url, headers=headers) as response:
                    if response.status == 429:
                        retry_after = response.headers.get("Retry-After", "unknown")
                        details = (await response.text())[:300]
                        print(
                            f"[VirusTotal] Polling rate limited (HTTP 429), attempt={attempt}/60, "
                            f"retry_after={retry_after}, details={details}",
                            flush=True,
                        )
                        return "error_429"
                    if response.status != 200:
                        details = (await response.text())[:500]
                        print(
                            f"[VirusTotal] Analysis polling failed: HTTP {response.status}, "
                            f"attempt={attempt}/60: {details}",
                            flush=True,
                        )
                        return f"error_{response.status}"
                    result = await response.json()

                attributes = result.get("data", {}).get("attributes", {})
                status = attributes.get("status", "unknown")
                if status == "completed":
                    stats = attributes.get("stats", {})
                    verdict = {
                        "malicious": int(stats.get("malicious", 0)),
                        "suspicious": int(stats.get("suspicious", 0)),
                    }
                    print(
                        f"[VirusTotal] Scan completed: file={file_name or 'upload.bin'}, "
                        f"size={len(file_content)}, attempts={attempt}, "
                        f"malicious={verdict['malicious']}, suspicious={verdict['suspicious']}",
                        flush=True,
                    )
                    return verdict

                print(
                    f"[VirusTotal] Analysis still pending: file={file_name or 'upload.bin'}, "
                    f"status={status}, attempt={attempt}/60",
                    flush=True,
                )

            print(
                f"[VirusTotal] Analysis timeout after 5 minutes: file={file_name or 'upload.bin'}, "
                f"analysis_id={analysis_id}. Checking whether the file report was refreshed.",
                flush=True,
            )
            # Резервный путь: GET /files/{sha256}. Используем отчёт только если
            # VirusTotal обновил дату анализа после нашего запроса на сканирование.
            async with session.get(
                f"https://www.virustotal.com/api/v3/files/{file_hash}",
                headers=headers,
            ) as report_response:
                if report_response.status == 200:
                    report_payload = await report_response.json()
                    report_attrs = report_payload.get("data", {}).get("attributes", {})
                    report_date = int(report_attrs.get("last_analysis_date") or 0)
                    if report_date >= scan_requested_at:
                        report_stats = report_attrs.get("last_analysis_stats", {})
                        verdict = {
                            "malicious": int(report_stats.get("malicious", 0)),
                            "suspicious": int(report_stats.get("suspicious", 0)),
                            "analysis_date": report_date,
                        }
                        print(
                            f"[VirusTotal] Fresh file report found after polling timeout: "
                            f"last_analysis_date={report_date}, malicious={verdict['malicious']}, "
                            f"suspicious={verdict['suspicious']}",
                            flush=True,
                        )
                        return verdict
                    print(
                        f"[VirusTotal] File report is stale: last_analysis_date={report_date}, "
                        f"scan_requested_at={scan_requested_at}. Not using old verdict.",
                        flush=True,
                    )
                else:
                    report_details = (await report_response.text())[:400]
                    print(
                        f"[VirusTotal] Fallback file report failed: HTTP {report_response.status}: "
                        f"{report_details}",
                        flush=True,
                    )
            return "pending"
    except Exception as exc:
        print(f"[VirusTotal] Scan exception: {type(exc).__name__}: {exc}", flush=True)
        return "error"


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
        "<b>📁 Проверка файлов (VirusTotal)</b>\n"
        "Отправленные в чат файлы могут проверяться через VirusTotal на известные угрозы. Для работы нужен API-ключ VirusTotal в настройках хостинга.\n"
        "/включитьантивирус или /onmalware — включить.\n"
        "/выключитьантивирус или /offmalware — выключить.\n\n"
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
register_toggle(["включитьантивирус", "onmalware"], "antimalware", True, "проверка файлов VirusTotal")
register_toggle(["выключитьантивирус", "offmalware"], "antimalware", False, "проверка файлов VirusTotal")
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
        await set_chat_lock(message.chat.id, "quiet", duration)
        await message.reply(f"🤫 Режим тишины включён на {label}. Администраторы смогут продолжать общение, чат откроется автоматически.")
    except Exception as exc:
        await message.reply(f"Не удалось включить режим тишины: {exc}")


@dp.message(Command("закрытьчат", "closechat"))
async def close_chat_handler(message: types.Message):
    if not await require_admin(message):
        return
    try:
        await set_chat_lock(message.chat.id, "closed")
        await message.reply("🔒 Чат закрыт для обычных участников. Администраторы могут писать. Чтобы открыть чат, используй /открытьчат.")
    except Exception as exc:
        await message.reply(f"Не удалось закрыть чат: {exc}")


@dp.message(Command("открытьчат", "openchat"))
async def open_chat_handler(message: types.Message):
    if not await require_admin(message):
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


@dp.message(Command("ban", "бан"))
async def ban_handler(message: types.Message):
    if not await require_admin(message):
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
    if not await require_admin(message):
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
    if not await require_admin(message):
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
        await mute_administrator(message.chat.id, user_id, duration)
        increment_stat(message.chat.id, "mutes")
        await message.reply(
            f"🔇 Пользователь {name} отправлен в мут на {label}."
            " Если это был администратор, его прежние права будут автоматически восстановлены после окончания мута."
        )
    except Exception as exc:
        await message.reply(f"Не удалось выдать мут: {exc}")


@dp.message(Command("unmute", "размут"))
async def unmute_handler(message: types.Message):
    if not await require_admin(message):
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
    if text.startswith("/"):
        return
    settings = settings_for(message.chat.id)
    user_id = message.from_user.id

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

    if message.document:
        malware_enabled = bool(settings.get("antimalware", False))
        print(
            f"[VirusTotal] Document received: chat={message.chat.id}, user={user_id}, "
            f"file={message.document.file_name}, size={message.document.file_size}, enabled={malware_enabled}",
            flush=True,
        )
        if malware_enabled:
            scan = await scan_file_with_virustotal(message.document.file_id, message.document.file_name)
            if isinstance(scan, dict):
                if scan["malicious"] > 0 or scan["suspicious"] > 0:
                    try:
                        await message.delete()
                    except Exception as exc:
                        print(f"[VirusTotal] Could not delete flagged file: {exc}", flush=True)
                    increment_stat(message.chat.id, "malware_triggers")
                    change_reputation(message.chat.id, user_id, -10, "malware_file")
                    await message.answer(
                        f"🦠 VirusTotal обнаружил угрозы в файле "
                        f"(опасных оценок: {scan['malicious']}, подозрительных: {scan['suspicious']}). Файл удалён."
                    )
                else:
                    await message.reply(
                        "✅ Проверка VirusTotal завершена: на данный момент вредоносных и подозрительных "
                        "оценок не обнаружено. Это не гарантирует абсолютную безопасность файла."
                    )
                return
            if scan == "not_configured":
                print("[VirusTotal] Scan skipped: VIRUSTOTAL_API_KEY is empty.", flush=True)
                await message.reply("⚠️ Антивирус включён, но VIRUSTOTAL_API_KEY не задан. Файл не проверен.")
            elif scan == "too_large":
                await message.reply("⚠️ Файл не проверен: превышен лимит VirusTotal в 32 МБ.")
            elif scan == "pending":
                await message.reply("⚠️ VirusTotal не завершил проверку вовремя. Файл не подтверждён как безопасный.")
            elif isinstance(scan, str) and scan.startswith("error"):
                await message.reply(f"⚠️ Не удалось проверить файл через VirusTotal ({scan}).")
            else:
                await message.reply("⚠️ Не удалось получить результат проверки VirusTotal. Файл не подтверждён как безопасный.")
        else:
            print(f"[VirusTotal] Scan skipped: antimalware disabled for chat={message.chat.id}", flush=True)
        return

    # Администраторы пропускают обычные модерационные проверки,
    # но документы уже прошли антивирусную проверку выше.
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

    flood_key = flood_content_key(message)
    if settings.get("antiflood", True) and flood_key and similar_to_recent(message.chat.id, user_id, flood_key):
        try:
            await message.delete()
            increment_stat(message.chat.id, "deletions")
        except Exception:
            pass
        increment_stat(message.chat.id, "antiflood_triggers")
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
