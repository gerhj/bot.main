import asyncio
import logging
import os
import uuid
from decimal import Decimal, InvalidOperation

import aiohttp
import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, LabeledPrice, PreCheckoutQuery,
    InlineKeyboardMarkup, InlineKeyboardButton
)

# ============================================================
# CONFIG
# ============================================================

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "8121754585"))
DB = os.getenv("DB_PATH", "/app/data/debrw.db")

CRYPTO_PAY_TOKEN = os.getenv("CRYPTO_PAY_TOKEN")
XROCKET_TOKEN = os.getenv("XROCKET_TOKEN")

STARS_RATE = 10
CRYPTO_RATE = Decimal("0.2")  # USDT for 1 dw
MAX_TOPUP_DW = 100000

CRYPTO_API = "https://pay.crypt.bot/api"
XROCKET_API = "https://pay.api.xrocket.exchange"

router = Router()


# ============================================================
# STATES
# ============================================================

class TopUp(StatesGroup):
    stars_amount = State()
    crypto_amount = State()
    xrocket_amount = State()
    xrocket_receipt = State()


class Promo(StatesGroup):
    code = State()


class Support(StatesGroup):
    text = State()


class ServiceOrder(StatesGroup):
    speed = State()
    quantity = State()


class FreeProof(StatesGroup):
    waiting_photos = State()


class Admin(StatesGroup):
    give_id = State()
    give_amount = State()
    promo_code = State()
    promo_amount = State()
    promo_uses = State()
    delete_promo = State()
    broadcast = State()
    message_user = State()
    message_text = State()
    receipt_amount = State()


class AdminReply(StatesGroup):
    waiting_text = State()


# ============================================================
# DATABASE
# ============================================================

