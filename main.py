import asyncio
import logging
import aiosqlite
import os
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, LabeledPrice, PreCheckoutQuery,
    InlineKeyboardMarkup, InlineKeyboardButton, InputMediaPhoto
)

import aiohttp

class CryptoPayConfig:
    def __init__(self, token):
        self.token = token

class CryptoPayAsync:
    def __init__(self, config):
        self.token = config.token
        self.session = None

    async def __aenter__(self):
        self.session = aiohttp.ClientSession(
            headers={"Crypto-Pay-API-Token": self.token}
        )
        return self

    async def __aexit__(self, *args):
        await self.session.close()

    async def create_invoice(self, **kwargs):
        async with self.session.post(
            "https://pay.crypt.bot/api/createInvoice",
            json=kwargs
        ) as response:
            result = await response.json()
            if not result.get("ok"):
                raise Exception(result.get("error", {}).get("name", "CryptoBot error"))
            return result["result"]

    async def get_invoices(self, invoice_ids):
        async with self.session.get(
            "https://pay.crypt.bot/api/getInvoices",
            params={"invoice_ids": ",".join(map(str, invoice_ids))}
        ) as response:
            result = await response.json()
            if not result.get("ok"):
                raise Exception("CryptoBot invoice check failed")
            return result["result"]["items"]

# ================== НАСТРОЙКИ ==================
BOT_TOKEN = os.getenv("BOT_TOKEN", "9000976358:AAFm1FFWsOlh77Raw6ecIKLZz9hJb45-WHk")
ADMIN_ID = int(os.getenv("ADMIN_ID", 8121754585))
DB = os.getenv("DB_PATH", "/app/data/debrw.db")

CRYPTO_PAY_TOKEN = os.getenv("CRYPTO_PAY_TOKEN", "687062:AABWEFe6eltgKvhCZWup1rMIMZ8Ip5GygIr")

STARS_RATE = 10
CRYPTO_RATE = 0.2
# ================================================

router = Router()

# ================== БД ==================
async def init_db():
    db_dir = os.path.dirname(DB)
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir, exist_ok=True)
    async with aiosqlite.connect(DB) as db:
        await db.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            balance INTEGER DEFAULT 0,
            orders INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS orders(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            target TEXT,
            speed TEXT,
            complaints INTEGER,
            price INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS promos(
            code TEXT PRIMARY KEY,
            amount INTEGER,
            uses_left INTEGER
        );
        CREATE TABLE IF NOT EXISTS promo_uses(
            code TEXT, user_id INTEGER, PRIMARY KEY(code, user_id)
        );
        CREATE TABLE IF NOT EXISTS tickets(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            text TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS ticket_messages(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id INTEGER,
            sender_id INTEGER,
            text TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)
        await db.commit()

async def ensure_user(uid, username):
    async with aiosqlite.connect(DB) as db:
        await db.execute("INSERT OR IGNORE INTO users(user_id, username) VALUES(?,?)", (uid, username or ""))
        await db.execute("UPDATE users SET username=? WHERE user_id=?", (username or "", uid))
        await db.commit()

async def get_user(uid):
    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE user_id=?", (uid,)) as cur:
            row = await cur.fetchone()
    return dict(row) if row else None

async def add_balance(uid, amount):
    async with aiosqlite.connect(DB) as db:
        await db.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (amount, uid))
        await db.commit()

# ================== СОСТОЯНИЯ ==================
class Order(StatesGroup):
    target = State()
    speed = State()
    complaints = State()

class FreeSnos(StatesGroup):
    waiting_photos = State()
    waiting_ref_proof = State()

class TopUp(StatesGroup):
    amount = State()
    crypto_amount = State()
    xrocket_amount = State()
    xrocket_receipt = State() 

class Support(StatesGroup):
    text = State()

class Promo(StatesGroup):
    code = State()

class Admin(StatesGroup):
    give_id = State()
    give_amount = State()
    promo_code = State()
    promo_amount = State()
    promo_uses = State()
    broadcast = State()

class AdminReply(StatesGroup):
    waiting_text = State()

# ================== КЛАВИАТУРЫ ==================
def main_menu(user_id: int = 0):
    kb = [
        [InlineKeyboardButton(text="👤 Профиль", callback_data="profile")],
        [InlineKeyboardButton(text="💳 Пополнить баланс", callback_data="topup_menu")],
        [InlineKeyboardButton(text="sn0s", callback_data="snos_menu")],
        [InlineKeyboardButton(text="🆘 Поддержка", callback_data="support")],
    ]
    if user_id == ADMIN_ID:
        kb.append([InlineKeyboardButton(text="🛠 Админ-панель", callback_data="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=kb)

def snos_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Заказать sn0s", callback_data="order")],
        [InlineKeyboardButton(text="free sn0s", callback_data="free_snos")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")],
    ])

def free_snos_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Комментарии", callback_data="free_snos_photos")],
        [InlineKeyboardButton(text="Реф. проход", callback_data="free_snos_refs")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="snos_menu")],
    ])

