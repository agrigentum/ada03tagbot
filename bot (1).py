"""Telegram-бот для тегов в группе: /all, /admins, свои списки тегов. Без рекламы.

Bot API не даёт ботам список участников группы, поэтому бот запоминает тех,
кто пишет в группе, вступает в неё или добавляется сам командой /join.
Админ может загрузить готовый список ников командой /import: их бот тегает через @ник.

Переменные окружения:
  BOT_TOKEN  - токен от @BotFather (обязательно)
  DB_PATH    - путь к файлу базы, по умолчанию bot.db (на Railway: /data/bot.db)
"""
import asyncio
import html
import logging
import os
import random
import re
import sqlite3
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

BATCH = 5            # сколько человек тегать в одном сообщении
PAUSE = 3.0          # пауза между сообщениями (лимит Telegram: ~20 сообщений в минуту в группе)
COOLDOWNS = [0, 60, 300, 900, 3600]   # варианты паузы между вызовами /all для обычных участников
EMOJIS = "🍎 🍊 🍋 🍉 🍇 🍓 🍒 🥝 🍍 🥥 🌵 🌻 🌈 ⭐ 🔥 ⚡ 🍀 🌙 ☀️ ❄️ 🎈 🎯 🎲 🎸 🚀 🐱 🐶 🦊 🐼 🐸 🐧 🦄 🐝 🐙 🦋".split()
USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")
IMPORT_LIMIT = 1000  # сколько ников можно загрузить в одну группу
TAG_NAME = re.compile(r"[a-zа-яё0-9_]{1,32}")
ALL_TRIGGER = re.compile(r"(^|\s)@(all|все|everyone)\b", re.IGNORECASE)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # в адресах запросов виден токен
log = logging.getLogger("bot")


# ---------- база ----------

SETTINGS_DEFAULTS = {
    "who": "all",        # кто может звать всех: all или admins
    "cooldown": 300,     # пауза между /all для обычных участников, секунд
    "style": "names",    # names или emoji
    "trigger": 1,        # реагировать на @all в тексте
    "last_call": 0.0,
}


ALL_TABLES = ("members", "settings", "tags", "tag_members", "imported", "tag_usernames")


