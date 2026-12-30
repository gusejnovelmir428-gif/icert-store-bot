import asyncio, html, os, re, sqlite3
from datetime import datetime, timezone
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile, BotCommand, BotCommandScopeChat
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
PAYMENT_DETAILS = os.getenv("PAYMENT_DETAILS", "Добавьте реквизиты оплаты в настройках")
SUPPORT = os.getenv("SUPPORT_USERNAME", "@your_support")
DB = sqlite3.connect(os.getenv("DB_PATH", "/data/icert_store.sqlite3"))
DB.row_factory = sqlite3.Row

START_PHOTO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "start.jpg")
ACCOUNT_PHOTO = os.path.join(os.path.dirname(START_PHOTO), "account.jpg")
REFERRAL_PHOTO = os.path.join(os.path.dirname(START_PHOTO), "referral.jpg")
UDID_PHOTO = os.path.join(os.path.dirname(START_PHOTO), "udid.jpg")
TARIFF_PHOTO = os.path.join(os.path.dirname(START_PHOTO), "tariffs.png")

# Тарифы: ключ -> (название, цена в ₽, срок гарантии, значок).
PRODUCTS = {
    "standard": ("Стандарт", 450, "месяц", "⚡️"),
    "premium": ("Премиум", 1200, "год", "🏆"),
}

DB.executescript("""
CREATE TABLE IF NOT EXISTS users(
 user_id INTEGER PRIMARY KEY, referrer_id INTEGER, balance INTEGER DEFAULT 0,
 created_at TEXT, referral_bonus_paid INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS orders(
 id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, product_key TEXT,
 amount INTEGER, status TEXT DEFAULT 'awaiting_proof', proof TEXT, created_at TEXT
);
""")
DB.commit()

class Proof(StatesGroup):
    waiting = State()

class Udid(StatesGroup):
    waiting = State()

# Новые устройства: 8-16 hex-символов через дефис, старые: 40 hex-символов.
UDID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{16}|[0-9a-fA-F]{40}")

def stamp(): return datetime.now(timezone.utc).isoformat()
def kb_home():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔥 Выбрать тариф", callback_data="catalog")],
        [InlineKeyboardButton(text="👤 Кабинет", callback_data="account"),
         InlineKeyboardButton(text="🎁 Пригласить друга", callback_data="ref")],
        [InlineKeyboardButton(text="📱 UDID устройства", callback_data="udid")],
        [InlineKeyboardButton(text="💬 Поддержка", url="https://t.me/" + SUPPORT.lstrip("@"))]
    ])

def welcome(first_name):
    min_price = min(price for _,price,_,_ in PRODUCTS.values())
    return (f"👋 Привет, <b>{html.escape(first_name)}</b>!\n"
            "✨ Добро пожаловать в <b>iCert Store</b>\n\n"
            f"⚡️ Тарифы от <b>{min_price} ₽</b>\n"
            "🛡 Гарантия от <b>месяца</b> до <b>года</b>\n"
            "🎁 <b>100 ₽</b> за друга после его первого заказа\n\n"
            "👇 Выберите раздел:")

async def show(c: CallbackQuery, text, reply_markup):
    # Сообщение с фото нельзя превратить в текстовое: фото остаётся в чате, раздел приходит ниже.
    if c.message.photo:
        await c.message.edit_reply_markup(reply_markup=None)
        await c.message.answer(text, reply_markup=reply_markup)
    else:
        await c.message.edit_text(text, reply_markup=reply_markup)

async def show_photo(c: CallbackQuery, photo, caption, reply_markup):
    # Текстовое сообщение нельзя превратить в фото: меню убираем, раздел присылаем с баннером.
    if c.message.photo:
        await c.message.edit_reply_markup(reply_markup=None)
    else:
        try: await c.message.delete()
        except TelegramBadRequest: await c.message.edit_reply_markup(reply_markup=None)  # старше 48 часов
    await c.message.answer_photo(FSInputFile(photo), caption=caption, reply_markup=reply_markup)