def back_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")]
    ])

def profile_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎟 Промокод", callback_data="promo")],
        [InlineKeyboardButton(text="💳 Пополнить баланс", callback_data="topup_menu")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")],
    ])

def topup_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⭐ Купить dw за звёзды", callback_data="topup_stars")],
        [InlineKeyboardButton(text="💎 CryptoBot", callback_data="topup_crypto")],
        [InlineKeyboardButton(text="🚀 xRocket (Чек)", callback_data="topup_xrocket")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")],
    ])

def admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💸 Выдать dw", callback_data="admin_give")],
        [InlineKeyboardButton(text="🎟 Создать промокод", callback_data="admin_promo")],
        [InlineKeyboardButton(text="👥 Список пользователей", callback_data="admin_users")],
        [InlineKeyboardButton(text="📢 Рассылка", callback_data="admin_broadcast")],
        [InlineKeyboardButton(text="🎫 Заявки", callback_data="admin_tickets")],
    ])

WELCOME = (
    "Добро пожаловать в debrw\n"
    "Мы даем полную гарантию на свои услуги, и если они вам не помогли вернём вам все средства.\n"
    "Выберите любое действие ниже👇"
)
THANKS = (
    "Спасибо за ваш заказ! Он будет обработан в скором времени и даст результаты.\n"
    "Мы даём полную гарантию, что выполним свою работу, если работа не была выполнена — "
    "напишите обращение в поддержку, и мы вернём вам средства."
)

# ================== СТАРТ / НАЗАД ==================
@router.message(CommandStart())
async def start(m: Message):
    await ensure_user(m.from_user.id, m.from_user.username)
    await m.answer(WELCOME, reply_markup=main_menu(m.from_user.id))

