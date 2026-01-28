import asyncio
import logging
import random
import sqlite3
import time
import json
import os
import math
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import FSInputFile, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest

# === КОНФИГУРАЦИЯ ===
BOT_TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")

# Настройки: сколько кнопок показывать на одной странице
SHOP_ITEMS_PER_PAGE = 6
INV_ITEMS_PER_PAGE = 6

# Загрузка предметов из файла
if os.path.exists("items.json"):
    with open("items.json", "r", encoding="utf-8") as f:
        ITEMS = json.load(f)
else:
    print("❌ ОШИБКА: Файл items.json не найден!")
    ITEMS = {}

logging.basicConfig(level=logging.INFO)

# === БАЗА ДАННЫХ ===
class Database:
    def __init__(self, db_file="sveta_stats.db"):
        self.connection = sqlite3.connect(db_file)
        self.cursor = self.connection.cursor()
        self.create_tables()

    def create_tables(self):
        with self.connection:
            # Таблица пользователей
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    first_name TEXT,
                    total_milk INTEGER DEFAULT 0,
                    successful_kisses INTEGER DEFAULT 0,
                    failed_kisses INTEGER DEFAULT 0,
                    unlock_time INTEGER DEFAULT 0,
                    aids_until INTEGER DEFAULT 0
                )
            """)
            # Таблица инвентаря
            # ВАЖНО: PRIMARY KEY (user_id, item_key) не дает создавать дубликаты строк
            self.cursor.execute("""
                CREATE TABLE IF NOT EXISTS inventory (
                    user_id INTEGER,
                    item_key TEXT,
                    quantity INTEGER DEFAULT 0,
                    PRIMARY KEY (user_id, item_key)
                )
            """)

    def get_user(self, user_id, first_name="User"):
        with self.connection:
            user = self.cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if not user:
                self.cursor.execute("INSERT INTO users (user_id, first_name) VALUES (?, ?)", (user_id, first_name))
                self.connection.commit()
                return (user_id, first_name, 0, 0, 0, 0, 0)
            return user

    def add_item(self, user_id, item_key, amount=1):
        with self.connection:
            # Если запись есть - плюсуем количество. Если нет - создаем.
            self.cursor.execute("""
                INSERT INTO inventory (user_id, item_key, quantity) VALUES (?, ?, ?)
                ON CONFLICT(user_id, item_key) DO UPDATE SET quantity = quantity + ?
            """, (user_id, item_key, amount, amount))

    def remove_item(self, user_id, item_key):
        with self.connection:
            current = self.get_item_count(user_id, item_key)
            if current > 0:
                self.cursor.execute("UPDATE inventory SET quantity = quantity - 1 WHERE user_id = ? AND item_key = ?", (user_id, item_key))
                self.cursor.execute("DELETE FROM inventory WHERE quantity <= 0")
                return True
            return False

    def get_item_count(self, user_id, item_key):
        with self.connection:
            res = self.cursor.execute("SELECT quantity FROM inventory WHERE user_id = ? AND item_key = ?", (user_id, item_key)).fetchone()
            return res[0] if res else 0

    def get_inventory(self, user_id):
        with self.connection:
            # Возвращает список кортежей [('item_key', quantity), ...]
            return self.cursor.execute("SELECT item_key, quantity FROM inventory WHERE user_id = ? AND quantity > 0", (user_id,)).fetchall()

    def spend_milk(self, user_id, amount):
        with self.connection:
            current = self.cursor.execute("SELECT total_milk FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if current and current[0] >= amount:
                self.cursor.execute("UPDATE users SET total_milk = total_milk - ? WHERE user_id = ?", (amount, user_id))
                return True
            return False

    def set_aids(self, user_id, duration):
        unban_time = int(time.time()) + duration
        with self.connection:
            self.cursor.execute("UPDATE users SET aids_until = ? WHERE user_id = ?", (unban_time, user_id))

    def update_stats(self, user_id, milk_added, success, next_attempt_time):
        with self.connection:
            if success:
                self.cursor.execute("""
                    UPDATE users 
                    SET total_milk = total_milk + ?, successful_kisses = successful_kisses + 1, unlock_time = ?
                    WHERE user_id = ?
                """, (milk_added, next_attempt_time, user_id))
            else:
                self.cursor.execute("""
                    UPDATE users 
                    SET failed_kisses = failed_kisses + 1, unlock_time = ?
                    WHERE user_id = ?
                """, (next_attempt_time, user_id))

    def get_top(self):
        with self.connection:
            return self.cursor.execute("SELECT first_name, total_milk, successful_kisses FROM users ORDER BY total_milk DESC LIMIT 10").fetchall()

db = Database()
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# === ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ (КЛАВИАТУРЫ) ===

def get_shop_keyboard(user_id, page=0):
    items_list = list(ITEMS.items())
    total_pages = math.ceil(len(items_list) / SHOP_ITEMS_PER_PAGE)
    
    start = page * SHOP_ITEMS_PER_PAGE
    end = start + SHOP_ITEMS_PER_PAGE
    current_items = items_list[start:end]

    keyboard = []
    row = []
    
    for key, item in current_items:
        btn_text = f"{item['name']} ({item['price']}л)"
        cb_data = f"buy_{user_id}_{key}_{page}"
        row.append(InlineKeyboardButton(text=btn_text, callback_data=cb_data))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    
    # Добавляем остатки, если ряд неполный
    if row:
        keyboard.append(row)

    # Навигация
    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton(text="⬅️", callback_data=f"shop_page_{user_id}_{page-1}"))
    nav_row.append(InlineKeyboardButton(text=f"{page+1}/{total_pages}", callback_data="ignore"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton(text="➡️", callback_data=f"shop_page_{user_id}_{page+1}"))
    
    keyboard.append(nav_row)
    return InlineKeyboardMarkup(inline_keyboard=keyboard)

def get_attack_keyboard(user_id, page=0):
    # 1. Получаем инвентарь
    inventory_data = db.get_inventory(user_id)
    
    # 2. Считаем страницы
    total_pages = math.ceil(len(inventory_data) / INV_ITEMS_PER_PAGE)
    if total_pages == 0: total_pages = 1 

    # 3. Режем список для текущей страницы
    start = page * INV_ITEMS_PER_PAGE
    end = start + INV_ITEMS_PER_PAGE
    current_items = inventory_data[start:end]

    keyboard = []
    
    # 4. Если это первая страница, добавляем кнопку "Без защиты"
    if page == 0:
        keyboard.append([InlineKeyboardButton(text="👹 Без гандона (Риск!)", callback_data=f"fuck_{user_id}_raw")])

    # 5. Генерируем кнопки предметов
    row = []
    for key, qty in current_items:
        item = ITEMS.get(key)
        if item:
            btn_text = f"{item['name']} (x{qty})"
            row.append(InlineKeyboardButton(text=btn_text, callback_data=f"fuck_{user_id}_{key}"))
            
            # Если в ряду 2 кнопки, добавляем ряд в клавиатуру и очищаем
            if len(row) == 2:
                keyboard.append(row)
                row = []
    
    # 6. ВАЖНО: Если осталась 1 кнопка (нечетное кол-во), добавляем её
    if row:
        keyboard.append(row)

    # 7. Навигация
    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton(text="⬅️", callback_data=f"fuck_page_{user_id}_{page-1}"))
    
    if total_pages > 1:
        nav_row.append(InlineKeyboardButton(text=f"{page+1}/{total_pages}", callback_data="ignore"))
    
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton(text="➡️", callback_data=f"fuck_page_{user_id}_{page+1}"))
    
    if nav_row:
        keyboard.append(nav_row)

    return InlineKeyboardMarkup(inline_keyboard=keyboard)

# === ХЕНДЛЕРЫ МАГАЗИНА ===
@dp.message(Command("shop"))
async def cmd_shop(message: types.Message):
    user_id = message.from_user.id
    user = db.get_user(user_id, message.from_user.first_name)
    balance = user[2]
    text = f"🏪 <b>Аптека</b>\n💰 Баланс: <b>{balance} л.</b>"
    await message.answer(text, reply_markup=get_shop_keyboard(user_id, 0), parse_mode=ParseMode.HTML)

@dp.callback_query(F.data.startswith("shop_page_"))
async def shop_nav(callback: CallbackQuery):
    try:
        parts = callback.data.split("_")
        owner_id = int(parts[2])
        page = int(parts[3])
        
        if callback.from_user.id != owner_id:
            await callback.answer("❌ Меню не твое!", show_alert=True)
            return

        user = db.get_user(owner_id)
        text = f"🏪 <b>Аптека</b>\n💰 Баланс: <b>{user[2]} л.</b>"
        
        await callback.message.edit_text(text, reply_markup=get_shop_keyboard(owner_id, page), parse_mode=ParseMode.HTML)
    except TelegramBadRequest:
        await callback.answer() # Игнорируем ошибку "сообщение не изменилось"
    except Exception as e:
        print(f"Error in shop_nav: {e}")
        await callback.answer("Ошибка")

@dp.callback_query(F.data.startswith("buy_"))
async def shop_buy(callback: CallbackQuery):
    try:
        parts = callback.data.split("_", 3)
        owner_id = int(parts[1])
        item_key = parts[2]
        page = int(parts[3])

        if callback.from_user.id != owner_id:
            await callback.answer("❌ Кошелек не твой!", show_alert=True)
            return

        item = ITEMS.get(item_key)
        if not item:
            await callback.answer("Ошибка товара", show_alert=True)
            return

        # === ВОТ ТУТ ГЛАВНОЕ ИЗМЕНЕНИЕ ===
        CHARGES = 10  # Сколько использований давать за одну покупку
        
        if db.spend_milk(owner_id, item['price']):
            # Добавляем сразу 10 штук (зарядов)
            db.add_item(owner_id, item_key, CHARGES) 
            
            user = db.get_user(owner_id)
            text = f"🏪 <b>Аптека</b>\n💰 Баланс: <b>{user[2]} л.</b>"
            
            # Обновляем сообщение
            await callback.message.edit_text(text, reply_markup=get_shop_keyboard(owner_id, page), parse_mode=ParseMode.HTML)
            
            # Пишем, что куплено 10 зарядов
            await callback.answer(f"✅ Куплено: {item['name']} (+{CHARGES} использований)", show_alert=False)
        else:
            await callback.answer("❌ Не хватает спермы!", show_alert=True)
    except TelegramBadRequest:
        await callback.answer()

# === ХЕНДЛЕРЫ ИНВЕНТАРЯ ===
@dp.message(Command("inv"))
async def cmd_inv(message: types.Message):
    user_id = message.from_user.id
    items = db.get_inventory(user_id)
    
    if not items:
        await message.answer("🎒 <b>Инвентарь пуст.</b>\nТы как бомж, иди в /shop", parse_mode=ParseMode.HTML)
        return

    text = "🎒 <b>Твой инвентарь:</b>\n\n"
    for key, qty in items:
        item = ITEMS.get(key)
        if item:
            text += f"🔹 <b>{item['name']}</b>: {qty} шт.\n"
    
    await message.answer(text, parse_mode=ParseMode.HTML)

# === ОСНОВНАЯ ИГРА (СЕКС) ===
@dp.message(Command("sveta"))
async def cmd_sveta(message: types.Message):
    user_id = message.from_user.id
    first_name = message.from_user.first_name
    user = db.get_user(user_id, first_name)
    
    unlock_time = user[5]
    aids_until = user[6]
    now = int(time.time())

    if now < aids_until:
        m = (aids_until - now) // 60
        await message.reply(f"🦠 <b>У тебя СПИД!</b> Света закрылась в ванной. Жди {m} мин.", parse_mode=ParseMode.HTML)
        return

    if now < unlock_time:
        rem = unlock_time - now
        m, s = divmod(rem, 60)
        await message.reply(f"⏳ Яйца пустые. Жди {m} мин. {s} сек.")
        return

    await message.answer("👇 Выбери, чем будешь защищаться:", reply_markup=get_attack_keyboard(user_id, 0))

@dp.callback_query(F.data.startswith("fuck_page_"))
async def fuck_nav(callback: CallbackQuery):
    try:
        parts = callback.data.split("_")
        owner_id = int(parts[2])
        page = int(parts[3])

        if callback.from_user.id != owner_id:
            await callback.answer("❌ Не твой выбор!", show_alert=True)
            return

        await callback.message.edit_reply_markup(reply_markup=get_attack_keyboard(owner_id, page))
    except TelegramBadRequest:
        await callback.answer()

@dp.callback_query(F.data.startswith("fuck_"))
async def process_fuck(callback: CallbackQuery):
    try:
        parts = callback.data.split("_", 2)
        if len(parts) < 3: return 
        
        owner_id = int(parts[1])
        mode = parts[2]
        user_id = callback.from_user.id

        if user_id != owner_id:
            await callback.answer("❌ Не лезь!", show_alert=True)
            return

        await callback.message.delete()
        
        chance = 50
        min_m, max_m = 5, 20
        cooldown = 600
        aids_risk = 20
        item_name = "Живую"
        img_name = None

        if mode != "raw":
            item = ITEMS.get(mode)
            # Проверка наличия предмета
            if not item or not db.remove_item(user_id, mode):
                await callback.message.answer("❌ Этот гандон закончился! Купи еще.")
                return
            
            chance = item['success_chance']
            min_m = item['min_milk']
            max_m = item['max_milk']
            cooldown = item['cooldown']
            aids_risk = 0
            item_name = item['name']
            img_name = item['image']

        now = int(time.time())
        next_time = now + cooldown

        # Механика удачи
        if random.randint(1, 100) <= chance:
            amount = random.randint(min_m, max_m)
            db.update_stats(user_id, amount, True, next_time)
            
            caption = (f"✅ <b>Успех!</b> ({item_name})\n"
                       f"Влито: <b>{amount} л.</b>\n"
                       f"Отдых: {cooldown//60} мин.")
            
            if img_name and os.path.exists(f"gandons/{img_name}"):
                photo = FSInputFile(f"gandons/{img_name}")
                await callback.message.answer_photo(photo, caption=caption, parse_mode=ParseMode.HTML)
            else:
                await callback.message.answer(caption, parse_mode=ParseMode.HTML)
        else:
            got_aids = False
            if mode == "raw" and random.randint(1, 100) <= aids_risk:
                got_aids = True
                db.set_aids(user_id, 3600)
            
            db.update_stats(user_id, 0, False, next_time)
            
            text = f"❌ <b>Не дала!</b> ({item_name})\nПролилось мимо..."
            if got_aids:
                text += "\n\n🦠 <b>ТЫ ПОДХВАТИЛ СПИД!</b>\nСвета тебя заблокировала на 1 час."
            else:
                text += f"\nПопробуй через {cooldown//60} мин."
                
            await callback.message.answer(text, parse_mode=ParseMode.HTML)
    except Exception as e:
        print(f"Error in fuck: {e}")
        await callback.answer("Ошибка")

@dp.callback_query(F.data == "ignore")
async def ignore(c: CallbackQuery):
    await c.answer()

@dp.message(Command("leaderboard"))
async def cmd_top(message: types.Message):
    top = db.get_top()
    text = "🏆 <b>Топ 10:</b>\n\n"
    for i, (name, milk, kisses) in enumerate(top, 1):
        medal = "🥇" if i==1 else "🥈" if i==2 else "🥉" if i==3 else "👤"
        text += f"{medal} <b>{name}</b>: {milk} л. ({kisses} раз)\n"
    await message.answer(text, parse_mode=ParseMode.HTML)

async def main():
    print("🚀 Бот запущен!")
    await dp.start_polling(bot)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:

        print("Стоп.")