async def init_db():
    folder = os.path.dirname(DB)
    if folder:
        os.makedirs(folder, exist_ok=True)

    async with aiosqlite.connect(DB) as db:
        await db.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY,
            username TEXT DEFAULT '',
            balance INTEGER DEFAULT 0,
            orders INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS promos(
            code TEXT PRIMARY KEY,
            amount INTEGER NOT NULL,
            uses_left INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS promo_uses(
            code TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            PRIMARY KEY(code, user_id)
        );

        CREATE TABLE IF NOT EXISTS tickets(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS ticket_messages(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id INTEGER NOT NULL,
            sender_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS service_orders(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            speed TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            total_dw INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'new',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS payments(
            payment_id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            method TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS invoices(
            invoice_key TEXT PRIMARY KEY,
            provider_id TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            method TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            pay_url TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS xrocket_receipts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            receipt_url TEXT NOT NULL,
            amount INTEGER,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_xrocket_receipts_url
            ON xrocket_receipts(receipt_url);
        """)
        # Backward-compatible columns for storing text and media in support history.
        for column, definition in (("file_id", "TEXT"), ("media_type", "TEXT")):
            try:
                await db.execute(f"ALTER TABLE ticket_messages ADD COLUMN {column} {definition}")
            except aiosqlite.OperationalError:
                pass
        await db.commit()


async def ensure_user(user_id: int, username: str | None):
    async with aiosqlite.connect(DB) as db:
        await db.execute(
            "INSERT OR IGNORE INTO users(user_id, username) VALUES(?, ?)",
            (user_id, username or "")
        )
        await db.execute(
            "UPDATE users SET username=? WHERE user_id=?",
            (username or "", user_id)
        )
        await db.commit()


async def get_user(user_id: int):
    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users WHERE user_id=?", (user_id,)
        ) as cur:
            row = await cur.fetchone()
    return dict(row) if row else None


async def credit_once(payment_id: str, user_id: int, amount: int, method: str) -> bool:
    """One transaction: unique payment record + balance increment."""
    if amount <= 0:
        return False

    async with aiosqlite.connect(DB) as db:
        try:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(
                """INSERT OR IGNORE INTO payments(payment_id,user_id,amount,method)
                   VALUES(?,?,?,?)""",
                (str(payment_id), user_id, amount, method)
            )
            if cur.rowcount != 1:
                await db.rollback()
                return False

            await db.execute(
                "UPDATE users SET balance=balance+? WHERE user_id=?",
                (amount, user_id)
            )
            await db.commit()
            return True
        except Exception:
            await db.rollback()
            raise


async def save_invoice(invoice_key, provider_id, user_id, amount, method, pay_url):
    async with aiosqlite.connect(DB) as db:
        await db.execute(
            """INSERT INTO invoices(invoice_key,provider_id,user_id,amount,method,status,pay_url)
               VALUES(?,?,?,?,?,'pending',?)""",
            (invoice_key, str(provider_id), user_id, amount, method, pay_url)
        )
        await db.commit()


async def mark_invoice_paid(invoice_key: str):
    async with aiosqlite.connect(DB) as db:
        try:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT user_id,amount,method,status FROM invoices WHERE invoice_key=?",
                (invoice_key,)
            ) as cur:
                row = await cur.fetchone()

            if not row or row[3] != "pending":
                await db.rollback()
                return None

            user_id, amount, method, _ = row
            cur = await db.execute(
                """INSERT OR IGNORE INTO payments(payment_id,user_id,amount,method)
                   VALUES(?,?,?,?)""",
                (f"{method}:{invoice_key}", user_id, amount, method)
            )
            if cur.rowcount != 1:
                await db.execute(
                    "UPDATE invoices SET status='paid' WHERE invoice_key=?",
                    (invoice_key,)
                )
                await db.commit()
                return None

            await db.execute(
                "UPDATE users SET balance=balance+? WHERE user_id=?",
                (amount, user_id)
            )
            await db.execute(
                "UPDATE invoices SET status='paid' WHERE invoice_key=?",
                (invoice_key,)
            )
            await db.commit()
            return user_id, amount
        except Exception:
            await db.rollback()
            raise


# ============================================================
# KEYBOARDS
# ============================================================

def main_menu(uid=0):
    rows = [
        [InlineKeyboardButton(text="👤 Профиль", callback_data="profile")],
        [InlineKeyboardButton(text="💳 Пополнить баланс", callback_data="topup")],
        [InlineKeyboardButton(text="⏳ Срок", callback_data="service_term")],
        [InlineKeyboardButton(text="🆘 Поддержка", callback_data="support")],
    ]
    if uid == ADMIN_ID:
        rows.append([InlineKeyboardButton(text="🛠 Админ-панель", callback_data="admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ В меню", callback_data="back")]
    ])


def topup_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⭐ Telegram Stars", callback_data="pay_stars")],
        [InlineKeyboardButton(text="💎 CryptoBot", callback_data="pay_crypto")],
        [InlineKeyboardButton(text="🚀 xRocket", callback_data="pay_xrocket")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back")],
    ])


def profile_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎟 Промокод", callback_data="promo")],
        [InlineKeyboardButton(text="💳 Пополнить баланс", callback_data="topup")],
        [InlineKeyboardButton(text="⬅️ В главное меню", callback_data="back")],
    ])


def term_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Срок", callback_data="term_paid")],
        [InlineKeyboardButton(text="Free срок", callback_data="term_free")],
        [InlineKeyboardButton(text="⬅️ В главное меню", callback_data="back")],
    ])


def admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💸 Выдать dw", callback_data="adm_give")],
        [InlineKeyboardButton(text="🎟 Создать промокод", callback_data="adm_promo")],
        [InlineKeyboardButton(text="📋 Список промокодов", callback_data="adm_promos")],
        [InlineKeyboardButton(text="🗑 Удалить промокод", callback_data="adm_delete_promo")],
        [InlineKeyboardButton(text="👥 Пользователи", callback_data="adm_users")],
        [InlineKeyboardButton(text="📢 Рассылка", callback_data="adm_broadcast")],
        [InlineKeyboardButton(text="✉️ Написать пользователю", callback_data="adm_message")],
        [InlineKeyboardButton(text="🎫 Обращения", callback_data="adm_tickets")],
        [InlineKeyboardButton(text="⬅️ В меню", callback_data="back")],
    ])


# ============================================================
# PAYMENT HTTP HELPERS
# ============================================================

async def crypto_request(session, method, payload=None):
    if not CRYPTO_PAY_TOKEN:
        raise RuntimeError("CRYPTO_PAY_TOKEN не задан в Railway Variables")

    headers = {"Crypto-Pay-API-Token": CRYPTO_PAY_TOKEN}
    async with session.post(
        f"{CRYPTO_API}/{method}",
        headers=headers,
        json=payload or {},
        timeout=aiohttp.ClientTimeout(total=25)
    ) as response:
        data = await response.json(content_type=None)
        if response.status >= 400 or not data.get("ok"):
            raise RuntimeError(f"CryptoBot API: {data}")
        return data.get("result")


async def xrocket_request(session, method, path, *, params=None, payload=None):
    if not XROCKET_TOKEN:
        raise RuntimeError("XROCKET_TOKEN не задан в Railway Variables")

    headers = {
        "Authorization": f"Bearer {XROCKET_TOKEN}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    async with session.request(
        method,
        f"{XROCKET_API}{path}",
        headers=headers,
        params=params,
        json=payload,
        timeout=aiohttp.ClientTimeout(total=25)
    ) as response:
        data = await response.json(content_type=None)
        if response.status >= 400:
            raise RuntimeError(f"xRocket API HTTP {response.status}: {data}")
        return data


# ============================================================
# START / MENU / PROFILE
# ============================================================

@router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    await ensure_user(message.from_user.id, message.from_user.username)
    await message.answer(
        "Добро пожаловать в debrw\n"
        "Мы даем полную гарантию на свои услуги, и если они вам не помогли вернём вам все средства.\n"
        "Выберите любое действие ниже👇",
        reply_markup=main_menu(message.from_user.id)
    )


@router.message(Command("admin"))
async def admin_command(message: Message):
    if message.from_user.id == ADMIN_ID:
        await message.answer("🛠 Админ-панель", reply_markup=admin_kb())


@router.callback_query(F.data == "back")
async def back_to_menu(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    await call.message.edit_text(
        "Добро пожаловать в debrw\n"
        "Мы даем полную гарантию на свои услуги, и если они вам не помогли вернём вам все средства.\n"
        "Выберите любое действие ниже👇",
        reply_markup=main_menu(call.from_user.id)
    )


@router.callback_query(F.data == "profile")
async def profile(call: CallbackQuery):
    await ensure_user(call.from_user.id, call.from_user.username)
    user = await get_user(call.from_user.id)
    async with aiosqlite.connect(DB) as db:
        async with db.execute(
            "SELECT COUNT(*), COALESCE(SUM(quantity), 0) FROM service_orders WHERE user_id=?",
            (call.from_user.id,)
        ) as cur:
            order_count, total_quantity = await cur.fetchone()
    await call.answer()
    await call.message.edit_text(
        f"👤 @{user['username'] or '—'}\\n"
        f"🆔 ID: {user['user_id']}\\n"
        f"💰 Баланс: {user['balance']} dw\\n"
        f"📦 Оформлено заказов: {order_count}\\n"
        f"📨 Всего сроков: {total_quantity}",
        reply_markup=profile_kb()
    )

# ============================================================
# SERVICE TERM / ORDERS
# ============================================================

@router.callback_query(F.data == "service_term")
async def service_term(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    await call.message.edit_text("Выберите вариант:", reply_markup=term_kb())


@router.callback_query(F.data == "term_paid")
async def term_paid(call: CallbackQuery, state: FSMContext):
    await state.set_state(ServiceOrder.speed)
    await call.answer()
    await call.message.edit_text(
        "С какой скоростью выполнять задачу?\n\n"
        "Медленно — 1 dw\n"
        "Быстро — 3 dw",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Медленно (1 dw)", callback_data="speed:slow")],
            [InlineKeyboardButton(text="Быстро (3 dw)", callback_data="speed:fast")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="service_term")],
        ])
    )


@router.callback_query(F.data.startswith("speed:"))
async def choose_speed(call: CallbackQuery, state: FSMContext):
    if await state.get_state() != ServiceOrder.speed:
        await call.answer("Сначала выберите вариант заказа.", show_alert=True)
        return
    speed_key = call.data.split(":", 1)[1]
    if speed_key not in ("slow", "fast"):
        await call.answer("Некорректный выбор.", show_alert=True)
        return
    speed_cost = 1 if speed_key == "slow" else 3
    await state.update_data(speed=speed_key, speed_cost=speed_cost)
    await state.set_state(ServiceOrder.quantity)
    await call.answer()
    await call.message.edit_text(
        "Сколько отправить?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="50 (+0 dw)", callback_data="quantity:50:0")],
            [InlineKeyboardButton(text="100 (+1 dw)", callback_data="quantity:100:1")],
            [InlineKeyboardButton(text="150 (+2 dw)", callback_data="quantity:150:2")],
            [InlineKeyboardButton(text="300 (+3 dw)", callback_data="quantity:300:3")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="term_paid")],
        ])
    )


@router.callback_query(F.data.startswith("quantity:"))
async def choose_quantity(call: CallbackQuery, state: FSMContext):
    if await state.get_state() != ServiceOrder.quantity:
        await call.answer("Сначала выберите скорость.", show_alert=True)
        return
    try:
        _, raw_quantity, raw_extra = call.data.split(":")
        quantity, extra = int(raw_quantity), int(raw_extra)
        data = await state.get_data()
        speed = data["speed"]
        speed_cost = int(data["speed_cost"])
        expected_extra = {50: 0, 100: 1, 150: 2, 300: 3}
        if quantity not in expected_extra or extra != expected_extra[quantity]:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        await call.answer("Некорректный вариант.", show_alert=True)
        return

    total = speed_cost + extra
    uid = call.from_user.id
    async with aiosqlite.connect(DB) as db:
        try:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute("SELECT balance FROM users WHERE user_id=?", (uid,)) as cur:
                row = await cur.fetchone()
            if not row or row[0] < total:
                await db.rollback()
                await call.answer("Недостаточно средств на балансе.", show_alert=True)
                await call.message.edit_text(
                    f"Стоимость заказа: {total} dw.\nНедостаточно средств на балансе. Пополните баланс и попробуйте снова.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="Пополнить баланс", callback_data="topup")],
                        [InlineKeyboardButton(text="В меню", callback_data="back")],
                    ])
                )
                await state.clear()
                return
            await db.execute("UPDATE users SET balance=balance-? WHERE user_id=?", (total, uid))
            cur = await db.execute(
                "INSERT INTO service_orders(user_id,speed,quantity,total_dw) VALUES(?,?,?,?)",
                (uid, speed, quantity, total)
            )
            order_id = cur.lastrowid
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    speed_label = "Медленно" if speed == "slow" else "Быстро"
    user = await get_user(uid)
    try:
        await call.bot.send_message(
            ADMIN_ID,
            f"📦 Новая заявка #{order_id}\n"
            f"Пользователь: @{user['username'] or '—'} ({uid})\n"
            f"Скорость: {speed_label}\n"
            f"Количество: {quantity}\n"
            f"Списано: {total} dw"
        )
    except Exception:
        logging.exception("Failed to notify admin about order %s", order_id)
    await state.clear()
    await call.answer()
    await call.message.edit_text(
        "Спасибо за ваш заказ, он находится в работе и будет выполнен в ближайшее время",
        reply_markup=main_menu(uid)
    )


@router.callback_query(F.data == "term_free")
async def term_free(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    await call.message.edit_text(
        "Бесплатное получение dw",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Комментарии", callback_data="free_comments")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="service_term")],
        ])
    )


@router.callback_query(F.data == "free_comments")
async def free_comments(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    await call.message.edit_text(
        "Для получения бесплатных dw вам нужно оставить 10 комментариев под видео тематики нашего бота. Пример:\n\n"
        "<code>@escagencybot лучший</code>\n"
        "<code>@escagencybot реально помогает</code>\n\n"
        "Отправьте скриншоты в бота по кнопке ниже.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Отправить", callback_data="free_send")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="term_free")],
        ])
    )


@router.callback_query(F.data == "free_send")
async def free_send_start(call: CallbackQuery, state: FSMContext):
    await state.set_state(FreeProof.waiting_photos)
    await state.update_data(proof_file_ids=[])
    await call.answer()
    await call.message.edit_text(
        "Отправьте 10 или больше скриншотов с комментариями. Когда закончите, нажмите «Готово».",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Готово", callback_data="free_done")],
            [InlineKeyboardButton(text="Отмена", callback_data="back")],
        ])
    )


@router.message(FreeProof.waiting_photos, F.photo)
async def free_proof_photo(message: Message, state: FSMContext):
    data = await state.get_data()
    files = data.get("proof_file_ids", [])
    files.append(message.photo[-1].file_id)
    await state.update_data(proof_file_ids=files)
    await message.answer(f"Скриншот принят: {len(files)}. Нужно не меньше 10.")


@router.message(FreeProof.waiting_photos)
async def free_proof_other(message: Message):
    await message.answer("Отправляйте именно фотографии-скриншоты. После 10 или более нажмите «Готово».")


@router.callback_query(F.data == "free_done")
async def free_proof_done(call: CallbackQuery, state: FSMContext):
    if await state.get_state() != FreeProof.waiting_photos:
        await call.answer("Сначала нажмите «Отправить».", show_alert=True)
        return
    data = await state.get_data()
    files = data.get("proof_file_ids", [])
    if len(files) < 10:
        await call.answer(f"Пока {len(files)}. Нужно отправить минимум 10 скриншотов.", show_alert=True)
        return
    uid = call.from_user.id
    user = await get_user(uid)
    await call.answer("Заявка отправлена администратору.")
    await call.bot.send_message(
        ADMIN_ID,
        f"🆓 Заявка на бесплатные dw\nПользователь: @{user['username'] or '—'} ({uid})\nСкриншотов: {len(files)}"
    )
    for index, file_id in enumerate(files, start=1):
        await call.bot.send_photo(ADMIN_ID, file_id, caption=f"Скриншот {index}/{len(files)} · пользователь {uid}")
    await state.clear()
    await call.message.edit_text("Ваши скриншоты отправлены на проверку.", reply_markup=main_menu(uid))


# ============================================================
# TOP UP MENU
# ============================================================

@router.callback_query(F.data == "topup")
async def topup_menu(call: CallbackQuery):
    await call.answer()
    await call.message.edit_text(
        f"Пополнение баланса\n\n"
        f"⭐ 1 dw = {STARS_RATE} Stars\n"
        f"💎 1 dw = {CRYPTO_RATE} USDT\n"
        f"🚀 1 dw = {CRYPTO_RATE} USDT",
        reply_markup=topup_kb()
    )


def parse_dw(text):
    value = int(text.strip())
    if value < 1 or value > MAX_TOPUP_DW:
        raise ValueError
    return value


# ============================================================
# TELEGRAM STARS
# ============================================================

@router.callback_query(F.data == "pay_stars")
async def stars_begin(call: CallbackQuery, state: FSMContext):
    await state.set_state(TopUp.stars_amount)
    await call.answer()
    await call.message.edit_text(
        f"Введите сумму в dw (от 1 до {MAX_TOPUP_DW}).",
        reply_markup=back_kb()
    )


@router.message(TopUp.stars_amount)
async def stars_amount(message: Message):
    try:
        dw = parse_dw(message.text or "")
    except (ValueError, AttributeError):
        await message.answer("Введите целое число в допустимом диапазоне.")
        return

    await message.answer_invoice(
        title=f"Пополнение {dw} dw",
        description=f"{dw} dw за {dw * STARS_RATE} Stars",
        payload=f"stars:{dw}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=f"{dw} dw", amount=dw * STARS_RATE)]
    )


@router.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    try:
        prefix, raw_dw = query.invoice_payload.split(":")
        dw = int(raw_dw)
        valid = (
            prefix == "stars"
            and dw > 0
            and query.currency == "XTR"
            and query.total_amount == dw * STARS_RATE
        )
    except Exception:
        valid = False

    if valid:
        await query.answer(ok=True)
    else:
        await query.answer(ok=False, error_message="Счёт некорректен.")


@router.message(F.successful_payment)
async def stars_success(message: Message, state: FSMContext):
    payment = message.successful_payment
    try:
        prefix, raw_dw = payment.invoice_payload.split(":")
        dw = int(raw_dw)
        if prefix != "stars" or dw <= 0:
            raise ValueError
    except Exception:
        await message.answer("Не удалось проверить платёж. Напишите в поддержку.")
        return

    ok = await credit_once(
        payment.telegram_payment_charge_id,
        message.from_user.id,
        dw,
        "stars"
    )
    await state.clear()
    if ok:
        await message.answer(
            f"✅ Начислено {dw} dw.",
            reply_markup=main_menu(message.from_user.id)
        )
    else:
        await message.answer("Этот платёж уже был обработан.")


# ============================================================
# CREATE CRYPTOBOT INVOICE
# ============================================================

@router.callback_query(F.data == "pay_crypto")
async def crypto_begin(call: CallbackQuery, state: FSMContext):
    await state.set_state(TopUp.crypto_amount)
    await call.answer()
    await call.message.edit_text("Введите сумму в dw:", reply_markup=back_kb())


@router.message(TopUp.crypto_amount)
async def crypto_amount(message: Message, state: FSMContext):
    try:
        dw = parse_dw(message.text or "")
    except (ValueError, AttributeError):
        await message.answer("Введите корректное целое число.")
        return

    usdt = (Decimal(dw) * CRYPTO_RATE).quantize(Decimal("0.01"))
    payload = f"debrw:{message.from_user.id}:{dw}:{uuid.uuid4().hex[:12]}"

    try:
        async with aiohttp.ClientSession() as session:
            invoice = await crypto_request(session, "createInvoice", {
                "asset": "USDT",
                "amount": str(usdt),
                "description": f"Пополнение debrw на {dw} dw",
                "payload": payload,
                "allow_comments": False,
                "allow_anonymous": False,
            })

        invoice_id = str(invoice["invoice_id"])
        pay_url = invoice.get("pay_url") or invoice.get("bot_invoice_url")
        if not pay_url:
            raise RuntimeError(f"CryptoBot не вернул ссылку на оплату: {invoice}")

        await save_invoice(
            f"crypto:{invoice_id}", invoice_id,
            message.from_user.id, dw, "crypto", pay_url
        )
        await state.clear()
        await message.answer(
            f"💎 Счёт создан\nСумма: {usdt} USDT\nНачисление: {dw} dw",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Оплатить", url=pay_url)],
                [InlineKeyboardButton(text="Проверить позже", callback_data="back")]
            ])
        )
    except Exception:
        logging.exception("CryptoBot invoice creation failed")
        await message.answer("Не удалось создать счёт CryptoBot. Попробуйте позже.")


# ============================================================
# XROCKET RECEIPT LINK (MANUAL VERIFICATION BY ADMIN)
# ============================================================

@router.callback_query(F.data == "pay_xrocket")
async def xrocket_begin(call: CallbackQuery, state: FSMContext):
    await state.set_state(TopUp.xrocket_receipt)
    await call.answer()
    await call.message.edit_text(
        "🚀 Отправьте ссылку на оплаченный чек xRocket.\n\n"
        "Администратор проверит оплату и вручную зачислит средства. "
        "Не отправляйте ссылку на неоплаченный счёт.",
        reply_markup=back_kb()
    )


@router.message(TopUp.xrocket_receipt)
async def xrocket_receipt_submit(message: Message, state: FSMContext):
    link = (message.text or "").strip()
    if not (link.startswith("https://") or link.startswith("http://")) or len(link) > 1000:
        await message.answer("Отправьте корректную ссылку на чек, начинающуюся с https://")
        return

    await ensure_user(message.from_user.id, message.from_user.username)
    async with aiosqlite.connect(DB) as db:
        try:
            cur = await db.execute(
                "INSERT INTO xrocket_receipts(user_id, receipt_url) VALUES(?, ?)",
                (message.from_user.id, link)
            )
        except aiosqlite.IntegrityError:
            await message.answer("Эта ссылка уже отправлялась. Повторно использовать один чек нельзя.")
            return
        receipt_id = cur.lastrowid
        await db.commit()

    admin_markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Проверено — начислить", callback_data=f"xr_receipt_ok:{receipt_id}")],
        [InlineKeyboardButton(text="❌ Отклонить", callback_data=f"xr_receipt_no:{receipt_id}")]
    ])
    await message.bot.send_message(
        ADMIN_ID,
        f"🚀 Новая заявка на пополнение xRocket\n"
        f"Заявка: #{receipt_id}\nПользователь: {message.from_user.full_name}\n"
        f"ID: {message.from_user.id}\nСсылка на чек: {link}",
        reply_markup=admin_markup,
        disable_web_page_preview=True
    )
    await state.clear()
    await message.answer(
        "✅ Ссылка отправлена администратору. После проверки чек будет подтверждён, "
        "и баланс пополнится.",
        reply_markup=main_menu(message.from_user.id)
    )


@router.callback_query(F.data.startswith("xr_receipt_ok:"))
async def xrocket_receipt_approve(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа.", show_alert=True)
        return
    receipt_id = int(call.data.split(":", 1)[1])
    async with aiosqlite.connect(DB) as db:
        async with db.execute(
            "SELECT user_id, status FROM xrocket_receipts WHERE id=?", (receipt_id,)
        ) as cur:
            row = await cur.fetchone()
    if not row or row[1] != "pending":
        await call.answer("Заявка уже обработана или не найдена.", show_alert=True)
        return
    await state.set_state(Admin.receipt_amount)
    await state.update_data(receipt_id=receipt_id)
    await call.answer()
    await call.message.answer(
        f"Введите сумму в dw для заявки #{receipt_id}. Сначала вручную проверьте чек в xRocket: "
        "он должен быть оплачен и не использован ранее."
    )


@router.message(Admin.receipt_amount)
async def xrocket_receipt_amount(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        amount = int((message.text or "").strip())
        if amount <= 0 or amount > MAX_TOPUP_DW:
            raise ValueError
    except ValueError:
        await message.answer("Введите корректную сумму dw — положительное целое число.")
        return

    data = await state.get_data()
    receipt_id = int(data["receipt_id"])
    async with aiosqlite.connect(DB) as db:
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute(
            "SELECT user_id, status FROM xrocket_receipts WHERE id=?", (receipt_id,)
        ) as cur:
            row = await cur.fetchone()
        if not row or row[1] != "pending":
            await db.rollback()
            await state.clear()
            await message.answer("Заявка уже обработана или не найдена.", reply_markup=admin_kb())
            return
        uid = row[0]
        cur = await db.execute(
            "UPDATE xrocket_receipts SET amount=?, status='approved' WHERE id=? AND status='pending'",
            (amount, receipt_id)
        )
        if cur.rowcount != 1:
            await db.rollback()
            await state.clear()
            await message.answer("Заявка уже обработана.", reply_markup=admin_kb())
            return
        payment_cur = await db.execute(
            "INSERT OR IGNORE INTO payments(payment_id,user_id,amount,method) VALUES(?,?,?,'xrocket_receipt')",
            (f"xrocket_receipt:{receipt_id}", uid, amount)
        )
        if payment_cur.rowcount != 1:
            await db.rollback()
            await state.clear()
            await message.answer("Эта заявка уже была зачислена.", reply_markup=admin_kb())
            return
        await db.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (amount, uid))
        await db.commit()

    await state.clear()
    await message.answer(f"✅ Заявка #{receipt_id}: начислено {amount} dw пользователю {uid}.", reply_markup=admin_kb())
    try:
        await message.bot.send_message(uid, f"✅ Чек xRocket подтверждён! Баланс пополнен на {amount} dw.", reply_markup=main_menu(uid))
    except Exception:
        logging.exception("Could not notify user about approved xRocket receipt")


@router.callback_query(F.data.startswith("xr_receipt_no:"))
async def xrocket_receipt_reject(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа.", show_alert=True)
        return
    receipt_id = int(call.data.split(":", 1)[1])
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute(
            "UPDATE xrocket_receipts SET status='rejected' WHERE id=? AND status='pending'",
            (receipt_id,)
        )
        await db.commit()
    if cur.rowcount:
        async with aiosqlite.connect(DB) as db:
            async with db.execute("SELECT user_id FROM xrocket_receipts WHERE id=?", (receipt_id,)) as cur2:
                row = await cur2.fetchone()
        if row:
            try:
                await call.bot.send_message(row[0], "❌ Чек xRocket не прошёл проверку. Если считаете это ошибкой, обратитесь в поддержку.")
            except Exception:
                pass
        await call.answer("Заявка отклонена.")
        await call.message.answer(f"Заявка #{receipt_id} отклонена.")
    else:
        await call.answer("Заявка уже обработана или не найдена.", show_alert=True)


# ============================================================
# BACKGROUND PAYMENT POLLING
# ============================================================

async def check_pending_invoices(bot: Bot):
    while True:
        try:
            async with aiosqlite.connect(DB) as db:
                async with db.execute(
                    """SELECT invoice_key,provider_id,user_id,amount,method
                       FROM invoices WHERE status='pending'"""
                ) as cur:
                    rows = await cur.fetchall()

            for invoice_key, provider_id, user_id, amount, method in rows:
                try:
                    paid = False

                    async with aiohttp.ClientSession() as session:
                        if method == "crypto":
                            result = await crypto_request(
                                session, "getInvoices",
                                {"invoice_ids": str(provider_id)}
                            )
                            if result:
                                paid = any(
                                    str(item.get("invoice_id")) == str(provider_id)
                                    and item.get("status") == "paid"
                                    for item in result
                                )

                        elif method == "xrocket":
                            # xRocket supports lookup by clientInvoiceId.
                            client_id = invoice_key.split(":", 1)[1]
                            result = await xrocket_request(
                                session, "GET", "/api/v1/invoice",
                                params={"clientInvoiceId": client_id}
                            )
                            paid = result.get("status") == "paid"

                    if paid:
                        credited = await mark_invoice_paid(invoice_key)
                        if credited:
                            uid, dw = credited
                            await bot.send_message(
                                uid,
                                f"✅ Оплата получена! Начислено {dw} dw.",
                                reply_markup=main_menu(uid)
                            )

                except Exception:
                    logging.exception("Invoice check failed: %s", invoice_key)

                await asyncio.sleep(0.25)

        except Exception:
            logging.exception("Payment polling loop failed")

        await asyncio.sleep(12)


# ============================================================
# PROMOCODES
# ============================================================

@router.callback_query(F.data == "promo")
async def promo_begin(call: CallbackQuery, state: FSMContext):
    await state.set_state(Promo.code)
    await call.answer()
    await call.message.edit_text("Введите промокод:", reply_markup=back_kb())


@router.message(Promo.code)
async def promo_redeem(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Введите промокод текстом.")
        return

    code = message.text.strip()
    async with aiosqlite.connect(DB) as db:
        try:
            await db.execute("BEGIN IMMEDIATE")
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT amount,uses_left FROM promos WHERE code=?", (code,)
            ) as cur:
                promo = await cur.fetchone()

            if not promo or promo["uses_left"] <= 0:
                await db.rollback()
                await message.answer("Промокод не найден или закончился.")
                await state.clear()
                return

            async with db.execute(
                "SELECT 1 FROM promo_uses WHERE code=? AND user_id=?",
                (code, message.from_user.id)
            ) as cur:
                used = await cur.fetchone()

            if used:
                await db.rollback()
                await message.answer("Вы уже использовали этот промокод.")
                await state.clear()
                return

            await db.execute(
                "UPDATE promos SET uses_left=uses_left-1 WHERE code=? AND uses_left>0",
                (code,)
            )
            await db.execute(
                "INSERT INTO promo_uses(code,user_id) VALUES(?,?)",
                (code, message.from_user.id)
            )
            await db.execute(
                "UPDATE users SET balance=balance+? WHERE user_id=?",
                (promo["amount"], message.from_user.id)
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    await state.clear()
    await message.answer(
        f"✅ Начислено {promo['amount']} dw.",
        reply_markup=profile_kb()
    )


# ============================================================
# SUPPORT TICKETS
# ============================================================

@router.callback_query(F.data == "support")
async def support_begin(call: CallbackQuery, state: FSMContext):
    await state.set_state(Support.text)
    await call.answer()
    await call.message.edit_text("Напишите обращение текстом:", reply_markup=back_kb())


@router.message(Support.text)
async def support_send(message: Message, state: FSMContext):
    text_value = message.text or message.caption or ("[Фото]" if message.photo else "[Вложение]")
    file_id = message.photo[-1].file_id if message.photo else None
    media_type = "photo" if message.photo else None
    data = await state.get_data()
    ticket_id = data.get("ticket_id")

    async with aiosqlite.connect(DB) as db:
        if ticket_id:
            await db.execute(
                "INSERT INTO ticket_messages(ticket_id,sender_id,text,file_id,media_type) VALUES(?,?,?,?,?)",
                (ticket_id, message.from_user.id, text_value, file_id, media_type)
            )
        else:
            cur = await db.execute(
                "INSERT INTO tickets(user_id,text) VALUES(?,?)",
                (message.from_user.id, text_value)
            )
            ticket_id = cur.lastrowid
            if file_id:
                await db.execute(
                    "INSERT INTO ticket_messages(ticket_id,sender_id,text,file_id,media_type) VALUES(?,?,?,?,?)",
                    (ticket_id, message.from_user.id, text_value, file_id, media_type)
                )
        await db.commit()

    await state.clear()
    await message.answer("Обращение отправлено. Ожидайте ответа.", reply_markup=main_menu(message.from_user.id))
    user_label = f"@{message.from_user.username or '—'} ({message.from_user.id})"
    await message.bot.send_message(
        ADMIN_ID,
        f"🎫 Обращение #{ticket_id}\nОт: {user_label}\n\n{text_value}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="История переписки", callback_data=f"ticket_history:{ticket_id}")],
            [InlineKeyboardButton(text="Ответить", callback_data=f"ticket_reply:{ticket_id}")]
        ])
    )


@router.callback_query(F.data.startswith("ticket_history:"))
async def ticket_history(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа.", show_alert=True)
        return
    ticket_id = int(call.data.split(":", 1)[1])
    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT sender_id,text,file_id,media_type,created_at FROM ticket_messages WHERE ticket_id=? ORDER BY id",
            (ticket_id,)
        ) as cur:
            rows = await cur.fetchall()
        async with db.execute("SELECT user_id,text,created_at FROM tickets WHERE id=?", (ticket_id,)) as cur:
            ticket = await cur.fetchone()
    await call.answer()
    if not ticket:
        await call.message.answer("Обращение не найдено.")
        return
    await call.message.answer(f"📚 История обращения #{ticket_id} · пользователь {ticket['user_id']}\nПервое сообщение: {ticket['text']}")
    if not rows:
        await call.message.answer("Дополнительных сообщений пока нет.")
    for row in rows:
        role = "Администратор" if row["sender_id"] == ADMIN_ID else f"Пользователь {row['sender_id']}"
        caption = f"{role} · {row['created_at']}\n{row['text']}"
        if row["file_id"] and row["media_type"] == "photo":
            await call.bot.send_photo(ADMIN_ID, row["file_id"], caption=caption[:1024])
        else:
            await call.message.answer(caption[:4000])


@router.callback_query(F.data.startswith("ticket_reply:"))
async def ticket_reply_begin(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа.", show_alert=True)
        return
    ticket_id = int(call.data.split(":")[1])
    await state.update_data(ticket_id=ticket_id)
    await state.set_state(AdminReply.waiting_text)
    await call.answer()
    await call.message.answer(f"Введите ответ для обращения #{ticket_id}:")


@router.callback_query(F.data.startswith("user_ticket_reply:"))
async def user_ticket_reply_begin(call: CallbackQuery, state: FSMContext):
    ticket_id = int(call.data.split(":")[1])
    await state.update_data(ticket_id=ticket_id)
    await state.set_state(Support.text)
    await call.answer()
    await call.message.answer("Введите сообщение в поддержку:")


@router.message(AdminReply.waiting_text)
async def ticket_reply_send(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    if not message.text:
        await message.answer("Введите текстовый ответ.")
        return

    data = await state.get_data()
    ticket_id = data["ticket_id"]

    async with aiosqlite.connect(DB) as db:
        await db.execute(
            "INSERT INTO ticket_messages(ticket_id,sender_id,text) VALUES(?,?,?)",
            (ticket_id, ADMIN_ID, message.text)
        )
        async with db.execute(
            "SELECT user_id FROM tickets WHERE id=?", (ticket_id,)
        ) as cur:
            row = await cur.fetchone()
        await db.commit()

    await state.clear()
    if not row:
        await message.answer("Обращение не найдено.")
        return

    await message.bot.send_message(
        row[0],
        f"💬 Ответ поддержки по обращению #{ticket_id}:\n\n{message.text}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text="Ответить", callback_data=f"user_ticket_reply:{ticket_id}"
            )]
        ])
    )
    await message.answer("Ответ отправлен.", reply_markup=admin_kb())


# ============================================================
# ADMIN PANEL
# ============================================================

@router.callback_query(F.data == "admin")
async def admin_panel(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await call.answer()
    await call.message.edit_text("🛠 Админ-панель", reply_markup=admin_kb())


@router.callback_query(F.data == "adm_give")
async def admin_give_begin(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(Admin.give_id)
    await call.answer()
    await call.message.edit_text("Введите ID пользователя:", reply_markup=back_kb())


@router.message(Admin.give_id)
async def admin_give_id(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        uid = int((message.text or "").strip())
        if uid <= 0 or not await get_user(uid):
            raise ValueError
    except ValueError:
        await message.answer("Пользователь не найден. Нужен ID из базы.")
        return
    await state.update_data(target_uid=uid)
    await state.set_state(Admin.give_amount)
    await message.answer("Введите положительное количество dw:")


@router.message(Admin.give_amount)
async def admin_give_amount(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        amount = int((message.text or "").strip())
        if amount <= 0:
            raise ValueError
    except ValueError:
        await message.answer("Введите положительное целое число.")
        return
    data = await state.get_data()
    uid = data["target_uid"]
    async with aiosqlite.connect(DB) as db:
        await db.execute(
            "UPDATE users SET balance=balance+? WHERE user_id=?", (amount, uid)
        )
        await db.commit()
    await state.clear()
    await message.answer(f"Начислено {amount} dw пользователю {uid}.", reply_markup=admin_kb())
    try:
        await message.bot.send_message(uid, f"Администратор начислил вам {amount} dw.")
    except Exception:
        pass


@router.callback_query(F.data == "adm_promo")
async def admin_promo_begin(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(Admin.promo_code)
    await call.answer()
    await call.message.edit_text("Введите новый код промокода:", reply_markup=back_kb())


@router.message(Admin.promo_code)
async def admin_promo_code(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    code = (message.text or "").strip()
    if not code or len(code) > 50:
        await message.answer("Некорректный код.")
        return
    await state.update_data(promo_code=code)
    await state.set_state(Admin.promo_amount)
    await message.answer("Введите сумму начисления dw:")


@router.message(Admin.promo_amount)
async def admin_promo_amount(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        amount = int((message.text or "").strip())
        if amount <= 0:
            raise ValueError
    except ValueError:
        await message.answer("Введите положительное целое число.")
        return
    await state.update_data(promo_amount=amount)
    await state.set_state(Admin.promo_uses)
    await message.answer("Введите количество активаций:")


@router.message(Admin.promo_uses)
async def admin_promo_uses(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        uses = int((message.text or "").strip())
        if uses <= 0:
            raise ValueError
    except ValueError:
        await message.answer("Введите положительное целое число.")
        return

    data = await state.get_data()
    try:
        async with aiosqlite.connect(DB) as db:
            await db.execute(
                "INSERT INTO promos(code,amount,uses_left) VALUES(?,?,?)",
                (data["promo_code"], data["promo_amount"], uses)
            )
            await db.commit()
    except aiosqlite.IntegrityError:
        await message.answer("Такой промокод уже существует.")
        return

    await state.clear()
    await message.answer("Промокод создан.", reply_markup=admin_kb())


@router.callback_query(F.data == "adm_promos")
async def admin_promos_list(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа.", show_alert=True)
        return

    async with aiosqlite.connect(DB) as db:
        async with db.execute(
            """
            SELECT p.code, p.amount, p.uses_left,
                   (SELECT COUNT(*) FROM promo_uses pu WHERE pu.code=p.code) AS used_count
            FROM promos p
            ORDER BY p.code COLLATE NOCASE
            """
        ) as cur:
            rows = await cur.fetchall()

    await call.answer()
    if not rows:
        await call.message.edit_text("📋 Промокодов пока нет.", reply_markup=admin_kb())
        return

    entries = []
    for promo_code, amount, uses_left, used_count in rows:
        total_limit = uses_left + used_count
        entries.append(
            f"🎟 {promo_code}\\n"
            f"Начисление: {amount} dw\\n"
            f"Использовано: {used_count} из {total_limit}\\n"
            f"Осталось активаций: {uses_left}"
        )

    chunks = []
    current = "📋 Список промокодов:\\n\\n"
    for entry in entries:
        addition = entry + "\\n\\n"
        if len(current) + len(addition) > 3800 and current.strip():
            chunks.append(current.rstrip())
            current = ""
        current += addition
    if current.strip():
        chunks.append(current.rstrip())

    await call.message.edit_text(chunks[0], reply_markup=admin_kb())
    for chunk in chunks[1:]:
        await call.message.answer(chunk)


@router.callback_query(F.data == "adm_delete_promo")
async def admin_delete_promo_begin(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(Admin.delete_promo)
    await call.answer()
    await call.message.edit_text("Введите точный код промокода для удаления:", reply_markup=back_kb())


@router.message(Admin.delete_promo)
async def admin_delete_promo(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    code = (message.text or "").strip()
    if not code:
        await message.answer("Введите код промокода текстом.")
        return
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("DELETE FROM promos WHERE code=?", (code,))
        await db.execute("DELETE FROM promo_uses WHERE code=?", (code,))
        await db.commit()
    await state.clear()
    if cur.rowcount:
        await message.answer(f"Промокод {code} удалён.", reply_markup=admin_kb())
    else:
        await message.answer("Промокод не найден.", reply_markup=admin_kb())


@router.callback_query(F.data == "adm_users")
async def admin_users(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа.", show_alert=True)
        return
    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT user_id,username,balance FROM users ORDER BY balance DESC LIMIT 40"
        ) as cur:
            rows = await cur.fetchall()

    text = "👥 Пользователи:\n\n"
    for row in rows:
        text += f"@{row['username'] or '—'} | {row['user_id']} | {row['balance']} dw\n"
    await call.answer()
    await call.message.edit_text(text[:4000] or "Пользователей нет.", reply_markup=admin_kb())


# ============================================================
# ADMIN DIRECT MESSAGE BY ID OR USERNAME
# ============================================================

@router.callback_query(F.data == "adm_message")
async def admin_message_begin(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(Admin.message_user)
    await call.answer()
    await call.message.edit_text("Введите ID или @username пользователя:", reply_markup=back_kb())


@router.message(Admin.message_user)
async def admin_message_user(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    value = (message.text or "").strip().lstrip("@")
    if not value:
        await message.answer("Введите ID или username.")
        return

    async with aiosqlite.connect(DB) as db:
        if value.isdigit():
            query, params = "SELECT user_id FROM users WHERE user_id=?", (int(value),)
        else:
            query, params = "SELECT user_id FROM users WHERE LOWER(username)=LOWER(?)", (value,)
        async with db.execute(query, params) as cur:
            row = await cur.fetchone()

    if not row:
        await message.answer("Пользователь не найден. Он должен запустить бота хотя бы один раз.")
        return

    await state.update_data(message_uid=row[0])
    await state.set_state(Admin.message_text)
    await message.answer("Введите текст сообщения:")


@router.message(Admin.message_text)
async def admin_message_send(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    if not message.text:
        await message.answer("Введите текст.")
        return
    data = await state.get_data()
    try:
        await message.bot.send_message(data["message_uid"], message.text)
        await message.answer("Сообщение отправлено.", reply_markup=admin_kb())
    except Exception:
        await message.answer("Не удалось отправить сообщение пользователю.")
    await state.clear()


# ============================================================
# BROADCAST
# ============================================================

@router.callback_query(F.data == "adm_broadcast")
async def broadcast_begin(call: CallbackQuery, state: FSMContext):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа.", show_alert=True)
        return
    await state.set_state(Admin.broadcast)
    await call.answer()
    await call.message.edit_text("Введите текст рассылки:", reply_markup=back_kb())


@router.message(Admin.broadcast)
async def broadcast_send(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    if not message.text:
        await message.answer("Введите текст рассылки.")
        return
    await state.clear()

    async with aiosqlite.connect(DB) as db:
        async with db.execute("SELECT user_id FROM users") as cur:
            ids = [row[0] for row in await cur.fetchall()]

    sent = failed = 0
    for uid in ids:
        try:
            await message.bot.send_message(uid, message.text)
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)

    await message.answer(
        f"Рассылка завершена.\nУспешно: {sent}\nОшибок: {failed}",
        reply_markup=admin_kb()
    )


# ============================================================
# ADMIN TICKETS LIST
# ============================================================

@router.callback_query(F.data == "adm_tickets")
async def admin_tickets(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID:
        await call.answer("Нет доступа.", show_alert=True)
        return
    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id,user_id,text FROM tickets ORDER BY id DESC LIMIT 10"
        ) as cur:
            rows = await cur.fetchall()

    await call.answer()
    await call.message.edit_text("🎫 Последние обращения:", reply_markup=admin_kb())
    for row in rows:
        await call.message.answer(
            f"#{row['id']} | Пользователь {row['user_id']}\n\n{row['text']}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="История переписки", callback_data=f"ticket_history:{row['id']}")],
                [InlineKeyboardButton(text="Ответить", callback_data=f"ticket_reply:{row['id']}")]
            ])
        )


# ============================================================
# APP ENTRY POINT
# ============================================================

async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Добавьте BOT_TOKEN в Railway Variables")
    if not CRYPTO_PAY_TOKEN:
        logging.warning("CRYPTO_PAY_TOKEN не задан: CryptoBot пополнения отключены")
    if not XROCKET_TOKEN:
        logging.warning("XROCKET_TOKEN не задан: xRocket пополнения отключены")

    await init_db()

    bot = Bot(
        BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    poller = asyncio.create_task(check_pending_invoices(bot))
    try:
        await dp.start_polling(bot)
    finally:
        poller.cancel()
        try:
            await poller
        except asyncio.CancelledError:
            pass
        await bot.session.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    asyncio.run(main())