@router.callback_query(F.data == "back_main")
async def back_main(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text(WELCOME, reply_markup=main_menu(c.from_user.id))

@router.callback_query(F.data == "snos_menu")
async def snos_menu_handler(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text("Выберите опцию sn0s:", reply_markup=snos_menu())

# ================== ПРОФИЛЬ ==================
@router.callback_query(F.data == "profile")
async def profile(c: CallbackQuery):
    await ensure_user(c.from_user.id, c.from_user.username)
    u = await get_user(c.from_user.id)
    text = (
        f"👤 Имя пользователя: @{u['username'] or '—'}\n"
        f"💰 Баланс: {u['balance']} dw\n"
        f"🆔 ID: {u['user_id']}\n"
        f"Количество sn0s: {u['orders']}"
    )
    await c.message.edit_text(text, reply_markup=profile_kb())

# ================== ПРОМОКОД ==================
@router.callback_query(F.data == "promo")
async def promo(c: CallbackQuery, state: FSMContext):
    await state.set_state(Promo.code)
    await c.message.edit_text("Введите промокод:", reply_markup=back_kb())

@router.message(Promo.code)
async def promo_code(m: Message, state: FSMContext):
    code = m.text.strip()
    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM promos WHERE code=?", (code,)) as cur:
            row = await cur.fetchone()
        if not row:
            await m.answer("❌ Промокод не найден."); return
        if row["uses_left"] <= 0:
            await m.answer("❌ Промокод больше не действителен."); await state.clear(); return
        async with db.execute("SELECT 1 FROM promo_uses WHERE code=? AND user_id=?", (code, m.from_user.id)) as cur2:
            if await cur2.fetchone():
                await m.answer("❌ Вы уже использовали этот промокод."); await state.clear(); return
        await db.execute("UPDATE promos SET uses_left=uses_left-1 WHERE code=?", (code,))
        await db.execute("INSERT INTO promo_uses(code,user_id) VALUES(?,?)", (code, m.from_user.id))
        await db.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (row["amount"], m.from_user.id))
        await db.commit()
    await state.clear()
    await m.answer(
        f"✅ Промокод активирован! +{row['amount']} dw",
        reply_markup=main_menu(m.from_user.id)
    )

# ================== ПОПОЛНЕНИЕ (ОБЩЕЕ) ==================
@router.callback_query(F.data == "topup_menu")
async def topup_menu(c: CallbackQuery, state: FSMContext):
    await c.message.edit_text(
        "💳 Пополнение баланса\n\n"
        "⭐ 1 dw = 10 звёзд\n"
        "💎 1 dw = 0.2 USDT (CryptoBot)\n"
        "🚀 1 dw = 0.2 USDT (xRocket - по чеку)\n\n"
        "Выберите способ оплаты:",
        reply_markup=topup_kb()
    )

# ---------- TELEGRAM STARS ----------
@router.callback_query(F.data == "topup_stars")
async def topup_stars(c: CallbackQuery, state: FSMContext):
    await state.set_state(TopUp.amount)
    await c.message.edit_text(
        "💳 Введите сумму в dw, которую хотите получить:\n\n1 dw = 10 ⭐",
        reply_markup=back_kb()
    )

@router.message(TopUp.amount)
async def topup_amount(m: Message, state: FSMContext):
    try:
        dw = int(m.text.strip())
        if dw <= 0: raise ValueError
    except ValueError:
        await m.answer("Введите целое положительное число.")
        return
    stars = dw * STARS_RATE
    await m.answer_invoice(
        title=f"Пополнение на {dw} dw",
        description=f"Покупка {dw} dw за {stars} ⭐",
        payload=f"topup:{dw}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label="XTR", amount=stars)],
    )

@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    await q.answer(ok=True)

@router.message(F.successful_payment)
async def payment_ok(m: Message, state: FSMContext):
    payload = m.successful_payment.invoice_payload
    dw = int(payload.split(":")[1])
    await add_balance(m.from_user.id, dw)

    data = await state.get_data()
    pending = data.get("pending_order")
    await state.clear()

    if pending:
        user = await get_user(m.from_user.id)
        if user["balance"] >= pending["total"]:
            await process_order(m.bot, m.from_user, pending)
            await m.answer(THANKS, reply_markup=main_menu(m.from_user.id))
        else:
            await m.answer(
                f"❗ Всё ещё не хватает {pending['total'] - user['balance']} dw",
                reply_markup=main_menu(m.from_user.id)
            )
        return

    await m.answer(
        f"✅ Баланс пополнен на {dw} dw",
        reply_markup=main_menu(m.from_user.id)
    )

# ---------- CRYPTOBOT ----------
@router.callback_query(F.data == "topup_crypto")
async def topup_crypto(c: CallbackQuery, state: FSMContext):
    await state.set_state(TopUp.crypto_amount)
    await c.message.edit_text(
        "💎 Введите сумму в dw для пополнения через CryptoBot:\n\n"
        "1 dw = 0.2 USDT",
        reply_markup=back_kb()
    )

@router.message(TopUp.crypto_amount)
async def topup_crypto_amount(m: Message, state: FSMContext):
    try:
        dw = int(m.text.strip())
        if dw <= 0: raise ValueError
    except ValueError:
        await m.answer("Введите целое положительное число.")
        return

    usdt = round(dw * CRYPTO_RATE, 2)
    cfg = CryptoPayConfig(token=CRYPTO_PAY_TOKEN)
    async with CryptoPayAsync(cfg) as cp:
        try:
            invoice = await cp.create_invoice(
                asset="USDT",
                amount=usdt,
                description=f"Пополнение на {dw} dw ({usdt} USDT)",
                payload=f"cryptobot:{m.from_user.id}:{dw}"
            )
            pay_url = invoice["pay_url"]
            await m.answer(
                f"💎 Счёт на {dw} dw создан.\n"
                f"Сумма к оплате: {usdt} USDT\n"
                f"Оплатите по ссылке: {pay_url}\n\n"
                f"После оплаты баланс пополнится автоматически.",
                reply_markup=main_menu(m.from_user.id)
            )
            asyncio.create_task(poll_crypto_invoice(cp, invoice["invoice_id"], m.from_user.id, dw, m.bot))
        except Exception as e:
            await m.answer(f"Ошибка при создании счёта: {e}")

async def poll_crypto_invoice(cp, invoice_id, user_id, dw, bot):
    await asyncio.sleep(5)
    while True:
        try:
            invoices = await cp.get_invoices(invoice_ids=[invoice_id])
            if invoices and invoices[0]["status"] == "paid":
                await add_balance(user_id, dw)
                try:
                    await bot.send_message(
                        user_id,
                        f"✅ Оплата через CryptoBot получена! Баланс пополнен на {dw} dw.",
                        reply_markup=main_menu(user_id)
                    )
                except Exception:
                    pass
                break
        except Exception:
            pass
        await asyncio.sleep(10)

# ---------- XROCKET (ПО ССЫЛКАМ НА ЧЕКИ) ----------
@router.callback_query(F.data == "topup_xrocket")
async def topup_xrocket(c: CallbackQuery, state: FSMContext):
    await state.set_state(TopUp.xrocket_amount)
    await c.message.edit_text(
        "🚀 Введите сумму в dw, на которую вы хотите пополнить баланс:",
        reply_markup=back_kb()
    )

@router.message(TopUp.xrocket_amount)
async def topup_xrocket_amount(m: Message, state: FSMContext):
    try:
        dw = int(m.text.strip())
        if dw <= 0: raise ValueError
    except ValueError:
        await m.answer("Введите целое положительное число.")
        return

    await state.update_data(xrocket_dw=dw)
    await state.set_state(TopUp.xrocket_receipt)
    
    text = (
        "Мы затрудняемся с оплатой на xRocket, поэтому просим вас присылать <b>ссылки на чеки</b> в бота.\n\n"
        "Пожалуйста, отправьте ссылку на ваш чек (текстом).\n\n"
        "Если сумма не соответствует указанной, вам будет выдано столько, сколько вы оплатили. "
        "Администратор обработает вашу форму в ближайшее время."
    )
    await m.answer(text, reply_markup=back_kb())

@router.message(TopUp.xrocket_receipt, F.text)
async def topup_xrocket_receipt(m: Message, state: FSMContext):
    data = await state.get_data()
    dw = data.get("xrocket_dw")
    
    await state.clear()
    await m.answer("✅ Ссылка на чек отправлена администратору! Ожидайте зачисления баланса.", reply_markup=main_menu(m.from_user.id))
    
    try:
        await m.bot.send_message(
            ADMIN_ID,
            f"📦 **Новый чек xRocket**\n"
            f"От: @{m.from_user.username} ({m.from_user.id})\n"
            f"Заявленная сумма: {dw} dw\n"
            f"Ссылка на чек: {m.text}",
            parse_mode="Markdown"
        )
    except Exception as e:
        await m.answer(f"⚠️ Не удалось отправить чек администратору, напишите в поддержку.")

@router.message(TopUp.xrocket_receipt)
async def topup_xrocket_wrong_format(m: Message):
    await m.answer("Пожалуйста, отправьте именно <b>ссылку на чек (текстом)</b>. Фото и файлы не принимаются.", parse_mode="HTML")


# ================== FREE SN0S ==================
@router.callback_query(F.data == "free_snos")
async def free_snos_start(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text("Выберите способ получения бесплатных dw:", reply_markup=free_snos_menu())

# Раздел 1: Комментарии
@router.callback_query(F.data == "free_snos_photos")
async def free_snos_photos(c: CallbackQuery, state: FSMContext):
    await state.set_state(FreeSnos.waiting_photos)
    await state.update_data(photos=[])
    
    text = (
        "Чтобы получить бесплатные dw вам нужно оставить 10 комментариев под роликами такого же контента, какого наш бот, оставить комментарии по типу:\n\n"
        "<code>@escagencybot лучший</code> или <code>@escagencybot реально помогает</code>\n\n"
        "Также со своими вариациями, и отправить скриншоты сюда (минимум 10 штук)."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Отмена", callback_data="back_main")]
    ])
    await c.message.edit_text(text, reply_markup=kb, parse_mode="HTML")

@router.message(FreeSnos.waiting_photos, F.photo)
async def collect_photos(m: Message, state: FSMContext):
    data = await state.get_data()
    photos = data.get("photos", [])
    photos.append(m.photo[-1].file_id)
    await state.update_data(photos=photos)
    
    count = len(photos)
    if count < 10:
        await m.answer(f"Принято скриншотов: {count}/10. Отправьте ещё {10 - count}.")
    else:
        await state.clear()
        await m.answer("Спасибо за выполнение задания! оно будет обработано в течении 48 часов", reply_markup=main_menu(m.from_user.id))
        try:
            media_group = [InputMediaPhoto(media=file_id) for file_id in photos[:10]]
            await m.bot.send_media_group(ADMIN_ID, media=media_group)
            await m.bot.send_message(
                ADMIN_ID, 
                f"📦 **Новая заявка на free sn0s (Комментарии)**\n"
                f"От: @{m.from_user.username} ({m.from_user.id})\n"
                f"Отправлено скриншотов: {count}",
                parse_mode="Markdown"
            )
        except Exception as e:
            await m.bot.send_message(ADMIN_ID, f"⚠️ Ошибка при отправке фото от {m.from_user.id}: {e}")

@router.message(FreeSnos.waiting_photos)
async def wrong_format(m: Message):
    await m.answer("Пожалуйста, отправьте именно скриншоты (фотографии). Текст и другие файлы не принимаются.")

# Раздел 2: Реф. проход
@router.callback_query(F.data == "free_snos_refs")
async def free_snos_refs(c: CallbackQuery, state: FSMContext):
    text = (
        "Также вы можете перейти по реферальным ссылкам, каждая засчитанная ссылка = 1 dw.\n\n"
        "⚠️ <b>Важно:</b> отписываться от каналов можно после 24 часов, иначе выплата не последует. "
        "Также выплата не начисляется, если вы уже были в этих ботах ранее.\n\n"
        "🔗 <a href='https://t.me/Crackerstars_bot?start=8121754585'>Crackerstars</a> — пройти вход\n"
        "🔗 <a href='https://t.me/LeetGoodiesBoT?start=BM0tvuJxqmJf'>LeetGoodies</a> — сделать задания пока не закончатся\n"
        "🔗 <a href='https://t.me/PocoyoGiftrobot?start=8121754585'>PocoyoGift</a> — выполнить 5 заданий\n\n"
        "После выполнения заданий нажмите кнопку ниже, чтобы отправить доказательства."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📤 Отправить доказательства", callback_data="ref_proof_start")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="free_snos")]
    ])
    await c.message.edit_text(text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)

