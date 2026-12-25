import asyncio
import logging
import os
import re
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

from crypto_pay_api import CryptoPayAsync, CryptoPayConfig


# ================== НАСТРОЙКИ ==================

BOT_TOKEN = os.getenv("9000976358:AAFm1FFWsOlh77Raw6ecIKLZz9hJb45-WHk")
ADMIN_ID = int(os.getenv("ADMIN_ID", "8121754585"))
DB = os.getenv("DB_PATH", "/app/data/debrw.db")

CRYPTO_PAY_TOKEN = os.getenv("687062:AABWEFe6eltgKvhCZWup1rMIMZ8Ip5GygIr")
XROCKET_TOKEN = os.getenv("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJhcHBJZCI6IjMxMTM4MSIsImp0aSI6ImFwcDozMTEzODE6NWVjODY3ZGMtYWU2ZS00MzYxLTkzZjctNzNkOGUxMTU1ZjE4IiwiaWF0IjoxNzk1Nzg3NzQ4fQ.wx9TjaPACVS_3KRFcxSKhaTW_UVh_da111xzynLHE-4")

STARS_RATE = 10
CRYPTO_RATE = 0.2

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN")

if not CRYPTO_PAY_TOKEN:
    raise RuntimeError("Не задан CRYPTO_PAY_TOKEN")

router = Router()


# ================== БАЗА ДАННЫХ ==================

async def init_db():
    directory = os.path.dirname(DB)
    if directory:
        os.makedirs(directory, exist_ok=True)

    async with aiosqlite.connect(DB) as db:
        await db.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            balance INTEGER DEFAULT 0,
            orders INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS promos(
            code TEXT PRIMARY KEY,
            amount INTEGER,
            uses_left INTEGER
        );

        CREATE TABLE IF NOT EXISTS promo_uses(
            code TEXT,
            user_id INTEGER,
            PRIMARY KEY(code, user_id)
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

        CREATE TABLE IF NOT EXISTS payments(
            payment_id TEXT PRIMARY KEY,
            user_id INTEGER,
            amount INTEGER,
            method TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS crypto_invoices(
            invoice_id TEXT PRIMARY KEY,
            user_id INTEGER,
            amount INTEGER,
            status TEXT DEFAULT 'pending'
        );

        CREATE TABLE IF NOT EXISTS xrocket_receipts(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            amount INTEGER,
            receipt TEXT,
            status TEXT DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)
        await db.commit()


async def ensure_user(uid, username):
    async with aiosqlite.connect(DB) as db:
        await db.execute(
            "INSERT OR IGNORE INTO users(user_id, username) VALUES(?, ?)",
            (uid, username or "")
        )
        await db.execute(
            "UPDATE users SET username=? WHERE user_id=?",
            (username or "", uid)
        )
        await db.commit()


async def get_user(uid):
    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users WHERE user_id=?", (uid,)
        ) as cur:
            row = await cur.fetchone()
    return dict(row) if row else None


async def add_balance(uid, amount):
    if amount <= 0:
        return False

    async with aiosqlite.connect(DB) as db:
        cur = await db.execute(
            "UPDATE users SET balance=balance+? WHERE user_id=?",
            (amount, uid)
        )
        await db.commit()
        return cur.rowcount > 0


async def credit_payment(payment_id, uid, amount, method):
    """Атомарное зачисление с защитой от повторного платежа."""
    if amount <= 0:
        return False

    async with aiosqlite.connect(DB) as db:
        try:
            await db.execute("BEGIN IMMEDIATE")

            cur = await db.execute(
                """
                INSERT OR IGNORE INTO payments
                (payment_id, user_id, amount, method)
                VALUES (?, ?, ?, ?)
                """,
                (str(payment_id), uid, amount, method)
            )

            if cur.rowcount == 0:
                await db.rollback()
                return False

            await db.execute(
                "UPDATE users SET balance=balance+? WHERE user_id=?",
                (amount, uid)
            )

            await db.commit()
            return True

        except Exception:
            await db.rollback()
            raise


# ================== СОСТОЯНИЯ ==================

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

    message_user = State()
    message_text = State()


class AdminReply(StatesGroup):
    waiting_text = State()


# ================== КЛАВИАТУРЫ ==================

def main_menu(user_id=0):
    kb = [
        [InlineKeyboardButton(
            text="👤 Профиль", callback_data="profile"
        )],
        [InlineKeyboardButton(
            text="💳 Пополнить баланс", callback_data="topup_menu"
        )],
        [InlineKeyboardButton(
            text="🆘 Поддержка", callback_data="support"
        )],
    ]

    if user_id == ADMIN_ID:
        kb.append([
            InlineKeyboardButton(
                text="🛠 Админ-панель", callback_data="admin_panel"
            )
        ])

    return InlineKeyboardMarkup(inline_keyboard=kb)


def back_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="⬅️ Назад", callback_data="back_main"
        )]
    ])


