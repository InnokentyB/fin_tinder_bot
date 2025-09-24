import asyncio
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Tuple

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is required")
VERIFIER_IDS = {int(x.strip()) for x in os.getenv("VERIFIER_IDS", "").split(",") if x.strip().isdigit()}

DB_PATH = "bot.db"

CURRENCIES = ["RUB", "EUR", "USD"]
KINDS = ["CARD", "PHONE", "IBAN", "LINK"]

@dataclass
class PaymentRecord:
    id: int
    user_id: int
    username: Optional[str]
    currency: str
    kind: str
    value: str
    status: str
    created_at: str
    updated_at: str
    verified_by: Optional[int]

def init_db():
    with closing(sqlite3.connect(DB_PATH)) as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_seen_at TEXT
        );
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS payment_methods (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT,
            currency TEXT NOT NULL,
            kind TEXT NOT NULL,
            value TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            verified_by INTEGER
        );
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS operation_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            payment_id INTEGER NOT NULL,
            feedback_type TEXT NOT NULL,
            feedback_user_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (payment_id) REFERENCES payment_methods (id)
        );
        """)
        conn.commit()

def upsert_user(user_id: int, username: Optional[str]):
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.cursor()
        cur.execute("SELECT user_id FROM users WHERE user_id=?", (user_id,))
        if cur.fetchone() is None:
            cur.execute(
                "INSERT INTO users (user_id, username, first_seen_at) VALUES (?, ?, ?)",
                (user_id, username, datetime.utcnow().isoformat())
            )
        else:
            cur.execute("UPDATE users SET username=? WHERE user_id=?", (username, user_id))
        conn.commit()

def insert_payment(user_id: int, username: Optional[str], currency: str, kind: str, value: str) -> int:
    now = datetime.utcnow().isoformat()
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO payment_methods (user_id, username, currency, kind, value, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
        """, (user_id, username, currency, kind, value, now, now))
        conn.commit()
        return cur.lastrowid

def list_user_payments(user_id: int) -> List[PaymentRecord]:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT id, user_id, username, currency, kind, value, status, created_at, updated_at, verified_by
            FROM payment_methods WHERE user_id=? ORDER BY id DESC
        """, (user_id,))
        rows = cur.fetchall()
        return [PaymentRecord(*row) for row in rows]

def get_latest_by_username_pref_pending(username: str) -> Optional[PaymentRecord]:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.cursor()
        # Try pending first
        cur.execute("""
            SELECT id, user_id, username, currency, kind, value, status, created_at, updated_at, verified_by
            FROM payment_methods WHERE username=? COLLATE NOCASE AND status='pending' ORDER BY id DESC LIMIT 1
        """, (username,))
        row = cur.fetchone()
        if row:
            return PaymentRecord(*row)
        # Fallback to any latest
        cur.execute("""
            SELECT id, user_id, username, currency, kind, value, status, created_at, updated_at, verified_by
            FROM payment_methods WHERE username=? COLLATE NOCASE ORDER BY id DESC LIMIT 1
        """, (username,))
        row = cur.fetchone()
        return PaymentRecord(*row) if row else None

def get_by_id(rec_id: int) -> Optional[PaymentRecord]:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT id, user_id, username, currency, kind, value, status, created_at, updated_at, verified_by
            FROM payment_methods WHERE id=? LIMIT 1
        """, (rec_id,))
        row = cur.fetchone()
        return PaymentRecord(*row) if row else None

def find_payment_by_username_and_value(username: str, value: str) -> Optional[PaymentRecord]:
    """Find approved payment record by username and value (for public verification)"""
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT id, user_id, username, currency, kind, value, status, created_at, updated_at, verified_by
            FROM payment_methods 
            WHERE username=? COLLATE NOCASE AND value=? AND status='approved' 
            ORDER BY id DESC LIMIT 1
        """, (username, value))
        row = cur.fetchone()
        return PaymentRecord(*row) if row else None

def list_by_username(username: str) -> List[PaymentRecord]:
    """List all records for username (case-insensitive), newest first"""
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT id, user_id, username, currency, kind, value, status, created_at, updated_at, verified_by
            FROM payment_methods WHERE username=? COLLATE NOCASE ORDER BY id DESC
        """, (username,))
        rows = cur.fetchall()
        return [PaymentRecord(*row) for row in rows]