@router.callback_query(F.data == "ref_proof_start")
async def ref_proof_start(c: CallbackQuery, state: FSMContext):
    await state.set_state(FreeSnos.waiting_ref_proof)
    text = (
        "Отправьте скриншоты или текст (описание выполненных заданий).\n\n"
        "Вы можете отправить несколько сообщений подряд. Когда закончите, нажмите кнопку <b>«✅ Завершить»</b>."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Завершить", callback_data="ref_proof_finish")],
        [InlineKeyboardButton(text="⬅️ Отмена", callback_data="back_main")]
    ])
    await c.message.edit_text(text, reply_markup=kb, parse_mode="HTML")

@router.message(FreeSnos.waiting_ref_proof, F.text | F.photo | F.document)
async def ref_proof_collect(m: Message, state: FSMContext):
    caption = f"📦 **Доказательства реф. прохода**\nОт: @{m.from_user.username} ({m.from_user.id})\n\n"
    try:
        if m.photo:
            await m.bot.send_photo(ADMIN_ID, photo=m.photo[-1].file_id, caption=caption, parse_mode="Markdown")
        elif m.document:
            await m.bot.send_document(ADMIN_ID, document=m.document.file_id, caption=caption, parse_mode="Markdown")
        else:
            await m.bot.send_message(ADMIN_ID, text=f"{caption}{m.text}", parse_mode="Markdown")
        await m.answer("✅ Принято! Можете отправить еще или нажмите «Завершить».")
    except Exception as e:
        await m.answer("⚠️ Ошибка при отправке. Попробуйте еще раз.")

