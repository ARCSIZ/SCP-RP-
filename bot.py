
import asyncio
import html
import logging
import os
import re
import sqlite3
import time

from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import (
    Message,
    ChatMemberUpdated,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ChatPermissions,
)

# ============================================================
# CONFIGURATION
# ============================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0"))

CHAT_ID = int(os.getenv("CHAT_ID", "-1006065053570"))
WELCOME_THREAD_ID = int(os.getenv("WELCOME_THREAD_ID", "4"))

DB_PATH = os.getenv("DB_PATH", "scp_moderation.sqlite3")

DOSSIER_URL = "https://t.me/c/6065053570/8/9"
DEPARTMENTS_URL = "https://t.me/c/6065053570/12"

WELCOME_DELETE_SECONDS = 30

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

logger = logging.getLogger("SCP-RP")

router = Router()

# ============================================================
# DATABASE
# ============================================================

def db():
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def init_db():

    with db() as c:

        c.executescript("""

        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            seen_at INTEGER
        );

        CREATE TABLE IF NOT EXISTS roles (
            rank INTEGER PRIMARY KEY,
            name TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS user_roles (
            user_id INTEGER PRIMARY KEY,
            rank INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS role_permissions (
            rank INTEGER,
            permission TEXT,
            PRIMARY KEY(rank, permission)
        );

        CREATE TABLE IF NOT EXISTS sanctions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            kind TEXT,
            reason TEXT,
            issuer_id INTEGER,
            issuer_name TEXT,
            created_at INTEGER,
            expires_at INTEGER,
            active INTEGER DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS warnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            reason TEXT,
            issuer_id INTEGER,
            issuer_name TEXT,
            created_at INTEGER,
            active INTEGER DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS dossiers (
            user_id INTEGER PRIMARY KEY,
            character_name TEXT,
            clearance TEXT,
            department TEXT,
            position TEXT,
            updated_by INTEGER,
            updated_at INTEGER
        );

        """)

        c.execute("""
            INSERT OR IGNORE INTO roles(rank,name)
            VALUES(10,'Владелец')
        """)

        c.execute("""
            INSERT OR IGNORE INTO roles(rank,name)
            VALUES(9,'Заместитель владельца')
        """)

        c.execute("""
            INSERT OR IGNORE INTO roles(rank,name)
            VALUES(8,'Главный администратор')
        """)

        for permission in PERMISSIONS:
            c.execute("""
                INSERT OR IGNORE INTO role_permissions
                VALUES(10,?)
            """, (permission,))

        if OWNER_ID:
            c.execute("""
                INSERT OR REPLACE INTO user_roles
                VALUES(?,10)
            """, (OWNER_ID,))


# ============================================================
# PERMISSIONS
# ============================================================

PERMISSION_LABELS = {
    "promote": "Повысить",
    "mute": "Мут / Размут",
    "ban": "Бан / Разбан",
    "warn": "Варн / Снять варн",
    "kick": "Кик",
    "lists": "Бан лист / Мут лист",
    "reason": "Причина",
    "id": ".ид",
    "dossier": "Управление досье",
    "roles": "Управление ролями",
}

PERMISSIONS = set(PERMISSION_LABELS)


def get_rank(user_id):

    if user_id == OWNER_ID and OWNER_ID:
        return 10

    with db() as c:
        row = c.execute(
            "SELECT rank FROM user_roles WHERE user_id=?",
            (user_id,)
        ).fetchone()

    return row["rank"] if row else 0


def has_permission(user_id, permission):

    rank = get_rank(user_id)

    if rank == 10:
        return True

    if rank <= 0:
        return False

    with db() as c:
        row = c.execute("""
            SELECT 1 FROM role_permissions
            WHERE rank=? AND permission=?
        """, (rank, permission)).fetchone()

    return row is not None


def role_name(rank):

    with db() as c:
        row = c.execute(
            "SELECT name FROM roles WHERE rank=?",
            (rank,)
        ).fetchone()

    return row["name"] if row else "Нет роли"


# ============================================================
# USER DATABASE
# ============================================================

def remember_user(user):

    if not user or user.is_bot:
        return

    with db() as c:
        c.execute("""
            INSERT INTO users(user_id,username,full_name,seen_at)
            VALUES(?,?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET
            username=excluded.username,
            full_name=excluded.full_name,
            seen_at=excluded.seen_at
        """, (
            user.id,
            user.username.lower() if user.username else None,
            user.full_name,
            int(time.time())
        ))