def list_pending(limit: int = 20) -> List[PaymentRecord]:
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT id, user_id, username, currency, kind, value, status, created_at, updated_at, verified_by
            FROM payment_methods WHERE status='pending' ORDER BY id DESC LIMIT ?
        """, (limit,))
        rows = cur.fetchall()
        return [PaymentRecord(*row) for row in rows]

def set_status(record_id: int, status: str, verifier_id: int) -> bool:
    now = datetime.utcnow().isoformat()
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.cursor()
        cur.execute("""
            UPDATE payment_methods SET status=?, verified_by=?, updated_at=? WHERE id=?
        """, (status, verifier_id, now, record_id))
        conn.commit()
        return cur.rowcount > 0

def add_feedback(payment_id: int, feedback_type: str, user_id: int) -> bool:
    """Add operation feedback (success/fraud)"""
    now = datetime.utcnow().isoformat()
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.cursor()
        # Check if feedback already exists from this user
        cur.execute("""
            SELECT id FROM operation_feedback 
            WHERE payment_id=? AND feedback_user_id=?
        """, (payment_id, user_id))
        if cur.fetchone():
            return False  # Already exists
        cur.execute("""
            INSERT INTO operation_feedback (payment_id, feedback_type, feedback_user_id, created_at)
            VALUES (?, ?, ?, ?)
        """, (payment_id, feedback_type, user_id, now))
        conn.commit()
        return cur.rowcount > 0

def get_feedback_stats(payment_id: int) -> dict:
    """Get feedback statistics for a payment record"""
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT feedback_type, COUNT(*) 
            FROM operation_feedback 
            WHERE payment_id=? 
            GROUP BY feedback_type
        """, (payment_id,))
        stats = dict(cur.fetchall())
        return {
            'success': stats.get('success', 0),
            'fraud': stats.get('fraud', 0),
            'total': sum(stats.values())
        }

