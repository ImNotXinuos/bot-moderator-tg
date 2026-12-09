import os
import re
import asyncio
from datetime import datetime, timedelta
from aiohttp import web
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import ChatPermissions

token_env = os.environ.get('BOT_TOKEN')
port_env = int(os.environ.get('PORT', 10000))

bot = Bot(token=token_env)
dp = Dispatcher()

LINK_REGEX = re.compile(r'(https?://\S+|t\.me/\S+)')

async def is_admin(chat_id: int, user_id: int) -> bool:
    member = await bot.get_chat_member(chat_id, user_id)
    return member.status in ['administrator', 'creator']

@dp.message(Command('start'))
async def cmd_start(message: types.Message):
    await message.reply('Привет! Я бот-модератор. Назначь меня администратором группы.')

# БАН: ответом на сообщение /ban
@dp.message(Command('ban'))
async def cmd_ban(message: types.Message):
    if not message.reply_to_message:
        await message.reply('Ответь этой командой на сообщение нарушителя.')
        return
    if not await is_admin(message.chat.id, message.from_user.id):
        return

    target_user = message.reply_to_message.from_user
    await bot.ban_chat_member(message.chat.id, target_user.id)
    await message.reply(f'Пользователь {target_user.full_name} заблокирован.')

# РАЗБАН: ответом на сообщение /unban
@dp.message(Command('unban'))
async def cmd_unban(message: types.Message):
    if not message.reply_to_message:
        await message.reply('Ответь этой командой на сообщение пользователя для разбана.')
        return
    if not await is_admin(message.chat.id, message.from_user.id):
        return

    target_user = message.reply_to_message.from_user
    await bot.unban_chat_member(message.chat.id, target_user.id, only_if_banned=True)
    await message.reply(f'Пользователь {target_user.full_name} разблокирован.')

# МУТ: ответом на сообщение /mute или /mute 10 (где 10 - минуты, по умолчанию 15)
@dp.message(Command('mute'))
async def cmd_mute(message: types.Message):
    if not message.reply_to_message:
        await message.reply('Ответь этой командой на сообщение пользователя. Пример: /mute или /mute 30')
        return
    if not await is_admin(message.chat.id, message.from_user.id):
        return

    minutes = 15
    args = message.text.split()
    if len(args) > 1 and args[1].isdigit():
        minutes = int(args[1])

    target_user = message.reply_to_message.from_user
    until_date = datetime.now() + timedelta(minutes=minutes)

    permissions = ChatPermissions(can_send_messages=False)
    await bot.restrict_chat_member(
        chat_id=message.chat.id,
        user_id=target_user.id,
        permissions=permissions,
        until_date=until_date
    )
    await message.reply(f'Пользователь {target_user.full_name} отправлен в мут на {minutes} мин.')

# РАЗМУТ: ответом на сообщение /unmute
@dp.message(Command('unmute'))
async def cmd_unmute(message: types.Message):
    if not message.reply_to_message:
        await message.reply('Ответь этой командой на сообщение пользователя для снятия мута.')
        return
    if not await is_admin(message.chat.id, message.from_user.id):
        return

    target_user = message.reply_to_message.from_user
    permissions = ChatPermissions(
        can_send_messages=True,
        can_send_media_messages=True,
        can_send_other_messages=True,
        can_add_web_page_previews=True
    )
    await bot.restrict_chat_member(
        chat_id=message.chat.id,
        user_id=target_user.id,
        permissions=permissions
    )
    await message.reply(f'С пользователя {target_user.full_name} сняты ограничения.')

# Фильтрация сообщений (только ссылки)
@dp.message(F.text)
async def filter_messages(message: types.Message):
    if message.chat.type == 'private':
        return
    if await is_admin(message.chat.id, message.from_user.id):
        return

    text = message.text.lower()
    if LINK_REGEX.search(text):
        await message.delete()
        await message.answer(f'{message.from_user.first_name}, отправка ссылок запрещена.')

async def handle_ping(request):
    return web.Response(text='Bot is alive and running!')

async def start_web_server():
    app = web.Application()
    app.router.add_get('/', handle_ping)
    app.router.add_get('/healthz', handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', port_env)
    await site.start()

async def main():
    if not token_env:
        raise ValueError('BOT_TOKEN не задан в Environment Variables на Render!')
    await start_web_server()
    print(f'Web server started on port {port_env}')
    await dp.start_polling(bot)

if __name__ == '__main__':
    asyncio.run(main())