@router.callback_query(F.data == "ref_proof_finish", FreeSnos.waiting_ref_proof)
async def ref_proof_finish(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text(
        "Спасибо за выполнение задания! Оно будет обработано в течение 48 часов.",
        reply_markup=main_menu(c.from_user.id)
    )
    try:
        await c.bot.send_message(
            ADMIN_ID, 
            f"✅ **Пользователь @{c.from_user.username} ({c.from_user.id}) завершил отправку доказательств по реф. проходу.**"
        )
    except Exception:
        pass


# ================== ЗАКАЗ SN0S ==================
@router.callback_query(F.data == "order")
async def order_start(c: CallbackQuery, state: FSMContext):
    await state.set_state(Order.target)
    await c.message.edit_text(
        "sn0s\n\nУкажите user/ID пользователя, которого нужно snesti:",
        reply_markup=back_kb()
    )

@router.message(Order.target)
async def order_target(m: Message, state: FSMContext):
    await state.update_data(target=m.text.strip())
    await state.set_state(Order.speed)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Медленно — 1 dw (48 часов)", callback_data="speed_slow")],
        [InlineKeyboardButton(text="Быстро — 3 dw (12 часов)", callback_data="speed_fast")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")],
    ])
    await m.answer("Выберите скорость:", reply_markup=kb)