def get_recent_feedback(payment_id: int, limit: int = 5) -> List[dict]:
    """Get recent feedback with usernames"""
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT of.feedback_type, of.created_at, u.username, of.feedback_user_id
            FROM operation_feedback of
            LEFT JOIN users u ON of.feedback_user_id = u.user_id
            WHERE of.payment_id = ?
            ORDER BY of.created_at DESC
            LIMIT ?
        """, (payment_id, limit))
        rows = cur.fetchall()
        return [
            {
                'type': row[0],
                'date': row[1],
                'username': row[2] or f"ID{row[3]}",
                'user_id': row[3]
            }
            for row in rows
        ]

# ------------- Validation utils -------------

CARD_DIGITS_RE = re.compile(r"\D+")

def luhn_valid(num: str) -> bool:
    s = 0
    alt = False
    for d in reversed(num):
        n = ord(d) - 48
        if n < 0 or n > 9:
            return False
        if alt:
            n *= 2
            if n > 9:
                n -= 9
        s += n
        alt = not alt
    return s % 10 == 0

E164_RE = re.compile(r"^\+?[1-9]\d{7,14}$")

IBAN_LEN_MIN, IBAN_LEN_MAX = 15, 34

def iban_valid(iban: str) -> bool:
    s = re.sub(r"\s+", "", iban).upper()
    if not (IBAN_LEN_MIN <= len(s) <= IBAN_LEN_MAX):
        return False
    # Move first 4 to end
    rearr = s[4:] + s[:4]
    # Convert A=10..Z=35
    digits = []
    for ch in rearr:
        if ch.isdigit():
            digits.append(ch)
        elif "A" <= ch <= "Z":
            digits.append(str(ord(ch) - 55))
        else:
            return False
    num = "".join(digits)
    # mod 97 == 1
    rem = 0
    for c in num:
        rem = (rem * 10 + (ord(c) - 48)) % 97
    return rem == 1

def normalize_phone(value: str) -> Optional[str]:
    s = re.sub(r"\s+", "", value)
    s = s.replace("(", "").replace(")", "").replace("-", "")
    if s.startswith("00"):
        s = "+" + s[2:]
    if s.startswith("+"):
        pass
    elif s.startswith("8") and len(s) == 11:
        s = "+7" + s[1:]
    elif s.isdigit():
        s = "+" + s
    if not E164_RE.match(s):
        return None
    return s

def mask_value(kind: str, value: str) -> str:
    if kind == "CARD":
        digits = CARD_DIGITS_RE.sub("", value)
        if len(digits) <= 4:
            return "*" * len(digits)
        return "*" * (len(digits) - 4) + digits[-4:]
    if kind == "PHONE":
        if len(value) <= 5:
            return "*" * len(value)
        return value[:-5].replace("+", "+*").replace(" ", "") + "*" * 4 + value[-1:]
    if kind == "IBAN":
        s = re.sub(r"\s+", "", value).upper()
        if len(s) <= 6:
            return "*" * len(s)
        return s[:4] + "*" * (len(s) - 6) + s[-2:]
    if kind == "LINK":
        # For links, show domain and mask the rest
        if "://" in value:
            domain = value.split("://")[1].split("/")[0]
            return f"https://{domain}/***"
        return "***"
    return value

def validate_and_normalize(kind: str, value: str) -> Tuple[bool, Optional[str], Optional[str]]:
    v = value.strip()
    if kind == "CARD":
        digits = CARD_DIGITS_RE.sub("", v)
        if 12 <= len(digits) <= 19 and luhn_valid(digits):
            return True, digits, None
        return False, None, "Некорректный номер карты. Введи 12-19 цифр."
    if kind == "PHONE":
        norm = normalize_phone(v)
        if norm:
            return True, norm, None
        return False, None, "Некорректный телефон (E.164). Пример: +79991234567"
    if kind == "IBAN":
        s = re.sub(r"\s+", "", v).upper()
        if iban_valid(s):
            return True, s, None
        return False, None, "Некорректный IBAN."
    if kind == "LINK":
        # Basic URL validation
        if v.startswith(("http://", "https://")) and len(v) > 10:
            return True, v, None
        return False, None, "Некорректная ссылка. Должна начинаться с http:// или https://"
    return False, None, "Неизвестный тип данных."

# ------------- FSM -------------

class AddStates(StatesGroup):
    currency = State()
    kind = State()
    value = State()

class CheckStates(StatesGroup):
    kind = State()
    currency = State()
    value = State()
    username = State()

router = Router()

def kb_from_list(options: List[str], prefix: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for opt in options:
        kb.add(InlineKeyboardButton(text=opt, callback_data=f"{prefix}:{opt}"))
    kb.adjust(3)
    return kb.as_markup()

def main_menu_kb() -> InlineKeyboardMarkup:
    """Main menu keyboard for regular users"""
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Добавить платёжные данные", callback_data="menu:add")
    kb.button(text="🔍 Проверить данные", callback_data="menu:check")
    kb.adjust(1)
    return kb.as_markup()

@router.message(Command("start"))
async def on_start(m: Message):
    upsert_user(m.from_user.id, m.from_user.username)
    
    if is_verifier(m.from_user.id):
        # Full command list for verifiers
        await m.answer(
            "🔐 Добро пожаловать, верификатор!\n\n"
            "Этот бот помогает собирать и верифицировать платёжные данные.\n\n"
            "📋 Команды для верификаторов:\n"
            "• /verify @username — проверить записи пользователя\n"
            "• /pending [n] — список ожидающих верификации\n"
            "• /verify_id <id> — проверить запись по ID\n"
            "• /feedback_stats — статистика отзывов\n\n"
            "👤 Пользовательские команды:\n"
            "• /add — добавить платёжные данные\n"
            "• /my — мои записи\n"
            "• /check — проверить принадлежность данных\n"
            "• /whoami — показать Telegram ID"
        )
    else:
        # Simple menu for regular users
        await m.answer(
            "👋 Добро пожаловать!\n\n"
            "Этот бот помогает безопасно верифицировать платёжные данные.\n\n"
            "🔐 Как это работает:\n"
            "1️⃣ Добавьте свои платёжные данные\n"
            "2️⃣ Администратор проверит и утвердит их\n"
            "3️⃣ Другие пользователи смогут проверить принадлежность данных\n\n"
            "Выберите действие:",
            reply_markup=main_menu_kb()
        )

@router.message(Command("whoami"))
async def whoami(m: Message):
    await m.answer(f"Ваш Telegram ID: {m.from_user.id}")

@router.message(Command("add"))
async def add_begin(m: Message, state: FSMContext):
    upsert_user(m.from_user.id, m.from_user.username)
    await state.set_state(AddStates.currency)
    await m.answer("Выбери валюту:", reply_markup=kb_from_list(CURRENCIES, "cur"))

@router.callback_query(F.data.startswith("menu:"))
async def menu_action(c: CallbackQuery, state: FSMContext):
    action = c.data.split(":", 1)[1]
    if action == "add":
        await state.set_state(AddStates.currency)
        await c.message.edit_text("Выбери валюту:", reply_markup=kb_from_list(CURRENCIES, "cur"))
    elif action == "check":
        await state.set_state(CheckStates.kind)
        await c.message.edit_text("Проверка принадлежности платёжных данных.\nВыбери тип данных:", reply_markup=kb_from_list(KINDS, "check_kind"))
    await c.answer()

@router.callback_query(F.data.startswith("cur:"), AddStates.currency)
async def pick_currency(c: CallbackQuery, state: FSMContext):
    currency = c.data.split(":", 1)[1]
    if currency not in CURRENCIES:
        await c.answer("Неверная валюта", show_alert=True)
        return
    await state.update_data(currency=currency)
    await state.set_state(AddStates.kind)
    await c.message.edit_text(f"Валюта: {currency}\nВыбери тип:", reply_markup=kb_from_list(KINDS, "kind"))
    await c.answer()

@router.callback_query(F.data.startswith("kind:"), AddStates.kind)
async def pick_kind(c: CallbackQuery, state: FSMContext):
    kind = c.data.split(":", 1)[1]
    if kind not in KINDS:
        await c.answer("Неверный тип", show_alert=True)
        return
    await state.update_data(kind=kind)
    await state.set_state(AddStates.value)
    await c.message.edit_text(f"Тип: {kind}\nОтправь значение (например, номер карты/телефон/IBAN/ссылка):")
    await c.answer()

@router.message(AddStates.value)
async def set_value(m: Message, state: FSMContext):
    value = m.text.strip()
    if len(value) < 3:
        await m.answer("Слишком короткое значение, попробуй ещё раз:")
        return
    data = await state.get_data()
    ok, normalized, err = validate_and_normalize(data["kind"], value)
    if not ok:
        await m.answer(err + "\nОтправь значение ещё раз:")
        return
    rec_id = insert_payment(
        user_id=m.from_user.id,
        username=m.from_user.username,
        currency=data["currency"],
        kind=data["kind"],
        value=normalized or value
    )
    await state.clear()
    await m.answer(
        f"Запись сохранена (ID {rec_id}). Статус: pending.\n"
        "Верификатор проверит и утвердит/отклонит."
    )

@router.message(Command("my"))
async def my_records(m: Message):
    recs = list_user_payments(m.from_user.id)
    if not recs:
        await m.answer("У тебя пока нет записей. Используй /add.")
        return
    lines = []
    for r in recs[:10]:
        lines.append(f"ID {r.id} | {r.currency}/{r.kind} | {mask_value(r.kind, r.value)} | {r.status}")
    await m.answer("\n".join(lines))

@router.message(Command("check"))
async def check_begin(m: Message, state: FSMContext):
    """Start step-by-step verification process"""
    await state.set_state(CheckStates.kind)
    await m.answer("Проверка принадлежности платёжных данных.\nВыбери тип данных:", reply_markup=kb_from_list(KINDS, "check_kind"))

@router.callback_query(F.data.startswith("check_kind:"), CheckStates.kind)
async def check_pick_kind(c: CallbackQuery, state: FSMContext):
    kind = c.data.split(":", 1)[1]
    if kind not in KINDS:
        await c.answer("Неверный тип", show_alert=True)
        return
    await state.update_data(kind=kind)
    await state.set_state(CheckStates.currency)
    await c.message.edit_text(f"Тип: {kind}\nВыбери валюту:", reply_markup=kb_from_list(CURRENCIES, "check_cur"))
    await c.answer()

@router.callback_query(F.data.startswith("check_cur:"), CheckStates.currency)
async def check_pick_currency(c: CallbackQuery, state: FSMContext):
    currency = c.data.split(":", 1)[1]
    if currency not in CURRENCIES:
        await c.answer("Неверная валюта", show_alert=True)
        return
    await state.update_data(currency=currency)
    await state.set_state(CheckStates.value)
    await c.message.edit_text(f"Тип: {currency}\nВведи платёжные данные для проверки (карта/телефон/IBAN/ссылка):")
    await c.answer()

@router.message(CheckStates.value)
async def check_set_value(m: Message, state: FSMContext):
    value = m.text.strip()
    if len(value) < 3:
        await m.answer("Слишком короткое значение, попробуй ещё раз:")
        return
    
    data = await state.get_data()
    ok, normalized, err = validate_and_normalize(data["kind"], value)
    if not ok:
        await m.answer(err + "\nОтправь значение ещё раз:")
        return
    
    await state.update_data(value=normalized or value)
    await state.set_state(CheckStates.username)
    await m.answer(f"Данные: {data['currency']}/{data['kind']} - {mask_value(data['kind'], normalized or value)}\nВведи имя пользователя (без @):")

@router.message(CheckStates.username)
async def check_set_username(m: Message, state: FSMContext):
    username = m.text.strip()
    if username.startswith("@"):
        username = username[1:]
    
    if len(username) < 2:
        await m.answer("Слишком короткое имя пользователя, попробуй ещё раз:")
        return
    
    data = await state.get_data()
    
    # Find approved payment record
    rec = find_payment_by_username_and_value(username, data["value"])
    
    if rec:
        stats = get_feedback_stats(rec.id)
        recent_feedback = get_recent_feedback(rec.id, 5)
        
        feedback_info = ""
        if stats['total'] > 0:
            feedback_info = f"\nОтзывы: ✅{stats['success']} 🚨{stats['fraud']}"
        
        message_text = (
            f"✅ ПОДТВЕРЖДЕНО\n"
            f"Пользователь: @{rec.username}\n"
            f"Данные: {rec.currency}/{rec.kind}\n"
            f"Значение: {mask_value(rec.kind, rec.value)}\n"
            f"Статус: {rec.status}\n"
            f"Верифицировано: {rec.updated_at[:10]}{feedback_info}"
        )
        
        if recent_feedback:
            message_text += "\n\n📝 Последние отзывы:"
            for fb in recent_feedback:
                emoji = "✅" if fb['type'] == 'success' else "🚨"
                date_str = fb['date'][:10]  # YYYY-MM-DD
                message_text += f"\n{emoji} @{fb['username']} ({date_str})"
        
        await m.answer(message_text, reply_markup=approved_record_kb(rec.id))
    else:
        await m.answer(
            f"❌ НЕ НАЙДЕНО\n"
            f"Платежные данные '{mask_value(data['kind'], data['value'])}' "
            f"не найдены у пользователя @{username} или не верифицированы.\n\n"
            f"Возможные причины:\n"
            f"• Данные не добавлены пользователем\n"
            f"• Данные не верифицированы администратором\n"
            f"• Неверный формат данных"
        )
    
    await state.clear()

def is_verifier(user_id: int) -> bool:
    return user_id in VERIFIER_IDS

def verify_kb(rec_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Approve", callback_data=f"v:ok:{rec_id}")
    kb.button(text="❌ Reject", callback_data=f"v:rej:{rec_id}")
    kb.adjust(2)
    return kb.as_markup()

def approved_record_kb(rec_id: int) -> InlineKeyboardMarkup:
    """Keyboard for approved records with feedback options"""
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Успешная операция", callback_data=f"fb:success:{rec_id}")
    kb.button(text="🚨 Мошенничество", callback_data=f"fb:fraud:{rec_id}")
    kb.adjust(1)
    return kb.as_markup()

def feedback_kb(rec_id: int) -> InlineKeyboardMarkup:
    """Keyboard for operation feedback after verification"""
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Успешная операция", callback_data=f"fb:success:{rec_id}")
    kb.button(text="🚨 Мошенничество", callback_data=f"fb:fraud:{rec_id}")
    kb.adjust(1)
    return kb.as_markup()

def record_text(rec: PaymentRecord) -> str:
    stats = get_feedback_stats(rec.id)
    feedback_info = ""
    if stats['total'] > 0:
        feedback_info = f"\nОтзывы: ✅{stats['success']} 🚨{stats['fraud']}"
    
    return (
        f"ID {rec.id}\n"
        f"User: @{rec.username or '-'} ({rec.user_id})\n"
        f"{rec.currency}/{rec.kind}\n"
        f"Value: {mask_value(rec.kind, rec.value)}\n"
        f"Status: {rec.status}{feedback_info}"
    )

def record_compact(rec: PaymentRecord) -> str:
    return f"ID {rec.id} | @{rec.username or '-'} | {rec.currency}/{rec.kind} | {mask_value(rec.kind, rec.value)} | {rec.status}"

@router.message(Command("verify"))
async def verify_cmd(m: Message, command: CommandObject):
    if not is_verifier(m.from_user.id):
        await m.answer("Недостаточно прав.")
        return
    if not command.args:
        await m.answer("Укажи ник: /verify @username")
        return
    username = command.args.strip()
    if username.startswith("@"):
        username = username[1:]
    records = list_by_username(username)
    if not records:
        await m.answer("Записей не найдено.")
        return
    # Send each record with action buttons
    sent = 0
    for rec in records[:15]:
        if rec.status == "pending":
            await m.answer(record_text(rec), reply_markup=verify_kb(rec.id))
        elif rec.status == "approved":
            await m.answer(record_text(rec), reply_markup=approved_record_kb(rec.id))
        else:
            await m.answer(record_text(rec))
        sent += 1
    if len(records) > sent:
        await m.answer(f"Показаны последние {sent} из {len(records)} записей.")

@router.message(Command("verify_id"))
async def verify_by_id(m: Message, command: CommandObject):
    if not is_verifier(m.from_user.id):
        await m.answer("Недостаточно прав.")
        return
    if not command.args or not command.args.strip().isdigit():
        await m.answer("Укажи ID: /verify_id 123")
        return
    rec = get_by_id(int(command.args.strip()))
    if not rec:
        await m.answer("Запись не найдена.")
        return
    
    if rec.status == "pending":
        await m.answer(record_text(rec), reply_markup=verify_kb(rec.id))
    elif rec.status == "approved":
        await m.answer(record_text(rec), reply_markup=approved_record_kb(rec.id))
    else:
        await m.answer(record_text(rec))

@router.message(Command("pending"))
async def pending_cmd(m: Message, command: CommandObject):
    if not is_verifier(m.from_user.id):
        await m.answer("Недостаточно прав.")
        return
    limit = 20
    if command.args and command.args.strip().isdigit():
        limit = max(1, min(50, int(command.args.strip())))
    recs = list_pending(limit)
    if not recs:
        await m.answer("Нет записей в статусе pending.")
        return
    for r in recs:
        await m.answer(record_text(r), reply_markup=verify_kb(r.id))

@router.message(Command("feedback_stats"))
async def feedback_stats_cmd(m: Message):
    """Show feedback statistics for verifiers"""
    if not is_verifier(m.from_user.id):
        await m.answer("Недостаточно прав.")
        return
    
    with closing(sqlite3.connect(DB_PATH)) as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT feedback_type, COUNT(*) 
            FROM operation_feedback 
            GROUP BY feedback_type
        """)
        stats = dict(cur.fetchall())
        
        total = sum(stats.values())
        success = stats.get('success', 0)
        fraud = stats.get('fraud', 0)
        
        if total == 0:
            await m.answer("Пока нет отзывов об операциях.")
            return
            
        success_rate = (success / total * 100) if total > 0 else 0
        fraud_rate = (fraud / total * 100) if total > 0 else 0
        
        await m.answer(
            f"📊 Статистика отзывов:\n\n"
            f"✅ Успешные операции: {success} ({success_rate:.1f}%)\n"
            f"🚨 Мошенничества: {fraud} ({fraud_rate:.1f}%)\n"
            f"📈 Всего отзывов: {total}"
        )