def find_username(username):

    username = username.lstrip("@").lower()

    with db() as c:
        row = c.execute(
            "SELECT user_id FROM users WHERE username=?",
            (username,)
        ).fetchone()

    return row["user_id"] if row else None


# ============================================================
# TARGET RESOLUTION
# ============================================================

async def resolve_target(message, text):

    text = text.strip()

    if message.reply_to_message:
        target = message.reply_to_message.from_user

        if target:
            remember_user(target)
            return target.id, text

    parts = text.split(maxsplit=1)

    if not parts:
        return None, ""

    first = parts[0].rstrip(",")

    rest = parts[1] if len(parts) > 1 else ""

    if first.isdigit():
        return int(first), rest

    if first.startswith("@"):
        return find_username(first), rest

    return None, text


async def check_permission(message, permission):

    if has_permission(message.from_user.id, permission):
        return True

    await message.reply(
        "⛔ <b>ДОСТУП ЗАПРЕЩЁН</b>\n\n"
        "Ваш уровень допуска не позволяет выполнить эту операцию."
    )

    return False


async def get_target(message, text):

    user_id, rest = await resolve_target(message, text)

    if not user_id:
        await message.reply(
            "❌ Не удалось определить пользователя.\n\n"
            "Используйте ответ на сообщение, Telegram ID "
            "или ранее известный @username."
        )
        return None, rest

    if user_id == message.from_user.id:
        await message.reply("Нельзя применять эту операцию к себе.")
        return None, rest

    if user_id == OWNER_ID and message.from_user.id != OWNER_ID:
        await message.reply("⛔ Нельзя применять наказания к владельцу.")
        return None, rest

    if get_rank(user_id) >= get_rank(message.from_user.id) and message.from_user.id != OWNER_ID:
        await message.reply("⛔ Нельзя применять эту операцию к равному или старшему рангу.")
        return None, rest

    return user_id, rest


# ============================================================
# TIME SYSTEM
# ============================================================

TIME_UNITS = {
    "м": 60,
    "мин": 60,
    "минута": 60,
    "минуты": 60,
    "минут": 60,

    "ч": 3600,
    "час": 3600,
    "часа": 3600,
    "часов": 3600,

    "д": 86400,
    "день": 86400,
    "дня": 86400,
    "дней": 86400,

    "н": 604800,
    "неделя": 604800,
    "недели": 604800,
    "недель": 604800,

    "мес": 2592000,
    "месяц": 2592000,
    "месяца": 2592000,
    "месяцев": 2592000,

    "г": 31536000,
    "год": 31536000,
    "года": 31536000,
    "лет": 31536000,
}


def parse_duration(number, unit):

    try:
        number = int(number)
    except (ValueError, TypeError):
        return None

    if number <= 0:
        return None

    factor = TIME_UNITS.get(unit.lower().rstrip("."))

    if not factor:
        return None

    return number * factor


def format_date(timestamp):

    if not timestamp:
        return "Навсегда"

    return datetime.fromtimestamp(timestamp).strftime(
        "%d.%m.%Y %H:%M"
    )


def remaining_time(timestamp):

    if not timestamp:
        return "Навсегда"

    left = timestamp - int(time.time())

    if left <= 0:
        return "Срок истёк"

    for seconds, name in [
        (31536000, "лет"),
        (2592000, "месяцев"),
        (604800, "недель"),
        (86400, "дней"),
        (3600, "часов"),
        (60, "минут"),
    ]:

        if left >= seconds:
            return f"{left // seconds} {name}"

    return "Менее минуты"


# ============================================================
# SANCTIONS DATABASE
# ============================================================

def add_sanction(user_id, kind, reason, issuer, expires):

    with db() as c:

        c.execute("""
            UPDATE sanctions
            SET active=0
            WHERE user_id=? AND kind=? AND active=1
        """, (user_id, kind))

        c.execute("""
            INSERT INTO sanctions(
                user_id,kind,reason,issuer_id,
                issuer_name,created_at,expires_at,active
            )
            VALUES(?,?,?,?,?,?,?,1)
        """, (
            user_id,
            kind,
            reason,
            issuer.id,
            issuer.full_name,
            int(time.time()),
            expires
        ))


def close_sanction(user_id, kind):

    with db() as c:
        c.execute("""
            UPDATE sanctions SET active=0
            WHERE user_id=? AND kind=? AND active=1
        """, (user_id, kind))