@router.callback_query(F.data.startswith("speed_"), Order.speed)
async def order_speed(c: CallbackQuery, state: FSMContext):
    speed = "медленно" if c.data == "speed_slow" else "быстро"
    price = 1 if c.data == "speed_slow" else 3
    await state.update_data(speed=speed, speed_price=price)
    await state.set_state(Order.complaints)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="50 (+0 dw)",  callback_data="cmp_50_0")],
        [InlineKeyboardButton(text="100 (+1 dw)", callback_data="cmp_100_1")],
        [InlineKeyboardButton(text="150 (+2 dw)", callback_data="cmp_150_2")],
        [InlineKeyboardButton(text="300 (+3 dw)", callback_data="cmp_300_3")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")],
    ])
    await c.message.edit_text(
        f"Сколько жалоб?\n\nСкорость: {speed} ({price} dw)",
        reply_markup=kb
    )

async def process_order(bot, user, data):
    async with aiosqlite.connect(DB) as db:
        await db.execute("UPDATE users SET balance=balance-? WHERE user_id=?", (data["total"], user.id))
        await db.execute(
            "INSERT INTO orders(user_id,target,speed,complaints,price) VALUES(?,?,?,?,?)",
            (user.id, data["target"], data["speed"], data["complaints"], data["total"])
        )
        await db.execute("UPDATE users SET orders=orders+1 WHERE user_id=?", (user.id,))
        await db.commit()
    try:
        await bot.send_message(
            ADMIN_ID,
            f"📦 Новый sn0s\n"
            f"От: @{user.username} ({user.id})\n"
            f"Цель: {data['target']}\n"
            f"Скорость: {data['speed']}\n"
            f"Жалоб: {data['complaints']}\n"
            f"Оплачено: {data['total']} dw"
        )
    except Exception:
        pass

@router.callback_query(F.data.startswith("cmp_"), Order.complaints)
async def order_complaints(c: CallbackQuery, state: FSMContext):
    _, count, extra = c.data.split("_")
    count, extra = int(count), int(extra)
    data = await state.get_data()
    total = data["speed_price"] + extra
    data["complaints"] = count
    data["total"] = total

    user = await get_user(c.from_user.id)
    if user["balance"] < total:
        missing = total - user["balance"]
        await state.update_data(pending_order=data)
        await state.set_state(TopUp.amount)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💳 Пополнить баланс", callback_data="topup_menu")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")],
        ])
        await c.message.edit_text(
            f"❗ Не хватает {missing} dw\n\n"
            f"💳 Введите сумму в dw, которую хотите получить:\n1 dw = 10 ⭐",
            reply_markup=kb
        )
        return

    await process_order(c.bot, c.from_user, data)
    await state.clear()
    await c.message.edit_text(THANKS, reply_markup=main_menu(c.from_user.id))

# ================== ПОДДЕРЖКА (ТИКЕТЫ) ==================
@router.callback_query(F.data == "support")
async def support(c: CallbackQuery, state: FSMContext):
    await state.set_state(Support.text)
    await c.message.edit_text(
        "Здравствуйте, напишите ваше обращение, и оно будет передано администратору.",
        reply_markup=back_kb()
    )

@router.message(Support.text)
async def support_text(m: Message, state: FSMContext):
    data = await state.get_data()
    ticket_id = data.get("ticket_id")
    await state.clear()
    
    async with aiosqlite.connect(DB) as db:
        if not ticket_id:
            cur = await db.execute("INSERT INTO tickets(user_id,text) VALUES(?,?)", (m.from_user.id, m.text))
            await db.commit()
            ticket_id = cur.lastrowid
        else:
            await db.execute("INSERT INTO ticket_messages(ticket_id, sender_id, text) VALUES(?,?,?)", (ticket_id, m.from_user.id, m.text))
            await db.commit()

    await m.answer(
        "Спасибо за ваше обращение. Ожидайте ответа прямо в бота.",
        reply_markup=main_menu(m.from_user.id)
    )
    
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Ответить", callback_data=f"reply_ticket:{ticket_id}")]
    ])
    try:
        # Уведомление админу о новой заявке
        await m.bot.send_message(
            ADMIN_ID,
            f"🔔 **Новая заявка в поддержку!**\n\n"
            f"🎫 **Заявка #{ticket_id}**\nОт @{m.from_user.username} ({m.from_user.id}):\n\n{m.text}",
            reply_markup=kb,
            parse_mode="Markdown"
        )
    except Exception:
        pass