@router.callback_query(F.data.startswith("v:"))
async def verify_action(c: CallbackQuery):
    if not is_verifier(c.from_user.id):
        await c.answer("Нет прав", show_alert=True)
        return
    try:
        _, action, rec_id_s = c.data.split(":")
        rec_id = int(rec_id_s)
    except Exception:
        await c.answer("Некорректные данные", show_alert=True)
        return
    if action == "ok":
        ok = set_status(rec_id, "approved", c.from_user.id)
        msg = "Запись утверждена." if ok else "Не удалось изменить статус."
    else:
        ok = set_status(rec_id, "rejected", c.from_user.id)
        msg = "Запись отклонена." if ok else "Не удалось изменить статус."
    await c.answer(msg, show_alert=not ok)
    if ok:
        rec = get_by_id(rec_id)
        if rec:
            await c.message.edit_reply_markup(reply_markup=None)
            await c.message.edit_text(record_text(rec))
            # Send feedback request for approved records
            if action == "ok":
                await c.message.answer(
                    "Операция завершена. Оцените результат:",
                    reply_markup=feedback_kb(rec_id)
                )

@router.callback_query(F.data.startswith("fb:"))
async def feedback_action(c: CallbackQuery):
    try:
        _, feedback_type, rec_id_s = c.data.split(":")
        rec_id = int(rec_id_s)
    except Exception:
        await c.answer("Некорректные данные", show_alert=True)
        return
    
    ok = add_feedback(rec_id, feedback_type, c.from_user.id)
    if ok:
        if feedback_type == "success":
            msg = "✅ Отмечено как успешная операция"
        else:
            msg = "🚨 Отмечено как мошенничество"
        await c.answer(msg, show_alert=False)
        await c.message.edit_reply_markup(reply_markup=None)
        # Update the record text with new feedback stats
        rec = get_by_id(rec_id)
        if rec:
            await c.message.edit_text(record_text(rec))
    else:
        await c.answer("Вы уже оставили отзыв по этой записи", show_alert=True)

async def main():
    init_db()
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())

if __name__ == "__main__":
    asyncio.run(main())