def profile_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="🎟 Промокод", callback_data="promo"
        )],
        [InlineKeyboardButton(
            text="💳 Пополнить баланс", callback_data="topup_menu"
        )],
        [InlineKeyboardButton(
            text="⬅️ Назад", callback_data="back_main"
        )],
    ])


def topup_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="⭐ Telegram Stars", callback_data="topup_stars"
        )],
        [InlineKeyboardButton(
            text="💎 CryptoBot", callback_data="topup_crypto"
        )],
        [InlineKeyboardButton(
            text="🚀 xRocket (чек)", callback_data="topup_xrocket"
        )],
        [InlineKeyboardButton(
            text="⬅️ Назад", callback_data="back_main"
        )],
    ])


def admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="💸 Выдать dw", callback_data="admin_give"
        )],
        [InlineKeyboardButton(
            text="🎟 Создать промокод", callback_data="admin_promo"
        )],
        [InlineKeyboardButton(
            text="👥 Список пользователей", callback_data="admin_users"
        )],
        [InlineKeyboardButton(
            text="📢 Рассылка", callback_data="admin_broadcast"
        )],
        [InlineKeyboardButton(
            text="✉️ Написать пользователю", callback_data="admin_message"
        )],
        [InlineKeyboardButton(
            text="🎫 Заявки", callback_data="admin_tickets"
        )],
    ])


WELCOME = (
    "Добро пожаловать в debrw!\n\n"
    "Выберите действие ниже."
)


# ================== СТАРТ ==================

@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await ensure_user(m.from_user.id, m.from_user.username)
    await m.answer(
        WELCOME,
        reply_markup=main_menu(m.from_user.id)
    )