@router.callback_query(F.data.startswith("user_reply:"))
async def user_reply_start(c: CallbackQuery, state: FSMContext):
    ticket_id = int(c.data.split(":")[1])
    await state.update_data(ticket_id=ticket_id)
    await state.set_state(Support.text)
    await c.message.answer("Введите ваше сообщение для поддержки:")

# ================== ОТВЕТЫ АДМИНА ==================
@router.callback_query(F.data.startswith("reply_ticket:"))
async def admin_reply_start(c: CallbackQuery, state: FSMContext):
    if c.from_user.id != ADMIN_ID: return
    ticket_id = int(c.data.split(":")[1])
    await state.update_data(ticket_id=ticket_id)
    await state.set_state(AdminReply.waiting_text)
    await c.message.answer(f"Введите текст ответа для заявки #{ticket_id}:")

@router.message(AdminReply.waiting_text)
async def admin_reply_send(m: Message, state: FSMContext):
    if m.from_user.id != ADMIN_ID: return
    data = await state.get_data()
    ticket_id = data["ticket_id"]
    await state.clear()
    
    async with aiosqlite.connect(DB) as db:
        await db.execute("INSERT INTO ticket_messages(ticket_id, sender_id, text) VALUES(?,?,?)", (ticket_id, ADMIN_ID, m.text))
        await db.commit()
        async with db.execute("SELECT user_id FROM tickets WHERE id=?", (ticket_id,)) as cur:
            row = await cur.fetchone()
            
    if row:
        user_id = row[0]
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Ответить в поддержку", callback_data=f"user_reply:{ticket_id}")]
        ])
        try:
            await m.bot.send_message(
                user_id,
                f"💬 **Ответ от поддержки** (Заявка #{ticket_id}):\n\n{m.text}",
                reply_markup=kb,
                parse_mode="Markdown"
            )
            await m.answer("✅ Ответ отправлен пользователю.")
        except Exception as e:
            await m.answer(f"❌ Ошибка при отправке: {e}")
    else:
        await m.answer("❌ Пользователь не найден.")

# ================== АДМИН-ПАНЕЛЬ ==================
@router.message(Command("admin"))
async def admin_cmd(m: Message):
    if m.from_user.id != ADMIN_ID:
        return
    await m.answer("🛠 Админ-панель", reply_markup=admin_kb())

@router.callback_query(F.data == "admin_panel")
async def admin_panel_btn(c: CallbackQuery):
    if c.from_user.id != ADMIN_ID: return
    await c.message.edit_text("🛠 Админ-панель", reply_markup=admin_kb())

@router.callback_query(F.data == "admin_give")
async def admin_give(c: CallbackQuery, state: FSMContext):
    if c.from_user.id != ADMIN_ID: return
    await state.set_state(Admin.give_id)
    await c.message.edit_text("Введите ID пользователя:", reply_markup=back_kb())

@router.message(Admin.give_id)
async def admin_give_id(m: Message, state: FSMContext):
    if m.from_user.id != ADMIN_ID: return
    try:
        uid = int(m.text.strip())
    except ValueError:
        await m.answer("Некорректный ID.")
        return
    await state.update_data(give_id=uid)
    await state.set_state(Admin.give_amount)
    await m.answer("Введите сумму в dw:")

@router.message(Admin.give_amount)
async def admin_give_amount(m: Message, state: FSMContext):
    if m.from_user.id != ADMIN_ID: return
    try:
        amount = int(m.text.strip())
    except ValueError:
        await m.answer("Некорректная сумма.")
        return
    data = await state.get_data()
    uid = data["give_id"]
    await ensure_user(uid, "")
    await add_balance(uid, amount)
    await state.clear()
    await m.answer(
        f"✅ Выдано {amount} dw пользователю {uid}",
        reply_markup=admin_kb()
    )
    try:
        await m.bot.send_message(uid, f"✅Вам было начислено {amount} dw.")
    except Exception:
        pass

@router.callback_query(F.data == "admin_promo")
async def admin_promo(c: CallbackQuery, state: FSMContext):
    if c.from_user.id != ADMIN_ID: return
    await state.set_state(Admin.promo_code)
    await c.message.edit_text("Введите код промокода:", reply_markup=back_kb())