def get_sanction(user_id, kind):

    now = int(time.time())

    with db() as c:
        row = c.execute("""
            SELECT * FROM sanctions
            WHERE user_id=? AND kind=? AND active=1
            ORDER BY id DESC LIMIT 1
        """, (user_id, kind)).fetchone()

    if row and row["expires_at"] and row["expires_at"] <= now:

        close_sanction(user_id, kind)

        return None

    return row


# ============================================================
# TELEGRAM PERMISSIONS
# ============================================================

MUTED_PERMISSIONS = ChatPermissions(
    can_send_messages=False,
    can_send_audios=False,
    can_send_documents=False,
    can_send_photos=False,
    can_send_videos=False,
    can_send_video_notes=False,
    can_send_voice_notes=False,
    can_send_polls=False,
    can_send_other_messages=False,
    can_add_web_page_previews=False,
)

UNMUTED_PERMISSIONS = ChatPermissions(
    can_send_messages=True,
    can_send_audios=True,
    can_send_documents=True,
    can_send_photos=True,
    can_send_videos=True,
    can_send_video_notes=True,
    can_send_voice_notes=True,
    can_send_polls=True,
    can_send_other_messages=True,
    can_add_web_page_previews=True,
)


# ============================================================
# HELP SYSTEM
# ============================================================

def help_text(user_id):

    rank = get_rank(user_id)

    lines = [
        "╔══ <b>SCP FOUNDATION</b> ══╗",
        "<b>СИСТЕМА КОМАНД</b>",
        "",
        f"Ваш ранг: <b>{html.escape(role_name(rank))}</b>",
        "",
        "<b>ОСНОВНЫЕ КОМАНДЫ</b>",
        "/start — запуск бота",
        "/help — список команд",
        "Мое досье — просмотр личного досье",
    ]

    commands = {
        "promote": [
            "Повысить [цель] — назначить администратором"
        ],
        "mute": [
            "Мут [цель] [число] [время] — выдать мут",
            "Размут [цель] — снять мут",
        ],
        "ban": [
            "Бан [цель] [число] [время] — выдать бан",
            "Разбан [цель] — снять бан",
        ],
        "warn": [
            "Варн [цель] — выдать предупреждение",
            "Снять варн [цель] — снять предупреждение",
        ],
        "kick": [
            "Кик [цель] — удалить из группы",
        ],
        "lists": [
            "Бан лист — список заблокированных",
            "Мут лист — список замученных",
        ],
        "reason": [
            "Причина [цель] — информация о наказании",
        ],
        "id": [
            ".ид [цель] — узнать ID пользователя",
        ],
        "dossier": [
            "Досье установить [цель] | ФИО | допуск | департамент | должность",
        ],
        "roles": [
            "Создать роль [ранг] [название]",
            "Назначить роль [цель] [ранг]",
            "Роли — список рангов",
            "Права [ранг] all/none/ключи",
        ],
    }

    for permission, items in commands.items():

        if has_permission(user_id, permission):

            lines.append("")
            lines.append(f"<b>{html.escape(PERMISSION_LABELS[permission]).upper()}</b>")

            lines.extend(items)

    lines.extend([
        "",
        "<i>Цель можно указать ответом на сообщение, "
        "через Telegram ID или известный @username.</i>",
        "",
        "<i>Secure. Contain. Protect.</i>",
    ])

    return "\n".join(lines)


# ============================================================
# START / HELP
# ============================================================

@router.message(Command("start"))
async def start_command(message: Message):

    remember_user(message.from_user)

    if message.chat.type == "private":

        await message.answer(
            "🛡️ <b>SCP FOUNDATION</b>\n\n"
            "Система управления персоналом и безопасности объекта.\n\n"
            "Я являюсь официальным ботом управления SCP RP.\n\n"
            "Используйте /help для просмотра доступных команд.\n\n"
            "<i>Secure. Contain. Protect.</i>"
        )

    else:

        await message.reply(
            "🛡️ Система SCP Foundation активирована.\n"
            "Используйте /help для списка доступных команд."
        )


@router.message(Command("help"))
async def help_command(message: Message):

    remember_user(message.from_user)

    await message.answer(
        help_text(message.from_user.id)
    )


# ============================================================
# DOSSIER
# ============================================================