@router.callback_query(F.data == "back_main")
async def back_main(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    await c.message.edit_text(
        WELCOME,
        reply_markup=main_menu(c.from_user.id)
    )


# ================== ПРОФИЛЬ ==================

@router.callback_query(F.data == "profile")
async def profile(c: CallbackQuery):
    await ensure_user(c.from_user.id, c.from_user.username)
    u = await get_user(c.from_user.id)

    text = (
        f"👤 Пользователь: @{u['username'] or '—'}\n"
        f"💰 Баланс: {u['balance']} dw\n"
        f"🆔 ID: {u['user_id']}\n"
        f"Количество заказов: {u['orders']}"
    )

    await c.answer()
    await c.message.edit_text(text, reply_markup=profile_kb())


# ================== ПРОМОКОДЫ ==================

@router.callback_query(F.data == "promo")
async def promo_start(c: CallbackQuery, state: FSMContext):
    await state.set_state(Promo.code)
    await c.answer()
    await c.message.edit_text(
        "Введите промокод:",
        reply_markup=back_kb()
    )


@router.message(Promo.code)
async def promo_code(m: Message, state: FSMContext):
    if not m.text:
        await m.answer("Введите промокод текстом.")
        return

    code = m.text.strip()

    async with aiosqlite.connect(DB) as db:
        try:
            await db.execute("BEGIN IMMEDIATE")

            db.row_factory = aiosqlite.Row

            async with db.execute(
                "SELECT * FROM promos WHERE code=?", (code,)
            ) as cur:
                row = await cur.fetchone()

            if not row or row["uses_left"] <= 0:
                await db.rollback()
                await m.answer("❌ Промокод не найден или закончился.")
                await state.clear()
                return

            async with db.execute(
                "SELECT 1 FROM promo_uses WHERE code=? AND user_id=?",
                (code, m.from_user.id)
            ) as cur:
                used = await cur.fetchone()

            if used:
                await db.rollback()
                await m.answer("❌ Вы уже использовали этот промокод.")
                await state.clear()
                return

            await db.execute(
                """
                UPDATE promos SET uses_left=uses_left-1
                WHERE code=? AND uses_left>0
                """,
                (code,)
            )

            await db.execute(
                "INSERT INTO promo_uses(code,user_id) VALUES(?,?)",
                (code, m.from_user.id)
            )

            await db.execute(
                "UPDATE users SET balance=balance+? WHERE user_id=?",
                (row["amount"], m.from_user.id)
            )

            await db.commit()

        except Exception:
            await db.rollback()
            raise

    await state.clear()
    await m.answer(
        f"✅ Промокод активирован! +{row['amount']} dw",
        reply_markup=main_menu(m.from_user.id)
    )


# ================== ПОПОЛНЕНИЕ ==================

@router.callback_query(F.data == "topup_menu")
async def topup_menu(c: CallbackQuery):
    await c.answer()
    await c.message.edit_text(
        "💳 Пополнение баланса\n\n"
        f"⭐ 1 dw = {STARS_RATE} Stars\n"
        f"💎 1 dw = {CRYPTO_RATE} USDT (CryptoBot)\n"
        f"🚀 1 dw = {CRYPTO_RATE} USDT (xRocket)\n\n"
        "Выберите способ оплаты:",
        reply_markup=topup_kb()
    )


# ================== TELEGRAM STARS ==================

@router.callback_query(F.data == "topup_stars")
async def topup_stars(c: CallbackQuery, state: FSMContext):
    await state.set_state(TopUp.amount)
    await c.answer()
    await c.message.edit_text(
        f"Введите сумму в dw.\n1 dw = {STARS_RATE} ⭐",
        reply_markup=back_kb()
    )


@router.message(TopUp.amount)
async def topup_amount(m: Message, state: FSMContext):
    try:
        dw = int(m.text.strip())
        if dw <= 0 or dw > 100000:
            raise ValueError
    except (ValueError, AttributeError):
        await m.answer("Введите положительное целое число до 100000.")
        return

    stars = dw * STARS_RATE

    await m.answer_invoice(
        title=f"Пополнение на {dw} dw",
        description=f"Покупка {dw} dw за {stars} Stars",
        payload=f"topup:{dw}",
        provider_token="",
        currency="XTR",
        prices=[
            LabeledPrice(label=f"{dw} dw", amount=stars)
        ],
    )


@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    try:
        payload = q.invoice_payload
        if not payload.startswith("topup:"):
            await q.answer(
                ok=False,
                error_message="Некорректный счёт."
            )
            return

        dw = int(payload.split(":")[1])
        if dw <= 0 or q.total_amount != dw * STARS_RATE:
            await q.answer(
                ok=False,
                error_message="Сумма счёта не совпадает."
            )
            return

        await q.answer(ok=True)

    except Exception:
        await q.answer(
            ok=False,
            error_message="Ошибка проверки платежа."
        )


@router.message(F.successful_payment)
async def payment_ok(m: Message, state: FSMContext):
    payment = m.successful_payment
    payload = payment.invoice_payload

    try:
        prefix, amount = payload.split(":")
        dw = int(amount)

        if prefix != "topup" or dw <= 0:
            raise ValueError

    except ValueError:
        await m.answer("Не удалось проверить платёж. Обратитесь в поддержку.")
        return

    payment_id = payment.telegram_payment_charge_id

    credited = await credit_payment(
        payment_id,
        m.from_user.id,
        dw,
        "telegram_stars"
    )

    if not credited:
        await m.answer("Этот платёж уже был обработан.")
        return

    await state.clear()
    await m.answer(
        f"✅ Баланс пополнен на {dw} dw!",
        reply_markup=main_menu(m.from_user.id)
    )


# ================== CRYPTOBOT ==================

@router.callback_query(F.data == "topup_crypto")
async def topup_crypto(c: CallbackQuery, state: FSMContext):
    await state.set_state(TopUp.crypto_amount)
    await c.answer()
    await c.message.edit_text(
        f"Введите сумму в dw.\n1 dw = {CRYPTO_RATE} USDT",
        reply_markup=back_kb()
    )


@router.message(TopUp.crypto_amount)
async def topup_crypto_amount(m: Message, state: FSMContext):
    try:
        dw = int(m.text.strip())
        if dw <= 0 or dw > 100000:
            raise ValueError
    except (ValueError, AttributeError):
        await m.answer("Введите положительное целое число до 100000.")
        return

    usdt = round(dw * CRYPTO_RATE, 2)

    try:
        cfg = CryptoPayConfig(token=CRYPTO_PAY_TOKEN)

        async with CryptoPayAsync(cfg) as cp:
            invoice = await cp.create_invoice(
                asset="USDT",
                amount=usdt,
                description=f"Пополнение на {dw} dw",
                payload=f"cryptobot:{m.from_user.id}:{dw}"
            )

        invoice_id = str(invoice["invoice_id"])
        pay_url = invoice["pay_url"]

        async with aiosqlite.connect(DB) as db:
            await db.execute(
                """
                INSERT OR REPLACE INTO crypto_invoices
                (invoice_id,user_id,amount,status)
                VALUES(?,?,?,'pending')
                """,
                (invoice_id, m.from_user.id, dw)
            )
            await db.commit()

        await state.clear()

        await m.answer(
            f"💎 Счёт создан.\n\n"
            f"Сумма: {usdt} USDT\n"
            f"Начисление: {dw} dw\n\n"
            f"Оплатить: {pay_url}\n\n"
            "После оплаты баланс пополнится автоматически.",
            reply_markup=main_menu(m.from_user.id)
        )

    except Exception:
        logging.exception("Ошибка создания CryptoBot invoice")
        await m.answer("❌ Не удалось создать счёт. Попробуйте позже.")


async def check_crypto_invoices(bot: Bot):
    """Проверяет сохранённые счета, в том числе после перезапуска."""

    while True:
        try:
            async with aiosqlite.connect(DB) as db:
                async with db.execute(
                    """
                    SELECT invoice_id,user_id,amount
                    FROM crypto_invoices
                    WHERE status='pending'
                    """
                ) as cur:
                    invoices = await cur.fetchall()

            for invoice_id, user_id, dw in invoices:
                try:
                    cfg = CryptoPayConfig(token=CRYPTO_PAY_TOKEN)

                    async with CryptoPayAsync(cfg) as cp:
                        result = await cp.get_invoices(
                            invoice_ids=[invoice_id]
                        )

                    if not result:
                        continue

                    invoice = result[0]

                    if invoice["status"] != "paid":
                        continue

                    credited = await credit_payment(
                        f"cryptobot:{invoice_id}",
                        user_id,
                        dw,
                        "cryptobot"
                    )

                    async with aiosqlite.connect(DB) as db:
                        await db.execute(
                            """
                            UPDATE crypto_invoices
                            SET status='paid'
                            WHERE invoice_id=?
                            """,
                            (invoice_id,)
                        )
                        await db.commit()

                    if credited:
                        await bot.send_message(
                            user_id,
                            f"✅ CryptoBot: получена оплата!\n"
                            f"Баланс пополнен на {dw} dw.",
                            reply_markup=main_menu(user_id)
                        )

                except Exception:
                    logging.exception(
                        "Ошибка проверки CryptoBot invoice %s",
                        invoice_id
                    )

        except Exception:
            logging.exception("Ошибка фоновой проверки CryptoBot")

        await asyncio.sleep(15)


# ================== XROCKET ==================

@router.callback_query(F.data == "topup_xrocket")
async def topup_xrocket(c: CallbackQuery, state: FSMContext):
    await state.set_state(TopUp.xrocket_amount)
    await c.answer()
    await c.message.edit_text(
        "🚀 Введите сумму в dw для пополнения через xRocket:",
        reply_markup=back_kb()
    )


@router.message(TopUp.xrocket_amount)
async def topup_xrocket_amount(m: Message, state: FSMContext):
    try:
        dw = int(m.text.strip())
        if dw <= 0 or dw > 100000:
            raise ValueError
    except (ValueError, AttributeError):
        await m.answer("Введите положительное целое число до 100000.")
        return

    await state.update_data(xrocket_dw=dw)
    await state.set_state(TopUp.xrocket_receipt)

    await m.answer(
        "🚀 Отправьте ссылку на чек xRocket.\n\n"
        "После проверки администратор подтвердит оплату "
        "и начислит средства.",
        reply_markup=back_kb()
    )


@router.message(TopUp.xrocket_receipt, F.text)
async def topup_xrocket_receipt(m: Message, state: FSMContext):
    data = await state.get_data()
    dw = data.get("xrocket_dw")

    receipt = m.text.strip()

    if not re.match(r"^https?://", receipt, re.IGNORECASE):
        await m.answer("Отправьте корректную ссылку, начинающуюся с http:// или https://")
        return

    async with aiosqlite.connect(DB) as db:
        cur = await db.execute(
            """
            INSERT INTO xrocket_receipts(user_id,amount,receipt)
            VALUES(?,?,?)
            """,
            (m.from_user.id, dw, receipt)
        )
        receipt_id = cur.lastrowid
        await db.commit()

    await state.clear()

    await m.answer(
        "✅ Чек отправлен администратору. Ожидайте проверки.",
        reply_markup=main_menu(m.from_user.id)
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="✅ Подтвердить",
                callback_data=f"xrocket_approve:{receipt_id}"
            )
        ],
        [
            InlineKeyboardButton(
                text="❌ Отклонить",
                callback_data=f"xrocket_reject:{receipt_id}"
            )
        ]
    ])

    await m.bot.send_message(
        ADMIN_ID,
        f"🚀 Новый чек xRocket #{receipt_id}\n"
        f"Пользователь: @{m.from_user.username or '—'}\n"
        f"ID: {m.from_user.id}\n"
        f"Заявленная сумма: {dw} dw\n"
        f"Чек: {receipt}",
        reply_markup=kb
    )