def add_user(uid, ref=None):
    if DB.execute("SELECT 1 FROM users WHERE user_id=?", (uid,)).fetchone(): return
    if ref == uid: ref = None
    DB.execute("INSERT INTO users(user_id,referrer_id,created_at) VALUES(?,?,?)", (uid,ref,stamp()))
    DB.commit()

async def start(m: Message):
    ref = None
    args = (m.text or "").split(maxsplit=1)
    if len(args) == 2 and args[1].startswith("ref_"):
        try: ref = int(args[1][4:])
        except ValueError: pass
    add_user(m.from_user.id, ref)
    await m.answer_photo(FSInputFile(START_PHOTO), caption=welcome(m.from_user.first_name), reply_markup=kb_home())

async def home(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(c, welcome(c.from_user.first_name), kb_home())
    await c.answer()

async def catalog(c: CallbackQuery):
    rows = [[InlineKeyboardButton(text=f"{icon} {price} ₽ · {warranty}", callback_data=f"buy:{key}")]
            for key,(_,price,warranty,icon) in PRODUCTS.items()]
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="home")])
    plans = "\n".join(f"{icon} {price} ₽ — гарантия <b>{warranty}</b>"
                      for _,price,warranty,icon in PRODUCTS.values())
    await show(c, f"🔥 <b>Выберите тариф</b>\n\n{plans}", InlineKeyboardMarkup(inline_keyboard=rows))
    await c.answer()

async def buy(c: CallbackQuery, state: FSMContext):
    key = c.data.split(":",1)[1]
    if key not in PRODUCTS:
        await c.answer("Тариф не найден", show_alert=True); return
    name, price, warranty, icon = PRODUCTS[key]
    cur = DB.execute("INSERT INTO orders(user_id,product_key,amount,created_at) VALUES(?,?,?,?)",
                     (c.from_user.id,key,price,stamp()))
    order_id = cur.lastrowid; DB.commit()
    await state.update_data(order_id=order_id); await state.set_state(Proof.waiting)
    await show_photo(c, TARIFF_PHOTO,
        f"🧾 <b>Заказ №{order_id}</b>\n{icon} Тариф: <b>{name}</b>\n🛡 Гарантия: <b>{warranty}</b>\n💳 К оплате: <b>{price} ₽</b>\n\n"
        f"Реквизиты/инструкция:\n<code>{html.escape(PAYMENT_DETAILS)}</code>\n\n"
        "После оплаты отправьте фото или файл чека. Не присылайте CVV, PIN или пароли.",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Отменить заказ", callback_data=f"cancel:{order_id}")]
        ]))
    await c.answer()

async def cancel(c: CallbackQuery, state: FSMContext):
    oid = int(c.data.split(":")[1])
    DB.execute("UPDATE orders SET status='cancelled' WHERE id=? AND user_id=? AND status='awaiting_proof'", (oid,c.from_user.id))
    DB.commit(); await state.clear()
    await show(c, "Заказ отменён.", kb_home()); await c.answer()

async def proof(m: Message, state: FSMContext, bot: Bot):
    oid = (await state.get_data()).get("order_id")
    if not oid: await state.clear(); return
    if m.photo: fid, typ = m.photo[-1].file_id, "photo"
    elif m.document: fid, typ = m.document.file_id, "document"
    else:
        await m.answer("Отправьте фото или файл подтверждения оплаты."); return
    DB.execute("UPDATE orders SET proof=?,status='pending_review' WHERE id=? AND user_id=?", (fid,oid,m.from_user.id))
    DB.commit()
    caption = (f"🔔 <b>Заказ №{oid}: проверка оплаты</b>\n"
               f"Покупатель: {m.from_user.full_name}\nID: <code>{m.from_user.id}</code>\n"
               "Сверьте поступление средств в банковском приложении.")
    buttons = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Подтвердить",callback_data=f"approve:{oid}"),
        InlineKeyboardButton(text="❌ Отклонить",callback_data=f"reject:{oid}")
    ]])
    if typ == "photo": await bot.send_photo(ADMIN_ID,fid,caption=caption,reply_markup=buttons)
    else: await bot.send_document(ADMIN_ID,fid,caption=caption,reply_markup=buttons)
    await m.answer("✅ Чек отправлен администратору. Заказ ожидает проверки.")
    await state.clear()

