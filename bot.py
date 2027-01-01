"""Архиватор личных чатов. pip install -U aiogram ; задайте BOT_TOKEN и запустите."""
import asyncio, html, logging, os, re, sqlite3, time

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import BaseFilter, Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BotCommand, BotCommandScopeChat, FSInputFile, BufferedInputFile, BusinessConnection, BusinessMessagesDeleted, CallbackQuery,
                           InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice,
                           Message, PreCheckoutQuery)

DAY = 86400
# Значения по умолчанию. Менять их можно прямо в боте: /admin → Настройки
DEFAULTS = {"price": 399, "paid_days": 30, "trial_days": 7, "ref_target": 5, "ref_bonus": 14}
BASE = os.path.dirname(os.path.abspath(__file__))
DATA = "/data" if os.path.isdir("/data") else BASE  # на хостинге база лежит в /data и переживает обновления


def read_setting(env, filename):
    """Берёт значение из переменной окружения или из текстового файла рядом с bot.py."""
    if os.getenv(env):
        return os.environ[env].strip()
    path = os.path.join(BASE, filename)
    return open(path, encoding="utf-8").read().strip() if os.path.exists(path) else ""


SUPPORT_URL = read_setting("SUPPORT_URL", "support.txt") or "https://t.me/targedto"  # можно переопределить файлом support.txt
SUPPORT_HANDLE = "@" + SUPPORT_URL.rstrip("/").rsplit("/", 1)[-1]
# Прокси берётся из файла proxy.txt (например http://127.0.0.1:10809). Слово none = без прокси.
PROXY = read_setting("PROXY", "proxy.txt")  # на сервере прокси не нужен
if PROXY.lower() in ("none", "нет", "off"):
    PROXY = ""

# ID владельца (безлимитный доступ и админ-команды). Узнать свой ID: команда /myid в боте.
_admin = read_setting("ADMIN_ID", "admin.txt")
ADMIN_ID = int(_admin) if _admin.isdigit() else None


def check_proxy():
    """Проверяет, слушает ли прокси свой порт, и подсказывает, если нет."""
    import socket
    from urllib.parse import urlparse
    u = urlparse(PROXY)

    def is_open(port):
        try:
            socket.create_connection((u.hostname, port), timeout=0.5).close()
            return True
        except OSError:
            return False

    if is_open(u.port):
        return True
    print(f"!!! Прокси {PROXY} не отвечает: Happ выключен или порт другой.")
    found = [p for p in (1080, 2080, 7890, 7891, 7897, 8080, 10808, 10809, 10810, 10811, 20171, 20172) if is_open(p)]
    if found:
        print("    Открытые порты на этом компьютере:", ", ".join(map(str, found)))
        print("    Впишите один из них в файл proxy.txt, например: http://127.0.0.1:" + str(found[0]))
    else:
        print("    Ни один типичный порт не открыт. Включите Happ (кнопка питания, «Подключён») и запустите бота снова.")
    return False
# Картинка-баннер для /start: положите рядом с bot.py файл welcome.png (или welcome.jpg)
WELCOME_IMG = next((p for p in (os.path.join(BASE, n) for n in ("welcome.png", "welcome.jpg", "welcome.jpeg", "instruction.jpg"))
                    if os.path.exists(p)), None)
_welcome_file_id = None  # после первой отправки Telegram запоминает картинку, повторно загружать её не нужно
INSTRUCTION_VIDEO = os.path.join(BASE, "instruction.mp4")  # видео-инструкция (необязательно)  # положите картинку рядом с bot.py


def instruction_text(username):
    """Красивая инструкция по подключению. Тег бота нажимается и копируется."""
    return ("🔑 <b>Как подключить бота</b>\n\n"
            "1️⃣ Зайдите в <b>Настройки</b> Telegram\n"
            "2️⃣ В правом верхнем углу нажмите <b>«Изменить»</b>\n"
            "3️⃣ Откройте раздел <b>«Автоматизация чатов»</b>\n"
            f"4️⃣ Вставьте тег нашего бота: <code>@{username}</code>\n"
            "    <i>(нажмите на тег, чтобы скопировать)</i>\n\n"
            "Готово ✅")

db = sqlite3.connect(os.path.join(DATA, "archive.db"))
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, expires_at INTEGER NOT NULL,
  referrer_id INTEGER, referrals INTEGER NOT NULL DEFAULT 0,
  save_enabled INTEGER NOT NULL DEFAULT 1, save_media INTEGER NOT NULL DEFAULT 1,
  ref_counted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS connections(
  id TEXT PRIMARY KEY, owner_id INTEGER, notify_chat_id INTEGER, enabled INTEGER);
CREATE TABLE IF NOT EXISTS messages(
  owner_id INTEGER, chat_id INTEGER, message_id INTEGER,
  chat_name TEXT, sender_id INTEGER, sender_name TEXT,
  kind TEXT, text TEXT, file_id TEXT, date INTEGER, deleted INTEGER DEFAULT 0,
  PRIMARY KEY(owner_id, chat_id, message_id));
CREATE TABLE IF NOT EXISTS payments(
  charge_id TEXT PRIMARY KEY, user_id INTEGER, stars INTEGER, date INTEGER);
CREATE TABLE IF NOT EXISTS promos(
  code TEXT PRIMARY KEY, days INTEGER NOT NULL, max_uses INTEGER NOT NULL,
  used INTEGER NOT NULL DEFAULT 0, created_at INTEGER);
CREATE TABLE IF NOT EXISTS promo_uses(
  code TEXT, user_id INTEGER, date INTEGER, PRIMARY KEY(code, user_id));
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
""")


def ensure_column(table, col, decl):
    if col not in [r[1] for r in db.execute(f"PRAGMA table_info({table})")]:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


for _t, _c, _d in (("users", "banned", "INTEGER NOT NULL DEFAULT 0"),
                   ("users", "created_at", "INTEGER NOT NULL DEFAULT 0"),
                   ("payments", "refunded", "INTEGER NOT NULL DEFAULT 0"),
                   ("messages", "sender_username", "TEXT")):
    ensure_column(_t, _c, _d)
db.commit()
db.create_function("pylower", 1, lambda s: s.lower() if s else "")  # поиск без учёта регистра, в том числе для кириллицы
db.executescript("""
CREATE TABLE IF NOT EXISTS alert_words(owner_id INTEGER, word TEXT, PRIMARY KEY(owner_id, word));
CREATE TABLE IF NOT EXISTS edits(owner_id INTEGER, chat_id INTEGER, message_id INTEGER, PRIMARY KEY(owner_id, chat_id, message_id));
CREATE TABLE IF NOT EXISTS autoreply(owner_id INTEGER PRIMARY KEY, text TEXT, enabled INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS autoreply_log(owner_id INTEGER, chat_id INTEGER, last_ts INTEGER, PRIMARY KEY(owner_id, chat_id));
""")


def cfg(key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return int(row[0]) if row else DEFAULTS[key]
dp = Dispatcher()


def ensure_user(uid, referrer=None):
    """Создаёт пользователя с триалом. True, если он новый."""
    now = int(time.time())
    with db:
        return db.execute("INSERT OR IGNORE INTO users(id, expires_at, referrer_id, created_at) VALUES(?,?,?,?)",
                          (uid, now + cfg("trial_days") * DAY, referrer, now)).rowcount == 1


def extend(uid, days):
    with db:
        db.execute("UPDATE users SET expires_at = MAX(expires_at, ?) + ? WHERE id=?",
                   (int(time.time()), days * DAY, uid))


def active(uid):
    if ADMIN_ID is not None and uid == ADMIN_ID:
        return True
    row = db.execute("SELECT expires_at, banned FROM users WHERE id=?", (uid,)).fetchone()
    return bool(row) and not row["banned"] and row["expires_at"] > time.time()


def save_connection(c: BusinessConnection):
    ensure_user(c.user.id)
    with db:
        db.execute("INSERT OR REPLACE INTO connections VALUES(?,?,?,?)",
                   (c.id, c.user.id, c.user_chat_id, int(c.is_enabled)))


async def connection(bot: Bot, cid: str):
    query = "SELECT * FROM connections WHERE id=?"
    row = db.execute(query, (cid,)).fetchone()
    if not row:
        save_connection(await bot.get_business_connection(cid))
        row = db.execute(query, (cid,)).fetchone()
    return row if row["enabled"] and active(row["owner_id"]) else None


def settings(uid):
    return db.execute("SELECT save_enabled, save_media FROM users WHERE id=?", (uid,)).fetchone() \
        or {"save_enabled": 1, "save_media": 1}


def extract(m: Message):
    if m.photo:
        return "photo", m.photo[-1].file_id
    for kind in ("voice", "video_note", "video", "animation", "audio", "document", "sticker"):
        if obj := getattr(m, kind):
            return kind, obj.file_id
    return ("text" if m.text else "other"), None


def store(owner, m: Message):
    kind, file_id = extract(m)
    if not settings(owner)["save_media"]:
        file_id = None
    sender = m.from_user
    with db:
        db.execute("INSERT OR REPLACE INTO messages(owner_id, chat_id, message_id, chat_name, sender_id, sender_name, "
                   "sender_username, kind, text, file_id, date, deleted) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
                   (owner, m.chat.id, m.message_id, m.chat.full_name,
                    sender.id if sender else m.chat.id,
                    sender.full_name if sender else m.chat.full_name,
                    (sender.username if sender else m.chat.username) or "",
                    kind, m.text or m.caption or "", file_id, int(m.date.timestamp())))


async def send_saved(bot: Bot, to: int, row, header: str):
    body = f"{header}\n{label(row)}: {row['text'] or '[' + row['kind'] + ']'}"
    await bot.send_message(to, body[:4096])
    if row["file_id"]:
        await getattr(bot, f"send_{row['kind']}")(to, row["file_id"])


KIND_NAMES = {"photo": "Фото", "voice": "Голосовое сообщение", "video": "Видео", "video_note": "Видеосообщение",
              "animation": "GIF", "audio": "Аудио", "document": "Файл", "sticker": "Стикер"}
NO_CAPTION = {"video_note", "sticker"}  # у этих типов в Telegram нет подписи


def esc(text):
    return html.escape(text or "")


def person(uid, name, username=None):
    # username: None = неизвестен (старая запись), "" = у человека его нет
    tag = "" if username is None else (f" @{esc(username)}" if username else " (нет username)")
    return f'<a href="tg://user?id={uid}">{esc(name)}</a> [{uid}]{tag}'


def label(row):
    """Имя и @username из сохранённой записи (обычный текст, без HTML)."""
    u = row["sender_username"]
    return f"{row['sender_name']} @{u}" if u else row["sender_name"]


def quote(text, limit=1500):
    text = text or ""
    return f"<blockquote>{esc(text[:limit] + ('…' if len(text) > limit else ''))}</blockquote>"


def deleted_text(row, foot, limit=1500, owner_id=None):
    if owner_id is not None and row["sender_id"] == owner_id:  # удалили вы сами
        parts = [f"Вы удалили сообщение в чате «{esc(row['chat_name'])}»", ""]
    else:
        parts = [f"{person(row['sender_id'], row['sender_name'], row['sender_username'])} удалил(а) сообщение", ""]
    if row["kind"] in KIND_NAMES:
        parts.append(f"📎 {KIND_NAMES[row['kind']]}")
    if row["text"]:
        parts += ["Текст:", quote(row["text"], limit)]
    return "\n".join(parts + ["", foot])


def edited_text(old, new, foot, limit=1500):
    return "\n".join([f"{person(old['sender_id'], old['sender_name'], old['sender_username'])} изменил(а) сообщение", "",
                      "Было:", quote(old["text"] or "—", limit), "",
                      "Стало:", quote(new or "—", limit), "", foot])


async def notify_deleted(bot: Bot, to: int, row, owner_id=None):
    foot = "@" + (await bot.me()).username
    text = deleted_text(row, foot, owner_id=owner_id)
    if len(text) > 4000:
        text = deleted_text(row, foot, 500, owner_id)
    send = getattr(bot, f"send_{row['kind']}", None) if row["file_id"] else None
    try:
        if send and row["kind"] not in NO_CAPTION and len(text) <= 1024:
            return await send(to, row["file_id"], caption=text, parse_mode="HTML")  # медиа и подпись одним сообщением
        await bot.send_message(to, text, parse_mode="HTML")
        if send:
            await send(to, row["file_id"])
    except TelegramBadRequest:  # запасной вариант без форматирования
        await bot.send_message(to, f"{label(row)} [{row['sender_id']}] удалил(а) сообщение\n\n{row['text'] or ''}"[:4096])


async def notify_edited(bot: Bot, to: int, old, new: str):
    foot = "@" + (await bot.me()).username
    text = edited_text(old, new, foot)
    if len(text) > 4000:
        text = edited_text(old, new, foot, 600)
    try:
        await bot.send_message(to, text, parse_mode="HTML")
    except TelegramBadRequest:
        await bot.send_message(to, f"{label(old)} [{old['sender_id']}] изменил(а) сообщение\nБыло: {old['text']}\nСтало: {new}"[:4096])


def find(owner, chat_id, message_id):
    return db.execute("SELECT * FROM messages WHERE owner_id=? AND chat_id=? AND message_id=?",
                      (owner, chat_id, message_id)).fetchone()


@dp.business_connection()
async def on_connection(c: BusinessConnection, bot: Bot):
    save_connection(c)
    if not c.is_enabled:
        return
    await bot.send_message(c.user_chat_id, "Бот подключён ✅")
    me = db.execute("SELECT referrer_id, ref_counted FROM users WHERE id=?", (c.user.id,)).fetchone()
    if me and me["referrer_id"] and not me["ref_counted"]:
        with db:
            db.execute("UPDATE users SET ref_counted=1 WHERE id=?", (c.user.id,))
            db.execute("UPDATE users SET referrals = referrals + 1 WHERE id=?", (me["referrer_id"],))
        n = db.execute("SELECT referrals FROM users WHERE id=?", (me["referrer_id"],)).fetchone()["referrals"]
        if n % cfg("ref_target") == 0:
            extend(me["referrer_id"], cfg("ref_bonus"))
            await bot.send_message(me["referrer_id"],
                                   f"🎉 {cfg('ref_target')} друзей подключили бота: +{cfg('ref_bonus')} дней доступа.")


@dp.business_message()
async def on_message(m: Message, bot: Bot):
    conn = await connection(bot, m.business_connection_id)
    if not conn:
        return
    if m.from_user and m.from_user.id == conn["owner_id"]:  # пишет сам владелец
        if (conn["owner_id"], m.chat.id) in anim_busy:      # идёт анимация: её кадры не сохраняем
            return
        cmd = parse_anim(m.text) if m.text else None
        if cmd:
            return await start_anim(bot, conn, m, *cmd)
    if settings(conn["owner_id"])["save_enabled"]:
        store(conn["owner_id"], m)
    if m.from_user and m.from_user.id != conn["owner_id"] and not m.from_user.is_bot:  # пишет собеседник
        await check_alerts(bot, conn, m)
        await maybe_autoreply(bot, conn, m)


@dp.edited_business_message()
async def on_edit(m: Message, bot: Bot):
    if not (conn := await connection(bot, m.business_connection_id)):
        return
    if m.from_user and m.from_user.id == conn["owner_id"] and (conn["owner_id"], m.chat.id) in anim_busy:
        return  # правки самой анимации не считаем
    old = find(conn["owner_id"], m.chat.id, m.message_id)
    new = m.text or m.caption or ""
    if settings(conn["owner_id"])["save_enabled"]:
        store(conn["owner_id"], m)
    if old and old["text"] != new:
        with db:
            db.execute("INSERT OR IGNORE INTO edits VALUES(?,?,?)", (conn["owner_id"], m.chat.id, m.message_id))
    if old and old["text"] != new and old["sender_id"] != conn["owner_id"]:
        await notify_edited(bot, conn["notify_chat_id"], old, new)


@dp.deleted_business_messages()
async def on_delete(e: BusinessMessagesDeleted, bot: Bot):
    if not (conn := await connection(bot, e.business_connection_id)):
        return
    # Telegram присылает только ID: текст берём из своей базы
    rows = [r for i in e.message_ids if (r := find(conn["owner_id"], e.chat.id, i))]
    with db:
        for r in rows:
            db.execute("UPDATE messages SET deleted=1 WHERE owner_id=? AND chat_id=? AND message_id=?",
                       (r["owner_id"], r["chat_id"], r["message_id"]))
    if len(rows) > 5:  # очистка чата: не заваливаем уведомлениями
        foot = "@" + (await bot.me()).username
        await bot.send_message(conn["notify_chat_id"],
                               f"🗑 В чате «{esc(rows[0]['chat_name'])}» удалено сообщений: {len(rows)}\n\n"
                               f"Посмотреть: /history\n\n{foot}", parse_mode="HTML")
        return
    for r in rows:  # и удаления собеседника, и ваши собственные
        await notify_deleted(bot, conn["notify_chat_id"], r, conn["owner_id"])


def menu_kb(uid):
    dot = "🟢 Вкл" if settings(uid)["save_enabled"] else "🔴 Выкл"

    def b(t, d):
        return InlineKeyboardButton(text=t, callback_data=d)

    kb = [
        [b("🔑 Подключить", "how"), b("🥳 Доступ", "access")],
        [b("👥 Рефералы", "refs"), b("⚙️ Настройки", "settings")],
        [b(f"📥 Сохранение чатов: {dot}", "toggle")],
    ]
    if SUPPORT_URL.startswith("https://"):
        kb.append([InlineKeyboardButton(text="👨‍💻 Поддержка", url=SUPPORT_URL)])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def days_word(n):
    """1 день, 2 дня, 5 дней."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "дня"
    return "дней"


def get_text(key, default=None):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_text(key, value):
    with db:
        db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)", (key, value))