class DB:
    def __init__(self, path: str):
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        self.c = sqlite3.connect(path)
        self.c.row_factory = sqlite3.Row
        with self.c:
            self.c.executescript(
                """
                CREATE TABLE IF NOT EXISTS members(
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    username TEXT NOT NULL DEFAULT '',
                    optout INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(chat_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS settings(
                    chat_id INTEGER PRIMARY KEY,
                    who TEXT NOT NULL DEFAULT 'all',
                    cooldown INTEGER NOT NULL DEFAULT 300,
                    style TEXT NOT NULL DEFAULT 'names',
                    trigger INTEGER NOT NULL DEFAULT 1,
                    last_call REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS tags(
                    chat_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    PRIMARY KEY(chat_id, name)
                );
                CREATE TABLE IF NOT EXISTS tag_members(
                    chat_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    PRIMARY KEY(chat_id, name, user_id)
                );
                -- ники, загруженные списком (/import): бот тегает их через @ник
                CREATE TABLE IF NOT EXISTS imported(
                    chat_id INTEGER NOT NULL,
                    username TEXT NOT NULL,
                    PRIMARY KEY(chat_id, username)
                );
                -- ники в своих списках, если человек боту ещё не знаком
                CREATE TABLE IF NOT EXISTS tag_usernames(
                    chat_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    username TEXT NOT NULL,
                    PRIMARY KEY(chat_id, name, username)
                );
                """
            )

    # участники
    def upsert_member(self, chat_id: int, user):
        with self.c:
            self.c.execute(
                "INSERT INTO members(chat_id, user_id, name, username) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(chat_id, user_id) DO UPDATE SET name = excluded.name, username = excluded.username",
                (chat_id, user.id, user.full_name or "", (user.username or "").lower()),
            )

    def remove_member(self, chat_id: int, user_id: int):
        row = self.c.execute(
            "SELECT username FROM members WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
        ).fetchone()
        with self.c:
            if row and row["username"]:
                for table in ("imported", "tag_usernames"):
                    self.c.execute(
                        f"DELETE FROM {table} WHERE chat_id = ? AND username = ?", (chat_id, row["username"])
                    )
            self.c.execute("DELETE FROM members WHERE chat_id = ? AND user_id = ?", (chat_id, user_id))
            self.c.execute("DELETE FROM tag_members WHERE chat_id = ? AND user_id = ?", (chat_id, user_id))

    def set_optout(self, chat_id: int, user_id: int, value: bool):
        with self.c:
            self.c.execute(
                "UPDATE members SET optout = ? WHERE chat_id = ? AND user_id = ?",
                (int(value), chat_id, user_id),
            )

    def members(self, chat_id: int):
        return self.c.execute(
            "SELECT * FROM members WHERE chat_id = ? ORDER BY name", (chat_id,)
        ).fetchall()

    def find_by_username(self, chat_id: int, username: str):
        return self.c.execute(
            "SELECT * FROM members WHERE chat_id = ? AND username = ?", (chat_id, username.lower())
        ).fetchone()

    def remove_chat(self, chat_id: int):
        with self.c:
            for table in ALL_TABLES:
                self.c.execute(f"DELETE FROM {table} WHERE chat_id = ?", (chat_id,))

    def migrate(self, old_id: int, new_id: int):
        with self.c:
            for table in ALL_TABLES:
                self.c.execute(f"UPDATE OR REPLACE {table} SET chat_id = ? WHERE chat_id = ?", (new_id, old_id))

    # настройки
    def settings(self, chat_id: int):
        with self.c:
            self.c.execute("INSERT OR IGNORE INTO settings(chat_id) VALUES(?)", (chat_id,))
        return self.c.execute("SELECT * FROM settings WHERE chat_id = ?", (chat_id,)).fetchone()

    def set_setting(self, chat_id: int, key: str, value):
        assert key in SETTINGS_DEFAULTS, key
        self.settings(chat_id)
        with self.c:
            self.c.execute(f"UPDATE settings SET {key} = ? WHERE chat_id = ?", (value, chat_id))

    # свои теги
    def tags(self, chat_id: int):
        return [
            {"name": t["name"], "n": len(people_in_tag(chat_id, t["name"]))}
            for t in self.c.execute(
                "SELECT name FROM tags WHERE chat_id = ? ORDER BY name", (chat_id,)
            ).fetchall()
        ]

    def tag_exists(self, chat_id: int, name: str) -> bool:
        return self.c.execute(
            "SELECT 1 FROM tags WHERE chat_id = ? AND name = ?", (chat_id, name)
        ).fetchone() is not None

    def create_tag(self, chat_id: int, name: str):
        with self.c:
            self.c.execute("INSERT OR IGNORE INTO tags(chat_id, name) VALUES(?, ?)", (chat_id, name))

    def delete_tag(self, chat_id: int, name: str):
        with self.c:
            self.c.execute("DELETE FROM tags WHERE chat_id = ? AND name = ?", (chat_id, name))
            self.c.execute("DELETE FROM tag_members WHERE chat_id = ? AND name = ?", (chat_id, name))
            self.c.execute("DELETE FROM tag_usernames WHERE chat_id = ? AND name = ?", (chat_id, name))

    def tag_add(self, chat_id: int, name: str, user_id: int):
        with self.c:
            self.c.execute(
                "INSERT OR IGNORE INTO tag_members(chat_id, name, user_id) VALUES(?, ?, ?)",
                (chat_id, name, user_id),
            )

    def tag_remove(self, chat_id: int, name: str, user_id: int):
        with self.c:
            self.c.execute(
                "DELETE FROM tag_members WHERE chat_id = ? AND name = ? AND user_id = ?",
                (chat_id, name, user_id),
            )

    def tag_members(self, chat_id: int, name: str):
        return self.c.execute(
            "SELECT m.* FROM tag_members t JOIN members m "
            "ON m.chat_id = t.chat_id AND m.user_id = t.user_id "
            "WHERE t.chat_id = ? AND t.name = ? ORDER BY m.name",
            (chat_id, name),
        ).fetchall()

    def tag_usernames(self, chat_id: int, name: str) -> list[str]:
        return [r["username"] for r in self.c.execute(
            "SELECT username FROM tag_usernames WHERE chat_id = ? AND name = ?", (chat_id, name)
        )]

    def tag_add_username(self, chat_id: int, name: str, username: str):
        with self.c:
            self.c.execute(
                "INSERT OR IGNORE INTO tag_usernames(chat_id, name, username) VALUES(?, ?, ?)",
                (chat_id, name, username),
            )

    def tag_remove_username(self, chat_id: int, name: str, username: str):
        with self.c:
            self.c.execute(
                "DELETE FROM tag_usernames WHERE chat_id = ? AND name = ? AND username = ?",
                (chat_id, name, username),
            )

    # загруженный список ников
    def imported(self, chat_id: int) -> list[str]:
        return [r["username"] for r in self.c.execute(
            "SELECT username FROM imported WHERE chat_id = ? ORDER BY username", (chat_id,)
        )]

    def import_usernames(self, chat_id: int, usernames: list[str]) -> int:
        before = len(self.imported(chat_id))
        with self.c:
            self.c.executemany(
                "INSERT OR IGNORE INTO imported(chat_id, username) VALUES(?, ?)",
                [(chat_id, u) for u in usernames],
            )
        return len(self.imported(chat_id)) - before

    def forget_usernames(self, chat_id: int, usernames: list[str]) -> int:
        with self.c:
            return sum(
                self.c.execute(
                    "DELETE FROM imported WHERE chat_id = ? AND username = ?", (chat_id, u)
                ).rowcount
                for u in usernames
            )

    def clear_imported(self, chat_id: int) -> int:
        with self.c:
            return self.c.execute("DELETE FROM imported WHERE chat_id = ?", (chat_id,)).rowcount


