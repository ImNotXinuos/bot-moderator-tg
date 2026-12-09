import os
import re
import asyncio
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command

token_env = os.environ.get("BOT_TOKEN")
port_env = int(os.environ.get("PORT", 10000))

bot = Bot(token=token_env)
dp = Dispatcher()

BAD_WORDS = ["спам", "казино", "крипта", "заработок"]
LINK_REGEX = re.compile(r"(https?://\S+|t\.me/\S+)")

async def is_admin(chat_id: int, user_id: int) -> bool:
    member = await bot.get_chat_member(chat_id, user_id)
    return member.status in ["administrator", "creator"]

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    await message.reply("Привет! Я бот-модератор. Добавь меня в группу админом.")

@dp.message(Command("ban"))
async def cmd_ban(message: types.Message):
    if not message.reply_to_message:
        await message.reply("Ответь этой командой на сообщение нарушителя.")
        return
    if not await is_admin(message.chat.id, message.from_user.id):
        return
    target_user = message.reply_to_message.from_user
    await bot.ban_chat_member(message.chat.id, target_user.id)
    await message.reply(f"Пользователь {target_user.full_name} заблокирован.")

@dp.message(F.text)
async def filter_messages(message: types.Message):
    if message.chat.type == "private":
        return
    if await is_admin(message.chat.id, message.from_user.id):
        return

    text = message.text.lower()
    if any(word in text for word in BAD_WORDS):
        await message.delete()
        await message.answer(f"{message.from_user.first_name}, сообщение удалено (запрещенные слова).")
        return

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