def del_text(key):
    with db:
        db.execute("DELETE FROM settings WHERE key=?", (key,))


def default_welcome_text():
    """Текст под картинкой в /start. Цена, триал и условия рефералов берутся из настроек (/admin)."""
    return (
        "👋 <b>Добро пожаловать в Архив переписок!</b>\n\n"
        "Бот сохраняет ваши личные чаты и сообщает, когда собеседник что-то удалил или изменил.\n\n"
        "<b>Что умеет:</b>\n"
        "🗑 Присылает удалённые сообщения\n"
        "✏️ Показывает, что было до правки и что стало\n"
        "📸 Сохраняет фото, видео, голосовые и файлы\n"
        "🗂 Хранит архив переписок: команда /history\n\n"
        "<b>Как подключить:</b>\n"
        "Нажмите кнопку «🔑 Как подключить бота» ниже, там короткая инструкция из 4 шагов.\n\n"
        "<b>Доступ:</b>\n"
        + (f"🎁 Бесплатный период: {cfg('trial_days')} {days_word(cfg('trial_days'))}\n" if cfg("trial_days") else "") +
        f"⭐ Подписка: {cfg('price')} Stars за {cfg('paid_days')} {days_word(cfg('paid_days'))}\n"
        "🎟 Есть промокод? Отправьте /promo КОД\n\n"
        f"<blockquote>🎁 <b>Оплата NFT-подарком</b>\nХотите оплатить подписку NFT-подарком? Напишите в поддержку ({SUPPORT_HANDLE}): "
        "обсудим ваш подарок и скажем, сколько дней доступа вы за него получите.</blockquote>\n\n"
        "<b>Рефералы:</b>\n"
        f"👥 Пригласите {cfg('ref_target')} друзей по своей ссылке (кнопка «Мои рефералы»). "
        f"Когда они подключат бота, вы получите +{cfg('ref_bonus')} {days_word(cfg('ref_bonus'))} бесплатно.")


PLACEHOLDERS = "{price} цена, {paid_days} дней за оплату, {trial_days} дней триала, {ref_target} друзей для бонуса, {ref_bonus} дней бонуса, {support} тег поддержки"


def welcome_text():
    """Свой текст из админ-панели (с автоподстановкой цифр) или стандартный."""
    custom = get_text("welcome_text")
    if not custom:
        return default_welcome_text()
    values = {"{price}": cfg("price"), "{paid_days}": cfg("paid_days"), "{trial_days}": cfg("trial_days"),
              "{ref_target}": cfg("ref_target"), "{ref_bonus}": cfg("ref_bonus"), "{support}": SUPPORT_HANDLE}
    for key, value in values.items():
        custom = custom.replace(key, str(value))
    return custom


def access_line(uid):
    """Строка про остаток доступа конкретного пользователя (считается заново при каждом показе)."""
    if ADMIN_ID is not None and uid == ADMIN_ID:
        return "♾ Ваш доступ: безлимитный (владелец)"
    row = db.execute("SELECT expires_at FROM users WHERE id=?", (uid,)).fetchone()
    left = (row["expires_at"] if row else 0) - time.time()
    if left <= 0:
        return "⌛ Ваш доступ закончился. Продлить: /buy"
    if left < DAY:
        hours = int(left // 3600) + 1
        return f"⚠️ Ваш доступ: осталось около {hours} ч. Продлить: /buy (до {fmt_local(time.time() + left)})"
    days = int(left // DAY) + (1 if left % DAY else 0)
    icon = "⚠️" if days <= 3 else "⏳"  # за 3 дня до конца — мягкое напоминание продлить
    tail = " Продлить: /buy" if days <= 3 else ""
    return f"{icon} Ваш доступ: осталось {days} {days_word(days)}.{tail} (до {fmt_local(time.time() + left)})"


def holiday_banner():
    """Новогодняя строка сама появляется с 20 декабря по 10 января (по Москве) и сама пропадает после."""
    md = time.gmtime(time.time() + TZ_OFFSET * 3600)[1:3]  # (месяц, день)
    return "🎄 С Новым годом! 🎄\n\n" if md >= (12, 20) or md <= (1, 10) else ""


async def send_welcome(m: Message, uid: int):
    """Приветствие: фото + текст + кнопки меню. Используется в /start и в предпросмотре админки."""
    global _welcome_file_id
    ensure_user(uid)  # на случай предпросмотра у владельца, который ещё не писал /start
    text, kb = holiday_banner() + welcome_text() + "\n\n" + access_line(uid), menu_kb(uid)
    custom = get_text("welcome_photo")  # file_id из админки, "-" = без фото, нет записи = файл welcome.png
    if custom == "-":
        photo = None
    elif custom:
        photo = custom
    else:
        photo = _welcome_file_id or (FSInputFile(WELCOME_IMG) if WELCOME_IMG else None)
    if photo:
        try:
            if len(text) <= 1024:  # подпись к фото в Telegram не длиннее 1024 символов
                sent = await m.answer_photo(photo, caption=text, parse_mode="HTML", reply_markup=kb)
            else:  # длинный текст: фото отдельно, текст с кнопками сразу под ним
                sent = await m.answer_photo(photo)
                await m.answer(text, parse_mode="HTML", reply_markup=kb)
            if not custom:
                _welcome_file_id = sent.photo[-1].file_id
            return
        except Exception:  # фото не отправилось: пользователь всё равно получит текст и меню
            logging.exception("Не удалось отправить картинку приветствия")
    try:
        await m.answer(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:  # на случай сломанной разметки в своём тексте
        await m.answer(re.sub(r"<[^>]+>", "", text), reply_markup=kb)


@dp.message(CommandStart())
async def start(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()  # выходим из любого ожидания ответа
    arg = (command.args or "").removeprefix("ref_")
    ref = int(arg) if arg.isdigit() and int(arg) != m.from_user.id else None
    ensure_user(m.from_user.id, ref)
    await send_welcome(m, m.from_user.id)


@dp.callback_query(F.data == "how")
async def cb_how(q: CallbackQuery, bot: Bot):
    await q.answer()
    text = instruction_text((await bot.me()).username)
    if os.path.exists(INSTRUCTION_VIDEO):
        await q.message.answer_video(FSInputFile(INSTRUCTION_VIDEO), caption=text, parse_mode="HTML", reply_markup=back_kb())
    else:
        await q.message.answer(text, parse_mode="HTML", reply_markup=back_kb())


def back_kb(extra=None):
    """Клавиатура с кнопкой «В главное меню» (и дополнительными рядами сверху)."""
    return InlineKeyboardMarkup(inline_keyboard=(extra or []) + [[InlineKeyboardButton(text="⬅️ В главное меню", callback_data="back_main")]])


@dp.callback_query(F.data == "back_main")
async def cb_back_main(q: CallbackQuery):
    await q.answer()
    try:
        await q.message.delete()
    except Exception:  # сообщение старше 48 часов Telegram не даёт удалить
        pass
    await q.message.answer("📋 Главное меню", reply_markup=menu_kb(q.from_user.id))


@dp.callback_query(F.data == "access")
async def cb_access(q: CallbackQuery):
    await q.answer()
    if ADMIN_ID is not None and q.from_user.id == ADMIN_ID:
        return await q.message.answer("♾ Безлимитный доступ (владелец)", reply_markup=back_kb())
    text = access_line(q.from_user.id) + "\n\nЕсть промокод? Отправьте: /promo КОД"
    await q.message.answer(text, reply_markup=back_kb([[InlineKeyboardButton(text=f"⭐ Продлить ({cfg('price')} Stars)", callback_data="buy")]]))


@dp.callback_query(F.data == "buy")
async def cb_buy(q: CallbackQuery):
    await q.answer()
    await send_invoice(q.message, q.from_user.id)


@dp.callback_query(F.data == "refs")
async def cb_refs(q: CallbackQuery, bot: Bot):
    await q.answer()
    n = db.execute("SELECT referrals FROM users WHERE id=?", (q.from_user.id,)).fetchone()["referrals"]
    me = await bot.me()
    await q.message.answer(f"Приглашено (подключили бота): {n}\nДо бонуса +{cfg('ref_bonus')} дней: {cfg('ref_target') - n % cfg('ref_target')}\n"
                           f"Ваша ссылка: https://t.me/{me.username}?start=ref_{q.from_user.id}", reply_markup=back_kb())


async def refresh_menu(q: CallbackQuery):
    try:
        await q.message.edit_reply_markup(reply_markup=menu_kb(q.from_user.id))
    except Exception:  # сообщение могло не измениться
        pass


@dp.callback_query(F.data == "toggle")
async def cb_toggle(q: CallbackQuery):
    with db:
        db.execute("UPDATE users SET save_enabled = 1 - save_enabled WHERE id=?", (q.from_user.id,))
    await q.answer("Сохранение " + ("включено" if settings(q.from_user.id)["save_enabled"] else "выключено"))
    await refresh_menu(q)


def settings_kb(uid):
    mark = "🟢" if settings(uid)["save_media"] else "🔴"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🖼 Сохранять медиа | {mark}", callback_data="toggle_media")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back")]])


@dp.callback_query(F.data == "settings")
async def cb_settings(q: CallbackQuery):
    await q.answer()
    await q.message.edit_reply_markup(reply_markup=settings_kb(q.from_user.id))


@dp.callback_query(F.data == "toggle_media")
async def cb_toggle_media(q: CallbackQuery):
    with db:
        db.execute("UPDATE users SET save_media = 1 - save_media WHERE id=?", (q.from_user.id,))
    await q.answer()
    await q.message.edit_reply_markup(reply_markup=settings_kb(q.from_user.id))


@dp.callback_query(F.data == "back")
async def cb_back(q: CallbackQuery):
    await q.answer()
    await refresh_menu(q)


PROMO_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # без похожих символов (0/O, 1/I)
promo_fails = {}  # защита от подбора кодов: user_id -> (число неудач, время первой неудачи)


def make_code():
    import secrets
    return "NX-" + "".join(secrets.choice(PROMO_ALPHABET) for _ in range(6))


def is_admin(m: Message):
    return ADMIN_ID is not None and m.from_user.id == ADMIN_ID


@dp.message(Command("myid"))
async def my_id(m: Message):
    await m.answer(f"Ваш Telegram ID: {m.from_user.id}")


@dp.message(Command("promo"))
async def promo(m: Message, command: CommandObject):
    uid = m.from_user.id
    code = (command.args or "").strip().upper()
    if not code:
        return await m.answer("Отправьте промокод так: /promo ВАШ_КОД")
    fails, since = promo_fails.get(uid, (0, 0))
    if time.time() - since > 3600:  # блокировка действует час
        fails = 0
    if fails >= 10:
        return await m.answer("Слишком много неверных попыток. Попробуйте через час.")
    ensure_user(uid)
    row = db.execute("SELECT * FROM promos WHERE code=?", (code,)).fetchone()
    if not row or row["used"] >= row["max_uses"]:
        promo_fails[uid] = (fails + 1, since if fails else time.time())
        return await m.answer("❌ Код не найден или уже использован.")
    if db.execute("SELECT 1 FROM promo_uses WHERE code=? AND user_id=?", (code, uid)).fetchone():
        return await m.answer("Вы уже активировали этот код.")
    with db:
        db.execute("INSERT INTO promo_uses VALUES(?,?,?)", (code, uid, int(time.time())))
        db.execute("UPDATE promos SET used = used + 1 WHERE code=?", (code,))
    extend(uid, row["days"])
    await m.answer(f"🎁 Промокод активирован: +{row['days']} дн. доступа!")