db = DB(os.getenv("DB_PATH", "bot.db"))


def combine(chat_id: int, members, usernames) -> list[dict]:
    """Знакомые участники + ники из списков. Ник знакомого человека не дублируется."""
    people = [dict(m) for m in members]
    known = {p["username"] for p in people if p["username"]}
    for u in usernames:
        if u in known:
            continue
        row = db.find_by_username(chat_id, u)
        if row:  # человек знаком, но не входит в members-выборку (например, в своём списке)
            people.append(dict(row))
        else:
            people.append({"user_id": None, "name": "", "username": u, "optout": 0})
        known.add(u)
    return people


def everyone(chat_id: int) -> list[dict]:
    return combine(chat_id, db.members(chat_id), db.imported(chat_id))


def people_in_tag(chat_id: int, name: str) -> list[dict]:
    return combine(chat_id, db.tag_members(chat_id, name), db.tag_usernames(chat_id, name))


def parse_usernames(text: str) -> list[str]:
    """Ники из вставленного списка: @nick, t.me/nick или просто nick; через пробел, запятую или с новой строки."""
    result = []
    for token in re.split(r"[\s,;]+", text or ""):
        token = re.sub(r"^(https?://)?(t\.me|telegram\.me)/", "", token.strip()).lstrip("@").rstrip(".:!?)")
        if USERNAME.fullmatch(token):
            u = token.lower()
            if u not in result:
                result.append(u)
    return result


def command_body(update: Update) -> str:
    """Текст после команды целиком, с переносами строк (context.args их теряет)."""
    text = update.effective_message.text or ""
    parts = text.split(maxsplit=1)
    return parts[1] if len(parts) > 1 else ""
running: dict[int, asyncio.Task] = {}   # текущая рассылка тегов в каждой группе


# ---------- общие функции ----------

