import asyncio
import logging
import re
import os
from datetime import datetime, timedelta
from typing import Optional

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder
from aiogram.types import ChatPermissions, FSInputFile
from apscheduler.schedulers.asyncio import AsyncIOScheduler
try:
    from apscheduler.exceptions import JobLookupError
except (ImportError, ModuleNotFoundError):
    # Если библиотека не установлена, создаем пустой класс-заглушку, 
    # чтобы программа не вылетала при старте
    class JobLookupError(Exception): 
        pass
import aiosqlite

# ================= НАСТРОЙКИ =================
TOKEN = "7771134211:AAHd-5Rb_cgQoDhfrryN4ewjR4T-PzXDvvI"
DB_NAME = "ultimate_moderator.db"
# =============================================

logging.basicConfig(level=logging.INFO)
bot = Bot(token=TOKEN)
dp = Dispatcher(storage=MemoryStorage())
scheduler = AsyncIOScheduler(timezone="Europe/Moscow")

# --- СОСТОЯНИЯ FSM ---
class AdminStates(StatesGroup):
    waiting_for_chat_id = State()
    waiting_for_welcome = State()
    waiting_for_rules = State()
    waiting_for_delete_time = State()
    waiting_for_stopword = State()
    waiting_for_log_channel = State()
    waiting_for_ad_name = State()
    waiting_for_ad_photo = State()
    waiting_for_ad_text = State()
    waiting_for_ad_time = State()
    editing_ad_text = State()
    editing_ad_photo = State()
    editing_ad_time = State()