@router.message()
async def handle_text(message: Message, bot: Bot):

    if not message.from_user or not message.text:
        return

    if message.chat.id != CHAT_ID and message.chat.type != "private":
        return

    remember_user(message.from_user)

    text = message.text.strip()

    # --------------------------------------------------------
    # MY DOSSIER
    # --------------------------------------------------------

    if text.casefold() == "мое досье":

        with db() as c:
            row = c.execute(
                "SELECT * FROM dossiers WHERE user_id=?",
                (message.from_user.id,)
            ).fetchone()

        if not row:

            await message.reply(
                "📁 <b>ЛИЧНОЕ ДОСЬЕ НЕ НАЙДЕНО</b>\n\n"
                "Ваше досье ещё не зарегистрировано.\n"
                "Обратитесь к администратору объекта."
            )

        else:

            await message.reply(
                "╔══ <b>ЛИЧНОЕ ДОСЬЕ</b> ══╗\n\n"
                f"👤 ФИО: <b>{html.escape(row['character_name'])}</b>\n"
                f"🔐 Допуск: <b>{html.escape(row['clearance'])}</b>\n"
                f"🏢 Департамент: <b>{html.escape(row['department'])}</b>\n"
                f"📌 Должность: <b>{html.escape(row['position'])}</b>\n\n"
                "<i>SCP FOUNDATION // PERSONNEL DATABASE</i>"
            )

        return

    # --------------------------------------------------------
    # DOSSIER ADMINISTRATION
    # --------------------------------------------------------

    if text.casefold().startswith("досье установить"):

        if not await check_permission(message, "dossier"):
            return

        data = text[len("досье установить"):].strip()

        uid, rest = await resolve_target(message, data)

        if not uid or "|" not in rest:

            await message.reply(
                "Формат:\n"
                "<code>Досье установить [ID] | ФИО | допуск | департамент | должность</code>\n\n"
                "Либо ответьте на сообщение пользователя."
            )

            return

        fields = [x.strip() for x in rest.split("|")]

        if len(fields) != 4 or any(not x for x in fields):

            await message.reply("Необходимо заполнить все четыре поля.")

            return

        with db() as c:

            c.execute("""
                INSERT INTO dossiers(
                    user_id,character_name,clearance,
                    department,position,updated_by,updated_at
                )
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET
                    character_name=excluded.character_name,
                    clearance=excluded.clearance,
                    department=excluded.department,
                    position=excluded.position,
                    updated_by=excluded.updated_by,
                    updated_at=excluded.updated_at
            """, (
                uid,
                *fields,
                message.from_user.id,
                int(time.time())
            ))

        await message.reply(
            f"✅ Досье <code>{uid}</code> сохранено."
        )

        return

    # --------------------------------------------------------
    # ROLE CREATION
    # --------------------------------------------------------

    if text.casefold().startswith("создать роль"):

        if not await check_permission(message, "roles"):
            return

        match = re.match(
            r"создать роль\s+([1-9])\s+(.+)",
            text,
            re.I
        )

        if not match:

            await message.reply(
                "Формат: Создать роль [ранг 1-9] [название]"
            )

            return

        rank = int(match.group(1))
        name = match.group(2).strip()

        with db() as c:

            count = c.execute(
                "SELECT COUNT(*) n FROM roles"
            ).fetchone()["n"]

            exists = c.execute(
                "SELECT 1 FROM roles WHERE rank=?",
                (rank,)
            ).fetchone()

            if not exists and count >= 10:

                await message.reply("Достигнут лимит в 10 ролей.")

                return

            c.execute("""
                INSERT INTO roles(rank,name)
                VALUES(?,?)
                ON CONFLICT(rank) DO UPDATE SET name=excluded.name
            """, (rank, name[:50]))

        await message.reply(
            f"✅ Ранг {rank}: <b>{html.escape(name[:50])}</b>"
        )

        return

    # --------------------------------------------------------
    # ROLE ASSIGNMENT
    # --------------------------------------------------------

    if text.casefold().startswith("назначить роль"):

        if not await check_permission(message, "roles"):
            return

        data = text[len("назначить роль"):].strip()

        uid, rest = await resolve_target(message, data)

        try:
            rank = int(rest.strip())
        except ValueError:
            rank = 0

        with db() as c:
            exists = c.execute(
                "SELECT 1 FROM roles WHERE rank=?",
                (rank,)
            ).fetchone()

        if not uid or not exists:

            await message.reply(
                "Формат: Назначить роль [ID] [ранг]\n"
                "Или ответьте на сообщение: Назначить роль [ранг]"
            )

            return

        if rank == 10 and message.from_user.id != OWNER_ID:
            await message.reply("Только владелец может назначить 10-й ранг.")
            return

        if message.from_user.id != OWNER_ID and rank >= get_rank(message.from_user.id):
            await message.reply("Нельзя назначить равный или более высокий ранг.")
            return

        with db() as c:

            c.execute("""
                INSERT INTO user_roles(user_id,rank)
                VALUES(?,?)
                ON CONFLICT(user_id) DO UPDATE SET rank=excluded.rank
            """, (uid, rank))

        await message.reply(
            f"✅ Пользователю <code>{uid}</code> назначен ранг "
            f"<b>{html.escape(role_name(rank))}</b>."
        )

        return

    # --------------------------------------------------------
    # PERMISSIONS CONFIGURATION
    # --------------------------------------------------------

    if text.casefold().startswith("права"):

        if not await check_permission(message, "roles"):
            return

        match = re.match(r"права\s+(\d+)\s+(.+)", text, re.I)

        if not match:

            await message.reply(
                "Формат: Права [ранг] [all/none/ключи]\n\n"
                "Ключи:\n"
                + "\n".join(
                    f"<code>{k}</code> — {v}"
                    for k, v in PERMISSION_LABELS.items()
                )
            )

            return

        rank = int(match.group(1))
        spec = match.group(2).strip().lower()

        if rank not in range(1, 10):

            await message.reply("Настраивать можно только ранги 1–9.")

            return

        if spec == "all":
            selected = PERMISSIONS

        elif spec == "none":
            selected = set()

        else:

            selected = {
                x.strip() for x in spec.split(",")
            }

            if not selected.issubset(PERMISSIONS):

                await message.reply("Обнаружен неизвестный ключ прав.")

                return

        with db() as c:

            if not c.execute(
                "SELECT 1 FROM roles WHERE rank=?",
                (rank,)
            ).fetchone():

                await message.reply("Сначала создайте этот ранг.")

                return

            c.execute(
                "DELETE FROM role_permissions WHERE rank=?",
                (rank,)
            )

            c.executemany(
                "INSERT INTO role_permissions(rank,permission) VALUES(?,?)",
                [(rank, p) for p in selected]
            )

        await message.reply(
            f"✅ Полномочия ранга {rank} обновлены."
        )

        return

    # --------------------------------------------------------
    # ROLE LIST
    # --------------------------------------------------------

    if text.casefold() == "роли":

        if not await check_permission(message, "roles"):
            return

        with db() as c:

            rows = c.execute(
                "SELECT rank,name FROM roles ORDER BY rank DESC"
            ).fetchall()

        await message.reply(
            "🏷️ <b>АДМИНИСТРАТИВНАЯ ИЕРАРХИЯ</b>\n\n"
            + "\n".join(
                f"{r['rank']}. {html.escape(r['name'])}"
                for r in rows
            )
        )

        return

    # --------------------------------------------------------
    # PROMOTE
    # --------------------------------------------------------

    if text.casefold().startswith("повысить"):

        if not await check_permission(message, "promote"):
            return

        uid, _ = await get_target(
            message,
            text[len("повысить"):].strip()
        )

        if not uid:
            return

        try:

            await bot.promote_chat_member(
                CHAT_ID,
                uid,
                can_manage_chat=True,
                can_delete_messages=True,
                can_manage_video_chats=False,
                can_restrict_members=False,
                can_promote_members=False,
                can_change_info=False,
                can_invite_users=True,
                can_pin_messages=False,
                can_manage_topics=False,
            )

            await message.reply(
                f"✅ Пользователь <code>{uid}</code> повышен до администратора."
            )

        except Exception:

            logger.exception("Promotion failed")

            await message.reply(
                "Не удалось повысить пользователя. "
                "Проверьте права бота на назначение администраторов."
            )

        return

    # --------------------------------------------------------
    # BAN / MUTE LISTS
    # --------------------------------------------------------

    if text.casefold() in ("бан лист", "мут лист"):

        if not await check_permission(message, "lists"):
            return

        kind = "ban" if text.casefold() == "бан лист" else "mute"

        now = int(time.time())

        with db() as c:

            rows = c.execute("""
                SELECT * FROM sanctions
                WHERE kind=? AND active=1
                ORDER BY created_at DESC
            """, (kind,)).fetchall()

        rows = [
            r for r in rows
            if not r["expires_at"] or r["expires_at"] > now
        ]

        title = "БАН-ЛИСТ" if kind == "ban" else "МУТ-ЛИСТ"

        if not rows:

            await message.reply(f"📋 <b>{title}</b>\nСписок пуст.")

            return

        blocks = []

        for r in rows:

            blocks.append(
                f"• <a href=\"tg://user?id={r['user_id']}\">Аккаунт</a>\n"
                f"  ID: <code>{r['user_id']}</code>\n"
                f"  Срок: {remaining_time(r['expires_at'])}\n"
                f"  Выдал: {html.escape(r['issuer_name'])}\n"
                f"  Причина: {html.escape(r['reason'])}"
            )

        await send_long_message(
            message,
            f"📋 <b>{title}</b>\n\n" + "\n\n".join(blocks)
        )

        return

    # --------------------------------------------------------
    # MODERATION COMMAND PARSING
    # --------------------------------------------------------

    match = re.match(
        r"^(мут|бан)\b(.*)$",
        text,
        re.I
    )

    if match:

        command = match.group(1).lower()
        data = match.group(2).strip()

        if data.casefold() == "лист":
            return

        permission = "mute" if command == "мут" else "ban"

        if not await check_permission(message, permission):
            return

        uid, rest = await get_target(message, data)

        if not uid:
            return

        parts = rest.split()

        duration = None
        reason = "Не указана"

        if len(parts) >= 2:

            duration = parse_duration(parts[0], parts[1])

            if duration is None:

                await message.reply(
                    "❌ Неверный формат времени.\n"
                    "Примеры: 10 минут, 2 часа, 3 дня, 1 неделя, 2 месяца, 10 лет."
                )

                return

            remaining = " ".join(parts[2:])

        else:
            remaining = rest

        if "|" in rest:
            reason = rest.split("|", 1)[1].strip() or "Не указана"
        elif remaining:
            reason = remaining

        expires = int(time.time()) + duration if duration else None

        # Telegram API принимает ограниченный срок за один вызов.
        api_until = min(
            expires,
            int(time.time()) + 366 * 86400
        ) if expires else None

        try:

            if command == "мут":

                await bot.restrict_chat_member(
                    CHAT_ID,
                    uid,
                    MUTED_PERMISSIONS,
                    until_date=api_until
                )

            else:

                await bot.ban_chat_member(
                    CHAT_ID,
                    uid,
                    until_date=api_until,
                    revoke_messages=False
                )

            add_sanction(
                uid,
                command,
                reason,
                message.from_user,
                expires
            )

            await message.reply(
                f"🔒 <b>{'МУТ' if command == 'мут' else 'БАН'} ПРИМЕНЁН</b>\n\n"
                f"ID: <code>{uid}</code>\n"
                f"Срок: <b>{remaining_time(expires)}</b>\n"
                f"Причина: {html.escape(reason)}"
            )

        except Exception:

            logger.exception("Sanction error")

            await message.reply(
                "Не удалось применить наказание. "
                "Проверьте права бота."
            )

        return

    # --------------------------------------------------------
    # UNMUTE / UNBAN / KICK
    # --------------------------------------------------------

    match = re.match(
        r"^(размут|разбан|кик)\b(.*)$",
        text,
        re.I
    )

    if match:

        command = match.group(1).lower()
        data = match.group(2).strip()

        permission = {
            "размут": "mute",
            "разбан": "ban",
            "кик": "kick",
        }[command]

        if not await check_permission(message, permission):
            return

        uid, _ = await get_target(message, data)

        if not uid:
            return

        try:

            if command == "размут":

                await bot.restrict_chat_member(
                    CHAT_ID,
                    uid,
                    UNMUTED_PERMISSIONS
                )

                close_sanction(uid, "мут")

            elif command == "разбан":

                await bot.unban_chat_member(
                    CHAT_ID,
                    uid,
                    only_if_banned=True
                )

                close_sanction(uid, "бан")

            else:

                await bot.ban_chat_member(
                    CHAT_ID,
                    uid,
                    revoke_messages=False
                )

                await bot.unban_chat_member(
                    CHAT_ID,
                    uid,
                    only_if_banned=True
                )

            await message.reply(
                f"✅ Операция «{command}» выполнена для <code>{uid}</code>."
            )

        except Exception:

            logger.exception("Unban/unmute/kick error")

            await message.reply("Не удалось выполнить операцию.")

        return

    # --------------------------------------------------------
    # WARN
    # --------------------------------------------------------

    if text.casefold().startswith("варн"):

        if not await check_permission(message, "warn"):
            return

        uid, rest = await get_target(
            message,
            text[len("варн"):].strip()
        )

        if not uid:
            return

        reason = (
            rest.split("|", 1)[1].strip()
            if "|" in rest else "Не указана"
        )

        with db() as c:

            c.execute("""
                INSERT INTO warnings(
                    user_id,reason,issuer_id,
                    issuer_name,created_at,active
                )
                VALUES(?,?,?,?,?,1)
            """, (
                uid,
                reason,
                message.from_user.id,
                message.from_user.full_name,
                int(time.time())
            ))

            count = c.execute("""
                SELECT COUNT(*) n FROM warnings
                WHERE user_id=? AND active=1
            """, (uid,)).fetchone()["n"]

        await message.reply(
            f"⚠️ <b>ПРЕДУПРЕЖДЕНИЕ ВЫДАНО</b>\n\n"
            f"ID: <code>{uid}</code>\n"
            f"Варны: <b>{count}/3</b>\n"
            f"Причина: {html.escape(reason)}"
        )

        if count >= 3:

            try:

                await bot.ban_chat_member(
                    CHAT_ID,
                    uid,
                    revoke_messages=False
                )

                add_sanction(
                    uid,
                    "бан",
                    "Автоматическая блокировка: 3/3 варнов",
                    message.from_user,
                    None
                )

                await message.reply(
                    f"⛔ Пользователь <code>{uid}</code> "
                    "заблокирован навсегда за 3/3 предупреждений."
                )

            except Exception:

                logger.exception("Automatic warn ban failed")

                await message.reply(
                    "⚠️ Лимит предупреждений достигнут, "
                    "но автоматический бан не выполнен. "
                    "Проверьте права бота."
                )

        return

    # --------------------------------------------------------
    # REMOVE WARN
    # --------------------------------------------------------

    if text.casefold().startswith("снять варн"):

        if not await check_permission(message, "warn"):
            return

        uid, _ = await get_target(
            message,
            text[len("снять варн"):].strip()
        )

        if not uid:
            return

        with db() as c:

            row = c.execute("""
                SELECT id FROM warnings
                WHERE user_id=? AND active=1
                ORDER BY id DESC LIMIT 1
            """, (uid,)).fetchone()

            if row:

                c.execute(
                    "UPDATE warnings SET active=0 WHERE id=?",
                    (row["id"],)
                )

            count = c.execute("""
                SELECT COUNT(*) n FROM warnings
                WHERE user_id=? AND active=1
            """, (uid,)).fetchone()["n"]

        await message.reply(
            f"✅ Последнее предупреждение снято.\n"
            f"Осталось: <b>{count}/3</b>"
        )

        return

    # --------------------------------------------------------
    # REASON
    # --------------------------------------------------------

    if text.casefold().startswith("причина"):

        if not await check_permission(message, "reason"):
            return

        uid, _ = await get_target(
            message,
            text[len("причина"):].strip()
        )

        if not uid:
            return

        ban = get_sanction(uid, "бан")
        mute = get_sanction(uid, "мут")

        row = ban or mute

        if not row:

            await message.reply(
                "Активное наказание не найдено."
            )

            return

        await message.reply(
            "📋 <b>ИНФОРМАЦИЯ О НАКАЗАНИИ</b>\n\n"
            f"Тип: {'Бан' if ban else 'Мут'}\n"
            f"Причина: {html.escape(row['reason'])}\n"
            f"Выдал: {html.escape(row['issuer_name'])}\n"
            f"Окончание: {format_date(row['expires_at'])}"
        )

        return

    # --------------------------------------------------------
    # USER ID
    # --------------------------------------------------------

    if text.casefold().startswith(".ид"):

        if not await check_permission(message, "id"):
            return

        uid, _ = await get_target(
            message,
            text[len(".ид"):].strip()
        )

        if uid:

            await message.reply(
                f"🆔 Telegram ID: <code>{uid}</code>"
            )

        return