@router.message(TopUp.xrocket_receipt)
async def xrocket_wrong_format(m: Message):
    await m.answer("Отправьте ссылку на чек текстовым сообщением.")


@router.callback_query(F.data.startswith("xrocket_approve:"))
async def xrocket_approve(c: CallbackQuery):
    if c.from_user.id != ADMIN_ID:
        await c.answer("Нет доступа.", show_alert=True)
        return

    receipt_id = int(c.data.split(":")[1])

    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")

        async with db.execute(
            "SELECT * FROM xrocket_receipts WHERE id=?",
            (receipt_id,)
        ) as cur:
            row = await cur.fetchone()

        if not row or row["status"] != "pending":
            await db.rollback()
            await c.answer("Заявка уже обработана.", show_alert=True)
            return

        payment_id = f"xrocket:{receipt_id}"

        cur = await db.execute(
            """
            INSERT OR IGNORE INTO payments
            (payment_id,user_id,amount,method)
            VALUES(?,?,?,'xrocket')
            """,
            (payment_id, row["user_id"], row["amount"])
        )

        if cur.rowcount == 1:
            await db.execute(
                "UPDATE users SET balance=balance+? WHERE user_id=?",
                (row["amount"], row["user_id"])
            )

        await db.execute(
            "UPDATE xrocket_receipts SET status='approved' WHERE id=?",
            (receipt_id,)
        )

        await db.commit()

    await c.answer("Подтверждено.")
    await c.message.edit_text(
        c.message.text + "\n\n✅ Подтверждено администратором."
    )

    await c.bot.send_message(
        row["user_id"],
        f"✅ Чек xRocket подтверждён!\n"
        f"Начислено: {row['amount']} dw.",
        reply_markup=main_menu(row["user_id"])
    )


