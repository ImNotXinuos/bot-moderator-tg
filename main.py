import os
import re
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

LINK_REGEX = re.compile(r"(https?://\S+|t\.me/\S+)")

async def is_admin(chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ["administrator", "creator"]
    except Exception:
        return False

async def get_target_user(message: types.Message):
    if message.reply_to_message:
        return message.reply_to_message.from_user
    if message.entities:
        for entity in message.entities:
            if entity.type == "text_mention" and entity.user:
                return entity.user
    args = message.text.split()
    for arg in args[1:]:
        clean = arg.lstrip("@")
        if clean.isdigit():
            try:
                member = await bot.get_chat_member(message.chat.id, int(clean))
                return member.user
            except Exception:
                pass
        elif arg.startswith("@"):
            return arg
    return None

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    await message.reply("Привет! Я бот-модератор. Назначь меня администратором группы.")

@dp.message(Command("ban"))
async def cmd_ban(message: types.Message):
    if not await is_admin(message.chat.id, message.from_user.id):
        return
    target = await get_target_user(message)
    if not target:
        await message.reply("Укажи пользователя: ответь на его сообщение или напиши: /ban @username")
        return
    if isinstance(target, str):
        await message.reply(f"Чтобы забанить {target}, боту нужен числовой ID или ответ на его сообщение в чате (ограничение Telegram API для ботов).")
        return
    try:
        await bot.ban_chat_member(message.chat.id, target.id)
        await message.reply(f"Пользователь {target.full_name} заблокирован.")
    except Exception as e:
        await message.reply(f"Не удалось заблокировать: {e}")

@dp.message(Command("unban"))
async def cmd_unban(message: types.Message):
    if not await is_admin(message.chat.id, message.from_user.id):
        return
    target = await get_target_user(message)
    if not target:
        await message.reply("Укажи пользователя: ответь на его сообщение или напиши: /unban @username")
        return
    if isinstance(target, str):
        await message.reply(f"Чтобы разбанить {target}, укажи числовой ID пользователя или ответь на его сообщение.")
        return
    try:
        await bot.unban_chat_member(message.chat.id, target.id, only_if_banned=True)
        await message.reply(f"Пользователь {target.full_name} разблокирован.")
    except Exception as e:
        await message.reply(f"Не удалось разблокировать: {e}")

@dp.message(Command("mute"))
async def cmd_mute(message: types.Message):
    if not await is_admin(message.chat.id, message.from_user.id):
        return
    target = await get_target_user(message)
    if not target:
        await message.reply("Укажи пользователя: ответь на его сообщение или напиши: /mute @username 30")
        return
    if isinstance(target, str):
        await message.reply(f"Чтобы замутить {target}, ответь на его сообщение или укажи его числовой ID.")
        return
    minutes = 15
    args = message.text.split()
    for arg in args[1:]:
        if arg.isdigit():
            minutes = int(arg)
            break
    until_date = datetime.now() + timedelta(minutes=minutes)
    permissions = ChatPermissions(can_send_messages=False)
    try:
        await bot.restrict_chat_member(chat_id=message.chat.id, user_id=target.id, permissions=permissions, until_date=until_date)
        await message.reply(f"Пользователь {target.full_name} отправлен в мут на {minutes} мин.")
    except Exception as e:
        await message.reply(f"Не удалось выдать мут: {e}")

@dp.message(Command("unmute"))
async def cmd_unmute(message: types.Message):
    if not await is_admin(message.chat.id, message.from_user.id):
        return
    target = await get_target_user(message)
    if not target:
        await message.reply("Укажи пользователя: ответь на его сообщение или напиши: /unmute @username")
        return
    if isinstance(target, str):
        await message.reply(f"Чтобы размутить {target}, ответь на его сообщение или укажи его числовой ID.")
        return
    permissions = ChatPermissions(can_send_messages=True, can_send_media_messages=True, can_send_other_messages=True, can_add_web_page_previews=True)
    try:
        await bot.restrict_chat_member(chat_id=message.chat.id, user_id=target.id, permissions=permissions)
        await message.reply(f"С пользователя {target.full_name} сняты ограничения.")
    except Exception as e:
        await message.reply(f"Не удалось снять ограничения: {e}")

@dp.message(F.text)
async def filter_messages(message: types.Message):
    if message.chat.type == "private":
        return
    if await is_admin(message.chat.id, message.from_user.id):
        return
    text = message.text.lower()
    if LINK_REGEX.search(text):
        await message.delete()
        await message.answer(f"{message.from_user.first_name}, отправка ссылок запрещена.")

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