@dp.message(Command("newpromo"))
async def new_promo(m: Message, command: CommandObject):
    if not is_admin(m):
        return
    parts = (command.args or "").split()
    try:
        days = int(parts[0])
        uses = int(parts[1]) if len(parts) > 1 else 1
        count = int(parts[2]) if len(parts) > 2 else 1
        assert 1 <= days <= 3650 and 1 <= uses <= 100000 and 1 <= count <= 50
    except (ValueError, IndexError, AssertionError):
        return await m.answer("Формат: /newpromo ДНИ [АКТИВАЦИЙ] [СКОЛЬКО КОДОВ]\n"
                              "Примеры:\n/newpromo 10 — один код на 10 дней\n"
                              "/newpromo 30 1 5 — пять одноразовых кодов на 30 дней\n"
                              "/newpromo 20 100 — один код на 20 дней для 100 человек")
    codes = []
    with db:
        while len(codes) < count:
            code = make_code()
            if db.execute("INSERT OR IGNORE INTO promos(code, days, max_uses, used, created_at) VALUES(?,?,?,0,?)",
                          (code, days, uses, int(time.time()))).rowcount:
                codes.append(code)
    await m.answer(f"Коды на {days} дн., активаций на код: {uses}\n\n" + "\n".join(codes))


@dp.message(Command("promos"))
async def list_promos(m: Message):
    if not is_admin(m):
        return
    rows = db.execute("SELECT * FROM promos ORDER BY created_at DESC LIMIT 60").fetchall()
    if not rows:
        return await m.answer("Промокодов пока нет. Создать: /newpromo 10")
    text = "\n".join(f"{r['code']} — {r['days']} дн., {r['used']}/{r['max_uses']}" for r in rows)
    await m.answer(("Код — срок, использовано/лимит\n" + text)[:4096])


@dp.message(Command("delpromo"))
async def del_promo(m: Message, command: CommandObject):
    if not is_admin(m):
        return
    code = (command.args or "").strip().upper()
    with db:
        n = db.execute("DELETE FROM promos WHERE code=?", (code,)).rowcount
    await m.answer("Удалён." if n else "Такого кода нет.")


def history_view(uid):
    if not active(uid):
        return "Доступ закончился. Оплатить: /buy", back_kb()
    chats = db.execute("SELECT chat_id, chat_name, MAX(date) d FROM messages WHERE owner_id=? "
                       "GROUP BY chat_id ORDER BY d DESC LIMIT 20", (uid,)).fetchall()
    if not chats:
        return "Архив пока пуст.", back_kb()
    rows = [[InlineKeyboardButton(text=c["chat_name"], callback_data=f"chat:{c['chat_id']}")] for c in chats]
    return "🗂 Выберите чат:", back_kb(rows)


@dp.message(Command("history"))
async def history(m: Message):
    text, kb = history_view(m.from_user.id)
    await m.answer(text, reply_markup=kb)


@dp.callback_query(F.data == "hist")
async def cb_hist(q: CallbackQuery):
    await q.answer()
    text, kb = history_view(q.from_user.id)
    try:
        await q.message.edit_text(text, reply_markup=kb)
    except Exception:
        await q.message.answer(text, reply_markup=kb)


@dp.callback_query(F.data.startswith("chat:"))
async def show_chat(q: CallbackQuery, bot: Bot):
    await q.answer()
    if not active(q.from_user.id):
        return await q.message.answer("Доступ закончился. Оплатить: /buy", reply_markup=back_kb())
    rows = db.execute("SELECT * FROM messages WHERE owner_id=? AND chat_id=? ORDER BY message_id DESC LIMIT 10",
                      (q.from_user.id, int(q.data.split(":")[1]))).fetchall()
    for r in reversed(rows):
        await send_saved(bot, q.from_user.id, r, "🗑 удалено" if r["deleted"] else "💬")
    chat_id = int(q.data.split(":")[1])
    await bot.send_message(q.from_user.id, "Показаны последние 10 сообщений.",
                           reply_markup=back_kb([[InlineKeyboardButton(text="📄 Экспорт всей переписки", callback_data=f"exp:{chat_id}")],
                                                 [InlineKeyboardButton(text="🗂 К списку чатов", callback_data="hist")]]))


@dp.message(Command("buy"))
async def buy(m: Message):
    await send_invoice(m, m.from_user.id)


async def send_invoice(m: Message, uid: int):
    ensure_user(uid)
    await m.answer_invoice(title="Подписка", description=f"{cfg('paid_days')} дней доступа. Оплата не возвращается.", payload="sub30",
                           currency="XTR", provider_token="",
                           prices=[LabeledPrice(label="Подписка", amount=cfg("price"))])


@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    row = db.execute("SELECT banned FROM users WHERE id=?", (q.from_user.id,)).fetchone()
    await q.answer(ok=q.invoice_payload == "sub30" and not (row and row["banned"]))


@dp.message(F.successful_payment)
async def paid(m: Message, bot: Bot):
    p = m.successful_payment
    with db:
        new = db.execute("INSERT OR IGNORE INTO payments(charge_id, user_id, stars, date) VALUES(?,?,?,?)",
                         (p.telegram_payment_charge_id, m.from_user.id, p.total_amount, int(time.time()))).rowcount
    if new:
        extend(m.from_user.id, cfg("paid_days"))
        await m.answer("Оплата получена, спасибо!")
        if ADMIN_ID is not None:
            try:
                await bot.send_message(ADMIN_ID, f"💰 Оплата: {p.total_amount}⭐ от {m.from_user.full_name} (ID {m.from_user.id})")
            except Exception:
                pass


@dp.message(Command("paysupport"))
async def pay_support(m: Message):
    contact = f"\nПоддержка: {SUPPORT_URL}" if SUPPORT_URL.startswith("https://") else ""
    await m.answer("Оплата подписки не возвращается: первые дни бота бесплатны, чтобы вы могли всё проверить. "
                   "Если оплатили, а доступ не появился, или списание прошло по ошибке, напишите в поддержку, разберёмся." + contact)


# ======================================================================
#                           АДМИН-ПАНЕЛЬ  (/admin)
# Видна и доступна только владельцу (ADMIN_ID). Содержимое чужих
# переписок в панели НЕ показывается: только счётчики и управление доступом.
# ======================================================================
class IsAdmin(BaseFilter):
    async def __call__(self, event) -> bool:
        user = getattr(event, "from_user", None)
        return bool(user) and ADMIN_ID is not None and user.id == ADMIN_ID


class Adm(StatesGroup):
    broadcast = State()
    find_user = State()
    promo_params = State()
    setting = State()
    welcome_photo = State()
    welcome_text = State()


SETTING_NAMES = {"price": "Цена подписки (Stars)", "paid_days": "Дней доступа за оплату",
                 "trial_days": "Дней бесплатного триала", "ref_target": "Друзей для бонуса",
                 "ref_bonus": "Дней бонуса за друзей"}
SETTING_LIMITS = {"price": (1, 100000), "paid_days": (1, 3650), "trial_days": (0, 365),
                  "ref_target": (1, 1000), "ref_bonus": (0, 3650)}
AUDIENCES = {"all": "1=1", "active": "expires_at > {now}", "expired": "expires_at <= {now}"}
broadcast_running = False
bg_tasks = set()