@router.callback_query(F.data.startswith("xrocket_reject:"))
async def xrocket_reject(c: CallbackQuery):
    if c.from_user.id != ADMIN_ID:
        await c.answer("Нет доступа.", show_alert=True)
        return

    receipt_id = int(c.data.split(":")[1])

    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row

        async with db.execute(
            "SELECT * FROM xrocket_receipts WHERE id=?",
            (receipt_id,)
        ) as cur:
            row = await cur.fetchone()

        if not row or row["status"] != "pending":
            await c.answer("Заявка уже обработана.", show_alert=True)
            return

        await db.execute(
            "UPDATE xrocket_receipts SET status='rejected' WHERE id=?",
            (receipt_id,)
        )
        await db.commit()

    await c.answer("Отклонено.")
    await c.message.edit_text(
        c.message.text + "\n\n❌ Отклонено администратором."
    )

    await c.bot.send_message(
        row["user_id"],
        "❌ Ваш чек xRocket отклонён. Если считаете это ошибкой, обратитесь в поддержку."
    )


# ================== ПОДДЕРЖКА ==================

@router.callback_query(F.data == "support")
async def support(c: CallbackQuery, state: FSMContext):
    await state.set_state(Support.text)
    await c.answer()
    await c.message.edit_text(
        "Напишите ваше обращение:",
        reply_markup=back_kb()
    )