async def decision(c: CallbackQuery, bot: Bot):
    if c.from_user.id != ADMIN_ID:
        await c.answer("Нет доступа",show_alert=True); return
    action, raw = c.data.split(":"); oid = int(raw)
    order = DB.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    if not order or order["status"] != "pending_review":
        await c.answer("Заказ уже обработан",show_alert=True); return
    if action == "approve":
        DB.execute("UPDATE orders SET status='paid' WHERE id=?", (oid,))
        referred = DB.execute("SELECT referrer_id,referral_bonus_paid FROM users WHERE user_id=?", (order["user_id"],)).fetchone()
        if referred and referred["referrer_id"] and not referred["referral_bonus_paid"]:
            DB.execute("UPDATE users SET balance=balance+100 WHERE user_id=?", (referred["referrer_id"],))
            DB.execute("UPDATE users SET referral_bonus_paid=1 WHERE user_id=?", (order["user_id"],))
            try: await bot.send_message(referred["referrer_id"], "🎉 Друг оплатил первый заказ. Вам начислено 100 ₽!")
            except Exception: pass
        DB.commit()
        await bot.send_message(order["user_id"], f"✅ Оплата заказа №{oid} подтверждена.")
        suffix = "\n\nСтатус: ОПЛАЧЕНО"
    else:
        DB.execute("UPDATE orders SET status='rejected' WHERE id=?", (oid,)); DB.commit()
        await bot.send_message(order["user_id"], f"❌ Чек заказа №{oid} не принят. Обратитесь в поддержку {SUPPORT}.")
        suffix = "\n\nСтатус: ОТКЛОНЕНО"
    await c.message.edit_caption((c.message.caption or "")+suffix); await c.answer("Готово")

async def account(c: CallbackQuery):
    add_user(c.from_user.id)
    row = DB.execute("SELECT balance FROM users WHERE user_id=?", (c.from_user.id,)).fetchone()
    count = DB.execute("SELECT COUNT(*) n FROM orders WHERE user_id=?", (c.from_user.id,)).fetchone()["n"]
    text = (f"👤 <b>Мой кабинет</b>\nID: <code>{c.from_user.id}</code>\n"
            f"Реферальный баланс: <b>{row['balance']} ₽</b>\nЗаказов: {count}\n"
            "Для вывода средств обратитесь в поддержку.")
    back = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Главное меню",callback_data="home")]])
    await show_photo(c, ACCOUNT_PHOTO, text, back)
    await c.answer()

async def referral(c: CallbackQuery):
    me = await c.bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{c.from_user.id}"
    await show_photo(c, REFERRAL_PHOTO, "🎁 <b>Реферальная программа</b>\n"
                              "Получайте 100 ₽ за каждого приглашённого друга после его первого подтверждённого заказа.\n\n"
                              f"Ваша ссылка:\n<code>{link}</code>",
                              InlineKeyboardMarkup(inline_keyboard=[
                                  [InlineKeyboardButton(text="⬅️ Главное меню",callback_data="home")]]))
    await c.answer()