def btn(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def kb_of(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_kb():
    return kb_of([[btn("📊 Статистика", "adm:stats"), btn("📢 Рассылка", "adm:bc")],
                  [btn("🎁 Промокоды", "adm:promo"), btn("👤 Пользователи", "adm:users")],
                  [btn("💰 Платежи", "adm:pay"), btn("⚙️ Настройки", "adm:cfg")],
                  [btn("👋 Приветствие", "adm:welcome"), btn("💾 Бэкап базы", "adm:backup")],
                  [btn("📝 Опрос за бесплатные дни", "sv:menu")]])


def back_row():
    return [btn("⬅️ В админ-панель", "adm:menu")]


def fmt_date(ts):
    return time.strftime("%d.%m.%Y %H:%M", time.localtime(ts))


def one(sql, *args):
    return db.execute(sql, args).fetchone()[0]


async def show(q: CallbackQuery, text, kb=None):
    try:
        await q.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            await q.message.answer(text, reply_markup=kb)


def audience_ids(kind):
    cond = AUDIENCES[kind].format(now=int(time.time()))
    return [r[0] for r in db.execute(f"SELECT id FROM users WHERE banned=0 AND {cond}")]


def stats_text():
    now = int(time.time())
    total = one("SELECT COUNT(*) FROM users")
    active_n = one("SELECT COUNT(*) FROM users WHERE banned=0 AND expires_at > ?", now)
    stars = one("SELECT COALESCE(SUM(stars),0) FROM payments WHERE refunded=0")
    return (
        "📊 Статистика\n\n"
        f"👥 Пользователей всего: {total}\n"
        f"✅ С доступом сейчас: {active_n}\n"
        f"⌛ Доступ истёк: {one('SELECT COUNT(*) FROM users WHERE expires_at <= ?', now)}\n"
        f"⛔ Забанено: {one('SELECT COUNT(*) FROM users WHERE banned=1')}\n"
        f"🆕 Новых за 24 ч / 7 дн: {one('SELECT COUNT(*) FROM users WHERE created_at > ?', now - DAY)}"
        f" / {one('SELECT COUNT(*) FROM users WHERE created_at > ?', now - 7 * DAY)}\n"
        f"🔗 Подключили бота: {one('SELECT COUNT(DISTINCT owner_id) FROM connections WHERE enabled=1')}\n"
        f"🤝 Приглашено друзей: {one('SELECT COALESCE(SUM(referrals),0) FROM users')}\n\n"
        f"💬 Сообщений в архивах: {one('SELECT COUNT(*) FROM messages')}\n"
        f"🗑 Из них удалённых собеседниками: {one('SELECT COUNT(*) FROM messages WHERE deleted=1')}\n\n"
        f"💰 Платежей: {one('SELECT COUNT(*) FROM payments WHERE refunded=0')} на {stars}⭐ (≈ ${stars * 0.013:.0f})\n"
        f"🎁 Активаций промокодов: {one('SELECT COUNT(*) FROM promo_uses')}")


def user_card(uid):
    u = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not u:
        return None
    left = u["expires_at"] - int(time.time())
    if uid == ADMIN_ID:
        access = "♾ владелец"
    elif left > 0:
        access = f"до {fmt_date(u['expires_at'])} (ещё {left // DAY + 1} дн.)"
    else:
        access = "истёк"
    paid_n, paid_sum = db.execute("SELECT COUNT(*), COALESCE(SUM(stars),0) FROM payments "
                                  "WHERE user_id=? AND refunded=0", (uid,)).fetchone()
    text = (f"👤 Пользователь {uid}\n\n"
            f"Регистрация: {fmt_date(u['created_at']) if u['created_at'] else 'неизвестно'}\n"
            f"Доступ: {access}\n"
            f"Статус: {'⛔ забанен' if u['banned'] else '✅ ок'}\n"
            f"Подключений бота: {one('SELECT COUNT(*) FROM connections WHERE owner_id=? AND enabled=1', uid)}\n"
            f"Сообщений в архиве: {one('SELECT COUNT(*) FROM messages WHERE owner_id=?', uid)}\n"
            f"Приглашено друзей: {u['referrals']}; пригласил: {u['referrer_id'] or '—'}\n"
            f"Платежей: {paid_n} на {paid_sum}⭐\n\n"
            "Содержимое переписок в админ-панели недоступно.")
    kb = kb_of([[btn("+7 дн", f"adm:uadd:{uid}:7"), btn("+30 дн", f"adm:uadd:{uid}:30"),
                 btn("+90 дн", f"adm:uadd:{uid}:90")],
                [btn("✅ Разбанить" if u["banned"] else "⛔ Забанить", f"adm:uban:{uid}"),
                 btn("🗑 Обнулить доступ", f"adm:ureset:{uid}")],
                back_row()])
    return text, kb


def parse_promo_args(text):
    """'ДНИ [АКТИВАЦИЙ] [КОЛИЧЕСТВО]' -> (days, uses, count) или None."""
    try:
        parts = text.split()
        days = int(parts[0])
        uses = int(parts[1]) if len(parts) > 1 else 1
        count = int(parts[2]) if len(parts) > 2 else 1
        assert 1 <= days <= 3650 and 1 <= uses <= 100000 and 1 <= count <= 50
        return days, uses, count
    except (ValueError, IndexError, AssertionError):
        return None


def create_promos(days, uses, count):
    codes = []
    with db:
        while len(codes) < count:
            code = make_code()
            if db.execute("INSERT OR IGNORE INTO promos(code, days, max_uses, used, created_at) VALUES(?,?,?,0,?)",
                          (code, days, uses, int(time.time()))).rowcount:
                codes.append(code)
    return codes


async def do_broadcast(bot: Bot, ids, chat_id, msg_id):
    global broadcast_running
    ok = blocked = failed = 0
    try:
        for uid in ids:
            for _ in range(2):  # вторая попытка, если Telegram попросил подождать
                try:
                    await bot.copy_message(uid, chat_id, msg_id)
                    ok += 1
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                    continue
                except TelegramForbiddenError:
                    blocked += 1
                except Exception:
                    failed += 1
                break
            else:
                failed += 1
            await asyncio.sleep(0.05)  # ~20 сообщений/сек, лимит Telegram — 30
    finally:
        broadcast_running = False
    await bot.send_message(ADMIN_ID, f"📢 Рассылка завершена\n✅ Доставлено: {ok}\n"
                                     f"🚫 Заблокировали бота: {blocked}\n⚠️ Ошибок: {failed}")


@dp.message(Command("admin"), IsAdmin())
async def admin_cmd(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("🛠 Админ-панель", reply_markup=admin_kb())


@dp.message(Command("cancel"), IsAdmin())
async def admin_cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отменено.", reply_markup=admin_kb())


@dp.message(Command("user"), IsAdmin())
async def user_cmd(m: Message, command: CommandObject):
    arg = (command.args or "").strip()
    card = user_card(int(arg)) if arg.isdigit() else None
    if not card:
        return await m.answer("Формат: /user ID — такого пользователя нет в базе.")
    await m.answer(card[0], reply_markup=card[1])


@dp.callback_query(F.data.startswith("adm:"), IsAdmin())
async def adm_cb(q: CallbackQuery, state: FSMContext, bot: Bot):
    global broadcast_running
    await q.answer()
    p = q.data.split(":")
    act = p[1]

    if act == "menu":
        await state.clear()
        return await show(q, "🛠 Админ-панель", admin_kb())
    if act == "stats":
        return await show(q, stats_text(), kb_of([[btn("🔄 Обновить", "adm:stats")], back_row()]))

    # ---------- рассылка ----------
    if act == "bc":
        return await show(q, "📢 Кому отправить рассылку?", kb_of([
            [btn(f"Всем ({len(audience_ids('all'))})", "adm:bcaud:all")],
            [btn(f"С активным доступом ({len(audience_ids('active'))})", "adm:bcaud:active")],
            [btn(f"С истёкшим доступом ({len(audience_ids('expired'))})", "adm:bcaud:expired")],
            back_row()]))
    if act == "bcaud" and p[2] in AUDIENCES:
        await state.set_state(Adm.broadcast)
        await state.update_data(aud=p[2])
        return await show(q, "Пришлите сообщение для рассылки: текст, фото, видео или файл. "
                             "Оно уйдёт в таком же виде, с форматированием.\n/cancel — отмена", kb_of([back_row()]))
    if act == "bcgo":
        data = await state.get_data()
        await state.clear()
        if broadcast_running:
            return await show(q, "Предыдущая рассылка ещё идёт. Дождитесь отчёта.", kb_of([back_row()]))
        if "msg_id" not in data:
            return await show(q, "Сообщение для рассылки не найдено, начните заново.", kb_of([back_row()]))
        ids = audience_ids(data["aud"])
        broadcast_running = True
        task = asyncio.create_task(do_broadcast(bot, ids, data["chat_id"], data["msg_id"]))
        bg_tasks.add(task)
        task.add_done_callback(bg_tasks.discard)
        return await show(q, f"🚀 Рассылка запущена: {len(ids)} получателей. Пришлю отчёт, когда закончится.",
                          kb_of([back_row()]))

    # ---------- промокоды ----------
    if act == "promo":
        rows = db.execute("SELECT * FROM promos ORDER BY created_at DESC LIMIT 15").fetchall()
        lines = "\n".join(f"{r['code']} — {r['days']} дн., {r['used']}/{r['max_uses']}" for r in rows) or "Пока нет кодов."
        return await show(q, f"🎁 Промокоды (последние 15)\n\n{lines}\n\nУдалить код: /delpromo КОД",
                          kb_of([[btn("➕ Создать коды", "adm:promonew")], back_row()]))
    if act == "promonew":
        await state.set_state(Adm.promo_params)
        return await show(q, "Отправьте: ДНИ АКТИВАЦИЙ КОЛИЧЕСТВО\n\nПримеры:\n"
                             "10 — один код на 10 дней\n30 1 5 — пять одноразовых кодов на 30 дней\n"
                             "20 100 — один код на 20 дней для 100 человек\n/cancel — отмена", kb_of([back_row()]))

    # ---------- пользователи ----------
    if act == "users":
        await state.set_state(Adm.find_user)
        rows = db.execute("SELECT id, expires_at FROM users ORDER BY created_at DESC, rowid DESC LIMIT 10").fetchall()
        lines = "\n".join(f"{r['id']} — {'доступ есть' if r['expires_at'] > time.time() else 'истёк'}" for r in rows)
        return await show(q, f"👤 Последние пользователи:\n{lines or 'пока никого'}\n\n"
                             "Пришлите ID пользователя, чтобы открыть карточку.\n/cancel — отмена", kb_of([back_row()]))
    if act in ("uadd", "uban", "ureset"):
        uid = int(p[2])
        if act == "uadd":
            extend(uid, int(p[3]))
        elif act == "ureset":
            with db:
                db.execute("UPDATE users SET expires_at=? WHERE id=?", (int(time.time()), uid))
        else:
            with db:
                db.execute("UPDATE users SET banned = 1 - banned WHERE id=?", (uid,))
        card = user_card(uid)
        return await show(q, card[0], card[1]) if card else await show(q, "Пользователь не найден.", kb_of([back_row()]))

    # ---------- платежи и возвраты ----------
    if act == "pay":
        rows = db.execute("SELECT * FROM payments ORDER BY date DESC LIMIT 15").fetchall()
        lines = "\n".join(f"{fmt_date(r['date'])} · {r['user_id']} · {r['stars']}⭐" for r in rows) or "Платежей пока нет."
        return await show(q, f"💰 Последние платежи\n\n{lines}", kb_of([back_row()]))

    # ---------- настройки ----------
    if act == "cfg":
        lines = "\n".join(f"{name}: {cfg(key)}" for key, name in SETTING_NAMES.items())
        buttons = [[btn(f"✏️ {name}", f"adm:cfgset:{key}")] for key, name in SETTING_NAMES.items()]
        return await show(q, f"⚙️ Настройки\n\n{lines}\n\nИзменения действуют сразу, для новых оплат и регистраций.",
                          kb_of(buttons + [back_row()]))
    if act == "cfgset" and p[2] in SETTING_NAMES:
        await state.set_state(Adm.setting)
        await state.update_data(key=p[2])
        lo, hi = SETTING_LIMITS[p[2]]
        return await show(q, f"«{SETTING_NAMES[p[2]]}»: сейчас {cfg(p[2])}.\n"
                             f"Пришлите новое число от {lo} до {hi}.\n/cancel — отмена", kb_of([back_row()]))

    # ---------- приветствие /start ----------
    if act == "welcome":
        await state.clear()
        photo_mode = get_text("welcome_photo")
        photo_state = ("выключено (без фото)" if photo_mode == "-" else "загружено через админ-панель" if photo_mode
                       else f"стандартное ({os.path.basename(WELCOME_IMG)})" if WELCOME_IMG else "нет")
        custom = get_text("welcome_text")
        text_state = f"свой ({len(custom)} символов)" if custom else "стандартный"
        return await show(q, f"👋 Приветствие по команде /start\n\nФото: {photo_state}\nТекст: {text_state}\n\n"
                             "Предпросмотр покажет всё так, как увидит новый пользователь.",
                          kb_of([[btn("🖼 Сменить фото", "adm:wphoto"), btn("🚫 Без фото", "adm:wphoto_off")],
                                 [btn("↩️ Стандартное фото", "adm:wphoto_def")],
                                 [btn("✏️ Сменить текст", "adm:wtext"), btn("↩️ Стандартный текст", "adm:wtext_def")],
                                 [btn("👁 Предпросмотр", "adm:wprev")], back_row()]))
    if act == "wphoto":
        await state.set_state(Adm.welcome_photo)
        return await show(q, "Пришлите картинку для приветствия. Отправьте её как фото, не файлом.\n/cancel — отмена",
                          kb_of([[btn("⬅️ К приветствию", "adm:welcome")]]))
    if act in ("wphoto_off", "wphoto_def", "wtext_def"):
        if act == "wphoto_off":
            set_text("welcome_photo", "-")
        elif act == "wphoto_def":
            del_text("welcome_photo")
        else:
            del_text("welcome_text")
        return await show(q, "✅ Готово.", kb_of([[btn("👁 Предпросмотр", "adm:wprev")], [btn("⬅️ К приветствию", "adm:welcome")]]))
    if act == "wtext":
        await state.set_state(Adm.welcome_text)
        return await show(q, "Пришлите новый текст приветствия. Форматирование Telegram сохранится "
                             "(жирный, курсив, цитата, ссылки).\n\nАвтоподстановки, чтобы цифры менялись сами:\n"
                             f"{PLACEHOLDERS}\n\nДо 1024 символов текст уместится под фото одним сообщением, "
                             "длиннее: фото придёт отдельно, текст сразу под ним.\n/cancel — отмена",
                          kb_of([[btn("⬅️ К приветствию", "adm:welcome")]]))
    if act == "wprev":
        await send_welcome(q.message, q.from_user.id)
        return await q.message.answer("☝️ Так выглядит /start", reply_markup=kb_of([[btn("⬅️ К приветствию", "adm:welcome")]]))

    # ---------- бэкап ----------
    if act == "backup":
        path = os.path.join(DATA, "backup_copy.db")
        copy = sqlite3.connect(path)
        db.backup(copy)
        copy.close()
        try:
            if os.path.getsize(path) > 49 * 1024 * 1024:
                return await q.message.answer("База больше 49 МБ, Telegram не примет такой файл. "
                                              "Скопируйте archive.db вручную с компьютера.")
            await bot.send_document(q.message.chat.id, FSInputFile(path, filename=f"archive_{time.strftime('%Y%m%d_%H%M')}.db"),
                                    caption="💾 Копия базы. В ней личные архивы пользователей, храните её в безопасном месте.")
        finally:
            os.remove(path)


@dp.message(Adm.broadcast, IsAdmin())
async def bc_preview(m: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    n = len(audience_ids(data["aud"]))
    await state.update_data(chat_id=m.chat.id, msg_id=m.message_id)
    await bot.copy_message(m.chat.id, m.chat.id, m.message_id)  # предпросмотр
    await m.answer(f"Выше то, что увидят получатели. Отправить {n} пользователям?",
                   reply_markup=kb_of([[btn(f"✅ Отправить ({n})", "adm:bcgo")], [btn("❌ Отмена", "adm:menu")]]))


@dp.message(Adm.welcome_photo, IsAdmin())
async def set_welcome_photo(m: Message, state: FSMContext):
    if not m.photo:
        return await m.answer("Нужна именно картинка: отправьте её как фото (не файлом). Или /cancel.",
                              reply_markup=kb_of([[btn("⬅️ К приветствию", "adm:welcome")]]))
    set_text("welcome_photo", m.photo[-1].file_id)
    await state.clear()
    await m.answer("✅ Фото приветствия обновлено.",
                   reply_markup=kb_of([[btn("👁 Предпросмотр", "adm:wprev")], [btn("⬅️ К приветствию", "adm:welcome")]]))


@dp.message(Adm.welcome_text, IsAdmin())
async def set_welcome_text(m: Message, state: FSMContext):
    if not (m.text or m.caption):
        return await m.answer("Пришлите текстом. Или /cancel.", reply_markup=kb_of([[btn("⬅️ К приветствию", "adm:welcome")]]))
    text = m.html_text
    if len(text) > 3800:
        return await m.answer("Слишком длинно, сократите до 3800 символов.", reply_markup=kb_of([[btn("⬅️ К приветствию", "adm:welcome")]]))
    set_text("welcome_text", text)
    await state.clear()
    note = "" if len(text) <= 1024 else "\n\nТекст длиннее 1024 символов: фото и текст придут двумя сообщениями."
    await m.answer("✅ Текст приветствия обновлён." + note,
                   reply_markup=kb_of([[btn("👁 Предпросмотр", "adm:wprev")], [btn("⬅️ К приветствию", "adm:welcome")]]))


@dp.message(Adm.find_user, IsAdmin())
async def find_user(m: Message, state: FSMContext):
    text = (m.text or "").strip()
    card = user_card(int(text)) if text.isdigit() else None
    if not card:
        return await m.answer("Не нашёл такого пользователя. Пришлите числовой ID или /cancel.", reply_markup=kb_of([back_row()]))
    await state.clear()
    await m.answer(card[0], reply_markup=card[1])


@dp.message(Adm.promo_params, IsAdmin())
async def promo_params(m: Message, state: FSMContext):
    parsed = parse_promo_args(m.text or "")
    if not parsed:
        return await m.answer("Не понял. Пример: 30 1 5 (дни, активаций, сколько кодов). Или /cancel.", reply_markup=kb_of([back_row()]))
    await state.clear()
    days, uses, count = parsed
    codes = create_promos(days, uses, count)
    await m.answer(f"Коды на {days} дн., активаций на код: {uses}\n\n" + "\n".join(codes),
                   reply_markup=kb_of([[btn("🎁 К промокодам", "adm:promo")], back_row()]))


@dp.message(Adm.setting, IsAdmin())
async def set_value(m: Message, state: FSMContext):
    data = await state.get_data()
    key = data.get("key")
    if key not in SETTING_LIMITS:  # состояние потерялось (например, после перезапуска бота)
        await state.clear()
        return await m.answer("Что-то пошло не так, откройте /admin и повторите.")
    text = (m.text or "").strip()
    lo, hi = SETTING_LIMITS[key]
    if not text.isdigit() or not lo <= int(text) <= hi:
        return await m.answer(f"Нужно целое число от {lo} до {hi}. Или /cancel.", reply_markup=kb_of([back_row()]))
    with db:
        db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?,?)", (key, text))
    await state.clear()
    await m.answer(f"✅ «{SETTING_NAMES[key]}» теперь {text}.", reply_markup=kb_of([[btn("⚙️ К настройкам", "adm:cfg")], back_row()]))


# ======================================================================
#     ДОПОЛНИТЕЛЬНЫЕ ВОЗМОЖНОСТИ: поиск, алерты, статистика, экспорт,
#     автоответчик, автобэкап. Всё работает без платных сервисов.
# ======================================================================
TZ_OFFSET = 3  # часовой пояс для времени в поиске, статистике и экспорте (3 = Москва)
AUTOREPLY_COOLDOWN = 6 * 3600  # автоответчик отвечает одному человеку не чаще раза в 6 часов


MAX_EXPORT = 5000          # максимум сообщений в одном экспорте (последние)
SEARCH_COOLDOWN = 10       # секунд между поисками у одного человека
EXPORT_COOLDOWN = 60       # секунд между экспортами у одного человека
_last_use = {}


def cooldown_left(uid, key, seconds):
    """Сколько секунд ещё ждать; 0 — можно выполнять (и сразу отмечает запуск)."""
    now = time.time()
    left = seconds - (now - _last_use.get((uid, key), 0))
    if left > 0:
        return int(left) + 1
    _last_use[(uid, key)] = now
    if len(_last_use) > 5000:  # чтобы словарь не рос бесконечно
        for k in [k for k, v in _last_use.items() if now - v > 3600]:
            _last_use.pop(k, None)
    return 0


def fmt_local(ts):
    return time.strftime("%d.%m.%Y %H:%M", time.gmtime(int(ts) + TZ_OFFSET * 3600))


async def check_alerts(bot: Bot, conn, m: Message):
    """Сообщает владельцу, если собеседник написал одно из слов-алертов."""
    try:
        text = (m.text or m.caption or "").lower()
        if not text:
            return
        words = [r[0] for r in db.execute("SELECT word FROM alert_words WHERE owner_id=?", (conn["owner_id"],))]
        hit = [w for w in words if w in text]
        if hit:
            await bot.send_message(
                conn["notify_chat_id"],
                f"🔔 <b>Сработал алерт:</b> {esc(', '.join(hit))}\n\n"
                f"{person(m.from_user.id, m.from_user.full_name, m.from_user.username or "")} в чате «{esc(m.chat.full_name)}»:\n"
                f"{quote(m.text or m.caption)}", parse_mode="HTML")
    except Exception:
        logging.exception("Ошибка проверки алертов")


async def maybe_autoreply(bot: Bot, conn, m: Message):
    """Автоответ собеседнику от имени владельца (не чаще раза в AUTOREPLY_COOLDOWN)."""
    try:
        if not active(conn["owner_id"]):  # без подписки автоответчик молчит
            return
        afk = db.execute("SELECT text FROM afk WHERE owner_id=?", (conn["owner_id"],)).fetchone()
        row = ({"text": afk["text"], "enabled": 1} if afk else
               db.execute("SELECT text, enabled FROM autoreply WHERE owner_id=?", (conn["owner_id"],)).fetchone())
        if not row or not row["enabled"] or not row["text"]:
            return
        now = int(time.time())
        last = db.execute("SELECT last_ts FROM autoreply_log WHERE owner_id=? AND chat_id=?",
                          (conn["owner_id"], m.chat.id)).fetchone()
        if last and now - last["last_ts"] < AUTOREPLY_COOLDOWN:
            return
        with db:  # отмечаем заранее, чтобы не ответить дважды при быстрых сообщениях
            db.execute("INSERT OR REPLACE INTO autoreply_log VALUES(?,?,?)", (conn["owner_id"], m.chat.id, now))
        await bot.send_message(m.chat.id, row["text"], business_connection_id=m.business_connection_id)
    except Exception:
        logging.exception("Ошибка автоответа")


def pad_args(command: CommandObject):
    return (command.args or "").strip()


@dp.message(Command("search"))
async def search_cmd(m: Message, command: CommandObject):
    uid = m.from_user.id
    if not active(uid):
        return await m.answer("Доступ закончился. Оплатить: /buy")
    q = pad_args(command).lower()
    if len(q) < 2:
        return await m.answer("Поиск по всему вашему архиву.\nФормат: /search слово")
    wait_s = cooldown_left(uid, "search", SEARCH_COOLDOWN)
    if wait_s:
        return await m.answer(f"Не так быстро: повторите поиск через {wait_s} сек.")
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    rows = db.execute("SELECT * FROM messages WHERE owner_id=? AND pylower(text) LIKE ? ESCAPE '\\' "
                      "ORDER BY date DESC LIMIT 15", (uid, like)).fetchall()
    if not rows:
        return await m.answer("Ничего не найдено.")
    lines = []
    for r in rows:
        text = (r["text"] or "").replace("\n", " ")
        text = text[:120] + ("…" if len(text) > 120 else "")
        lines.append(f"{'🗑 ' if r['deleted'] else ''}{fmt_local(r['date'])} · {r['chat_name']}\n{label(r)}: {text}")
    await m.answer(f"🔎 Найдено (последние {len(rows)}):\n\n" + "\n\n".join(lines)[:3900])


@dp.message(Command("alerts"))
async def alerts_cmd(m: Message, command: CommandObject):
    uid = m.from_user.id
    ensure_user(uid)
    arg = pad_args(command)
    low = arg.lower()
    note = ""
    if low.startswith("del "):
        with db:
            db.execute("DELETE FROM alert_words WHERE owner_id=? AND word=?", (uid, low[4:].strip()))
        note = "Удалено.\n\n"
    elif low in ("clear", "очистить"):
        with db:
            db.execute("DELETE FROM alert_words WHERE owner_id=?", (uid,))
        note = "Список очищен.\n\n"
    elif arg:
        words = [w.strip() for w in low.split(",") if 2 <= len(w.strip()) <= 40]
        have = one("SELECT COUNT(*) FROM alert_words WHERE owner_id=?", uid)
        added = 0
        with db:
            for w in words:
                if have + added >= 30:
                    break
                added += db.execute("INSERT OR IGNORE INTO alert_words VALUES(?,?)", (uid, w)).rowcount
        note = f"Добавлено слов: {added}.\n\n" if added else "Не добавлено: слова короче 2 символов, повторы или лимит 30.\n\n"
    words = [r[0] for r in db.execute("SELECT word FROM alert_words WHERE owner_id=? ORDER BY word", (uid,))]
    await m.answer(note + "🔔 Алерты: бот сразу сообщит, если собеседник напишет одно из этих слов.\n\n"
                   + ("Ваши слова: " + ", ".join(words) if words else "Слов пока нет.")
                   + "\n\n/alerts срочно, деньги — добавить\n/alerts del срочно — удалить\n/alerts clear — очистить всё")


@dp.message(Command("autoreply"))
async def autoreply_cmd(m: Message, command: CommandObject):
    uid = m.from_user.id
    ensure_user(uid)
    if not active(uid):
        return await m.answer("🤖 Автоответчик работает только с активной подпиской.\nПродлить доступ: /buy")
    arg = pad_args(command)
    row = db.execute("SELECT text, enabled FROM autoreply WHERE owner_id=?", (uid,)).fetchone()
    note = ""
    if arg.lower() in ("off", "выкл"):
        with db:
            db.execute("UPDATE autoreply SET enabled=0 WHERE owner_id=?", (uid,))
        note = "Автоответчик выключен.\n\n"
    elif arg.lower() in ("on", "вкл"):
        if row and row["text"]:
            with db:
                db.execute("UPDATE autoreply SET enabled=1 WHERE owner_id=?", (uid,))
            note = "Автоответчик включён.\n\n"
        else:
            note = "Сначала задайте текст: /autoreply ТЕКСТ\n\n"
    elif arg:
        with db:
            db.execute("INSERT OR REPLACE INTO autoreply(owner_id, text, enabled) VALUES(?,?,1)", (uid, arg[:1000]))
        note = "Текст сохранён, автоответчик включён.\n\n"
    row = db.execute("SELECT text, enabled FROM autoreply WHERE owner_id=?", (uid,)).fetchone()
    status = "включён ✅" if row and row["enabled"] else "выключен"
    await m.answer(note + f"🤖 Автоответчик: {status}\n"
                   + (f"Текст: {row['text']}\n" if row and row["text"] else "")
                   + "\nОтвечает собеседнику от вашего имени, не чаще раза в 6 часов на человека.\n"
                   "В Telegram Business у бота должно быть разрешено отвечать на сообщения.\n\n"
                   "/autoreply ТЕКСТ — задать текст и включить\n/autoreply off — выключить\n/autoreply on — включить")


@dp.message(Command("stats"))
async def stats_cmd(m: Message):
    uid = m.from_user.id
    if not active(uid):
        return await m.answer("Доступ закончился. Оплатить: /buy")
    total = one("SELECT COUNT(*) FROM messages WHERE owner_id=?", uid)
    if not total:
        return await m.answer("Статистика появится, когда бот сохранит первые сообщения.")
    mine = one("SELECT COUNT(*) FROM messages WHERE owner_id=? AND sender_id=?", uid, uid)
    deleted = one("SELECT COUNT(*) FROM messages WHERE owner_id=? AND deleted=1 AND sender_id!=?", uid, uid)
    edited = one("SELECT COUNT(*) FROM edits WHERE owner_id=?", uid)
    top = db.execute("SELECT MAX(chat_name) n, COUNT(*) c, SUM(deleted) d FROM messages WHERE owner_id=? "
                     "GROUP BY chat_id ORDER BY c DESC LIMIT 5", (uid,)).fetchall()
    hour = db.execute("SELECT CAST(strftime('%H', date + ?, 'unixepoch') AS INTEGER) h, COUNT(*) c FROM messages "
                      "WHERE owner_id=? GROUP BY h ORDER BY c DESC LIMIT 1", (TZ_OFFSET * 3600, uid)).fetchone()
    lines = [f"{i}. {r['n']}: {r['c']} сообщ., удалено {r['d'] or 0}" for i, r in enumerate(top, 1)]
    await m.answer(f"📊 Ваша статистика\n\n💬 Сообщений в архиве: {total}\n✍️ Ваших: {mine}, собеседников: {total - mine}\n"
                   f"🗑 Удалено собеседниками: {deleted}\n✏️ Изменено сообщений: {edited}\n"
                   f"⏰ Самое активное время: {hour['h']:02d}:00–{hour['h']:02d}:59\n\n"
                   "Самые активные чаты:\n" + "\n".join(lines))


def build_export_html(rows, edited_ids, total=None):
    chat = esc(rows[-1]["chat_name"])
    items = []
    for r in rows:
        badge = f"<i>[{esc(KIND_NAMES.get(r['kind'], r['kind']))}]</i> " if r["kind"] in KIND_NAMES else ""
        flags = (" 🗑 удалено" if r["deleted"] else "") + (" ✏️ изменено" if r["message_id"] in edited_ids else "")
        items.append(f'<div class="m{" del" if r["deleted"] else ""}"><div class="h">{esc(label(r))} · '
                     f'{fmt_local(r["date"])}{flags}</div>{badge}{esc(r["text"]).replace(chr(10), "<br>")}</div>')
    return ("<!doctype html><html lang='ru'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>Переписка: {chat}</title><style>body{{font-family:sans-serif;max-width:720px;margin:0 auto;padding:16px;"
            "background:#f4f4f5;color:#111}.m{background:#fff;border-radius:12px;padding:10px 14px;margin:8px 0}"
            ".m.del{background:#fee2e2}.h{font-size:12px;color:#666;margin-bottom:4px}</style></head><body>"
            f"<h2>Переписка: {chat}</h2><p>Сообщений: {len(rows)}{f" (последние из {total})" if total and total > len(rows) else ""}. Фото и файлы в экспорт не включены, только пометки.</p>"
            + "".join(items) + "</body></html>")


@dp.callback_query(F.data.startswith("exp:"))
async def export_chat(q: CallbackQuery, bot: Bot):
    await q.answer("Готовлю файл…")
    uid = q.from_user.id
    if not active(uid):
        return await q.message.answer("Доступ закончился. Оплатить: /buy")
    chat_id = int(q.data.split(":")[1])
    wait_s = cooldown_left(uid, "export", EXPORT_COOLDOWN)
    if wait_s:
        return await q.message.answer(f"Экспорт можно делать раз в минуту. Повторите через {wait_s} сек.")
    total = one("SELECT COUNT(*) FROM messages WHERE owner_id=? AND chat_id=?", uid, chat_id)
    rows = db.execute("SELECT * FROM (SELECT * FROM messages WHERE owner_id=? AND chat_id=? "
                      "ORDER BY message_id DESC LIMIT ?) ORDER BY message_id", (uid, chat_id, MAX_EXPORT)).fetchall()
    if not rows:
        return await q.message.answer("В этом чате пока нет сообщений.")
    edited_ids = {r[0] for r in db.execute("SELECT message_id FROM edits WHERE owner_id=? AND chat_id=?", (uid, chat_id))}
    data = build_export_html(rows, edited_ids, total).encode("utf-8")
    if len(data) > 49 * 1024 * 1024:
        return await q.message.answer("Переписка слишком большая для одного файла.")
    await bot.send_document(uid, BufferedInputFile(data, filename=f"chat_{chat_id}.html"),
                            caption=f"📄 Экспорт переписки ({len(rows)} сообщ."
                                    + (f", последние из {total}" if total > len(rows) else "") + "). Откройте файл в браузере.")


async def backup_loop(bot: Bot):
    """Раз в сутки присылает владельцу копию базы."""
    while True:
        try:
            if ADMIN_ID is not None and time.time() - int(get_text("last_backup", "0")) >= DAY:
                path = os.path.join(DATA, "auto_backup.db")
                copy = sqlite3.connect(path)
                db.backup(copy)
                copy.close()
                try:
                    if os.path.getsize(path) <= 49 * 1024 * 1024:
                        await bot.send_document(ADMIN_ID, FSInputFile(path, filename=f"archive_{time.strftime('%Y%m%d')}.db"),
                                                caption="💾 Автобэкап базы (раз в сутки). Храните в безопасном месте.")
                        set_text("last_backup", str(int(time.time())))
                    else:
                        await bot.send_message(ADMIN_ID, "⚠️ База больше 49 МБ, автобэкап в Telegram не отправить.")
                        set_text("last_backup", str(int(time.time())))
                finally:
                    os.remove(path)
        except Exception:
            logging.exception("Ошибка автобэкапа")
        await asyncio.sleep(1800)


# ---------- анимации в чатах (Telegram Business) ----------
import math
import random

anim_busy = set()  # (owner_id, chat_id): в этом чате сейчас идёт анимация
ANIM_CMDS = ("type|love|hack|count|beat|wave|sky|load|fco|ghoul|rps|coin|act|cat|ping|note|afk|streak|"
             "bold|italic|quote|spoiler|code|gpt|secret|later|mood|anniversary|nye|snow|help")
ANIM_RE = re.compile(r"^\.(" + ANIM_CMDS + r")(?:\s+(.*))?$", re.S | re.I)
ANIM_HELP = ("🎭 Команды в чатах (пишите в любом подключённом чате)\n\n"
             "✨ Анимации\n"
             ".type текст — печать по буквам\n"
             ".love текст — сердечки и цитата\n"
             ".beat текст — пульсирующее сердце\n"
             ".wave текст — волна по буквам\n"
             ".sky текст — звёздное небо\n"
             ".load текст — полоска загрузки\n"
             ".count 5 текст — обратный отсчёт\n"
             ".hack имя — шуточный «взлом»\n"
             ".ghoul — «я гуль» (1000 − 7)\n\n"
             "🎄 Новый год\n"
             ".nye текст — новогодний отсчёт и поздравление с бенгальскими огнями\n"
             ".snow текст — падающий снег и пожелание на снежном фоне\n\n"
             "🎲 Развлечения\n"
             ".fco — предсказание на сегодня\n"
             ".coin — орёл или решка\n"
             ".rps — камень, ножницы, бумага\n"
             ".cat — случайный кот\n"
             ".act typing 10 — показать «печатает…» (typing, photo, video, voice, file, circle) на N секунд\n\n"
             "🛠 Удобное\n"
             ".bold / .italic / .quote / .spoiler / .code текст — форматирование\n"
             ".note 18:30 текст или .note 30m текст — напоминание (m минуты, h часы, d дни)\n"
             ".afk текст — режим «не в сети»: автоответ и отчёт, кто писал. Выключить: .afk off\n"
             ".streak — серия дней, когда вы оба писали в этом чате\n"
             ".ping — задержка бота\n"
             ".gpt вопрос — ответ нейросети прямо в чате (в боте: /ask вопрос)\n"
             ".secret 20 текст — секретное сообщение, само удалится через N сек. (5–120, по умолчанию 15)\n"
             ".later 18:30 текст / .later 2h текст — отправит сообщение в этот чат позже, от вашего имени\n"
             ".mood — настроение переписки по последним сообщениям\n"
             ".anniversary — сколько дней вы переписываетесь в этом чате\n"
             ".help — эта подсказка (придёт сюда, в бота)\n\n"
             "Работает с активной подпиской. Анимации видит и собеседник.\n"
             "В Telegram → Настройки → Telegram для бизнеса → Чат-боты у бота должно быть "
             "разрешено отвечать на сообщения и управлять ими.")


def parse_anim(text):
    mt = ANIM_RE.match(text.strip())
    return (mt.group(1).lower(), (mt.group(2) or "").strip()) if mt else None


def frames_type(arg):
    text = (arg or "Привет!")[:200]
    steps = min(len(text), 30)
    out = []
    for k in range(1, steps + 1):
        n = math.ceil(len(text) * k / steps)
        out.append((text if k == steps else text[:n] + "▌", False))
    return out


def frames_love(arg):
    text = (arg or "ты мне нравишься")[:150]
    rows, cols = 4, 7
    cells = [(r, c) for r in range(rows) for c in range(cols)]
    random.shuffle(cells)
    pink = set()

    def grid():
        return "\n".join("".join("💗" if (r, c) in pink else "🤍" for c in range(cols)) for r in range(rows))

    out = [(grid(), False)]
    for i, cell in enumerate(cells):
        pink.add(cell)
        if i % 3 == 2 or i == len(cells) - 1:
            out.append((grid(), False))
    steps = min(len(text), 6)
    for k in range(1, steps + 1):
        part = text[:math.ceil(len(text) * k / steps)]
        out.append((f"{grid()}\n\n<blockquote>{esc(part)}</blockquote>", True))
    return out


def frames_hack(arg):
    target = (arg or "цель")[:40]
    out = []
    for pct in range(0, 101, 10):
        bars = pct // 10
        out.append((f"💻 Взламываю: {target}\n[{'█' * bars}{'░' * (10 - bars)}] {pct}%", False))
    out.append((f"✅ Взлом завершён: {target}\n😄 Шутка! Ничего не взломано.", False))
    return out


def frames_count(arg):
    parts = (arg or "").split(None, 1)
    n = int(parts[0]) if parts and parts[0].isdigit() else 5
    n = max(1, min(n, 10))
    label = (parts[1] if len(parts) > 1 else (arg if arg and not parts[0].isdigit() else ""))[:100]
    out = [(f"⏳ {k}" + (f"\n{label}" if label else ""), False) for k in range(n, 0, -1)]
    out.append(("🎉 Поехали!" + (f"\n{label}" if label else ""), False))
    return out


def frames_beat(arg):
    text = (arg or "")[:100]
    cycle = ["🤍", "💗", "❤️", "💗"] * 3
    out = [(f"{h}  {text}  {h}" if text else h * 3, False) for h in cycle]
    out.append((f"❤️  {text}  ❤️" if text else "❤️❤️❤️", False))
    return out


def frames_wave(arg):
    text = (arg or "привет")[:40]
    steps = min(len(text), 30)
    out = []
    for k in range(steps):
        i = min(len(text) - 1, int(k * len(text) / steps))
        out.append((text[:i].lower() + text[i].upper() + text[i + 1:].lower(), False))
    out.append((text, False))
    return out


def frames_sky(arg):
    text = (arg or "").strip()[:100]
    rows, cols = 4, 8

    def sky():
        return "\n".join("".join(random.choice(["✨", "⭐"]) if random.random() < 0.3 else "🌑" for _ in range(cols))
                         for _ in range(rows))
    out = [(sky(), False) for _ in range(8)]
    out.append((sky() + (f"\n\n{text}" if text else ""), False))
    return out


def frames_load(arg):
    text = (arg or "Готово")[:100]
    out = []
    for pct in range(0, 101, 10):
        bars = pct // 10
        out.append((f"⏳ Загрузка\n[{'█' * bars}{'░' * (10 - bars)}] {pct}%", False))
    out.append((f"✅ {text}", False))
    return out


NYE_WISHES = [
    "Пусть всё задуманное сбудется!", "Новых сил, новых побед, новых приятных сюрпризов!",
    "Пусть год принесёт больше тепла, чем холода.", "С новым годом и новым счастьем!",
    "Пусть всё плохое останется в старом году.",
]


def frames_nye(arg):
    text = (arg or "").strip()[:150]
    out = [(f"🥂 {k}", False) for k in range(5, 0, -1)]
    tail = f"\n\n{text}" if text else f"\n\n{random.choice(NYE_WISHES)}"
    out.append((f"🎉🎆 С Новым годом!{tail}", False))
    return out


def frames_snow(arg):
    text = (arg or "").strip()[:150]
    rows, cols = 4, 8

    def snow():
        return "\n".join("".join(random.choice(["❄️", "🌨️"]) if random.random() < 0.35 else "⬛"
                                 for _ in range(cols)) for _ in range(rows))
    out = [(snow(), False) for _ in range(8)]
    out.append((snow() + f"\n\n☃️ {text if text else 'С наступающим Новым годом!'}", False))
    return out


async def _anim_edit(bot: Bot, cid, chat_id, mid, text, html_mode):
    for _ in range(2):
        try:
            await bot.edit_message_text(text=text, chat_id=chat_id, message_id=mid, business_connection_id=cid,
                                        parse_mode="HTML" if html_mode else None)
            return
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except TelegramBadRequest as e:
            if "not modified" in str(e).lower():
                return
            raise


async def run_animation(bot: Bot, conn, m: Message, frames, interval=0.8):
    cid, chat_id = m.business_connection_id, m.chat.id
    key = (conn["owner_id"], chat_id)
    if key in anim_busy:
        return
    anim_busy.add(key)
    target, last = m.message_id, None
    try:
        for i, (text, html_mode) in enumerate(frames):
            if text == last:
                continue
            try:
                await _anim_edit(bot, cid, chat_id, target, text, html_mode)
            except TelegramBadRequest:
                if i != 0:
                    break
                # свою команду отредактировать нельзя: отправим новое сообщение от имени бота, а команду удалим
                try:
                    sent = await bot.send_message(chat_id, text, business_connection_id=cid,
                                                  parse_mode="HTML" if html_mode else None)
                except Exception:
                    await bot.send_message(conn["notify_chat_id"],
                                           "⚠️ Не получилось сделать анимацию. Проверьте в Telegram → Настройки → "
                                           "Telegram для бизнеса → Чат-боты, что боту разрешено отвечать на "
                                           "сообщения и управлять ими.")
                    return
                target = sent.message_id
                try:
                    await bot.delete_business_messages(cid, [m.message_id])
                except Exception:
                    pass
            last = text
            await asyncio.sleep(interval)
    except Exception:
        logging.exception("Ошибка анимации")
    finally:
        anim_busy.discard(key)


PREDICTIONS = [
    "Сегодня тебя ждёт приятная неожиданность.", "Лучше отложи важный разговор до вечера.",
    "Удача рядом: делай первый шаг.", "Кто-то давно думает о тебе.",
    "Сегодня отличный день для новых идей.", "Не спеши с ответом: утро вечера мудренее.",
    "Тебя ждёт хорошая новость до конца дня.", "Сегодня звёзды советуют выпить чаю и отдохнуть.",
    "Одно маленькое решение сегодня изменит многое.", "Тебе повезёт там, где ты не ждёшь.",
    "Кто-то хочет тебе написать, но стесняется.", "Сегодня лучше довериться интуиции.",
    "Тебя ждёт вкусный сюрприз.", "Не откладывай то, что давно хотел сделать.",
]
ACT_ACTIONS = {"typing": "typing", "photo": "upload_photo", "video": "upload_video", "voice": "record_voice",
               "audio": "upload_voice", "file": "upload_document", "circle": "record_video_note",
               "sticker": "choose_sticker", "location": "find_location"}


POS_WORDS = ["люблю","любимый","любимая","классно","отлично","супер","спасибо","рад ","рада","рады",
             "смешно","ахах","хах","кайф","круто","обожаю","прекрасно","молодец","умница","скучаю",
             "❤️","😂","🥰","👍","✨","😍","💖","🔥","😊","🙏","💕","☺️","😁","🎉"]
NEG_WORDS = ["злюсь","бесит","грустно","плохо","устал","устала","обидно","обиделась","обиделся",
             "ненавиж","надоело","достало","жаль","виноват","прости","прощения","скучно","скандал",
             "😡","😢","💔","😭","🙄","😠","😞","😔","🤬","😤"]
SECRET_MIN, SECRET_MAX, SECRET_DEFAULT = 5, 120, 15
SCHED_MAX_ACTIVE = 50

db.executescript("""
CREATE TABLE IF NOT EXISTS scheduled(id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL, conn_id TEXT NOT NULL, text TEXT NOT NULL, ts INTEGER NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0);
""")


def parse_secret(arg):
    mt = re.match(r"^(\d{1,3})\s+(.+)$", arg or "", re.S)
    if mt:
        secs, text = int(mt.group(1)), mt.group(2).strip()
    else:
        secs, text = SECRET_DEFAULT, (arg or "").strip()
    if not text:
        return None
    return max(SECRET_MIN, min(secs, SECRET_MAX)), text[:1000]


def chat_mood(owner, chat_id, limit=80):
    rows = db.execute("SELECT text FROM messages WHERE owner_id=? AND chat_id=? AND text!='' "
                      "ORDER BY message_id DESC LIMIT ?", (owner, chat_id, limit)).fetchall()
    if len(rows) < 5:
        return None
    pos = neg = 0
    for r in rows:
        low = r["text"].lower()
        pos += sum(low.count(w) for w in POS_WORDS)
        neg += sum(low.count(w) for w in NEG_WORDS)
    score = 0.5 if pos + neg == 0 else pos / (pos + neg)
    return score, len(rows), pos, neg


def mood_label(score):
    if score >= 0.8:
        return "💞 Тёплая и дружелюбная"
    if score >= 0.6:
        return "🙂 В целом позитивная"
    if score >= 0.4:
        return "😐 Ровная, нейтральная"
    if score >= 0.2:
        return "😕 Есть напряжение"
    return "😬 Похоже, назревает конфликт"


def mood_bar(score):
    filled = round(score * 10)
    return "🟩" * filled + "⬜️" * (10 - filled)


def chat_anniversary(owner, chat_id):
    row = db.execute("SELECT MIN(date) d, COUNT(*) c FROM messages WHERE owner_id=? AND chat_id=?",
                     (owner, chat_id)).fetchone()
    if not row or not row["d"]:
        return None
    days = int((time.time() - row["d"]) // 86400)
    return days, row["c"], row["d"]


async def scheduled_loop(bot: Bot):
    """Раз в 15 секунд отправляет отложенные сообщения (.later) в чат от имени владельца."""
    while True:
        try:
            for r in db.execute("SELECT * FROM scheduled WHERE sent=0 AND ts<=?", (int(time.time()),)).fetchall():
                with db:
                    db.execute("UPDATE scheduled SET sent=1 WHERE id=?", (r["id"],))
                try:
                    await bot.send_message(r["chat_id"], r["text"], business_connection_id=r["conn_id"])
                except Exception:
                    logging.exception("Не удалось отправить отложенное сообщение")
                    row = db.execute("SELECT notify_chat_id FROM connections WHERE id=?", (r["conn_id"],)).fetchone()
                    if row:
                        try:
                            await bot.send_message(row["notify_chat_id"],
                                                   f"⚠️ Не получилось отправить отложенное сообщение:\n{r['text'][:200]}\n\n"
                                                   "Возможно, бот отключён от этого чата или нет прав отвечать.")
                        except Exception:
                            pass
        except Exception:
            logging.exception("Ошибка цикла отложенных сообщений")
        await asyncio.sleep(15)


async def cmd_secret(bot: Bot, conn, m: Message, arg):
    await hide_command(bot, m)
    parsed = parse_secret(arg)
    if not parsed:
        return await bot.send_message(conn["notify_chat_id"],
                                      "Формат: .secret 20 текст (секунды до самоудаления, от 5 до 120; "
                                      "без числа — 15 секунд).")
    secs, text = parsed
    try:
        sent = await bot.send_message(m.chat.id, f"🙈 Секретное сообщение (исчезнет через {secs} сек.)\n\n{text}",
                                      business_connection_id=m.business_connection_id)
    except TelegramBadRequest:
        logging.exception("Ошибка .secret при отправке")
        return await bot.send_message(conn["notify_chat_id"],
                                      "⚠️ Не получилось отправить секретное сообщение: нет прав отвечать в этом чате.")
    await asyncio.sleep(secs)
    try:
        await bot.delete_business_messages(m.business_connection_id, [sent.message_id])
    except TelegramBadRequest:
        try:
            await bot.edit_message_text(text="🙈 Сообщение исчезло.", chat_id=m.chat.id, message_id=sent.message_id,
                                        business_connection_id=m.business_connection_id)
        except Exception:
            logging.exception("Не удалось убрать секретное сообщение")


async def cmd_later(bot: Bot, conn, m: Message, arg):
    await hide_command(bot, m)
    owner, notify, cid, chat_id = conn["owner_id"], conn["notify_chat_id"], m.business_connection_id, m.chat.id
    parsed = parse_when(arg)
    if not parsed or not parsed[1]:
        return await bot.send_message(notify, "Формат: .later 18:30 текст или .later 2h текст (m/h/d — минуты/часы/дни). "
                                              "Сообщение уйдёт в этот чат от вашего имени.")
    ts, text = parsed
    if one("SELECT COUNT(*) FROM scheduled WHERE owner_id=? AND sent=0", owner) >= SCHED_MAX_ACTIVE:
        return await bot.send_message(notify, f"Слишком много отложенных сообщений (максимум {SCHED_MAX_ACTIVE}).")
    with db:
        db.execute("INSERT INTO scheduled(owner_id, chat_id, conn_id, text, ts) VALUES(?,?,?,?,?)",
                  (owner, chat_id, cid, text[:1000], int(ts)))
    await bot.send_message(notify, f"✅ Отправлю в чат «{esc(m.chat.full_name)}» {fmt_local(ts)} (МСК):\n{text[:1000]}")


def frames_fco(arg):
    out = [("🔮 Смотрю в хрустальный шар", False), ("🔮 Смотрю в хрустальный шар.", False),
           ("🔮 Смотрю в хрустальный шар..", False), ("🔮 Смотрю в хрустальный шар...", False)]
    out.append((f"🔮 Предсказание на сегодня:\n\n{random.choice(PREDICTIONS)}", False))
    return out


def frames_ghoul(arg):
    lines, n = [], 1000
    for _ in range(12):
        lines.append(f"{n} − 7 = {n - 7}")
        n -= 7
    out = [("\n".join(lines[:k]), False) for k in range(1, len(lines) + 1)]
    out.append(("\n".join(lines) + "\n\n😳 Я гуль...", False))
    return out


def frames_rps(arg):
    pick = random.choice(["✊ Камень", "✌️ Ножницы", "✋ Бумага"])
    out = [(e, False) for e in ["✊", "✌️", "✋", "✊", "✌️", "✋"]]
    out.append((f"Выпало: {pick}", False))
    return out


def frames_coin(arg):
    out = [(f"🪙 {s}", False) for s in ["Подбрасываю", "Подбрасываю.", "Подбрасываю..", "Подбрасываю..."]]
    out.append((random.choice(["🦅 Орёл!", "🪙 Решка!"]), False))
    return out


def frames_fmt(name, arg):
    tags = {"bold": "<b>{}</b>", "italic": "<i>{}</i>", "quote": "<blockquote>{}</blockquote>",
            "spoiler": "<tg-spoiler>{}</tg-spoiler>", "code": "<code>{}</code>"}
    return [(tags[name].format(esc(arg or "текст")), True)]


def calc_streak(owner, chat_id):
    """Дни подряд, в которые писали оба. Возвращает (текущая серия, рекорд)."""
    mine, theirs = set(), set()
    for r in db.execute("SELECT date, sender_id FROM messages WHERE owner_id=? AND chat_id=?", (owner, chat_id)):
        (mine if r["sender_id"] == owner else theirs).add((r["date"] + TZ_OFFSET * 3600) // 86400)
    days = sorted(mine & theirs)
    if not days:
        return 0, 0
    best = run = 1
    for i in range(1, len(days)):
        run = run + 1 if days[i] == days[i - 1] + 1 else 1
        best = max(best, run)
    today = int(time.time() + TZ_OFFSET * 3600) // 86400
    return (run if days[-1] >= today - 1 else 0), best


def parse_when(s):
    """'18:30 текст' или '30m текст' -> (время UTC, текст) либо None."""
    mt = re.match(r"^(\d{1,2}):(\d{2})\s+(.+)$", s, re.S)
    if mt:
        hh, mm = int(mt.group(1)), int(mt.group(2))
        if hh > 23 or mm > 59:
            return None
        now = time.time()
        local_midnight = (int(now + TZ_OFFSET * 3600) // 86400) * 86400
        ts = local_midnight + hh * 3600 + mm * 60 - TZ_OFFSET * 3600
        return (ts if ts > now else ts + 86400), mt.group(3).strip()
    mt = re.match(r"^(\d{1,4})\s*([mмhчdд])\s+(.+)$", s, re.S | re.I)
    if mt:
        mult = {"m": 60, "м": 60, "h": 3600, "ч": 3600, "d": 86400, "д": 86400}[mt.group(2).lower()]
        secs = int(mt.group(1)) * mult
        if not 60 <= secs <= 30 * 86400:
            return None
        return time.time() + secs, mt.group(3).strip()
    return None


db.executescript("""
CREATE TABLE IF NOT EXISTS reminders(id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL, text TEXT NOT NULL, ts INTEGER NOT NULL, sent INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS afk(owner_id INTEGER PRIMARY KEY, text TEXT NOT NULL, since INTEGER NOT NULL);
""")


async def reminder_loop(bot: Bot):
    """Раз в 20 секунд отправляет сработавшие напоминания (.note)."""
    while True:
        try:
            for r in db.execute("SELECT * FROM reminders WHERE sent=0 AND ts<=?", (int(time.time()),)).fetchall():
                with db:
                    db.execute("UPDATE reminders SET sent=1 WHERE id=?", (r["id"],))
                try:
                    await bot.send_message(r["chat_id"], f"⏰ Напоминание:\n{r['text']}")
                except Exception:
                    logging.exception("Не удалось отправить напоминание")
        except Exception:
            logging.exception("Ошибка цикла напоминаний")
        await asyncio.sleep(20)


async def hide_command(bot: Bot, m: Message):
    """Убирает служебную команду из чата, чтобы собеседник её не видел."""
    try:
        await bot.delete_business_messages(m.business_connection_id, [m.message_id])
    except Exception:
        try:
            await bot.edit_message_text(text="✔️", chat_id=m.chat.id, message_id=m.message_id,
                                        business_connection_id=m.business_connection_id)
        except Exception:
            pass


async def cmd_note(bot: Bot, conn, m: Message, arg):
    await hide_command(bot, m)
    owner, notify = conn["owner_id"], conn["notify_chat_id"]
    parsed = parse_when(arg)
    if not parsed or not parsed[1]:
        return await bot.send_message(notify, "Формат: .note 18:30 текст или .note 30m текст (m — минуты, h — часы, d — дни)")
    ts, text = parsed
    if one("SELECT COUNT(*) FROM reminders WHERE owner_id=? AND sent=0", owner) >= 50:
        return await bot.send_message(notify, "Слишком много активных напоминаний (максимум 50).")
    with db:
        db.execute("INSERT INTO reminders(owner_id, chat_id, text, ts) VALUES(?,?,?,?)", (owner, notify, text[:500], int(ts)))
    await bot.send_message(notify, f"✅ Напомню {fmt_local(ts)} (МСК): {text[:500]}")


async def cmd_afk(bot: Bot, conn, m: Message, arg):
    await hide_command(bot, m)
    owner, notify = conn["owner_id"], conn["notify_chat_id"]
    if arg.lower() in ("off", "выкл"):
        row = db.execute("SELECT since FROM afk WHERE owner_id=?", (owner,)).fetchone()
        if not row:
            return await bot.send_message(notify, "Режим «не в сети» и так выключен.")
        with db:
            db.execute("DELETE FROM afk WHERE owner_id=?", (owner,))
        rows = db.execute("SELECT MAX(chat_name) n, COUNT(*) c FROM messages WHERE owner_id=? AND sender_id!=? AND date>=? "
                          "GROUP BY chat_id ORDER BY c DESC LIMIT 15", (owner, owner, row["since"])).fetchall()
        report = "\n".join(f"• {r['n']}: {r['c']} сообщ." for r in rows) or "Никто не писал."
        return await bot.send_message(notify, f"👋 Режим «не в сети» выключен.\nПока вас не было писали:\n\n{report}")
    text = arg[:500] or "Сейчас не в сети, отвечу позже."
    with db:
        db.execute("INSERT OR REPLACE INTO afk(owner_id, text, since) VALUES(?,?,?)", (owner, text, int(time.time())))
    await bot.send_message(notify, f"😴 Режим «не в сети» включён. Собеседникам отвечу:\n{text}\n\nВыключить: .afk off")


async def cmd_act(bot: Bot, conn, m: Message, arg):
    await hide_command(bot, m)
    parts = arg.split()
    key = parts[0].lower() if parts and parts[0].lower() in ACT_ACTIONS else "typing"
    nums = [p for p in parts if p.isdigit()]
    secs = max(3, min(int(nums[0]), 30)) if nums else 10
    try:
        for _ in range(secs // 4 + 1):
            await bot.send_chat_action(m.chat.id, ACT_ACTIONS[key], business_connection_id=m.business_connection_id)
            await asyncio.sleep(4)
    except Exception:
        logging.exception("Ошибка .act")


async def cmd_cat(bot: Bot, conn, m: Message):
    import aiohttp
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
            async with s.get("https://api.thecatapi.com/v1/images/search") as r:
                url = (await r.json())[0]["url"]
        await bot.send_photo(m.chat.id, url, business_connection_id=m.business_connection_id)
        await hide_command(bot, m)
    except Exception:
        logging.exception("Ошибка .cat")
        await bot.send_message(conn["notify_chat_id"], "⚠️ Не получилось получить кота: сервис недоступен или нет прав отправлять сообщения.")


async def start_anim(bot: Bot, conn, m: Message, name, arg):
    if name == "help":
        await bot.send_message(conn["notify_chat_id"], ANIM_HELP)
        return await hide_command(bot, m)
    if name == "note":
        return await cmd_note(bot, conn, m, arg)
    if name == "afk":
        return await cmd_afk(bot, conn, m, arg)
    if name == "act":
        task = asyncio.create_task(cmd_act(bot, conn, m, arg))
        bg_tasks.add(task)
        return task.add_done_callback(bg_tasks.discard)
    if name == "cat":
        return await cmd_cat(bot, conn, m)
    if name == "gpt":
        task = asyncio.create_task(cmd_gpt(bot, conn, m, arg))
        bg_tasks.add(task)
        return task.add_done_callback(bg_tasks.discard)
    if name == "secret":
        task = asyncio.create_task(cmd_secret(bot, conn, m, arg))
        bg_tasks.add(task)
        return task.add_done_callback(bg_tasks.discard)
    if name == "later":
        return await cmd_later(bot, conn, m, arg)
    if name == "mood":
        res = chat_mood(conn["owner_id"], m.chat.id)
        if not res:
            frames = [("😶 Пока маловато сообщений, чтобы понять настроение переписки.", False)]
        else:
            score, n, pos, neg = res
            frames = [("📊 Считаю настроение переписки…", False),
                      (f"{mood_bar(score)}\n\n{mood_label(score)}\n\nПо последним {n} сообщениям "
                       f"(🙂 {pos} · 🙁 {neg})", False)]
    elif name == "anniversary":
        res = chat_anniversary(conn["owner_id"], m.chat.id)
        if not res:
            frames = [("😶 В архиве нет сообщений этого чата.", False)]
        else:
            days, total, first_ts = res
            frames = [("📅 Считаю, сколько дней вы вместе…", False),
                      (f"📅 Вы переписываетесь уже {days} {days_word(days)}\n"
                       f"✉️ Сообщений в архиве: {total}\n"
                       f"🕰 Первое сообщение: {fmt_local(first_ts)}", False)]
    elif name == "ping":
        t0 = time.perf_counter()
        await bot.get_me()
        frames = [(f"🏓 Понг! {int((time.perf_counter() - t0) * 1000)} мс", False)]
    elif name == "streak":
        cur, best = calc_streak(conn["owner_id"], m.chat.id)
        frames = [(f"🔥 Серия: {cur} дн. подряд\n🏆 Рекорд: {best} дн." if best else
                   "🔥 Серии пока нет: нужен хотя бы один день, когда писали оба.", False)]
    elif name in ("bold", "italic", "quote", "spoiler", "code"):
        frames = frames_fmt(name, arg)
    else:
        frames = {"type": frames_type, "love": frames_love, "hack": frames_hack, "count": frames_count,
                  "beat": frames_beat, "wave": frames_wave, "sky": frames_sky, "load": frames_load,
                  "fco": frames_fco, "ghoul": frames_ghoul, "rps": frames_rps, "coin": frames_coin,
                  "nye": frames_nye, "snow": frames_snow}[name](arg)
    task = asyncio.create_task(run_animation(bot, conn, m, frames))
    bg_tasks.add(task)
    task.add_done_callback(bg_tasks.discard)


# ---------- нейросеть (любой сервис с OpenAI-совместимым API) ----------
AI_KEY = read_setting("AI_KEY", "ai_key.txt")
AI_URL = read_setting("AI_URL", "ai_url.txt") or "https://generativelanguage.googleapis.com/v1beta/openai"
AI_MODEL = read_setting("AI_MODEL", "ai_model.txt") or "gemini-2.5-flash"
AI_DAILY_LIMIT = 15  # вопросов в сутки на человека (бесплатные квоты общие для всех, их надо беречь)
AI_SYSTEM = "Ты полезный ассистент в мессенджере. Отвечай по-русски, коротко и по делу, не длиннее 1500 символов."
ai_usage = {}


def ai_allow(uid):
    """Считает вопрос; возвращает False, если суточный лимит человека исчерпан."""
    day = int(time.time() + TZ_OFFSET * 3600) // 86400
    for k in [k for k in ai_usage if k[1] != day]:
        ai_usage.pop(k, None)
    if ai_usage.get((uid, day), 0) >= AI_DAILY_LIMIT:
        return False
    ai_usage[(uid, day)] = ai_usage.get((uid, day), 0) + 1
    return True


async def ask_ai(question):
    import aiohttp
    payload = {"model": AI_MODEL, "max_tokens": 800,
               "messages": [{"role": "system", "content": AI_SYSTEM}, {"role": "user", "content": question[:2000]}]}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45)) as s:
        async with s.post(AI_URL.rstrip("/") + "/chat/completions", json=payload,
                          headers={"Authorization": f"Bearer {AI_KEY}"}) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                raise RuntimeError(f"ИИ вернул код {r.status}: {str(data)[:200]}")
            return data["choices"][0]["message"]["content"].strip()


async def cmd_gpt(bot: Bot, conn, m: Message, arg):
    notify = conn["notify_chat_id"]
    if not AI_KEY:
        await bot.send_message(notify, "⚠️ Нейросеть не настроена: администратору нужно добавить ключ AI_KEY.")
        return await hide_command(bot, m)
    if not arg:
        return await bot.send_message(notify, "Формат: .gpt ваш вопрос")
    if not ai_allow(conn["owner_id"]):
        await bot.send_message(notify, f"Лимит нейросети на сегодня исчерпан ({AI_DAILY_LIMIT} вопросов). Завтра снова.")
        return await hide_command(bot, m)
    try:
        await bot.send_chat_action(m.chat.id, "typing", business_connection_id=m.business_connection_id)
    except Exception:
        pass
    try:
        answer = await ask_ai(arg)
    except Exception:
        logging.exception("Ошибка нейросети")
        await bot.send_message(notify, "⚠️ Нейросеть сейчас не отвечает. Попробуйте позже.")
        return await hide_command(bot, m)
    text = f"❓ {arg[:300]}\n\n🤖 {answer[:3400]}"
    await run_animation(bot, conn, m, [(text, False)])


@dp.message(Command("ask"))
async def ask_cmd(m: Message, command: CommandObject):
    uid = m.from_user.id
    if not active(uid):
        return await m.answer("Доступ закончился. Оплатить: /buy")
    q = pad_args(command)
    if not AI_KEY:
        return await m.answer("Нейросеть пока не подключена.")
    if not q:
        return await m.answer("Задайте вопрос: /ask что такое чёрная дыра?")
    if not ai_allow(uid):
        return await m.answer(f"Лимит на сегодня исчерпан ({AI_DAILY_LIMIT} вопросов). Завтра снова.")
    wait = await m.answer("🤖 Думаю…")
    try:
        answer = await ask_ai(q)
    except Exception:
        logging.exception("Ошибка нейросети")
        return await wait.edit_text("⚠️ Нейросеть сейчас не отвечает. Попробуйте позже.")
    await wait.edit_text(answer[:4000])


@dp.message(Command("anim"))
async def anim_cmd(m: Message):
    await m.answer(ANIM_HELP)


# ---------- опрос за бесплатные дни ----------
class Sv(StatesGroup):
    question = State()
    days = State()
    reply = State()
    answering = State()


db.executescript("""
CREATE TABLE IF NOT EXISTS surveys(id INTEGER PRIMARY KEY AUTOINCREMENT, question TEXT NOT NULL,
    days INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS survey_answers(id INTEGER PRIMARY KEY AUTOINCREMENT, survey_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL, name TEXT, username TEXT, text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    created_at INTEGER NOT NULL, UNIQUE(survey_id, user_id));
""")
SV_MAX_DAYS = 30        # максимум дней за один ответ
SV_ANSWER_WINDOW = 900  # секунд на написание ответа после нажатия кнопки


def sv_active():
    return db.execute("SELECT * FROM surveys WHERE active=1 ORDER BY id DESC LIMIT 1").fetchone()


def sv_back():
    return [btn("⬅️ К опросу", "sv:menu")]


def sv_menu():
    s = sv_active()
    if not s:
        return ("📝 Опрос за бесплатные дни\n\nСейчас активного опроса нет. Опрос запускаете только вы: пишете вопрос, "
                "число дней и выбираете, кому отправить. Дни выдаются лишь после вашего подтверждения.",
                kb_of([[btn("➕ Новый опрос", "sv:new")], back_row()]))
    total = one("SELECT COUNT(*) FROM survey_answers WHERE survey_id=?", s["id"])
    pending = one("SELECT COUNT(*) FROM survey_answers WHERE survey_id=? AND status='pending'", s["id"])
    return (f"📝 Опрос идёт\n\n{s['question']}\n\n🎁 За ответ: +{s['days']} дн. (после вашего подтверждения)\n"
            f"✉️ Ответов: {total}, на проверке: {pending}",
            kb_of([[btn(f"📬 Ответы на проверке ({pending})", "sv:pending")],
                   [btn("🛑 Закрыть опрос", "sv:close")], back_row()]))


def sv_answer_kb(aid):
    return kb_of([[btn("✅ Подтвердить", f"svok:{aid}"), btn("❌ Отклонить", f"svno:{aid}")],
                  [btn("💬 Ответить", f"svre:{aid}")]])


def sv_admin_text(a):
    s = db.execute("SELECT * FROM surveys WHERE id=?", (a["survey_id"],)).fetchone()
    return (f"📝 <b>Ответ на опрос</b> (+{s['days']} дн. после подтверждения)\n\n"
            f"{person(a['user_id'], a['name'] or 'без имени', a['username'] or '')}\n\n"
            f"<b>Вопрос:</b> {esc(s['question'])}\n<b>Ответ:</b> {esc(a['text'])}")


async def sv_mark(q: CallbackQuery, line):
    try:
        await q.message.edit_text(q.message.html_text + f"\n\n{line}", parse_mode="HTML", reply_markup=None)
    except Exception:
        pass


async def sv_send(bot: Bot, ids, sid):
    global broadcast_running
    s = db.execute("SELECT * FROM surveys WHERE id=?", (sid,)).fetchone()
    text = (f"📝 Короткий опрос\n\n{s['question']}\n\n"
            f"🎁 За ответ: +{s['days']} {days_word(s['days'])} доступа (после проверки администратором)")
    kb = kb_of([[btn("✍️ Ответить", f"svans:{sid}")]])
    ok = blocked = failed = 0
    try:
        for uid in ids:
            for _ in range(2):
                try:
                    await bot.send_message(uid, text, reply_markup=kb)
                    ok += 1
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                    continue
                except TelegramForbiddenError:
                    blocked += 1
                except Exception:
                    failed += 1
                break
            else:
                failed += 1
            await asyncio.sleep(0.05)
    finally:
        broadcast_running = False
    await bot.send_message(ADMIN_ID, f"📝 Опрос разослан\n✅ Доставлено: {ok}\n🚫 Заблокировали бота: {blocked}\n"
                                     f"⚠️ Ошибок: {failed}\n\nОтветы будут приходить сюда с кнопками «Подтвердить» и «Ответить».")


@dp.callback_query(F.data.startswith("sv:"), IsAdmin())
async def sv_admin_cb(q: CallbackQuery, state: FSMContext, bot: Bot):
    global broadcast_running
    await q.answer()
    p = q.data.split(":")
    act = p[1]
    if act == "menu":
        await state.clear()
        text, kb = sv_menu()
        return await show(q, text, kb)
    if act == "new":
        if sv_active():
            return await show(q, "Сначала закройте текущий опрос.", kb_of([sv_back()]))
        await state.set_state(Sv.question)
        return await show(q, "Напишите вопрос для пользователей (до 500 символов), например: «Чего вам не хватает "
                             "в боте?»\n/cancel — отмена", kb_of([sv_back()]))
    if act == "aud" and p[2] in AUDIENCES:
        data = await state.get_data()
        if not data.get("question") or not data.get("days"):
            text, kb = sv_menu()
            return await show(q, text, kb)
        n = len(audience_ids(p[2]))
        return await show(q, f"Проверьте:\n\n📝 {data['question']}\n🎁 За ответ: +{data['days']} дн. "
                             f"(после вашего подтверждения)\n👥 Получателей: {n}",
                          kb_of([[btn(f"✅ Разослать ({n})", f"sv:go:{p[2]}")], [btn("❌ Отмена", "sv:menu")]]))
    if act == "go" and p[2] in AUDIENCES:
        data = await state.get_data()
        if broadcast_running:
            return await show(q, "Сейчас идёт другая рассылка, подождите её окончания.", kb_of([sv_back()]))
        if not data.get("question") or not data.get("days") or sv_active():
            text, kb = sv_menu()
            return await show(q, text, kb)
        ids = audience_ids(p[2])
        with db:
            sid = db.execute("INSERT INTO surveys(question, days, created_at) VALUES(?,?,?)",
                             (data["question"], data["days"], int(time.time()))).lastrowid
        await state.clear()
        broadcast_running = True
        task = asyncio.create_task(sv_send(bot, ids, sid))
        bg_tasks.add(task)
        task.add_done_callback(bg_tasks.discard)
        return await show(q, f"✅ Опрос запущен, рассылка идёт в фоне ({len(ids)} получателей). "
                             "Ответы будут приходить сюда.", kb_of([[btn("📝 К опросу", "sv:menu")]]))
    if act == "pending":
        rows = db.execute("SELECT * FROM survey_answers WHERE status='pending' ORDER BY id LIMIT 5").fetchall()
        if not rows:
            return await show(q, "Нет ответов на проверке.", kb_of([sv_back()]))
        for a in rows:
            await q.message.answer(sv_admin_text(a), parse_mode="HTML", reply_markup=sv_answer_kb(a["id"]))
        return
    if act == "close":
        with db:
            db.execute("UPDATE surveys SET active=0 WHERE active=1")
        text, kb = sv_menu()
        return await show(q, "🛑 Опрос закрыт. Новые ответы не принимаются, неразобранные остаются на проверке.\n\n" + text, kb)


@dp.message(Sv.question, IsAdmin())
async def sv_question(m: Message, state: FSMContext):
    text = (m.text or "").strip()
    if not text or len(text) > 500:
        return await m.answer("Пришлите вопрос текстом, до 500 символов. /cancel — отмена")
    await state.update_data(question=text)
    await state.set_state(Sv.days)
    await m.answer(f"Сколько дней доступа давать за подтверждённый ответ? Число от 1 до {SV_MAX_DAYS}.\n/cancel — отмена")


@dp.message(Sv.days, IsAdmin())
async def sv_days(m: Message, state: FSMContext):
    t = (m.text or "").strip()
    if not t.isdigit() or not 1 <= int(t) <= SV_MAX_DAYS:
        return await m.answer(f"Нужно число от 1 до {SV_MAX_DAYS}. /cancel — отмена")
    await state.update_data(days=int(t))
    await m.answer("Кому отправить опрос?", reply_markup=kb_of([
        [btn(f"Всем ({len(audience_ids('all'))})", "sv:aud:all")],
        [btn(f"С активным доступом ({len(audience_ids('active'))})", "sv:aud:active")],
        [btn(f"С истёкшим доступом ({len(audience_ids('expired'))})", "sv:aud:expired")],
        [btn("❌ Отмена", "sv:menu")]]))


@dp.callback_query(F.data.startswith("svans:"))
async def sv_user_start(q: CallbackQuery, state: FSMContext):
    await q.answer()
    sid, uid = int(q.data.split(":")[1]), q.from_user.id
    if not db.execute("SELECT 1 FROM surveys WHERE id=? AND active=1", (sid,)).fetchone():
        return await q.message.answer("Этот опрос уже закрыт.")
    u = db.execute("SELECT banned FROM users WHERE id=?", (uid,)).fetchone()
    if not u or u["banned"]:
        return
    if db.execute("SELECT 1 FROM survey_answers WHERE survey_id=? AND user_id=?", (sid, uid)).fetchone():
        return await q.message.answer("Вы уже ответили на этот опрос, спасибо!")
    await state.set_state(Sv.answering)
    await state.update_data(sid=sid, t=time.time())
    await q.message.answer("✍️ Напишите ответ одним сообщением (до 1000 символов).\nОтмена: /cancel")


@dp.message(Command("cancel"))
async def user_cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отменено.")


@dp.message(Sv.answering)
async def sv_user_answer(m: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    if time.time() - data.get("t", 0) > SV_ANSWER_WINDOW:
        await state.clear()
        return await m.answer("Время на ответ истекло. Нажмите «Ответить» в сообщении с опросом ещё раз.")
    text = (m.text or "").strip()
    if not text:
        return await m.answer("Пришлите ответ текстом.")
    if text.startswith("/"):
        await state.clear()
        return await m.answer("Отменено.")
    if len(text) > 1000:
        return await m.answer("Слишком длинно, сократите до 1000 символов.")
    sid = data.get("sid")
    if not db.execute("SELECT 1 FROM surveys WHERE id=? AND active=1", (sid,)).fetchone():
        await state.clear()
        return await m.answer("Этот опрос уже закрыт.")
    try:
        with db:
            aid = db.execute("INSERT INTO survey_answers(survey_id, user_id, name, username, text, created_at) "
                             "VALUES(?,?,?,?,?,?)", (sid, m.from_user.id, m.from_user.full_name,
                                                      m.from_user.username or "", text, int(time.time()))).lastrowid
    except sqlite3.IntegrityError:
        await state.clear()
        return await m.answer("Вы уже ответили на этот опрос, спасибо!")
    await state.clear()
    await m.answer("✅ Спасибо! Ответ отправлен на проверку. Дни добавятся после подтверждения администратором.")
    if ADMIN_ID is not None:
        a = db.execute("SELECT * FROM survey_answers WHERE id=?", (aid,)).fetchone()
        await bot.send_message(ADMIN_ID, sv_admin_text(a), parse_mode="HTML", reply_markup=sv_answer_kb(aid))


@dp.callback_query(F.data.startswith("svok:"), IsAdmin())
async def sv_ok(q: CallbackQuery, bot: Bot):
    aid = int(q.data.split(":")[1])
    a = db.execute("SELECT a.*, s.days FROM survey_answers a JOIN surveys s ON s.id=a.survey_id WHERE a.id=?",
                   (aid,)).fetchone()
    if not a:
        return await q.answer("Ответ не найден", show_alert=True)
    with db:
        done = db.execute("UPDATE survey_answers SET status='approved' WHERE id=? AND status='pending'",
                          (aid,)).rowcount
    if not done:
        return await q.answer("Этот ответ уже обработан", show_alert=True)
    extend(a["user_id"], a["days"])
    await q.answer("Дни начислены")
    try:
        await bot.send_message(a["user_id"], f"🎉 Спасибо за ответ! Вам добавлено +{a['days']} {days_word(a['days'])} доступа.")
    except Exception:
        pass
    await sv_mark(q, f"✅ Подтверждено: начислено +{a['days']} дн.")


@dp.callback_query(F.data.startswith("svno:"), IsAdmin())
async def sv_no(q: CallbackQuery, bot: Bot):
    aid = int(q.data.split(":")[1])
    a = db.execute("SELECT * FROM survey_answers WHERE id=?", (aid,)).fetchone()
    if not a:
        return await q.answer("Ответ не найден", show_alert=True)
    with db:
        done = db.execute("UPDATE survey_answers SET status='rejected' WHERE id=? AND status='pending'",
                          (aid,)).rowcount
    if not done:
        return await q.answer("Этот ответ уже обработан", show_alert=True)
    await q.answer("Отклонено")
    try:
        await bot.send_message(a["user_id"], "К сожалению, ваш ответ в опросе не засчитан.")
    except Exception:
        pass
    await sv_mark(q, "❌ Отклонено")


@dp.callback_query(F.data.startswith("svre:"), IsAdmin())
async def sv_reply_start(q: CallbackQuery, state: FSMContext):
    await q.answer()
    await state.set_state(Sv.reply)
    await state.update_data(aid=int(q.data.split(":")[1]))
    await q.message.answer("Напишите ответ пользователю одним сообщением. /cancel — отмена")


@dp.message(Sv.reply, IsAdmin())
async def sv_reply_send(m: Message, state: FSMContext, bot: Bot):
    if not m.text:
        return await m.answer("Пришлите ответ текстом. /cancel — отмена")
    data = await state.get_data()
    a = db.execute("SELECT * FROM survey_answers WHERE id=?", (data.get("aid"),)).fetchone()
    await state.clear()
    if not a:
        return await m.answer("Ответ не найден.")
    try:
        await bot.send_message(a["user_id"], "💬 Ответ администратора на ваш ответ в опросе:\n\n" + m.text)
    except Exception:
        return await m.answer("Не удалось отправить: возможно, пользователь заблокировал бота.")
    await m.answer("✅ Ответ отправлен." + (" Теперь можно подтвердить или отклонить ответ:" if a["status"] == "pending" else ""),
                   reply_markup=sv_answer_kb(a["id"]) if a["status"] == "pending" else None)


async def setup_commands(bot: Bot):
    """Список команд: появляется кнопкой «Меню» рядом со строкой ввода."""
    user_cmds = [BotCommand(command="start", description="🏠 Главное меню"),
                 BotCommand(command="history", description="🗂 Архив переписок"),
                 BotCommand(command="buy", description="⭐ Оплатить доступ"),
                 BotCommand(command="promo", description="🎁 Ввести промокод"),
                 BotCommand(command="search", description="🔎 Поиск по архиву"),
                 BotCommand(command="stats", description="📊 Моя статистика"),
                 BotCommand(command="alerts", description="🔔 Слова-алерты"),
                 BotCommand(command="autoreply", description="🤖 Автоответчик"),
                 BotCommand(command="anim", description="🎭 Анимации в чатах"),
                 BotCommand(command="ask", description="🧠 Вопрос нейросети"),
                 BotCommand(command="paysupport", description="💬 Вопросы по оплате")]
    await bot.set_my_commands(user_cmds)
    if ADMIN_ID is not None:  # у владельца в меню есть ещё админ-команды
        await bot.set_my_commands(user_cmds + [BotCommand(command="admin", description="🛠 Админ-панель"),
                                               BotCommand(command="myid", description="🆔 Мой Telegram ID")],
                                  scope=BotCommandScopeChat(chat_id=ADMIN_ID))


async def main():
    logging.basicConfig(level=logging.INFO)
    print("1/3 Файл запущен, читаю token.txt...")
    token = read_setting("BOT_TOKEN", "token.txt")
    if not token:
        raise SystemExit("Не найден token.txt рядом с bot.py или он пустой.")
    if ":" not in token or " " in token:
        raise SystemExit("В token.txt должен быть токен от @BotFather (вид 1234567890:AAAbbb...). Сейчас там что-то другое.")
    print(f"2/3 Токен найден. Прокси: {PROXY or 'нет'}. Подключаюсь к Telegram...")
    if PROXY and not check_proxy():
        raise SystemExit(1)
    session = AiohttpSession(proxy=PROXY) if PROXY else AiohttpSession()
    bot = Bot(token, session=session)
    try:
        me = await bot.get_me()
        try:
            await setup_commands(bot)
        except Exception as e:
            print(f"Не удалось обновить меню команд: {e}")
        print(f"3/3 Готово! Бот @{me.username} работает. Не закрывайте это окно.")
        for coro in (backup_loop(bot), reminder_loop(bot), scheduled_loop(bot)):
            task = asyncio.create_task(coro)
            bg_tasks.add(task)
            task.add_done_callback(bg_tasks.discard)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    except Exception as e:
        print(f"ОШИБКА: {type(e).__name__}: {e}")
        raise
    finally:
        await bot.session.close()
        print("Бот остановлен.")


if __name__ == "__main__":
    asyncio.run(main())