@router.message(Support.text)
async def support_text(m: Message, state: FSMContext):
    if not m.text:
        await m.answer("Отправьте обращение текстом.")
        return

    data = await state.get_data()
    ticket_id = data.get("ticket_id")

    async with aiosqlite.connect(DB) as db:
        if not ticket_id:
            cur = await db.execute(
                "INSERT INTO tickets(user_id,text) VALUES(?,?)",
                (m.from_user.id, m.text)
            )
            ticket_id = cur.lastrowid
        else:
            await db.execute(
                """
                INSERT INTO ticket_messages(ticket_id,sender_id,text)
                VALUES(?,?,?)
                """,
                (ticket_id, m.from_user.id, m.text)
            )

        await db.commit()

    await state.clear()

    await m.answer(
        "✅ Сообщение отправлено в поддержку.",
        reply_markup=main_menu(m.from_user.id)
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="Ответить",
            callback_data=f"reply_ticket:{ticket_id}"
        )]
    ])

    await m.bot.send_message(
        ADMIN_ID,
        f"🎫 Обращение #{ticket_id}\n"
        f"От: @{m.from_user.username or '—'} ({m.from_user.id})\n\n"
        f"{m.text}",
        reply_markup=kb
    )


@router.callback_query(F.data.startswith("user_reply:"))
async def user_reply_start(c: CallbackQuery, state: FSMContext):
    ticket_id = int(c.data.split(":")[1])

    await state.update_data(ticket_id=ticket_id)
    await state.set_state(Support.text)

    await c.answer()
    await c.message.answer("Введите сообщение для поддержки:")


# ================== ОТВЕТ АДМИНА НА ТИКЕТ ==================

@router.callback_query(F.data.startswith("reply_ticket:"))
async def admin_reply_start(c: CallbackQuery, state: FSMContext):
    if c.from_user.id != ADMIN_ID:
        await c.answer("Нет доступа.", show_alert=True)
        return

    ticket_id = int(c.data.split(":")[1])

    await state.update_data(ticket_id=ticket_id)
    await state.set_state(AdminReply.waiting_text)

    await c.answer()
    await c.message.answer(
        f"Введите ответ для заявки #{ticket_id}:"
    )


@router.message(AdminReply.waiting_text)
async def admin_reply_send(m: Message, state: FSMContext):
    if m.from_user.id != ADMIN_ID:
        return

    if not m.text:
        await m.answer("Введите текстовый ответ.")
        return

    data = await state.get_data()
    ticket_id = data["ticket_id"]

    async with aiosqlite.connect(DB) as db:
        await db.execute(
            """
            INSERT INTO ticket_messages(ticket_id,sender_id,text)
            VALUES(?,?,?)
            """,
            (ticket_id, ADMIN_ID, m.text)
        )

        async with db.execute(
            "SELECT user_id FROM tickets WHERE id=?",
            (ticket_id,)
        ) as cur:
            row = await cur.fetchone()

        await db.commit()

    await state.clear()

    if not row:
        await m.answer("Заявка не найдена.")
        return

    try:
        await m.bot.send_message(
            row[0],
            f"💬 Ответ поддержки по заявке #{ticket_id}:\n\n{m.text}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text="Ответить",
                    callback_data=f"user_reply:{ticket_id}"
                )]
            ])
        )
        await m.answer("✅ Ответ отправлен.")
    except Exception:
        await m.answer("❌ Не удалось отправить сообщение пользователю.")


# ================== АДМИН-ПАНЕЛЬ ==================

@router.message(Command("admin"))
async def admin_cmd(m: Message):
    if m.from_user.id != ADMIN_ID:
        return

    await m.answer("🛠 Админ-панель", reply_markup=admin_kb())


@router.callback_query(F.data == "admin_panel")
async def admin_panel_btn(c: CallbackQuery):
    if c.from_user.id != ADMIN_ID:
        await c.answer("Нет доступа.", show_alert=True)
        return

    await c.answer()
    await c.message.edit_text(
        "🛠 Админ-панель",
        reply_markup=admin_kb()
    )


# ================== ВЫДАЧА БАЛАНСА ==================

@router.callback_query(F.data == "admin_give")
async def admin_give(c: CallbackQuery, state: FSMContext):
    if c.from_user.id != ADMIN_ID:
        await c.answer("Нет доступа.", show_alert=True)
        return

    await state.set_state(Admin.give_id)
    await c.answer()
    await c.message.edit_text(
        "Введите ID пользователя:",
        reply_markup=back_kb()
    )


@router.message(Admin.give_id)
async def admin_give_id(m: Message, state: FSMContext):
    if m.from_user.id != ADMIN_ID:
        return

    try:
        uid = int(m.text.strip())
        if uid <= 0:
            raise ValueError
    except (ValueError, AttributeError):
        await m.answer("Введите корректный ID.")
        return

    user = await get_user(uid)
    if not user:
        await m.answer("Пользователь не найден в базе.")
        return

    await state.update_data(give_id=uid)
    await state.set_state(Admin.give_amount)
    await m.answer("Введите положительную сумму dw:")