# --- БАЗА ДАННЫХ ---
async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                chat_id INTEGER PRIMARY KEY, welcome_text TEXT, rules_link TEXT,
                log_channel_id INTEGER, welcome_delete_time INTEGER DEFAULT 5
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS ads (
                ad_id INTEGER PRIMARY KEY AUTOINCREMENT, 
                chat_id INTEGER, name TEXT, photo_id TEXT, text TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS ad_schedules (
                schedule_id INTEGER PRIMARY KEY AUTOINCREMENT,
                ad_id INTEGER, send_time TEXT,
                FOREIGN KEY(ad_id) REFERENCES ads(ad_id) ON DELETE CASCADE
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS stop_words (
                chat_id INTEGER, word TEXT, PRIMARY KEY (chat_id, word)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS user_stats (
                chat_id INTEGER, user_id INTEGER, join_date TIMESTAMP, PRIMARY KEY (chat_id, user_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS admin_profiles (
                user_id INTEGER PRIMARY KEY, last_chat_id INTEGER
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS chat_members (
                chat_id INTEGER, user_id INTEGER, username TEXT, full_name TEXT,
                PRIMARY KEY (chat_id, user_id)
            )
        """)
        await db.commit()

async def get_admin_chat(user_id):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT last_chat_id FROM admin_profiles WHERE user_id = ?", (user_id,)) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else None

async def set_admin_chat(user_id, chat_id):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("INSERT OR REPLACE INTO admin_profiles (user_id, last_chat_id) VALUES (?, ?)", (user_id, chat_id))
        await db.commit()

async def get_settings(chat_id):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT welcome_text, rules_link, log_channel_id, welcome_delete_time FROM settings WHERE chat_id = ?", (chat_id,)) as cursor:
            return await cursor.fetchone()

async def update_setting(chat_id, column, value):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(f"INSERT INTO settings (chat_id) VALUES (?) ON CONFLICT(chat_id) DO UPDATE SET {column}=?", (chat_id, value))
        await db.commit()

async def get_stop_words(chat_id):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT word FROM stop_words WHERE chat_id = ?", (chat_id,)) as cursor:
            rows = await cursor.fetchall()
            return [row[0].lower() for row in rows]

async def add_stop_word(chat_id, word):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("INSERT OR IGNORE INTO stop_words (chat_id, word) VALUES (?, ?)", (chat_id, word.lower()))
        await db.commit()

async def log_action(chat_id, text):
    settings = await get_settings(chat_id)
    if settings and settings[2]:
        try: await bot.send_message(settings[2], f"📢 [Лог {chat_id}]: {text}")
        except: pass

# --- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ---

async def delete_msg(chat_id, msg_id):
    try: await bot.delete_message(chat_id, msg_id)
    except: pass

async def send_with_timer(chat_id, text, delay_seconds=15, reply_markup=None, parse_mode="HTML"):
    try:
        msg = await bot.send_message(chat_id, text, reply_markup=reply_markup, parse_mode=parse_mode)
        scheduler.add_job(delete_msg, 'date', run_date=datetime.now() + timedelta(seconds=delay_seconds), args=[chat_id, msg.message_id])
        return msg
    except Exception as e: logging.error(f"Timer send error: {e}")

def parse_time(time_str: str) -> Optional[timedelta]:
    if not time_str: return timedelta(days=1)
    total_seconds = 0
    patterns = {'d': 86400, 'h': 3600, 'm': 60}
    found = False
    for unit, seconds in patterns.items():
        match = re.search(rf'(\d+)\s*{unit}', time_str.lower())
        if match:
            total_seconds += int(match.group(1)) * seconds
            found = True
    return timedelta(seconds=total_seconds) if found else None

async def is_chat_admin(chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ["administrator", "creator"]
    except: return False

async def track_user(chat_id, user):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("INSERT OR REPLACE INTO chat_members (chat_id, user_id, username, full_name) VALUES (?, ?, ?, ?)",
                         (chat_id, user.id, user.username, user.full_name))
        await db.commit()

async def export_users(chat_id):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT username, full_name, user_id FROM chat_members WHERE chat_id = ?", (chat_id,)) as cursor:
            users = await cursor.fetchall()
    if not users: return None
    file_name = f"users_{chat_id}.txt"
    with open(file_name, "w", encoding="utf-8") as f:
        f.write(f"User list for {chat_id}\n" + "-"*30 + "\n")
        for username, full_name, user_id in users:
            f.write(f"@{username if username else 'NoUser'} | {full_name} | ID: {user_id}\n")
    return file_name

# --- РЕКЛАМА ---
async def send_scheduled_ad(chat_id, ad_id):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT photo_id, text FROM ads WHERE ad_id = ?", (ad_id,)) as cursor:
            ad = await cursor.fetchone()
            if ad:
                photo, text = ad
                try:
                    if photo: await bot.send_photo(chat_id, photo, caption=text)
                    else: await bot.send_message(chat_id, text)
                except: pass

async def sync_scheduler():
    scheduler.remove_all_jobs()
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT s.send_time, a.ad_id, a.chat_id FROM ad_schedules s JOIN ads a ON s.ad_id = a.ad_id") as cursor:
            for time_str, ad_id, chat_id in await cursor.fetchall():
                try:
                    h, m = map(int, time_str.split(':'))
                    scheduler.add_job(send_scheduled_ad, 'cron', hour=h, minute=m, args=[chat_id, ad_id])
                except: pass

# --- КЛАВИАТУРЫ ---
def main_menu_kb():
    builder = ReplyKeyboardBuilder()
    builder.row(types.KeyboardButton(text="👋 Приветствие"), types.KeyboardButton(text="📜 Правила"))
    builder.row(types.KeyboardButton(text="⏱ Время удаления"), types.KeyboardButton(text="📢 Реклама"))
    builder.row(types.KeyboardButton(text="🚫 Стоп-слова"), types.KeyboardButton(text="📁 Лог-канал"))
    builder.row(types.KeyboardButton(text="📈 Статистика"), types.KeyboardButton(text="👥 Список юзеров"))
    builder.row(types.KeyboardButton(text="📞 Контакты"), types.KeyboardButton(text="🔄 Сменить чат"))
    return builder.as_markup(resize_keyboard=True)

# --- ХЕНДЛЕРЫ МОДЕРАЦИИ ---

@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def global_tracker(message: types.Message):
    await track_user(message.chat.id, message.from_user)
    stop_words = await get_stop_words(message.chat.id)
    if stop_words:
        text_lower = message.text.lower() if message.text else ""
        if any(word in text_lower for word in stop_words):
            await message.delete()
            await send_with_timer(message.chat.id, f"❌ {message.from_user.mention_html()}, сообщение удалено!", delay_seconds=10)
            await log_action(message.chat.id, f"Удалено сообщение {message.from_user.full_name} за стоп-слово.")
            return

@dp.message(F.new_chat_members)
async def welcome_new_member(message: types.Message):
    for user in message.new_chat_members:
        await track_user(message.chat.id, user)
        async with aiosqlite.connect(DB_NAME) as db:
            await db.execute("INSERT OR IGNORE INTO user_stats (chat_id, user_id, join_date) VALUES (?, ?, ?)", 
                             (message.chat.id, user.id, datetime.now()))
            await db.commit()
    settings = await get_settings(message.chat.id)
    if settings and settings[0]:
        welcome_text, rules_link, _, delete_time = settings
        delay = (delete_time * 60) if delete_time else 300
        builder = InlineKeyboardBuilder()
        builder.row(types.InlineKeyboardButton(text="📖 Правила", url=rules_link))
        await send_with_timer(message.chat.id, f"{welcome_text}\n\n👇 Правила ниже:", 
                              delay_seconds=delay, reply_markup=builder.as_markup())

@dp.message(Command("mute"), F.chat.type.in_({"group", "supergroup"}))
async def mute_user(message: types.Message):
    if not message.reply_to_message: return await send_with_timer(message.chat.id, "❌ Ответьте на сообщение!")
    if not await is_chat_admin(message.chat.id, message.from_user.id): return await send_with_timer(message.chat.id, "❌ Нет прав.")
    args = message.text.replace("/mute", "").strip()
    duration = parse_time(args)
    if duration is None: return await send_with_timer(message.chat.id, "❌ Формат: 30m, 1h, 1d")
    try:
        await bot.restrict_chat_member(chat_id=message.chat.id, user_id=message.reply_to_message.from_user.id,
                                       permissions=ChatPermissions(can_send_messages=False), until_date=datetime.now() + duration)
        await send_with_timer(message.chat.id, f"🤐 {message.reply_to_message.from_user.full_name} замучен на {args or '24ч'}!")
    except Exception as e: await send_with_timer(message.chat.id, f"❌ Ошибка: {e}")

@dp.message(Command("unmute"), F.chat.type.in_({"group", "supergroup"}))
async def unmute_user(message: types.Message):
    if not message.reply_to_message: return await send_with_timer(message.chat.id, "❌ Ответьте на сообщение!")
    if not await is_chat_admin(message.chat.id, message.from_user.id): return await send_with_timer(message.chat.id, "❌ Нет прав.")
    try:
        await bot.restrict_chat_member(chat_id=message.chat.id, user_id=message.reply_to_message.from_user.id,
                                       permissions=ChatPermissions(can_send_messages=True, can_send_media_messages=True, can_send_other_messages=True))
        await send_with_timer(message.chat.id, "✅ Пользователь размучен!")
    except Exception as e: await send_with_timer(message.chat.id, f"❌ Ошибка: {e}")

@dp.message(Command("ban"), F.chat.type.in_({"group", "supergroup"}))
async def ban_user(message: types.Message):
    if not message.reply_to_message: return await send_with_timer(message.chat.id, "❌ Ответьте на сообщение!")
    if not await is_chat_admin(message.chat.id, message.from_user.id): return await send_with_timer(message.chat.id, "❌ Нет прав.")
    try:
        await bot.ban_chat_member(chat_id=message.chat.id, user_id=message.reply_to_message.from_user.id)
        await send_with_timer(message.chat.id, f"🔨 {message.reply_to_message.from_user.full_name} забанен!")
    except Exception as e: await send_with_timer(message.chat.id, f"❌ Ошибка: {e}")

@dp.message(Command("unban"), F.chat.type.in_({"group", "supergroup"}))
async def unban_user(message: types.Message):
    if not message.reply_to_message: return await send_with_timer(message.chat.id, "❌ Ответьте на сообщение!")
    if not await is_chat_admin(message.chat.id, message.from_user.id): return await send_with_timer(message.chat.id, "❌ Нет прав.")
    try:
        await bot.unban_chat_member(chat_id=message.chat.id, user_id=message.reply_to_message.from_user.id)
        await send_with_timer(message.chat.id, "✅ Пользователь разбанен!")
    except Exception as e: await send_with_timer(message.chat.id, f"❌ Ошибка: {e}")

@dp.message(Command("report"), F.chat.type.in_({"group", "supergroup"}))
async def report_handler(message: types.Message):
    if not message.reply_to_message: return await send_with_timer(message.chat.id, "❌ Ответьте на сообщение!")
    settings = await get_settings(message.chat.id)
    if not settings or not settings[2]: return await send_with_timer(message.chat.id, "❌ Лог-канал не настроен.")
    chat_id_clean = str(message.chat.id).replace("-100", "")
    msg_link = f"https://t.me/c/{chat_id_clean}/{message.reply_to_message.message_id}"
    report_text = (f"⚠️ **ЖАЛОБА**\n\n👤 От: {message.from_user.mention_html()}\n"
                   f"🚫 На: {message.reply_to_message.from_user.mention_html()}\n"
                   f"💬 <a href='{msg_link}'>Перейти к сообщению</a>\n📍 Чат: {message.chat.id}")
    try:
        await bot.send_message(settings[2], report_text, parse_mode="HTML")
        await send_with_timer(message.chat.id, "✅ Жалоба отправлена!")
    except: await send_with_timer(message.chat.id, "❌ Ошибка отправки.")

# --- АДМИН ПАНЕЛЬ (ЛС) ---
@dp.message(CommandStart(), F.chat.type == "private")
async def start_private(message: types.Message, state: FSMContext):
    chat_id = await get_admin_chat(message.from_user.id)
    if chat_id:
        await message.answer(f"Ваш текущий чат: `{chat_id}`", parse_mode="Markdown", reply_markup=main_menu_kb())
    else:
        await message.answer("Введите ID чата (начинается с -100):", reply_markup=types.ReplyKeyboardRemove())
        await state.set_state(AdminStates.waiting_for_chat_id)

@dp.message(AdminStates.waiting_for_chat_id, F.chat.type == "private")
async def process_chat_id(message: types.Message, state: FSMContext):
    try:
        chat_id = int(message.text)
        if not await is_chat_admin(chat_id, message.from_user.id):
            return await message.answer("❌ Вы не админ или бот не в админах!")
        await set_admin_chat(message.from_user.id, chat_id)
        await message.answer("✅ Чат установлен!", reply_markup=main_menu_kb())
        await state.clear()
    except: await message.answer("Ошибка ID.")

@dp.message(F.text == "🔄 Сменить чат", F.chat.type == "private")
async def change_chat(message: types.Message, state: FSMContext):
    await state.set_state(AdminStates.waiting_for_chat_id)
    await message.answer("Введите новый ID чата:", reply_markup=types.ReplyKeyboardRemove())

@dp.message(F.chat.type == "private", F.text.in_({"👋 Приветствие", "📜 Правила", "⏱ Время удаления", "📢 Реклама", "🚫 Стоп-слова", "📁 Лог-канал", "📈 Статистика", "👥 Список юзеров", "📞 Контакты"}))
async def menu_handler(message: types.Message, state: FSMContext):
    chat_id = await get_admin_chat(message.from_user.id)
    if not chat_id: return await message.answer("Установите ID чата через /start")

    if message.text == "📞 Контакты":
        await message.answer("📞 Cпонсоры:\n@chponksupportnew")
    elif message.text == "👥 Список юзеров":
        file_path = await export_users(chat_id)
        if file_path:
            await message.answer("📁 Формирую список пользователей...")
            await message.answer_document(FSInputFile(file_path), caption=f"Список пользователей чата {chat_id}")
            os.remove(file_path)
        else: await message.answer("База пользователей пока пуста.")
    elif message.text == "📢 Реклама":
        async with aiosqlite.connect(DB_NAME) as db:
            async with db.execute("SELECT ad_id, name FROM ads WHERE chat_id = ?", (chat_id,)) as cursor:
                ads = await cursor.fetchall()
        builder = InlineKeyboardBuilder()
        for ad_id, name in ads: builder.row(types.InlineKeyboardButton(text=name, callback_data=f"ad_manage_{ad_id}"))
        builder.row(types.InlineKeyboardButton(text="➕ Добавить новую рекламу", callback_data="ad_create"))
        await message.answer("Список реклам:", reply_markup=builder.as_markup())
    elif message.text == "👋 Приветствие":
        await state.set_state(AdminStates.waiting_for_welcome)
        await message.answer("Введите текст приветствия:")
    elif message.text == "📜 Правила":
        await state.set_state(AdminStates.waiting_for_rules)
        await message.answer("Введите ссылку на правила:")
    elif message.text == "⏱ Время удаления":
        await state.set_state(AdminStates.waiting_for_delete_time)
        await message.answer("Через сколько минут удалять? (Число):")
    elif message.text == "🚫 Стоп-слова":
        await state.set_state(AdminStates.waiting_for_stopword)
        await message.answer("Введите слово для фильтра:")
    elif message.text == "📁 Лог-канал":
        await state.set_state(AdminStates.waiting_for_log_channel)
        await message.answer("Введите ID канала для логов:")
    elif message.text == "📈 Статистика":
        async with aiosqlite.connect(DB_NAME) as db:
            async with db.execute("SELECT COUNT(*) FROM user_stats WHERE chat_id = ?", (chat_id,)) as cursor:
                count = await cursor.fetchone()
                await message.answer(f"📊 Всего вступлений в чат: {count[0]}")

# --- ФИНАЛЬНЫЕ НАСТРОЙКИ ---
@dp.message(AdminStates.waiting_for_welcome, F.chat.type == "private")
async def final_welcome(message: types.Message, state: FSMContext):
    chat_id = await get_admin_chat(message.from_user.id)
    await update_setting(chat_id, "welcome_text", message.text)
    await message.answer("✅ Сохранено!", reply_markup=main_menu_kb())
    await state.clear()

@dp.message(AdminStates.waiting_for_rules, F.chat.type == "private")
async def final_rules(message: types.Message, state: FSMContext):
    chat_id = await get_admin_chat(message.from_user.id)
    await update_setting(chat_id, "rules_link", message.text)
    await message.answer("✅ Сохранено!", reply_markup=main_menu_kb())
    await state.clear()

@dp.message(AdminStates.waiting_for_delete_time, F.chat.type == "private")
async def final_delete_time(message: types.Message, state: FSMContext):
    if not message.text.isdigit(): return await message.answer("Введите число!")
    chat_id = await get_admin_chat(message.from_user.id)
    await update_setting(chat_id, "welcome_delete_time", int(message.text))
    await message.answer("✅ Сохранено!", reply_markup=main_menu_kb())
    await state.clear()

@dp.message(AdminStates.waiting_for_stopword, F.chat.type == "private")
async def final_stopword(message: types.Message, state: FSMContext):
    chat_id = await get_admin_chat(message.from_user.id)
    await add_stop_word(chat_id, message.text)
    await message.answer("✅ Слово добавлено!", reply_markup=main_menu_kb())
    await state.clear()

@dp.message(AdminStates.waiting_for_log_channel, F.chat.type == "private")
async def final_log(message: types.Message, state: FSMContext):
    chat_id = await get_admin_chat(message.from_user.id)
    try:
        await update_setting(chat_id, "log_channel_id", int(message.text))
        await message.answer("✅ Лог-канал установлен!", reply_markup=main_menu_kb())
    except: await message.answer("Ошибка ID.")
    await state.clear()

# --- РЕКЛАМА ---
@dp.callback_query(F.data == "ad_create")
async def create_ad_start(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_for_ad_name)
    await callback.message.answer("Введите название рекламы:")
    await callback.answer()

@dp.message(AdminStates.waiting_for_ad_name, F.chat.type == "private")
async def ad_name_final(message: types.Message, state: FSMContext):
    await state.update_data(ad_name=message.text)
    await state.set_state(AdminStates.waiting_for_ad_photo)
    await message.answer("Отправьте фото:")

@dp.message(AdminStates.waiting_for_ad_photo, F.chat.type == "private", F.photo)
async def ad_photo_final(message: types.Message, state: FSMContext):
    await state.update_data(ad_photo=message.photo[-1].file_id)
    await state.set_state(AdminStates.waiting_for_ad_text)
    await message.answer("Отправьте текст:")

@dp.message(AdminStates.waiting_for_ad_text, F.chat.type == "private")
async def ad_text_final(message: types.Message, state: FSMContext):
    await state.update_data(ad_text=message.text)
    await state.set_state(AdminStates.waiting_for_ad_time)
    await message.answer("Время (ЧЧ:ММ):")

@dp.message(AdminStates.waiting_for_ad_time, F.chat.type == "private")
async def ad_time_final(message: types.Message, state: FSMContext):
    if ":" not in message.text: return await message.answer("Формат ЧЧ:ММ!")
    data = await state.get_data()
    chat_id = await get_admin_chat(message.from_user.id)
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute("INSERT INTO ads (chat_id, name, photo_id, text) VALUES (?, ?, ?, ?)", 
                                (chat_id, data['ad_name'], data['ad_photo'], data['ad_text']))
        ad_id = cursor.lastrowid
        await db.execute("INSERT INTO ad_schedules (ad_id, send_time) VALUES (?, ?)", (ad_id, message.text))
        await db.commit()
    await sync_scheduler()
    await message.answer("✅ Реклама создана!", reply_markup=main_menu_kb())
    await state.clear()

@dp.callback_query(F.data.startswith("ad_manage_"))
async def ad_manage(callback: types.CallbackQuery, state: FSMContext):
    ad_id = int(callback.data.split("_")[2])
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT photo_id, text FROM ads WHERE ad_id = ?", (ad_id,)) as cursor:
            details = await cursor.fetchone()
        async with db.execute("SELECT send_time FROM ad_schedules WHERE ad_id = ?", (ad_id,)) as cursor:
            schedules = [r[0] for r in await cursor.fetchall()]
    builder = InlineKeyboardBuilder()
    builder.row(types.InlineKeyboardButton(text="📝 Текст", callback_data=f"ad_edit_text_{ad_id}"))
    builder.row(types.InlineKeyboardButton(text="⏰ Время", callback_data=f"ad_edit_time_{ad_id}"))
    builder.row(types.InlineKeyboardButton(text="🗑 Удалить", callback_data=f"ad_del_{ad_id}"))
    builder.row(types.InlineKeyboardButton(text="⬅️ Назад", callback_data="ad_list"))
    await callback.message.edit_text(f"⚙️ Реклама\nТекст: {details[1]}\nВремя: {', '.join(schedules)}", reply_markup=builder.as_markup())

@dp.callback_query(F.data == "ad_list")
async def ad_list_back(callback: types.CallbackQuery):
    chat_id = await get_admin_chat(callback.from_user.id)
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT ad_id, name FROM ads WHERE chat_id = ?", (chat_id,)) as cursor:
            ads = await cursor.fetchall()
    builder = InlineKeyboardBuilder()
    for ad_id, name in ads: builder.row(types.InlineKeyboardButton(text=name, callback_data=f"ad_manage_{ad_id}"))
    builder.row(types.InlineKeyboardButton(text="➕ Добавить новую", callback_data="ad_create"))
    await callback.message.edit_text("Список реклам:", reply_markup=builder.as_markup())

@dp.callback_query(F.data.startswith("ad_edit_text_"))
async def edit_ad_text_start(callback: types.CallbackQuery, state: FSMContext):
    ad_id = int(callback.data.split("_")[3])
    await state.update_data(editing_ad_id=ad_id)
    await state.set_state(AdminStates.editing_ad_text)
    await callback.message.answer("Введите новый текст:")
    await callback.answer()

@dp.message(AdminStates.editing_ad_text, F.chat.type == "private")
async def edit_ad_text_final(message: types.Message, state: FSMContext):
    data = await state.get_data()
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE ads SET text = ? WHERE ad_id = ?", (message.text, data['editing_ad_id']))
        await db.commit()
    await message.answer("✅ Обновлено!", reply_markup=main_menu_kb())
    await state.clear()

@dp.callback_query(F.data.startswith("ad_edit_time_"))
async def edit_ad_time_start(callback: types.CallbackQuery, state: FSMContext):
    ad_id = int(callback.data.split("_")[3])
    await state.update_data(editing_ad_id=ad_id)
    await state.set_state(AdminStates.editing_ad_time)
    await callback.message.answer("Новое время (ЧЧ:ММ):")
    await callback.answer()

@dp.message(AdminStates.editing_ad_time, F.chat.type == "private")
async def edit_ad_time_final(message: types.Message, state: FSMContext):
    if ":" not in message.text: return await message.answer("Формат ЧЧ:ММ!")
    data = await state.get_data()
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("INSERT INTO ad_schedules (ad_id, send_time) VALUES (?, ?)", (data['editing_ad_id'], message.text))
        await db.commit()
    await sync_scheduler()
    await message.answer("✅ Время добавлено!", reply_markup=main_menu_kb())
    await state.clear()

@dp.callback_query(F.data.startswith("ad_del_"))
async def ad_del_final(callback: types.CallbackQuery):
    ad_id = int(callback.data.split("_")[2])
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("DELETE FROM ads WHERE ad_id = ?", (ad_id,))
        await db.execute("DELETE FROM ad_schedules WHERE ad_id = ?", (ad_id,))
        await db.commit()
    await sync_scheduler()
    await callback.answer("🗑 Удалено")
    await ad_list_back(callback)

# --- ЗАПУСК ---
async def main():
    await init_db()
    await bot.delete_webhook()
    scheduler.start()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