async def is_admin(bot, chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except TelegramError:
        return False
    return member.status in ("administrator", "creator")


def mention(member, style: str) -> str:
    if member["user_id"] is None:  # знаем только ник: обычное упоминание тоже присылает уведомление
        return f"@{member['username']}"
    if style == "emoji":
        label = EMOJIS[member["user_id"] % len(EMOJIS)]
    else:
        name = member["name"] or member["username"] or "участник"
        label = html.escape(name[:32])
    return f'<a href="tg://user?id={member["user_id"]}">{label}</a>'


def fmt_cooldown(s: int) -> str:
    if s == 0:
        return "нет"
    if s < 3600:
        return f"{s // 60} мин"
    return f"{s // 3600} ч"


async def send_retry(bot, chat_id: int, text: str, reply_to=None) -> bool:
    for _ in range(3):
        try:
            await bot.send_message(
                chat_id, text, parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_to_message_id=reply_to,
            )
            return True
        except RetryAfter as e:
            await asyncio.sleep(float(getattr(e, "retry_after", 5)) + 1)
        except TelegramError as e:
            if reply_to is not None:  # сообщение-вызов могли удалить, пробуем без ответа
                reply_to = None
                continue
            log.warning("Не удалось отправить в %s: %s", chat_id, e)
            return False
    return False


async def tag_people(bot, chat_id: int, people, header: str, style: str, reply_to):
    try:
        batches = [people[i:i + BATCH] for i in range(0, len(people), BATCH)]
        for i, batch in enumerate(batches):
            text = ", ".join(mention(p, style) for p in batch)
            if i == 0 and header:
                text = f"{header}\n\n{text}"
            if not await send_retry(bot, chat_id, text, reply_to if i == 0 else None):
                break
            if i + 1 < len(batches):
                await asyncio.sleep(PAUSE)
    finally:
        running.pop(chat_id, None)


def header_text(caller, text: str, label: str) -> str:
    who = html.escape(caller.full_name or "Кто-то")
    head = f"📢 <b>{who}</b> зовёт {label}"
    if text:
        head += f":\n{html.escape(text[:1000])}"
    return head


async def start_tagging(update: Update, context: ContextTypes.DEFAULT_TYPE, people, label: str, text: str):
    """Общая часть для /all, /admins и /tag: права, пауза, запуск рассылки."""
    msg = update.effective_message
    chat_id = update.effective_chat.id
    caller = update.effective_user
    s = db.settings(chat_id)
    admin = await is_admin(context.bot, chat_id, caller.id)

    if s["who"] == "admins" and not admin:
        await msg.reply_text("В этой группе звать всех могут только админы.")
        return
    task = running.get(chat_id)
    if task and not task.done():
        await msg.reply_text("Я уже тегаю. Остановить: /stop")
        return
    left = s["last_call"] + s["cooldown"] - time.time()
    if not admin and left > 0:
        await msg.reply_text(f"Слишком часто. Можно снова через {int(left) // 60 + 1} мин.")
        return

    caller_username = (caller.username or "").lower()
    people = [
        p for p in people
        if p["user_id"] != caller.id
        and not (caller_username and p["user_id"] is None and p["username"] == caller_username)
        and not p["optout"]
    ]
    if not people:
        await msg.reply_text(
            "Некого тегать. Я знаю только тех, кто писал в группе после моего добавления. "
            "Остальные могут добавиться командой /join, а админ может загрузить список ников: /import"
        )
        return
    db.set_setting(chat_id, "last_call", time.time())
    running[chat_id] = context.application.create_task(
        tag_people(context.bot, chat_id, people, header_text(caller, text, label), s["style"], msg.message_id)
    )


async def refresh_admins(bot, chat_id: int):
    """Админов Telegram отдаёт целиком, так что их бот знает всегда."""
    try:
        admins = await bot.get_chat_administrators(chat_id)
    except TelegramError:
        return []
    result = []
    for a in admins:
        if not a.user.is_bot:
            db.upsert_member(chat_id, a.user)
            result.append(a.user.id)
    return result


def args_text(context) -> str:
    return " ".join(context.args or []).strip()


# ---------- сбор участников ----------

async def collect(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    if msg is None or chat is None:
        return
    if msg.migrate_to_chat_id:
        db.migrate(chat.id, msg.migrate_to_chat_id)
        return
    user = msg.from_user
    if user and not user.is_bot:
        db.upsert_member(chat.id, user)
    for new in msg.new_chat_members or []:
        if new.id == context.bot.id:
            continue
        if not new.is_bot:
            db.upsert_member(chat.id, new)
    left = msg.left_chat_member
    if left:
        if left.id == context.bot.id:
            db.remove_chat(chat.id)
        else:
            db.remove_member(chat.id, left.id)


async def on_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Вступил или вышел участник (приходит, если бот админ)."""
    change = update.chat_member
    user = change.new_chat_member.user
    if user.is_bot:
        return
    if change.new_chat_member.status in ("left", "kicked"):
        db.remove_member(change.chat.id, user.id)
    else:
        db.upsert_member(change.chat.id, user)


async def on_my_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    change = update.my_chat_member
    chat = change.chat
    if chat.type not in ("group", "supergroup"):
        return
    if change.new_chat_member.status in ("left", "kicked"):
        db.remove_chat(chat.id)
        return
    if change.old_chat_member.status in ("left", "kicked"):
        await refresh_admins(context.bot, chat.id)
        try:
            await context.bot.send_message(
                chat.id,
                "Привет! Я тегаю участников: /all, /admins, свои списки через /tag. Справка: /help\n\n"
                "Telegram не даёт ботам список участников, поэтому я запоминаю тех, кто пишет. "
                "Чтобы я видел все сообщения, сделайте меня админом. "
                "Кто не пишет, но хочет получать теги, — нажмите /join.",
            )
        except TelegramError:
            pass


# ---------- команды ----------

HELP = (
    "<b>Теги</b>\n"
    "/all [текст] — тегнуть всех (или просто напишите @all в сообщении)\n"
    "/admins [текст] — тегнуть админов\n"
    "/tag имя [текст] — тегнуть свой список\n"
    "/stop — остановить тегание\n\n"
    "<b>Участники</b>\n"
    "/join — добавить себя, чтобы меня тегали\n"
    "/notag — не тегать меня в /all\n"
    "/count — сколько участников я знаю\n\n"
    "<b>Готовый список ников</b>\n"
    "/import @ник @ник… — загрузить список, /all будет тегать и их (админы)\n"
    "/imported — показать загруженный список\n"
    "/forget @ник… — убрать из списка, /clearimport — очистить (админы)\n\n"
    "<b>Свои списки</b>\n"
    "/tags — все списки\n"
    "/jointag имя, /leavetag имя — вступить в список или выйти\n"
    "/newtag имя, /deltag имя — создать или удалить список (админы)\n"
    "/addtag имя @ник… — добавить людей в список (админы; можно ответом на сообщение или списком ников)\n"
    "/rmtag имя @ник… — убрать людей из списка (админы)\n\n"
    "/settings — настройки группы (админы)\n\n"
    "Telegram не даёт ботам список участников, поэтому я знаю тех, кто писал после моего "
    "добавления, вступал в группу, нажал /join или есть в загруженном списке. "
    "Чтобы видеть все сообщения, мне нужны права админа."
)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = HELP
    if update.effective_chat.type == "private":
        text = "Добавьте меня в группу и сделайте админом.\n\n" + HELP
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await refresh_admins(context.bot, chat_id)
    await start_tagging(update, context, everyone(chat_id), "всех", args_text(context))


async def on_trigger(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Сообщение с @all / @все в тексте."""
    msg = update.effective_message
    text = msg.text or msg.caption or ""
    chat_id = update.effective_chat.id
    if not ALL_TRIGGER.search(text) or not db.settings(chat_id)["trigger"]:
        return
    if msg.from_user is None or msg.from_user.is_bot:
        return
    await refresh_admins(context.bot, chat_id)
    # текст уже в сообщении, на которое бот ответит, повторять не нужно
    await start_tagging(update, context, everyone(chat_id), "всех", "")


async def cmd_admins(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    ids = set(await refresh_admins(context.bot, chat_id))
    people = [m for m in db.members(chat_id) if m["user_id"] in ids]
    # отказ от тегов в /all не мешает звать админов
    people = [dict(p, optout=0) for p in people]
    await start_tagging(update, context, people, "админов", args_text(context))


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    task = running.get(chat_id)
    if not task or task.done():
        await update.effective_message.reply_text("Сейчас я никого не тегаю.")
        return
    task.cancel()
    running.pop(chat_id, None)
    await update.effective_message.reply_text("Остановил.")


async def cmd_join(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user = update.effective_user
    db.upsert_member(chat_id, user)
    db.set_optout(chat_id, user.id, False)
    await update.effective_message.reply_text("Готово, теперь я буду тегать вас в /all.")


async def cmd_notag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user = update.effective_user
    db.upsert_member(chat_id, user)
    db.set_optout(chat_id, user.id, True)
    await update.effective_message.reply_text(
        "Больше не буду тегать вас в /all. Админов /admins по-прежнему зовёт. Вернуть: /join"
    )


async def cmd_count(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await refresh_admins(context.bot, chat_id)
    members = everyone(chat_id)
    optout = sum(1 for m in members if m["optout"])
    try:
        total = await context.bot.get_chat_member_count(chat_id)
        total_text = f" из {total}" if total else ""
    except TelegramError:
        total_text = ""
    by_nick = sum(1 for m in members if m["user_id"] is None)
    text = f"Всего в /all: {sum(1 for m in members if not m['optout'])} человек"
    text += f" (участников в группе по данным Telegram: {total_text.removeprefix(' из ')}, вместе с ботами)." if total_text else "."
    if by_nick:
        text += f"\nИз них только по нику из загруженного списка: {by_nick}."
    if optout:
        text += f"\nОтказались от тегов: {optout}."
    text += "\nКого нет в списке — пусть напишет в чат или нажмёт /join."
    await update.effective_message.reply_text(text)


# ---------- загруженный список ников ----------

async def cmd_import(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_admin(update, context):
        return
    chat_id = update.effective_chat.id
    usernames = parse_usernames(command_body(update))
    reply = update.effective_message.reply_to_message
    if not usernames and reply:  # можно ответить /import на сообщение со списком
        usernames = parse_usernames(reply.text or reply.caption or "")
    if not usernames:
        await update.effective_message.reply_text(
            "Пришлите список ников после команды, например:\n"
            "/import @nick1 @nick2 @nick3\n\n"
            "Можно вставить столбиком, через запятую, с @ или без. "
            "Или ответьте командой /import на сообщение со списком."
        )
        return
    space = IMPORT_LIMIT - len(db.imported(chat_id))
    if space <= 0:
        await update.effective_message.reply_text(f"В списке уже {IMPORT_LIMIT} ников, больше нельзя.")
        return
    added = db.import_usernames(chat_id, usernames[:space])
    total = len(db.imported(chat_id))
    text = f"Добавлено новых ников: {added}, всего в списке: {total}. Теперь /all тегает и их."
    if len(usernames) > space:
        text += f"\nНе влезло: {len(usernames) - space} (лимит {IMPORT_LIMIT})."
    await update.effective_message.reply_text(text)


async def cmd_forget(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_admin(update, context):
        return
    usernames = parse_usernames(command_body(update))
    if not usernames:
        await update.effective_message.reply_text("Как пользоваться: /forget @nick @nick")
        return
    removed = db.forget_usernames(update.effective_chat.id, usernames)
    await update.effective_message.reply_text(f"Убрано из списка: {removed}.")


async def cmd_imported(update: Update, context: ContextTypes.DEFAULT_TYPE):
    names = db.imported(update.effective_chat.id)
    if not names:
        await update.effective_message.reply_text("Загруженного списка нет. Админ может добавить: /import @nick …")
        return
    # ники без @, чтобы просмотр списка никого не будил
    body = ", ".join(names)
    text = f"Загружено ников: {len(names)}\n\n{body}"
    if len(text) > 4000:
        text = text[:3990] + "…"
    await update.effective_message.reply_text(text)


async def cmd_clearimport(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_admin(update, context):
        return
    removed = db.clear_imported(update.effective_chat.id)
    await update.effective_message.reply_text(f"Загруженный список очищен, удалено ников: {removed}.")


# ---------- свои списки ----------

def tag_name_arg(context):
    if not context.args:
        return None
    name = context.args[0].lower().lstrip("#")
    return name if TAG_NAME.fullmatch(name) else None


async def require_admin(update: Update, context) -> bool:
    if await is_admin(context.bot, update.effective_chat.id, update.effective_user.id):
        return True
    await update.effective_message.reply_text("Эта команда только для админов группы.")
    return False


async def cmd_tags(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tags = db.tags(update.effective_chat.id)
    if not tags:
        await update.effective_message.reply_text("Списков пока нет. Админ может создать: /newtag имя")
        return
    lines = [f"• <code>{html.escape(t['name'])}</code> — {t['n']} чел." for t in tags]
    await update.effective_message.reply_text(
        "<b>Списки</b>\n" + "\n".join(lines) + "\n\nТегнуть: /tag имя текст\nВступить: /jointag имя",
        parse_mode=ParseMode.HTML,
    )


async def cmd_newtag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_admin(update, context):
        return
    name = tag_name_arg(context)
    if not name:
        await update.effective_message.reply_text(
            "Как пользоваться: /newtag имя (буквы, цифры и _, до 32 символов)"
        )
        return
    chat_id = update.effective_chat.id
    if db.tag_exists(chat_id, name):
        await update.effective_message.reply_text(f"Список «{name}» уже есть.")
        return
    db.create_tag(chat_id, name)
    await update.effective_message.reply_text(
        f"Список «{name}» создан. Вступить: /jointag {name}\n"
        f"Добавить людей: /addtag {name} @ник (или ответом на сообщение)"
    )


async def cmd_deltag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_admin(update, context):
        return
    name = tag_name_arg(context)
    chat_id = update.effective_chat.id
    if not name or not db.tag_exists(chat_id, name):
        await update.effective_message.reply_text("Нет такого списка. Все списки: /tags")
        return
    db.delete_tag(chat_id, name)
    await update.effective_message.reply_text(f"Список «{name}» удалён.")


def collect_targets(update: Update, context):
    """Люди из ответа и из @ников в аргументах. Возвращает (знакомые {id: имя}, незнакомые ники)."""
    chat_id = update.effective_chat.id
    found, missing = {}, []
    reply = update.effective_message.reply_to_message
    if reply and reply.from_user and not reply.from_user.is_bot:
        db.upsert_member(chat_id, reply.from_user)
        found[reply.from_user.id] = reply.from_user.full_name
    for username in parse_usernames(" ".join((context.args or [])[1:])):
        row = db.find_by_username(chat_id, username)
        if row:
            found[row["user_id"]] = row["name"] or f"@{username}"
        else:
            missing.append(username)
    return found, missing


async def change_tag_members(update: Update, context, add: bool):
    if not await require_admin(update, context):
        return
    chat_id = update.effective_chat.id
    name = tag_name_arg(context)
    cmd = "addtag" if add else "rmtag"
    if not name or not db.tag_exists(chat_id, name):
        await update.effective_message.reply_text(
            f"Как пользоваться: /{cmd} имя @ник @ник (или ответом на сообщение). Все списки: /tags"
        )
        return
    found, missing = collect_targets(update, context)
    for user_id in found:
        (db.tag_add if add else db.tag_remove)(chat_id, name, user_id)
    for username in missing:  # незнакомых храним по нику и тегаем через @ник
        (db.tag_add_username if add else db.tag_remove_username)(chat_id, name, username)
    names = [n or "участник" for n in found.values()] + [f"@{u}" for u in missing]
    parts = []
    if names:
        parts.append(("Добавлены в «{}»: {}" if add else "Убраны из «{}»: {}").format(name, ", ".join(names)))
    if not parts:
        parts.append(f"Укажите людей: /{cmd} {name} @ник или ответьте командой на сообщение.")
    await update.effective_message.reply_text("\n".join(parts))


async def cmd_addtag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await change_tag_members(update, context, add=True)


async def cmd_rmtag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await change_tag_members(update, context, add=False)


async def cmd_jointag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    name = tag_name_arg(context)
    if not name or not db.tag_exists(chat_id, name):
        await update.effective_message.reply_text("Нет такого списка. Все списки: /tags")
        return
    db.upsert_member(chat_id, update.effective_user)
    db.tag_add(chat_id, name, update.effective_user.id)
    await update.effective_message.reply_text(f"Вы в списке «{name}».")


async def cmd_leavetag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    name = tag_name_arg(context)
    if not name or not db.tag_exists(chat_id, name):
        await update.effective_message.reply_text("Нет такого списка. Все списки: /tags")
        return
    db.tag_remove(chat_id, name, update.effective_user.id)
    await update.effective_message.reply_text(f"Вы вышли из списка «{name}».")


async def cmd_tag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    name = tag_name_arg(context)
    if not name or not db.tag_exists(chat_id, name):
        await update.effective_message.reply_text("Как пользоваться: /tag имя текст. Все списки: /tags")
        return
    people = [dict(p, optout=0) for p in people_in_tag(chat_id, name)]  # в свой список вступили сами
    text = " ".join(context.args[1:]).strip()
    await start_tagging(update, context, people, f"«{html.escape(name)}»", text)


# ---------- настройки ----------

def settings_view(chat_id: int):
    s = db.settings(chat_id)
    text = (
        "<b>Настройки</b>\n\n"
        f"Кто может звать всех: {'все участники' if s['who'] == 'all' else 'только админы'}\n"
        f"Пауза между вызовами (для не-админов): {fmt_cooldown(s['cooldown'])}\n"
        f"Как выглядят теги: {'имена' if s['style'] == 'names' else 'эмодзи'}\n"
        f"Реагировать на @all в тексте: {'да' if s['trigger'] else 'нет'}"
    )
    rows = [
        [InlineKeyboardButton("👥 Кто может звать", callback_data="s:who")],
        [InlineKeyboardButton(f"⏱ Пауза: {fmt_cooldown(s['cooldown'])}", callback_data="s:cooldown")],
        [InlineKeyboardButton("🎨 Вид тегов", callback_data="s:style")],
        [InlineKeyboardButton("@all в тексте: " + ("вкл" if s["trigger"] else "выкл"), callback_data="s:trigger")],
    ]
    return text, InlineKeyboardMarkup(rows)


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await require_admin(update, context):
        return
    text, markup = settings_view(update.effective_chat.id)
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def on_settings_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    chat_id = q.message.chat.id
    if not await is_admin(context.bot, chat_id, q.from_user.id):
        await q.answer("Менять настройки могут только админы.", show_alert=True)
        return
    await q.answer()
    s = db.settings(chat_id)
    key = q.data.split(":", 1)[1]
    if key == "who":
        db.set_setting(chat_id, "who", "admins" if s["who"] == "all" else "all")
    elif key == "cooldown":
        i = COOLDOWNS.index(s["cooldown"]) if s["cooldown"] in COOLDOWNS else 0
        db.set_setting(chat_id, "cooldown", COOLDOWNS[(i + 1) % len(COOLDOWNS)])
    elif key == "style":
        db.set_setting(chat_id, "style", "emoji" if s["style"] == "names" else "names")
    elif key == "trigger":
        db.set_setting(chat_id, "trigger", 0 if s["trigger"] else 1)
    text, markup = settings_view(chat_id)
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except TelegramError:
        pass


# ---------- запуск ----------

async def post_init(app: Application):
    await app.bot.set_my_commands([
        ("all", "Тегнуть всех"),
        ("admins", "Тегнуть админов"),
        ("tag", "Тегнуть свой список"),
        ("stop", "Остановить тегание"),
        ("join", "Добавить себя в теги"),
        ("notag", "Не тегать меня"),
        ("tags", "Свои списки"),
        ("count", "Сколько участников я знаю"),
        ("import", "Загрузить список ников (админы)"),
        ("imported", "Показать загруженный список"),
        ("settings", "Настройки (админы)"),
        ("help", "Все команды"),
    ])


def main():
    app = Application.builder().token(os.environ["BOT_TOKEN"]).post_init(post_init).build()
    groups = filters.ChatType.GROUPS

    # запоминаем всех, кто пишет, отдельной группой обработчиков: срабатывает всегда
    app.add_handler(MessageHandler(groups, collect), group=-1)

    app.add_handler(CommandHandler(["start", "help"], cmd_help))
    commands = {
        "all": cmd_all, "admins": cmd_admins, "stop": cmd_stop,
        "join": cmd_join, "notag": cmd_notag, "count": cmd_count,
        "tags": cmd_tags, "tag": cmd_tag, "newtag": cmd_newtag, "deltag": cmd_deltag,
        "addtag": cmd_addtag, "rmtag": cmd_rmtag, "jointag": cmd_jointag, "leavetag": cmd_leavetag,
        "settings": cmd_settings,
        "import": cmd_import, "forget": cmd_forget, "imported": cmd_imported, "clearimport": cmd_clearimport,
    }
    for name, handler in commands.items():
        app.add_handler(CommandHandler(name, handler, filters=groups))
    app.add_handler(CallbackQueryHandler(on_settings_button, pattern=r"^s:"))
    app.add_handler(MessageHandler(groups & (filters.TEXT | filters.CAPTION) & ~filters.COMMAND, on_trigger))
    app.add_handler(ChatMemberHandler(on_chat_member, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(ChatMemberHandler(on_my_member, ChatMemberHandler.MY_CHAT_MEMBER))
    log.info("Бот запущен")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