@router.message(Admin.give_amount)
async def admin_give_amount(m: Message, state: FSMContext):
    if m.from_user.id != ADMIN_ID:
        return

    try:
        amount = int(m.text.strip())
        if amount <= 0:
            raise ValueError
    except (ValueError, AttributeError):
        await m.answer("Введите положительное целое число.")
        return

    data = await state.get_data()
    uid = data["give_id"]

    await add_balance(uid, amount)
    await state.clear()

    await m.answer(
        f"✅ Выдано {amount} dw пользователю {uid}.",
        reply_markup=admin_kb()
    )

    try:
        await m.bot.send_message(
            uid,
            f"✅ Вам начислено {amount} dw."
        )
    except Exception:
        pass


# ================== СОЗДАНИЕ ПРОМОКОДА ==================

@router.callback_query(F.data == "admin_promo")
async def admin_promo(c: CallbackQuery, state: FSMContext):
    if c.from_user.id != ADMIN_ID:
        await c.answer("Нет доступа.", show_alert=True)
        return

    await state.set_state(Admin.promo_code)
    await c.answer()
    await c.message.edit_text(
        "Введите код промокода:",
        reply_markup=back_kb()
    )


@router.message(Admin.promo_code)
async def admin_promo_code(m: Message, state: FSMContext):
    if m.from_user.id != ADMIN_ID:
        return

    if not m.text or len(m.text.strip()) > 50:
        await m.answer("Введите корректный код.")
        return

    await state.update_data(promo_code=m.text.strip())
    await state.set_state(Admin.promo_amount)
    await m.answer("Введите сумму dw:")


@router.message(Admin.promo_amount)
async def admin_promo_amount(m: Message, state: FSMContext):
    if m.from_user.id != ADMIN_ID:
        return

    try:
        amount = int(m.text.strip())
        if amount <= 0:
            raise ValueError
    except (ValueError, AttributeError):
        await m.answer("Введите положительное число.")
        return

    await state.update_data(promo_amount=amount)
    await state.set_state(Admin.promo_uses)
    await m.answer("Введите количество использований:")


@router.message(Admin.promo_uses)
async def admin_promo_uses(m: Message, state: FSMContext):
    if m.from_user.id != ADMIN_ID:
        return

    try:
        uses = int(m.text.strip())
        if uses <= 0:
            raise ValueError
    except (ValueError, AttributeError):
        await m.answer("Введите положительное число.")
        return

    data = await state.get_data()

    async with aiosqlite.connect(DB) as db:
        try:
            await db.execute(
                """
                INSERT INTO promos(code,amount,uses_left)
                VALUES(?,?,?)
                """,
                (data["promo_code"], data["promo_amount"], uses)
            )
            await db.commit()
        except aiosqlite.IntegrityError:
            await m.answer("Такой промокод уже существует.")
            return

    await state.clear()

    await m.answer(
        f"✅ Промокод создан: {data['promo_code']}\n"
        f"Начисление: {data['promo_amount']} dw\n"
        f"Использований: {uses}",
        reply_markup=admin_kb()
    )


# ================== СПИСОК ПОЛЬЗОВАТЕЛЕЙ ==================

@router.callback_query(F.data == "admin_users")
async def admin_users(c: CallbackQuery):
    if c.from_user.id != ADMIN_ID:
        await c.answer("Нет доступа.", show_alert=True)
        return

    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row

        async with db.execute(
            "SELECT * FROM users ORDER BY balance DESC LIMIT 50"
        ) as cur:
            rows = await cur.fetchall()

    if not rows:
        await c.answer()
        await c.message.edit_text(
            "Пользователей пока нет.",
            reply_markup=admin_kb()
        )
        return

    text = "👥 Пользователи (топ-50):\n\n"

    for row in rows:
        text += (
            f"@{row['username'] or '—'} | "
            f"ID: {row['user_id']} | "
            f"{row['balance']} dw\n"
        )

    await c.answer()
    await c.message.edit_text(
        text[:4000],
        reply_markup=admin_kb()
    )


# ================== ЛИЧНОЕ СООБЩЕНИЕ ПОЛЬЗОВАТЕЛЮ ==================