# ============================================================
# LONG MESSAGE SPLITTER
# ============================================================

async def send_long_message(message, text):

    while text:

        part = text[:3800]
        text = text[3800:]

        await message.reply(part)


# ============================================================
# WELCOME MESSAGE
# ============================================================

@router.chat_member()
async def welcome_new_member(event: ChatMemberUpdated, bot: Bot):

    if event.chat.id != CHAT_ID:
        return

    old = event.old_chat_member.status
    new = event.new_chat_member.status

    member_statuses = {
        "member",
        "administrator",
        "creator",
        "restricted"
    }

    was_member = old in member_statuses
    is_member = new in member_statuses

    if was_member or not is_member:
        return

    user = event.new_chat_member.user

    if user.is_bot:
        return

    remember_user(user)

    mention = (
        f'<a href="tg://user?id={user.id}">'
        f'{html.escape(user.full_name)}</a>'
    )

    text = (
        "<b>SCP FOUNDATION // PERSONNEL INTAKE</b>\n"
        "<i>REGISTRATION SYSTEM</i>\n\n"

        f"🛡️ {mention}, добро пожаловать на объект Фонда SCP.\n\n"

        "Ваша регистрация в системе учёта персонала зафиксирована.\n\n"

        "⚠️ <b>ПРОТОКОЛ НОВОГО СОТРУДНИКА:</b>\n\n"

        "1. Создайте личное досье.\n"
        "2. Ознакомьтесь с доступными департаментами.\n"
        "3. Соблюдайте внутренние регламенты объекта.\n\n"

        "<i>Secure. Contain. Protect.</i>\n"
        "<code>Уровень доступа: НЕ НАЗНАЧЕН</code>"
    )

    try:

        sent = await bot.send_message(
            chat_id=CHAT_ID,
            message_thread_id=WELCOME_THREAD_ID,
            text=text,
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="📁 Создать досье",
                            url=DOSSIER_URL
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text="🏢 Департаменты",
                            url=DEPARTMENTS_URL
                        )
                    ],
                ]
            ),
            disable_web_page_preview=True
        )

        # Удаляем только наше приветствие через 30 секунд.
        await asyncio.sleep(WELCOME_DELETE_SECONDS)

        await bot.delete_message(
            chat_id=CHAT_ID,
            message_id=sent.message_id
        )

    except Exception:

        logger.exception("Welcome message error")