@router.message(Admin.promo_code)
async def admin_promo_code(m: Message, state: FSMContext):
    if m.from_user.id != ADMIN_ID: return
    await state.update_data(promo_code=m.text.strip())
    await state.set_state(Admin.promo_amount)
    await m.answer("Введите сумму в dw:")

@router.message(Admin.promo_amount)
async def admin_promo_amount(m: Message, state: FSMContext):
    if m.from_user.id != ADMIN_ID: return
    try:
        amount = int(m.text.strip())
    except ValueError:
        await m.answer("Некорректная сумма.")
        return
    await state.update_data(promo_amount=amount)
    await state.set_state(Admin.promo_uses)
    await m.answer("Введите количество использований:")

@router.message(Admin.promo_uses)
async def admin_promo_uses(m: Message, state: FSMContext):
    if m.from_user.id != ADMIN_ID: return
    try:
        uses = int(m.text.strip())
    except ValueError:
        await m.answer("Некорректное число.")
        return
    data = await state.get_data()
    async with aiosqlite.connect(DB) as db:
        await db.execute(
            "INSERT OR REPLACE INTO promos(code,amount,uses_left) VALUES(?,?,?)",
            (data["promo_code"], data["promo_amount"], uses)
        )
        await db.commit()
    await state.clear()
    await m.answer(
        f"✅ Промокод создан: {data['promo_code']} | {data['promo_amount']} dw | {uses} исп.",
        reply_markup=admin_kb()
    )

@router.callback_query(F.data == "admin_users")
async def admin_users(c: CallbackQuery):
    if c.from_user.id != ADMIN_ID: return
    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users ORDER BY balance DESC LIMIT 50") as cur:
            rows = await cur.fetchall()
    if not rows:
        await c.message.edit_text("Пользователей нет.", reply_markup=admin_kb())
        return
    text = "👥 Пользователи (топ-50 по балансу):\n\n"
    for r in rows:
        text += f"@{r['username'] or '—'} | ID: {r['user_id']} | {r['balance']} dw | sn0s: {r['orders']}\n"
    if len(text) > 4000:
        text = text[:4000] + "\n…"
    await c.message.edit_text(text, reply_markup=admin_kb())

@router.callback_query(F.data == "admin_broadcast")
async def admin_broadcast(c: CallbackQuery, state: FSMContext):
    if c.from_user.id != ADMIN_ID: return
    await state.set_state(Admin.broadcast)
    await c.message.edit_text(
        "📢 Введите текст рассылки (отправится всем пользователям):",
        reply_markup=back_kb()
    )

@router.message(Admin.broadcast)
async def admin_broadcast_send(m: Message, state: FSMContext):
    if m.from_user.id != ADMIN_ID: return
    await state.clear()
    async with aiosqlite.connect(DB) as db:
        async with db.execute("SELECT user_id FROM users") as cur:
            uids = [r[0] for r in await cur.fetchall()]
    ok, fail = 0, 0
    for uid in uids:
        try:
            await m.bot.send_message(uid, m.text)
            ok += 1
        except Exception:
            fail += 1
    await m.answer(
        f"✅ Рассылка завершена\nУспешно: {ok}\nОшибок: {fail}",
        reply_markup=admin_kb()
    )

@router.callback_query(F.data == "admin_tickets")
async def admin_tickets(c: CallbackQuery):
    if c.from_user.id != ADMIN_ID: return
    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM tickets ORDER BY id DESC LIMIT 10") as cur:
            rows = await cur.fetchall()
    if not rows:
        await c.message.edit_text("Заявок нет.", reply_markup=admin_kb())
        return
    
    await c.message.edit_text("🎫 **Последние 10 заявок:**", reply_markup=admin_kb())
    for r in rows:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Ответить", callback_data=f"reply_ticket:{r['id']}")]
        ])
        async with aiosqlite.connect(DB) as db2:
            async with db2.execute("SELECT sender_id, text FROM ticket_messages WHERE ticket_id=? ORDER BY id ASC", (r['id'],)) as cur2:
                msgs = await cur2.fetchall()
        
        history = f"#{r['id']} | Пользователь: {r['user_id']}\n"
        history += f"Исходное: {r['text']}\n"
        if msgs:
            history += "--- Диалог ---\n"
            for s_id, txt in msgs:
                role = "Админ" if s_id == ADMIN_ID else "Юзер"
                history += f"[{role}]: {txt}\n"
                
        await c.message.answer(history, reply_markup=kb)

# ================== ЗАПУСК ==================
async def main():
    await init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    print("Бот запущен и работает!")
    await dp.start_polling(bot)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