@router.callback_query(F.data == "admin_message")
async def admin_message_start(c: CallbackQuery, state: FSMContext):
    if c.from_user.id != ADMIN_ID:
        await c.answer("Нет доступа.", show_alert=True)
        return

    await state.set_state(Admin.message_user)
    await c.answer()
    await c.message.edit_text(
        "Введите ID пользователя или @username:",
        reply_markup=back_kb()
    )


@router.message(Admin.message_user)
async def admin_message_user(m: Message, state: FSMContext):
    if m.from_user.id != ADMIN_ID:
        return

    if not m.text:
        await m.answer("Введите ID или username текстом.")
        return

    value = m.text.strip().lstrip("@")

    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row

        if value.isdigit():
            query = "SELECT user_id FROM users WHERE user_id=?"
            params = (int(value),)
        else:
            query = "SELECT user_id FROM users WHERE LOWER(username)=LOWER(?)"
            params = (value,)

        async with db.execute(query, params) as cur:
            row = await cur.fetchone()

    if not row:
        await m.answer(
            "Пользователь не найден. Он должен хотя бы один раз запустить бота."
        )
        return

    await state.update_data(message_user=row["user_id"])
    await state.set_state(Admin.message_text)
    await m.answer("Введите текст сообщения:")


@router.message(Admin.message_text)
async def admin_message_send(m: Message, state: FSMContext):
    if m.from_user.id != ADMIN_ID:
        return

    if not m.text:
        await m.answer("Введите текстовое сообщение.")
        return

    data = await state.get_data()
    uid = data["message_user"]

    try:
        await m.bot.send_message(uid, m.text)
        await m.answer(
            "✅ Сообщение отправлено.",
            reply_markup=admin_kb()
        )
    except Exception:
        await m.answer(
            "❌ Не удалось отправить сообщение. "
            "Возможно, пользователь заблокировал бота."
        )

    await state.clear()


# ================== РАССЫЛКА ==================

@router.callback_query(F.data == "admin_broadcast")
async def admin_broadcast(c: CallbackQuery, state: FSMContext):
    if c.from_user.id != ADMIN_ID:
        await c.answer("Нет доступа.", show_alert=True)
        return

    await state.set_state(Admin.broadcast)
    await c.answer()
    await c.message.edit_text(
        "Введите текст рассылки:",
        reply_markup=back_kb()
    )


@router.message(Admin.broadcast)
async def admin_broadcast_send(m: Message, state: FSMContext):
    if m.from_user.id != ADMIN_ID:
        return

    if not m.text:
        await m.answer("Введите текст рассылки.")
        return

    await state.clear()

    async with aiosqlite.connect(DB) as db:
        async with db.execute("SELECT user_id FROM users") as cur:
            uids = [row[0] for row in await cur.fetchall()]

    success = 0
    failed = 0

    for uid in uids:
        try:
            await m.bot.send_message(uid, m.text)
            success += 1
        except Exception:
            failed += 1

        await asyncio.sleep(0.05)

    await m.answer(
        f"📢 Рассылка завершена.\n"
        f"Успешно: {success}\n"
        f"Ошибок: {failed}",
        reply_markup=admin_kb()
    )


# ================== ЗАЯВКИ ==================

@router.callback_query(F.data == "admin_tickets")
async def admin_tickets(c: CallbackQuery):
    if c.from_user.id != ADMIN_ID:
        await c.answer("Нет доступа.", show_alert=True)
        return

    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row

        async with db.execute(
            "SELECT * FROM tickets ORDER BY id DESC LIMIT 10"
        ) as cur:
            rows = await cur.fetchall()

    await c.answer()

    if not rows:
        await c.message.edit_text(
            "Заявок пока нет.",
            reply_markup=admin_kb()
        )
        return

    await c.message.edit_text(
        "🎫 Последние заявки:",
        reply_markup=admin_kb()
    )

    for row in rows:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text="Ответить",
                callback_data=f"reply_ticket:{row['id']}"
            )]
        ])

        history = (
            f"Заявка #{row['id']}\n"
            f"Пользователь: {row['user_id']}\n\n"
            f"{row['text']}"
        )

        await c.message.answer(history, reply_markup=kb)


# ================== ЗАПУСК ==================

async def main():
    await init_db()

    bot = Bot(
        BOT_TOKEN,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML
        )
    )

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    crypto_task = asyncio.create_task(
        check_crypto_invoices(bot)
    )

    logging.info("Бот запущен.")

    try:
        await dp.start_polling(bot)
    finally:
        crypto_task.cancel()
        await bot.session.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