# ============================================================
# SANCTION EXPIRATION
# ============================================================

async def sanction_worker(bot):

    while True:

        now = int(time.time())

        try:

            with db() as c:

                rows = c.execute("""
                    SELECT * FROM sanctions
                    WHERE active=1
                    AND expires_at IS NOT NULL
                    AND expires_at<=?
                """, (now,)).fetchall()

            for row in rows:

                try:

                    if row["kind"] == "мут":

                        await bot.restrict_chat_member(
                            CHAT_ID,
                            row["user_id"],
                            UNMUTED_PERMISSIONS
                        )

                    elif row["kind"] == "бан":

                        await bot.unban_chat_member(
                            CHAT_ID,
                            row["user_id"],
                            only_if_banned=True
                        )

                    with db() as c:

                        c.execute(
                            "UPDATE sanctions SET active=0 WHERE id=?",
                            (row["id"],)
                        )

                except Exception:

                    logger.exception(
                        "Could not expire sanction %s",
                        row["id"]
                    )

        except Exception:

            logger.exception("Sanction worker error")

        await asyncio.sleep(30)


async def long_sanction_worker(bot):

    while True:

        try:

            now = int(time.time())

            with db() as c:

                rows = c.execute("""
                    SELECT * FROM sanctions
                    WHERE active=1
                    AND expires_at IS NOT NULL
                    AND expires_at>?
                    AND expires_at>?
                """, (
                    now,
                    now + 366 * 86400
                )).fetchall()

            for row in rows:

                api_until = min(
                    row["expires_at"],
                    now + 366 * 86400
                )

                if row["kind"] == "бан":

                    await bot.ban_chat_member(
                        CHAT_ID,
                        row["user_id"],
                        until_date=api_until,
                        revoke_messages=False
                    )

                elif row["kind"] == "мут":

                    await bot.restrict_chat_member(
                        CHAT_ID,
                        row["user_id"],
                        MUTED_PERMISSIONS,
                        until_date=api_until
                    )

        except Exception:

            logger.exception("Long sanction worker error")

        await asyncio.sleep(6 * 60 * 60)


# ============================================================
# STARTUP
# ============================================================

async def main():

    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN.")

    if not OWNER_ID:
        raise RuntimeError("Не задан OWNER_ID.")

    init_db()

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML
        )
    )

    dp = Dispatcher()
    dp.include_router(router)

    tasks = [
        asyncio.create_task(sanction_worker(bot)),
        asyncio.create_task(long_sanction_worker(bot)),
    ]

    logger.info("SCP RP Management System started.")

    try:

        await dp.start_polling(
            bot,
            allowed_updates=[
                "message",
                "chat_member"
            ]
        )

    finally:

        for task in tasks:
            task.cancel()

        await bot.session.close()


if __name__ == "__main__":

    asyncio.run(main())