async def udid_screen(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_photo(c, UDID_PHOTO, "📱 <b>UDID устройства</b>\n\n"
                  "Чтобы получить UDID своего iPhone:\n"
                  "1. Нажмите кнопку ниже «Как узнать UDID».\n"
                  "2. На сайте нажмите «Tap to find UDID».\n"
                  "3. Разрешите загрузку профиля.\n"
                  "4. Откройте «Настройки» → «Профиль загружен».\n"
                  "5. Проверьте профиль и установите его, только если доверяете источнику.\n"
                  "6. Скопируйте полученный UDID и вернитесь в бот.",
               InlineKeyboardMarkup(inline_keyboard=[
                   [InlineKeyboardButton(text="❓ Как узнать UDID", callback_data="udid_help")],
                   [InlineKeyboardButton(text="📤 Отправить UDID", callback_data="udid_send")],
                   [InlineKeyboardButton(text="🏠 Меню", callback_data="home")]]))
    await c.answer()

async def udid_help(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(c, "❓ <b>Как узнать UDID</b>\n\nhttps://udid.tech/",
               InlineKeyboardMarkup(inline_keyboard=[
                   [InlineKeyboardButton(text="📤 Отправить UDID", callback_data="udid_send")],
                   [InlineKeyboardButton(text="⬅️ Назад", callback_data="udid")]]))
    await c.answer()

async def udid_send(c: CallbackQuery, state: FSMContext):
    await state.set_state(Udid.waiting)
    await show(c, "📤 <b>Отправить UDID</b>\n\nПришлите UDID сообщением в этот чат.",
               InlineKeyboardMarkup(inline_keyboard=[
                   [InlineKeyboardButton(text="⬅️ Назад", callback_data="udid")]]))
    await c.answer()

async def udid_received(m: Message, state: FSMContext, bot: Bot):
    udid = (m.text or "").strip()
    if not UDID_RE.fullmatch(udid):
        await m.answer("Это не похоже на UDID. Пример: <code>00008030-001A2D2E3C38802E</code>")
        return
    await bot.send_message(ADMIN_ID, f"📱 <b>Новый UDID</b>\nПокупатель: {html.escape(m.from_user.full_name)}\n"
                                     f"ID: <code>{m.from_user.id}</code>\nUDID: <code>{udid}</code>")
    await state.clear()
    await m.answer("✅ UDID отправлен администратору.", reply_markup=kb_home())

async def admin(m: Message):
    if m.from_user.id != ADMIN_ID: return
    users = DB.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
    pending = DB.execute("SELECT COUNT(*) n FROM orders WHERE status='pending_review'").fetchone()["n"]
    paid = DB.execute("SELECT COUNT(*) n FROM orders WHERE status='paid'").fetchone()["n"]
    await m.answer(f"📊 <b>Админ-статистика</b>\nПользователей: {users}\nНа проверке: {pending}\nОплачено: {paid}")

async def main():
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.message.register(start, CommandStart())
    dp.message.register(admin, Command("admin"))
    dp.message.register(proof, Proof.waiting)
    dp.message.register(udid_received, Udid.waiting)
    dp.callback_query.register(udid_screen, F.data=="udid")
    dp.callback_query.register(udid_help, F.data=="udid_help")
    dp.callback_query.register(udid_send, F.data=="udid_send")
    dp.callback_query.register(home, F.data=="home")
    dp.callback_query.register(catalog, F.data=="catalog")
    dp.callback_query.register(account, F.data=="account")
    dp.callback_query.register(referral, F.data=="ref")
    dp.callback_query.register(buy, F.data.startswith("buy:"))
    dp.callback_query.register(cancel, F.data.startswith("cancel:"))
    dp.callback_query.register(decision, F.data.startswith("approve:") | F.data.startswith("reject:"))
    # В меню команд /admin видит только администратор.
    start_cmd = BotCommand(command="start", description="Запустить бота")
    await bot.set_my_commands([start_cmd])
    try:
        await bot.set_my_commands([start_cmd, BotCommand(command="admin", description="Статистика")],
                                  scope=BotCommandScopeChat(chat_id=ADMIN_ID))
    except TelegramBadRequest as e:  # администратор ещё не открывал бота
        print("Меню администратора не установлено:", e)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())