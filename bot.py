import asyncio
import html
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import Optional, Tuple

from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import ChatMemberUpdatedFilter
from aiogram.types import (
    Message, ChatMemberUpdated, InlineKeyboardMarkup, InlineKeyboardButton,
    ChatPermissions,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHAT_ID = int(os.getenv("CHAT_ID", "-1006065053570"))
WELCOME_THREAD_ID = int(os.getenv("WELCOME_THREAD_ID", "4"))
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "scp_moderation.sqlite3")

DOSSIER_URL = "https://t.me/c/6065053570/8/9"
DEPARTMENTS_URL = "https://t.me/c/6065053570/12"

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("scp-rp-bot")
router = Router()

WELCOME_KEYBOARD = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="📁 Создать досье", url=DOSSIER_URL)],
    [InlineKeyboardButton(text="🏢 Департаменты", url=DEPARTMENTS_URL)],
])

# Права, которыми можно управлять через систему рангов.
PERMISSION_LABELS = {
    "promote": "Повысить",
    "mute": "Мут / Размут",
    "warn": "Варн / Снять варн",
    "ban": "Бан / Разбан",
    "lists": "Бан лист / Мут лист",
    "reason": "Причина",
    "id": ".ид",
    "kick": "Кик",
    "dossier": "Управление досье",
    "roles": "Управление ролями и правами",
}
ALL_PERMISSIONS = set(PERMISSION_LABELS)

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY, username TEXT, full_name TEXT, seen_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS roles(
            rank INTEGER PRIMARY KEY CHECK(rank BETWEEN 1 AND 10),
            name TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS user_roles(
            user_id INTEGER PRIMARY KEY, rank INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS role_permissions(
            rank INTEGER NOT NULL, permission TEXT NOT NULL,
            PRIMARY KEY(rank, permission)
        );
        CREATE TABLE IF NOT EXISTS sanctions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL, kind TEXT NOT NULL,
            reason TEXT NOT NULL, issuer_id INTEGER NOT NULL,
            issuer_name TEXT NOT NULL, created_at INTEGER NOT NULL,
            expires_at INTEGER, active INTEGER NOT NULL DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS idx_sanctions_active ON sanctions(user_id, kind, active);
        CREATE TABLE IF NOT EXISTS warnings(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL, reason TEXT NOT NULL,
            issuer_id INTEGER NOT NULL, issuer_name TEXT NOT NULL,
            created_at INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS dossiers(
            user_id INTEGER PRIMARY KEY, character_name TEXT NOT NULL,
            clearance TEXT NOT NULL, department TEXT NOT NULL, position TEXT NOT NULL,
            updated_by INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        """)
        c.execute("INSERT OR IGNORE INTO roles(rank,name) VALUES(10,'Владелец')")
        c.execute("INSERT OR IGNORE INTO roles(rank,name) VALUES(9,'Заместитель владельца')")
        c.execute("INSERT OR IGNORE INTO roles(rank,name) VALUES(8,'Главный администратор')")
        # По умолчанию новые ранги закрыты от всех действий; владелец имеет полный доступ.
        for p in ALL_PERMISSIONS:
            c.execute("INSERT OR IGNORE INTO role_permissions(rank,permission) VALUES(10,?)", (p,))
        if OWNER_ID:
            c.execute("INSERT OR REPLACE INTO user_roles(user_id,rank) VALUES(?,10)", (OWNER_ID,))

def remember_user(user):
    if not user or user.is_bot:
        return
    with db() as c:
        c.execute("""INSERT INTO users(user_id,username,full_name,seen_at)
            VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
            username=excluded.username, full_name=excluded.full_name, seen_at=excluded.seen_at""",
            (user.id, user.username.lower() if user.username else None, user.full_name, int(time.time())))

def user_rank(user_id: int) -> int:
    with db() as c:
        row = c.execute("SELECT rank FROM user_roles WHERE user_id=?", (user_id,)).fetchone()
    return int(row["rank"]) if row else 0

def has_permission(user_id: int, permission: str) -> bool:
    rank = user_rank(user_id)
    if rank == 10:
        return True
    if rank <= 0:
        return False
    with db() as c:
        row = c.execute("SELECT 1 FROM role_permissions WHERE rank=? AND permission=?",
                        (rank, permission)).fetchone()
    return row is not None

def rank_name(rank: int) -> str:
    with db() as c:
        row = c.execute("SELECT name FROM roles WHERE rank=?", (rank,)).fetchone()
    return row["name"] if row else f"Ранг {rank}"

def user_label(user_id: int) -> str:
    with db() as c:
        row = c.execute("SELECT username,full_name FROM users WHERE user_id=?", (user_id,)).fetchone()
    if row:
        if row["username"]:
            return f"@{row['username']}"
        return row["full_name"] or str(user_id)
    return str(user_id)

def parse_duration(value: str, unit: Optional[str]) -> Optional[int]:
    if not value:
        return None
    try:
        n = int(value)
    except ValueError:
        return None
    if n <= 0:
        return None
    if not unit:
        return None
    u = unit.lower().rstrip(".")
    factors = {
        "м": 60, "мин": 60, "минута": 60, "минуты": 60, "минут": 60,
        "ч": 3600, "час": 3600, "часа": 3600, "часов": 3600,
        "д": 86400, "день": 86400, "дня": 86400, "дней": 86400,
        "н": 604800, "неделя": 604800, "недели": 604800, "недель": 604800,
        "мес": 2592000, "месяц": 2592000, "месяца": 2592000, "месяцев": 2592000,
        "г": 31536000, "год": 31536000, "года": 31536000, "лет": 31536000,
    }
    return n * factors.get(u, 0) if u in factors else None

def parse_target_and_tail(message: Message, raw: str) -> Tuple[Optional[int], str]:
    """Цель: reply, числовой ID или известный боту @username."""
    if message.reply_to_message and message.reply_to_message.from_user:
        target = message.reply_to_message.from_user
        remember_user(target)
        return target.id, raw.strip()
    bits = raw.strip().split(maxsplit=1)
    if not bits:
        return None, ""
    token = bits[0].strip().rstrip(",")
    tail = bits[1] if len(bits) > 1 else ""
    if token.isdigit():
        return int(token), tail
    if token.startswith("@"):
        username = token[1:].lower()
        with db() as c:
            row = c.execute("SELECT user_id FROM users WHERE username=?", (username,)).fetchone()
        return (int(row["user_id"]), tail) if row else (None, tail)
    return None, raw.strip()

def parse_reason(text: str, default="Не указана") -> str:
    if "|" in text:
        return text.split("|", 1)[1].strip() or default
    return default

def active_sanction(user_id: int, kind: str):
    now = int(time.time())
    with db() as c:
        row = c.execute("""SELECT * FROM sanctions WHERE user_id=? AND kind=? AND active=1
            ORDER BY id DESC LIMIT 1""", (user_id, kind)).fetchone()
    if row and row["expires_at"] and row["expires_at"] <= now:
        with db() as c:
            c.execute("UPDATE sanctions SET active=0 WHERE id=?", (row["id"],))
        return None
    return row

def add_sanction(user_id, kind, reason, issuer_id, issuer_name, expires_at):
    with db() as c:
        c.execute("UPDATE sanctions SET active=0 WHERE user_id=? AND kind=? AND active=1",
                  (user_id, kind))
        c.execute("""INSERT INTO sanctions(user_id,kind,reason,issuer_id,issuer_name,created_at,expires_at,active)
            VALUES(?,?,?,?,?,?,?,1)""",
            (user_id, kind, reason, issuer_id, issuer_name, int(time.time()), expires_at))

def close_sanction(user_id, kind):
    with db() as c:
        c.execute("UPDATE sanctions SET active=0 WHERE user_id=? AND kind=? AND active=1",
                  (user_id, kind))

def duration_text(expires_at):
    if not expires_at:
        return "навсегда"
    left = max(0, expires_at - int(time.time()))
    if left == 0:
        return "срок истёк"
    units = [(31536000, "г."), (2592000, "мес."), (604800, "нед."), (86400, "дн."),
             (3600, "ч."), (60, "мин.")]
    for seconds, label in units:
        if left >= seconds:
            return f"{left // seconds} {label}"
    return "менее минуты"

async def send_notice(message: Message, text: str, **kwargs):
    await message.reply(text, **kwargs)

async def require_permission(message: Message, permission: str) -> bool:
    uid = message.from_user.id
    if not has_permission(uid, permission):
        await message.reply("⛔ Недостаточно полномочий. Обратитесь к руководству объекта.")
        return False
    return True

async def resolve_target(message: Message, raw: str):
    uid, tail = parse_target_and_tail(message, raw)
    if not uid:
        await message.reply("Не удалось определить пользователя. Ответьте на его сообщение, укажите ID или ранее известный @username.")
        return None, tail
    if uid == message.from_user.id:
        await message.reply("Эта операция не может быть применена к вам.")
        return None, tail
    if OWNER_ID and uid == OWNER_ID and user_rank(message.from_user.id) < 10:
        await message.reply("⛔ Нельзя применять наказания к владельцу.")
        return None, tail
    return uid, tail

def extract_command(text: str):
    s = (text or "").strip()
    if not s:
        return "", ""
    parts = s.split(maxsplit=1)
    return parts[0].casefold(), parts[1] if len(parts) > 1 else ""

@router.message()
async def handle_text(message: Message, bot: Bot):
    if message.chat.id != CHAT_ID:
        return
    if message.from_user:
        remember_user(message.from_user)
    if not message.text:
        return

    cmd, raw = extract_command(message.text)
    if cmd == "мое" and raw.casefold() == "досье":
        with db() as c:
            row = c.execute("SELECT * FROM dossiers WHERE user_id=?", (message.from_user.id,)).fetchone()
        if not row:
            await message.reply("📂 Ваше досье пока не зарегистрировано. Обратитесь к администратору объекта.")
        else:
            await message.reply(
                "╔══ <b>ЛИЧНОЕ ДОСЬЕ СОТРУДНИКА</b> ══╗\n"
                f"👤 <b>ФИО персонажа:</b> {html.escape(row['character_name'])}\n"
                f"🔐 <b>Уровень допуска:</b> {html.escape(row['clearance'])}\n"
                f"🏢 <b>Департамент:</b> {html.escape(row['department'])}\n"
                f"📌 <b>Должность:</b> {html.escape(row['position'])}\n"
                "╚══════════════════════════════╝"
            )
        return

    # Команда выдачи / редактирования досье:
    if cmd == "досье" and raw.casefold().startswith("установить "):
        if not await require_permission(message, "dossier"):
            return
        data = raw[len("установить "):]
        uid, fields = parse_target_and_tail(message, data)
        if not uid or "|" not in fields:
            await message.reply("Формат: Досье установить [ID/@username] | ФИО | допуск | департамент | должность\nЛибо ответьте на сообщение пользователя: Досье установить | ФИО | допуск | департамент | должность")
            return
        values = [x.strip() for x in fields.split("|")]
        if len(values) != 4 or any(not x for x in values):
            await message.reply("Нужно указать ровно 4 поля: ФИО | допуск | департамент | должность.")
            return
        with db() as c:
            c.execute("""INSERT INTO dossiers(user_id,character_name,clearance,department,position,updated_by,updated_at)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
                character_name=excluded.character_name, clearance=excluded.clearance,
                department=excluded.department, position=excluded.position,
                updated_by=excluded.updated_by, updated_at=excluded.updated_at""",
                (uid, *values, message.from_user.id, int(time.time())))
        await message.reply(f"📁 Досье пользователя <code>{uid}</code> сохранено.")
        return

    # Роли и права — только владелец (ранг 10).
    if cmd == "создать" and raw.casefold().startswith("роль "):
        if not await require_permission(message, "roles"):
            return
        m = re.match(r"роль\s+([1-9])\s+(.+)$", raw, re.I)
        if not m:
            await message.reply("Формат: Создать роль [ранг 1-9] [название]. Ранг 10 зарезервирован за владельцем.")
            return
        rank, name = int(m.group(1)), m.group(2).strip()
        with db() as c:
            count = c.execute("SELECT COUNT(*) n FROM roles WHERE rank BETWEEN 1 AND 9").fetchone()["n"]
            exists = c.execute("SELECT 1 FROM roles WHERE rank=?", (rank,)).fetchone()
            if not exists and count >= 9:
                await message.reply("Достигнут лимит: максимум 10 ролей, включая владельца.")
                return
            c.execute("INSERT INTO roles(rank,name) VALUES(?,?) ON CONFLICT(rank) DO UPDATE SET name=excluded.name",
                      (rank, name[:50]))
        await message.reply(f"✅ Роль ранга {rank} создана/обновлена: <b>{html.escape(name[:50])}</b>.")
        return

    if cmd == "назначить" and raw.casefold().startswith("роль "):
        if not await require_permission(message, "roles"):
            return
        data = raw[len("роль "):]
        target, tail = parse_target_and_tail(message, data)
        try:
            rank = int(tail.strip())
        except ValueError:
            rank = 0
        with db() as c:
            exists = c.execute("SELECT 1 FROM roles WHERE rank=?", (rank,)).fetchone()
        if not target or not exists:
            await message.reply("Формат: Назначить роль [ID/@username] [ранг]. Для назначения по ответу: ответьте на сообщение и напишите «Назначить роль [ранг]».")
            return
        if rank >= 10 and message.from_user.id != OWNER_ID:
            await message.reply("Только владелец может назначать ранг владельца.")
            return
        if user_rank(message.from_user.id) <= rank and message.from_user.id != OWNER_ID:
            await message.reply("Нельзя назначить ранг, равный вашему или выше.")
            return
        with db() as c:
            c.execute("INSERT INTO user_roles(user_id,rank) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET rank=excluded.rank",
                      (target, rank))
        await message.reply(f"✅ Пользователю <code>{target}</code> назначен ранг {rank} — {html.escape(rank_name(rank))}.")
        return

    if cmd == "права":
        if not await require_permission(message, "roles"):
            return
        m = re.match(r"(\d+)\s+(.+)$", raw.strip(), re.I)
        if not m:
            lines = [f"{k} — {v}" for k, v in PERMISSION_LABELS.items()]
            await message.reply("Формат: Права [ранг] [all/none/список через запятую]\nКлючи:\n" + "\n".join(lines))
            return
        rank, spec = int(m.group(1)), m.group(2).strip().lower()
        if rank == 10 or rank not in range(1, 10):
            await message.reply("Настраивать можно только ранги 1–9. Ранг 10 — владелец с полными правами.")
            return
        if spec == "all":
            selected = ALL_PERMISSIONS
        elif spec == "none":
            selected = set()
        else:
            selected = {x.strip() for x in spec.split(",") if x.strip()}
            if not selected.issubset(ALL_PERMISSIONS):
                await message.reply("Неизвестный ключ. Используйте: " + ", ".join(sorted(ALL_PERMISSIONS)))
                return
        with db() as c:
            if not c.execute("SELECT 1 FROM roles WHERE rank=?", (rank,)).fetchone():
                await message.reply("Сначала создайте этот ранг: Создать роль [ранг] [название].")
                return
            c.execute("DELETE FROM role_permissions WHERE rank=?", (rank,))
            c.executemany("INSERT INTO role_permissions(rank,permission) VALUES(?,?)",
                          [(rank, p) for p in selected])
        await message.reply(f"✅ Права ранга {rank} обновлены: {', '.join(sorted(selected)) if selected else 'нет прав'}.")
        return

    if cmd == "роли":
        if not await require_permission(message, "roles"):
            return
        with db() as c:
            rows = c.execute("SELECT rank,name FROM roles ORDER BY rank DESC").fetchall()
        await message.reply("🏷️ <b>Штатная структура администрации</b>\n" +
                            "\n".join(f"{r['rank']}. {html.escape(r['name'])}" for r in rows))
        return

    if cmd == "повысить":
        if not await require_permission(message, "promote"):
            return
        uid, _ = await resolve_target(message, raw)
        if not uid:
            return
        try:
            # Выдаём администраторский статус Telegram с ограниченными стандартными правами.
            await bot.promote_chat_member(
                chat_id=CHAT_ID, user_id=uid,
                can_manage_chat=True, can_delete_messages=True,
                can_manage_video_chats=False, can_restrict_members=False,
                can_promote_members=False, can_change_info=False,
                can_invite_users=True, can_pin_messages=False,
                can_manage_topics=False, can_post_stories=False,
                can_edit_stories=False, can_delete_stories=False,
            )
            await message.reply(f"✅ Пользователь <code>{uid}</code> повышен до администратора Telegram.")
        except Exception as e:
            log.exception("promote failed")
            await message.reply("Не удалось повысить пользователя. Проверьте права бота: ему нужно право добавлять администраторов (can_promote_members), а также уровень назначаемых прав не должен превышать права бота.")
        return

    if cmd == "бан" and raw.casefold() == "лист":
        if not await require_permission(message, "lists"):
            return
        await send_sanction_list(message, "ban")
        return
    if cmd == "мут" and raw.casefold() == "лист":
        if not await require_permission(message, "lists"):
            return
        await send_sanction_list(message, "mute")
        return

    if cmd in ("мут", "бан"):
        permission = "mute" if cmd == "мут" else "ban"
        if not await require_permission(message, permission):
            return
        uid, tail = await resolve_target(message, raw)
        if not uid:
            return
        # В reply-сценарии raw начинается с длительности; при target в начале — tail.
        args = tail.split()
        seconds = None
        reason = "Не указана"
        if args:
            if len(args) >= 2:
                seconds = parse_duration(args[0], args[1])
                rest = " ".join(args[2:])
            else:
                rest = args[0]
            if "|" in tail:
                reason = parse_reason(tail)
            elif rest:
                reason = rest
        if args and len(args) >= 2 and seconds is None:
            await message.reply("Не распознано время. Примеры: 15 минут, 2 часа, 3 дня, 1 неделя, 2 месяца, 10 лет.")
            return
        expires = int(time.time()) + seconds if seconds else None
        issuer = message.from_user.full_name
        kind = "mute" if cmd == "мут" else "ban"
        try:
            if kind == "mute":
                # Telegram не принимает срок более 366 дней как обычное временное ограничение.
                # Длительные сроки контролируются фоновым продлением из SQLite.
                api_until = min(expires, int(time.time()) + 366 * 86400) if expires else None
                permissions = ChatPermissions(
                    can_send_messages=False, can_send_audios=False, can_send_documents=False,
                    can_send_photos=False, can_send_videos=False, can_send_video_notes=False,
                    can_send_voice_notes=False, can_send_polls=False,
                    can_send_other_messages=False, can_add_web_page_previews=False,
                )
                await bot.restrict_chat_member(CHAT_ID, uid, permissions, until_date=api_until)
            else:
                api_until = min(expires, int(time.time()) + 366 * 86400) if expires else None
                await bot.ban_chat_member(CHAT_ID, uid, until_date=api_until, revoke_messages=False)
            add_sanction(uid, kind, reason, message.from_user.id, issuer, expires)
            await message.reply(
                f"🔒 <b>{'Мут' if kind == 'mute' else 'Бан'} применён.</b>\n"
                f"Пользователь: <code>{uid}</code>\nСрок: <b>{duration_text(expires)}</b>\n"
                f"Причина: {html.escape(reason)}"
            )
        except Exception:
            log.exception("sanction failed")
            await message.reply("Не удалось применить наказание. Проверьте, что бот — администратор с правами ограничивать участников и блокировать пользователей.")
        return

    if cmd in ("размут", "разбан", "кик"):
        permission = {"размут": "mute", "разбан": "ban", "кик": "kick"}[cmd]
        if not await require_permission(message, permission):
            return
        uid, _ = await resolve_target(message, raw)
        if not uid:
            return
        try:
            if cmd == "размут":
                await bot.restrict_chat_member(CHAT_ID, uid, ChatPermissions(
                    can_send_messages=True, can_send_audios=True, can_send_documents=True,
                    can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
                    can_send_voice_notes=True, can_send_polls=True,
                    can_send_other_messages=True, can_add_web_page_previews=True,
                ))
                close_sanction(uid, "mute")
                await message.reply(f"🔓 Ограничения сняты с <code>{uid}</code>.")
            elif cmd == "разбан":
                await bot.unban_chat_member(CHAT_ID, uid, only_if_banned=True)
                close_sanction(uid, "ban")
                await message.reply(f"🔓 Блокировка снята с <code>{uid}</code>.")
            else:
                await bot.ban_chat_member(CHAT_ID, uid, revoke_messages=False)
                await bot.unban_chat_member(CHAT_ID, uid, only_if_banned=True)
                await message.reply(f"👢 Пользователь <code>{uid}</code> удалён из группы без постоянной блокировки.")
        except Exception:
            log.exception("unmute/unban/kick failed")
            await message.reply("Операция не выполнена. Проверьте права бота и ID пользователя.")
        return

    if cmd == "варн" or (cmd == "снять" and raw.casefold().startswith("варн")):
        if cmd == "варн":
            if not await require_permission(message, "warn"):
                return
            uid, tail = await resolve_target(message, raw)
            if not uid:
                return
            reason = parse_reason(tail)
            with db() as c:
                c.execute("""INSERT INTO warnings(user_id,reason,issuer_id,issuer_name,created_at,active)
                    VALUES(?,?,?,?,?,1)""",
                    (uid, reason, message.from_user.id, message.from_user.full_name, int(time.time())))
                count = c.execute("SELECT COUNT(*) n FROM warnings WHERE user_id=? AND active=1",
                                  (uid,)).fetchone()["n"]
            await message.reply(f"⚠️ Предупреждение выдано пользователю <code>{uid}</code>.\nВарны: <b>{count}/3</b>\nПричина: {html.escape(reason)}")
            if count >= 3:
                try:
                    await bot.ban_chat_member(CHAT_ID, uid, revoke_messages=False)
                    add_sanction(uid, "ban", "Автоматическая блокировка: 3/3 предупреждений",
                                 message.from_user.id, "Система предупреждений", None)
                    await message.reply(f"⛔ Пользователь <code>{uid}</code> заблокирован навсегда: достигнут лимит 3/3 варнов.")
                except Exception:
                    log.exception("auto-ban after 3 warns failed")
                    await message.reply("⚠️ Достигнут лимит 3/3, но автоматический бан не выполнен. Проверьте права бота.")
            return
        # Снять варн
        if not await require_permission(message, "warn"):
            return
        uid, _ = await resolve_target(message, raw[len("варн"):].strip())
        if not uid:
            return
        with db() as c:
            row = c.execute("SELECT id FROM warnings WHERE user_id=? AND active=1 ORDER BY id DESC LIMIT 1",
                            (uid,)).fetchone()
            if row:
                c.execute("UPDATE warnings SET active=0 WHERE id=?", (row["id"],))
                left = c.execute("SELECT COUNT(*) n FROM warnings WHERE user_id=? AND active=1",
                                 (uid,)).fetchone()["n"]
            else:
                left = 0
        await message.reply(f"✅ Последнее активное предупреждение снято. Текущий счёт: {left}/3.")
        return

    if cmd == "бан" and raw.casefold() == "лист":
        if not await require_permission(message, "lists"):
            return
        await send_sanction_list(message, "ban")
        return
    if cmd == "мут" and raw.casefold() == "лист":
        if not await require_permission(message, "lists"):
            return
        await send_sanction_list(message, "mute")
        return

    if cmd == "причина":
        if not await require_permission(message, "reason"):
            return
        uid, _ = await resolve_target(message, raw)
        if not uid:
            return
        ban = active_sanction(uid, "ban")
        mute = active_sanction(uid, "mute")
        if not ban and not mute:
            await message.reply("Активное наказание в базе данных не найдено.")
        else:
            row = ban or mute
            await message.reply(
                f"📋 <b>Действующее наказание</b>\nТип: {'Бан' if ban else 'Мут'}\n"
                f"Причина: {html.escape(row['reason'])}\n"
                f"Выдал: {html.escape(row['issuer_name'])}\n"
                f"Срок: {duration_text(row['expires_at'])}"
            )
        return

    if cmd == ".ид":
        if not await require_permission(message, "id"):
            return
        uid, _ = await resolve_target(message, raw)
        if uid:
            await message.reply(f"🆔 ID пользователя: <code>{uid}</code>")
        return

async def send_sanction_list(message: Message, kind: str):
    now = int(time.time())
    with db() as c:
        rows = c.execute("""SELECT user_id,reason,issuer_name,created_at,expires_at
            FROM sanctions WHERE kind=? AND active=1 ORDER BY created_at DESC""", (kind,)).fetchall()
    rows = [r for r in rows if not r["expires_at"] or r["expires_at"] > now]
    title = "БАН-ЛИСТ" if kind == "ban" else "МУТ-ЛИСТ"
    if not rows:
        await message.reply(f"📋 <b>{title}</b>\nСписок пуст.")
        return
    chunks = []
    for r in rows:
        # Без @упоминаний: ID является кликабельной ссылкой на профиль Telegram.
        chunks.append(
            f"• <a href=\"tg://user?id={r['user_id']}\">Аккаунт</a> "
            f"(<code>{r['user_id']}</code>)\n"
            f"  Срок: {duration_text(r['expires_at'])}\n"
            f"  Выдал: {html.escape(r['issuer_name'])}\n"
            f"  Причина: {html.escape(r['reason'])}"
        )
    text = f"📋 <b>{title} — {len(rows)}</b>\n\n" + "\n\n".join(chunks)
    # Telegram message limit ~4096 chars.
    for i in range(0, len(text), 3800):
        await message.reply(text[i:i+3800], disable_web_page_preview=True)

@router.chat_member()
async def welcome_new_member(event: ChatMemberUpdated, bot: Bot):
    if event.chat.id != CHAT_ID:
        return
    old = event.old_chat_member.status
    new = event.new_chat_member.status
    was = old in ("member", "administrator", "creator", "restricted")
    now_member = new in ("member", "administrator", "creator", "restricted")
    if was or not now_member:
        return
    user = event.new_chat_member.user
    if user.is_bot:
        return
    remember_user(user)
    mention = f'<a href="tg://user?id={user.id}">{html.escape(user.full_name)}</a>'
    text = (
        "╔════════════════════════════════╗\n"
        "      <b>SCP FOUNDATION // PERSONNEL INTAKE</b>\n"
        "╚════════════════════════════════╝\n\n"
        f"🛡️ {mention}, добро пожаловать на объект Фонда SCP.\n\n"
        "Ваша регистрация в системе учёта персонала зафиксирована.\n"
        "До получения допуска оформите личное досье и ознакомьтесь со структурой объекта.\n\n"
        "⚠️ <b>ПРОТОКОЛ НОВОГО СОТРУДНИКА:</b>\n"
        "1. Создайте досье и заполните сведения о персонаже.\n"
        "2. Ознакомьтесь с доступными департаментами.\n"
        "3. Соблюдайте внутренние регламенты объекта.\n\n"
        "<i>Secure. Contain. Protect.</i>\n"
        "<code>Уровень доступа: НЕ НАЗНАЧЕН</code>"
    )
    try:
        await bot.send_message(CHAT_ID, text, message_thread_id=WELCOME_THREAD_ID,
                               reply_markup=WELCOME_KEYBOARD, disable_web_page_preview=True)
    except Exception:
        log.exception("welcome failed")

async def enforce_long_sanctions(bot: Bot):
    """Периодически продлевает санкции длиннее лимита Telegram API."""
    while True:
        try:
            now = int(time.time())
            with db() as c:
                rows = c.execute("""SELECT * FROM sanctions WHERE active=1 AND expires_at IS NOT NULL
                    AND expires_at>? AND expires_at>?""", (now, now + 366*86400)).fetchall()
            for row in rows:
                api_until = min(row["expires_at"], now + 366*86400)
                if row["kind"] == "ban":
                    await bot.ban_chat_member(CHAT_ID, row["user_id"], until_date=api_until,
                                              revoke_messages=False)
                elif row["kind"] == "mute":
                    await bot.restrict_chat_member(CHAT_ID, row["user_id"], ChatPermissions(
                        can_send_messages=False, can_send_audios=False, can_send_documents=False,
                        can_send_photos=False, can_send_videos=False, can_send_video_notes=False,
                        can_send_voice_notes=False, can_send_polls=False,
                        can_send_other_messages=False, can_add_web_page_previews=False,
                    ), until_date=api_until)
        except Exception:
            log.exception("long sanction renewal error")
        await asyncio.sleep(6 * 60 * 60)

async def expire_sanctions(bot: Bot):
    """После перезапуска снимает просроченные ограничения."""
    while True:
        now = int(time.time())
        try:
            with db() as c:
                rows = c.execute("""SELECT * FROM sanctions WHERE active=1 AND expires_at IS NOT NULL
                    AND expires_at<=?""", (now,)).fetchall()
            for row in rows:
                try:
                    if row["kind"] == "mute":
                        await bot.restrict_chat_member(CHAT_ID, row["user_id"], ChatPermissions(
                            can_send_messages=True, can_send_audios=True, can_send_documents=True,
                            can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
                            can_send_voice_notes=True, can_send_polls=True,
                            can_send_other_messages=True, can_add_web_page_previews=True,
                        ))
                    elif row["kind"] == "ban":
                        await bot.unban_chat_member(CHAT_ID, row["user_id"], only_if_banned=True)
                    with db() as c:
                        c.execute("UPDATE sanctions SET active=0 WHERE id=?", (row["id"],))
                except Exception:
                    log.exception("failed to expire sanction %s", row["id"])
        except Exception:
            log.exception("expiration loop error")
        await asyncio.sleep(30)

async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Укажите BOT_TOKEN в переменных окружения.")
    if not OWNER_ID:
        raise RuntimeError("Укажите OWNER_ID — Telegram ID владельца. Без него система ролей не запустится.")
    init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    tasks = [
        asyncio.create_task(enforce_long_sanctions(bot)),
        asyncio.create_task(expire_sanctions(bot)),
    ]
    try:
        await dp.start_polling(bot, allowed_updates=["message", "chat_member"])
    finally:
        for task in tasks:
            task.cancel()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
