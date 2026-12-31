"""
Тайный Санта — Telegram-бот на aiogram 3 + SQLite.
Запуск: python -m pip install aiogram aiosqlite && python canta.py
"""
import asyncio
import atexit
import hashlib
import logging
import os
import tempfile
import json
import random
import secrets
import string
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

import aiosqlite
from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, PreCheckoutQuery, LabeledPrice,
    ReplyKeyboardMarkup, KeyboardButton
)
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.client.default import DefaultBotProperties

from config import BOT_TOKEN, OWNER_IDS, DB_PATH, REMINDER_CHECK_SECONDS

# Always open the same SQLite file regardless of the host's current working directory.
DB_PATH = os.fspath(DB_PATH)
if DB_PATH != ":memory:" and not DB_PATH.startswith("file:"):
    if not os.path.isabs(DB_PATH):
        script_candidate = os.path.join(os.path.dirname(os.path.abspath(__file__)), DB_PATH)
        cwd_candidate = os.path.abspath(DB_PATH)
        # Prefer an already-existing database in the working directory only when
        # the script directory does not yet contain one. This avoids silently
        # switching to a new empty database after a hosting start-command change.
        if os.path.isfile(cwd_candidate) and not os.path.isfile(script_candidate):
            DB_PATH = cwd_candidate
        else:
            DB_PATH = script_candidate
    db_parent = os.path.dirname(DB_PATH)
    if db_parent:
        os.makedirs(db_parent, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
log = logging.getLogger("secret_santa")

# Один экземпляр бота на токен в пределах текущего компьютера.
# Блокировка ОС автоматически освобождается при завершении/аварийном падении процесса.
_INSTANCE_LOCK_HANDLE = None


def acquire_instance_lock() -> bool:
    """Не позволяет запустить второй polling-процесс с тем же BOT_TOKEN."""
    global _INSTANCE_LOCK_HANDLE

    token_hash = hashlib.sha256(BOT_TOKEN.encode("utf-8")).hexdigest()[:20]
    lock_path = os.path.join(tempfile.gettempdir(), f"secret_santa_{token_hash}.lock")
    lock_file = None

    try:
        lock_file = open(lock_path, "a+b")
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"0")
            lock_file.flush()
        lock_file.seek(0)

        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        _INSTANCE_LOCK_HANDLE = lock_file
        atexit.register(release_instance_lock)
        return True
    except (OSError, IOError, BlockingIOError):
        if lock_file is not None:
            try:
                lock_file.close()
            except OSError:
                pass
        print(
            "⛔ Этот бот уже запущен на этом компьютере. "
            "Закройте предыдущую консоль с canta.py перед повторным запуском.",
            flush=True,
        )
        return False


def release_instance_lock() -> None:
    """Освобождает локальную блокировку при штатном завершении."""
    global _INSTANCE_LOCK_HANDLE
    lock_file = _INSTANCE_LOCK_HANDLE
    _INSTANCE_LOCK_HANDLE = None
    if lock_file is None:
        return
    try:
        lock_file.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            lock_file.close()
        except OSError:
            pass


dp = Dispatcher()
bot: Optional[Bot] = None


class CreateGame(StatesGroup):
    title = State()
    budget = State()
    event_date = State()
    description = State()


class Wishlist(StatesGroup):
    text = State()


class AnonymousMessage(StatesGroup):
    text = State()


class AdminBroadcast(StatesGroup):
    text = State()
    confirm = State()


class AdminUserSearch(StatesGroup):
    query = State()


class PaymentSupport(StatesGroup):
    message = State()


class TechSupport(StatesGroup):
    message = State()


class SupportReply(StatesGroup):
    text = State()


class FreeGift(StatesGroup):
    text = State()


class ExtendedWishlist(StatesGroup):
    description = State()
    colors = State()
    links = State()
    ideas = State()
    photos = State()


class GiftProblem(StatesGroup):
    details = State()


class GameReview(StatesGroup):
    text = State()


class RepeatGame(StatesGroup):
    event_date = State()


class CommunityEventCreate(StatesGroup):
    text = State()


class QuestRoom(StatesGroup):
    answer = State()


# Задания случайно назначаются участникам после жеребьёвки. Очки игровые,
# они не связаны с реферальным балансом и не могут быть потрачены в магазине.
GAME_TASKS = [
    "Изучи вишлист своего получателя и найди минимум три идеи, которые подходят его интересам.",
    "Напиши своему получателю одно доброе анонимное сообщение через бота.",
    "Придумай три варианта поздравления и выбери самое душевное.",
    "Найди в вишлисте получателя одну деталь, которая поможет сделать сюрприз персональным.",
    "Добавь в собственный вишлист любимый цвет и хотя бы одну идею подарка.",
    "Составь короткую загадку о себе, не раскрывая личность напрямую.",
    "Подготовь небольшое поздравление, которое поднимет настроение получателю.",
    "Проверь, что выбранный подарок укладывается в бюджет игры.",
    "Подумай о небольшом дополнении к основному подарку: открытке, записке или упаковке.",
    "Выбери три слова, которыми можно описать атмосферу этой игры.",
    "Найди в вишлисте получателя его хобби и придумай связанный с ним сюрприз.",
    "Напиши анонимную подсказку о том, что ты подготовил(а), не раскрывая самого подарка.",
    "Составь список из трёх вещей, которые делают хороший сюрприз запоминающимся.",
    "Подготовь короткое праздничное пожелание своими словами.",
    "Посмотри любимые цвета получателя и подбери к ним идею оформления подарка.",
    "Проверь дату раскрытия игры и запланируй своё участие заранее.",
    "Найди в интересах получателя тему для приятного анонимного разговора.",
    "Придумай маленький комплимент получателю и отправь его анонимно через бота.",
    "🔐 Секретно оставь своему получателю три добрые подсказки о себе, не раскрывая имя.",
    "🔐 Узнай одну новую деталь об интересах получателя через его вишлист и используй её в поздравлении.",
    "🔐 Подготовь загадку, ответ на которую связан с твоим характером или увлечением.",
    "🔐 Сделай так, чтобы получатель улыбнулся: отправь анонимное доброе сообщение.",
    "🔐 Придумай секретный девиз вашей игры и сохрани его до даты раскрытия.",
    "🔐 Найди общий интерес с получателем и подготовь тему для разговора после раскрытия.",
]
TASK_POINT_VALUES = (5, 10, 15)

# Совместная квест-комната: каждый правильный ответ открывает следующий этап всей игре.
QUEST_STAGES = [
    {"question": "Что можно увидеть с закрытыми глазами?", "answers": ("сон",), "hint": "Это происходит, когда ты спишь."},
    {"question": "Чем больше из неё берёшь, тем больше она становится. Что это?", "answers": ("яма",), "hint": "Представь, что копаешь землю."},
    {"question": "У него есть стрелки, но нет рук. Что это?", "answers": ("часы", "часики"), "hint": "Они помогают узнавать время."},
    {"question": "Что всегда идёт, но никогда не ходит?", "answers": ("время",), "hint": "Его нельзя остановить."},
    {"question": "Что принадлежит тебе, но другие используют чаще?", "answers": ("имя",), "hint": "Так к тебе обращаются люди."},
]
QUEST_STAGE_POINTS = 10

FREE_GIFTS = {
    "postcard": ("🎄", "Новогодняя открытка", "🎄 <b>Тебе новогодняя открытка от анонима!</b>"),
    "cocoa": ("☕", "Чашка какао", "☕ <b>Тебе чашечка виртуального какао от анонима!</b>"),
    "cookies": ("🍪", "Коробка печенья", "🍪 <b>Тебе коробка виртуального печенья от анонима!</b>"),
    "hug": ("🧣", "Тёплые объятия", "🧣 <b>Тебе тёплые объятия от анонима!</b>"),
    "bouquet": ("💐", "Виртуальный букет", "💐 <b>Тебе анонимно отправили виртуальный букет!</b>"),
    "lucky": ("🍀", "Клевер удачи", "🍀 <b>Тебе желают удачи и чудес от анонима!</b>"),
    "fireworks": ("🎆", "Праздничный салют", "🎆 <b>Для тебя зажгли маленький праздничный салют!</b>"),
    "music": ("🎵", "Музыкальное настроение", "🎵 <b>Тебе передают музыкальное настроение от анонима!</b>"),
    "star": ("🌟", "Звезда пожеланий", "🌟 <b>Тебе отправили звезду с самыми добрыми пожеланиями!</b>"),
    "surprise": ("🎊", "Коробка сюрпризов", "🎊 <b>Тебе прилетел маленький анонимный сюрприз!</b>"),
    "letter": ("💌", "Анонимное письмо", "💌 <b>Тебе пришло тёплое письмо от анонима!</b>"),
    "book": ("📚", "Книга вдохновения", "📚 <b>Тебе отправили немного вдохновения от анонима!</b>"),
    "rainbow": ("🌈", "Радуга настроения", "🌈 <b>Пусть твой день станет ярче! Подарок от анонима.</b>"),
    "magic": ("🪄", "Волшебное пожелание", "🪄 <b>Для тебя приготовили немного волшебства!</b>"),
    "compliment": ("✨", "Комплимент дня", "✨ <b>Кто-то считает тебя особенным человеком. Это подарок от анонима!</b>"),
    "goodluck": ("🧿", "Талисман удачи", "🧿 <b>Пусть удача будет на твоей стороне! От анонима.</b>"),
}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="minutes")


def parse_date(value: str) -> Optional[datetime]:
    """Accept current DD MM YY and legacy date formats for compatibility."""
    value = value.strip()
    formats = (
        "%d %m %y %H:%M", "%d %m %y", "%d %m %Y %H:%M", "%d %m %Y",
        "%d.%m.%Y %H:%M", "%d.%m.%Y", "%d.%m.%y %H:%M", "%d.%m.%y",
        "%Y-%m-%d %H:%M", "%Y-%m-%d",
    )
    for fmt in formats:
        try:
            dt = datetime.strptime(value, fmt)
            if "%H" not in fmt:
                dt = dt.replace(hour=18, minute=0)
            return dt.astimezone()
        except ValueError:
            pass
    return None


def format_event_date(value: Optional[str], fallback: str = "не указана") -> str:
    """Render dates uniformly as DD MM YY, preserving the time when present."""
    if not value:
        return fallback
    try:
        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt.astimezone().strftime("%d %m %y %H:%M")
    except (TypeError, ValueError):
        parsed = parse_date(str(value))
        return parsed.strftime("%d %m %y %H:%M") if parsed else fallback


def is_owner(user_id: int) -> bool:
    return user_id in OWNER_IDS


async def telegram_connection_retry(make_request, client_bot, method):
    """Retry only failures that occur while opening a TCP/TLS connection.

    Do not retry requests after transmission may have started: repeating a payment
    or send operation after an ambiguous disconnect can cause duplicates.
    """
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            return await make_request(client_bot, method)
        except TelegramNetworkError as exc:
            original = getattr(exc, "original", None)
            current = original or exc.__cause__ or exc.__context__
            is_connector_error = False
            seen = set()
            while current is not None and id(current) not in seen:
                seen.add(id(current))
                if current.__class__.__name__ == "ClientConnectorError":
                    is_connector_error = True
                    break
                current = (
                    getattr(current, "__cause__", None)
                    or getattr(current, "__context__", None)
                    or getattr(current, "os_error", None)
                )
            if not is_connector_error or attempt >= max_attempts:
                raise
            delay = 2 ** (attempt - 1)
            log.warning(
                "Не удалось установить соединение с Telegram для %s. Повтор %s/%s через %s сек.",
                method.__class__.__name__, attempt, max_attempts, delay
            )
            await asyncio.sleep(delay)


@asynccontextmanager
async def open_db():
    """Открывает SQLite с едиными настройками для всех обработчиков."""
    db = await aiosqlite.connect(DB_PATH, timeout=15)
    try:
        await db.execute("PRAGMA foreign_keys=ON")
        await db.execute("PRAGMA busy_timeout=10000")
        yield db
    finally:
        await db.close()


async def db_exec(sql: str, params=()):
    async with open_db() as db:
        await db.execute(sql, params)
        await db.commit()


async def db_one(sql: str, params=()):
    async with open_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(sql, params)
        row = await cur.fetchone()
        await cur.close()
        return row


async def db_all(sql: str, params=()):
    async with open_db() as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(sql, params)
        rows = await cur.fetchall()
        await cur.close()
        return rows


async def is_user_banned(user_id: int) -> bool:
    if is_owner(user_id):
        return False
    return bool(await db_one("SELECT 1 FROM user_bans WHERE user_id=?", (user_id,)))


async def promote_next_waitlisted(db, game_id: int):
    """Promote the first eligible reserve member inside the caller's transaction."""
    while True:
        cur = await db.execute(
            """SELECT w.user_id FROM waitlist w
            LEFT JOIN user_bans b ON b.user_id=w.user_id
            WHERE w.game_id=? AND b.user_id IS NULL
            ORDER BY w.joined_at ASC, w.user_id ASC LIMIT 1""",
            (game_id,)
        )
        row = await cur.fetchone()
        if not row:
            # Banned people are never promoted; clean their stale queue entries.
            await db.execute(
                "DELETE FROM waitlist WHERE game_id=? AND user_id IN (SELECT user_id FROM user_bans)",
                (game_id,)
            )
            return None
        user_id = row[0]
        await db.execute(
            "INSERT OR IGNORE INTO participants(game_id,user_id,wishlist,joined_at) VALUES(?,?,?,?)",
            (game_id, user_id, "", now_iso())
        )
        cur = await db.execute("SELECT changes()")
        inserted = (await cur.fetchone())[0]
        await db.execute("DELETE FROM waitlist WHERE game_id=? AND user_id=?", (game_id, user_id))
        if inserted:
            return user_id


class BanMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user:
            try:
                await save_user(user)
            except Exception:
                # User tracking must never break the actual interaction.
                log.exception("Could not update user activity for %s", getattr(user, "id", None))
        if user and await is_user_banned(user.id):
            # Keep an appeal route open for blocked users.
            text = (getattr(event, "text", None) or "").strip()
            command = text.split(maxsplit=1)[0].split("@", 1)[0] if text else ""
            allowed = command in ("/support", "/paysupport") or text == "🆘 Техподдержка"
            state = data.get("state")
            if not allowed and state is not None:
                try:
                    current_state = await state.get_state()
                    allowed = current_state in (TechSupport.message.state, PaymentSupport.message.state)
                except Exception:
                    allowed = False
            if not allowed:
                message = "🚫 Доступ к боту ограничен владельцем. Для апелляции отправь /support."
                try:
                    if isinstance(event, Message):
                        await event.answer(message)
                    elif isinstance(event, CallbackQuery):
                        await event.answer(message, show_alert=True)
                except TelegramAPIError:
                    pass
                return None
        return await handler(event, data)


dp.message.outer_middleware(BanMiddleware())
dp.callback_query.outer_middleware(BanMiddleware())



async def repair_multi_game_membership_schema(db):
    """Repair legacy tables that accidentally made user_id globally unique.

    Earlier database builds used user_id as a primary key in participants/waitlist.
    That prevented one person from joining a second game. Membership must be unique
    only within a particular game: (game_id, user_id).
    """
    async def has_global_user_unique(table_name):
        cur = await db.execute(f"PRAGMA table_info({table_name})")
        info = await cur.fetchall()
        pk_cols = [row[1] for row in sorted((r for r in info if r[5]), key=lambda r: r[5])]
        if pk_cols == ["user_id"]:
            return True
        cur = await db.execute(f"PRAGMA index_list({table_name})")
        for idx in await cur.fetchall():
            if not idx[2]:
                continue
            cur2 = await db.execute(f"PRAGMA index_info('{idx[1]}')")
            cols = [row[2] for row in await cur2.fetchall()]
            if cols == ["user_id"]:
                return True
        return False

    # Participants table
    if await has_global_user_unique("participants"):
        cur = await db.execute("PRAGMA table_info(participants)")
        existing = {row[1] for row in await cur.fetchall()}
        defaults = {
            "wishlist": "''", "wishlist_colors": "''", "wishlist_links": "''",
            "wishlist_ideas": "''", "wishlist_photos": "'[]'", "received": "0",
            "task_points": "0", "joined_at": "?"
        }
        target_cols = ["game_id", "user_id", "wishlist", "wishlist_colors", "wishlist_links",
                       "wishlist_ideas", "wishlist_photos", "received", "task_points", "joined_at"]
        select_expr = []
        for col in target_cols:
            if col in existing:
                select_expr.append(f"COALESCE({col},{defaults.get(col, 'NULL')})" if col in defaults else col)
            elif col == "game_id" or col == "user_id":
                raise RuntimeError(f"Legacy participants table is missing required column {col}")
            else:
                select_expr.append(defaults.get(col, "NULL"))
        await db.execute("""
            CREATE TABLE participants__multi_game_new (
                game_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                wishlist TEXT DEFAULT '',
                wishlist_colors TEXT DEFAULT '',
                wishlist_links TEXT DEFAULT '',
                wishlist_ideas TEXT DEFAULT '',
                wishlist_photos TEXT DEFAULT '[]',
                received INTEGER NOT NULL DEFAULT 0,
                task_points INTEGER NOT NULL DEFAULT 0,
                joined_at TEXT NOT NULL,
                PRIMARY KEY (game_id,user_id),
                FOREIGN KEY(game_id) REFERENCES games(id) ON DELETE CASCADE
            )
        """)
        sql = ("INSERT OR REPLACE INTO participants__multi_game_new (" + ",".join(target_cols) + ") SELECT "
               + ",".join(select_expr) + " FROM participants")
        await db.execute(sql, (now_iso(),) if "?" in sql else ())
        await db.execute("DROP TABLE participants")
        await db.execute("ALTER TABLE participants__multi_game_new RENAME TO participants")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_participants_user ON participants(user_id)")
        log.warning("Migrated legacy participants table: users can now join multiple games")

    # Reserve list table
    if await has_global_user_unique("waitlist"):
        cur = await db.execute("PRAGMA table_info(waitlist)")
        existing = {row[1] for row in await cur.fetchall()}
        if not {"game_id", "user_id"}.issubset(existing):
            raise RuntimeError("Legacy waitlist table is missing required columns")
        joined_expr = "COALESCE(joined_at,?)" if "joined_at" in existing else "?"
        await db.execute("""
            CREATE TABLE waitlist__multi_game_new (
                game_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                joined_at TEXT NOT NULL,
                PRIMARY KEY (game_id,user_id),
                FOREIGN KEY(game_id) REFERENCES games(id) ON DELETE CASCADE
            )
        """)
        if "joined_at" in existing:
            await db.execute(
                f"INSERT OR REPLACE INTO waitlist__multi_game_new(game_id,user_id,joined_at) SELECT game_id,user_id,{joined_expr} FROM waitlist",
                (now_iso(),)
            )
        else:
            await db.execute(
                "INSERT OR REPLACE INTO waitlist__multi_game_new(game_id,user_id,joined_at) SELECT game_id,user_id,? FROM waitlist",
                (now_iso(),)
            )
        await db.execute("DROP TABLE waitlist")
        await db.execute("ALTER TABLE waitlist__multi_game_new RENAME TO waitlist")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_waitlist_game ON waitlist(game_id, joined_at)")
        log.warning("Migrated legacy waitlist table: users can now reserve seats in multiple games")


async def restore_memberships_from_assignments(db):
    """Restore participant rows lost by legacy global-user UNIQUE constraints.

    Assignment rows are authoritative evidence that both users participated in
    that particular game. This cannot reconstruct members of old, undrawn games
    if their rows were already lost and no other source recorded them.
    """
    await db.execute("""
        INSERT OR IGNORE INTO participants(game_id,user_id,wishlist,joined_at)
        SELECT a.game_id,a.giver_id,'',COALESCE(g.drawn_at,g.created_at,?)
        FROM assignments a JOIN games g ON g.id=a.game_id
        UNION
        SELECT a.game_id,a.receiver_id,'',COALESCE(g.drawn_at,g.created_at,?)
        FROM assignments a JOIN games g ON g.id=a.game_id
    """, (now_iso(), now_iso()))
    cur = await db.execute("SELECT changes()")
    restored = int((await cur.fetchone())[0])
    if restored:
        log.warning("Restored %s missing game participant records from saved assignments", restored)

    # Add minimal user rows only when absent; later Telegram activity fills profile fields.
    await db.execute("""
        INSERT OR IGNORE INTO users(user_id,username,first_name,created_at)
        SELECT member.user_id,'','',COALESCE(g.created_at,?)
        FROM (
            SELECT game_id,giver_id AS user_id FROM assignments
            UNION
            SELECT game_id,receiver_id AS user_id FROM assignments
        ) member JOIN games g ON g.id=member.game_id
    """, (now_iso(),))
    await db.execute("CREATE INDEX IF NOT EXISTS idx_participants_user ON participants(user_id)")


async def repair_false_finished_games(db):
    """Move only demonstrably incomplete 'finished' games back to drawn.

    A finished game is valid only when every participant has exactly one outgoing
    and one incoming assignment and every participant confirmed receipt.
    """
    cur = await db.execute("SELECT id FROM games WHERE status='finished'")
    game_ids = [int(row[0]) for row in await cur.fetchall()]
    repaired = []
    for game_id in game_ids:
        cur = await db.execute("SELECT user_id,received FROM participants WHERE game_id=?", (game_id,))
        participant_rows = await cur.fetchall()
        members = {int(row[0]) for row in participant_rows}
        confirmed = sum(1 for row in participant_rows if int(row[1] or 0) == 1)
        cur = await db.execute("SELECT giver_id,receiver_id FROM assignments WHERE game_id=?", (game_id,))
        pairs = await cur.fetchall()
        givers = {int(row[0]) for row in pairs}
        receivers = {int(row[1]) for row in pairs}
        valid = bool(members) and len(pairs) == len(members) and givers == members and receivers == members and confirmed == len(members)
        if not valid and members and pairs and givers == members and receivers == members and len(pairs) == len(members):
            await db.execute("UPDATE games SET status='drawn' WHERE id=? AND status='finished'", (game_id,))
            repaired.append(game_id)
        elif not valid:
            log.error(
                "Game integrity warning game_id=%s: participants=%s assignments=%s givers=%s receivers=%s received=%s",
                game_id, len(members), len(pairs), len(givers), len(receivers), confirmed
            )
    if repaired:
        log.warning("Reopened %s falsely-finished games with incomplete receipt confirmations: %s", len(repaired), repaired)
    return repaired


async def init_db():
    async with open_db() as db:
        await db.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            created_at TEXT NOT NULL,
            points INTEGER NOT NULL DEFAULT 0,
            vip_until TEXT
        );
        CREATE TABLE IF NOT EXISTS games (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            owner_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            budget TEXT NOT NULL DEFAULT 'Не указан',
            event_at TEXT,
            description TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL,
            drawn_at TEXT,
            reveal_mode TEXT NOT NULL DEFAULT 'secret',
            reveal_announced INTEGER NOT NULL DEFAULT 0,
            premium_style INTEGER NOT NULL DEFAULT 0,
            admin_ended_at TEXT,
            admin_end_reason TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS participants (
            game_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            wishlist TEXT DEFAULT '',
            wishlist_colors TEXT DEFAULT '',
            wishlist_links TEXT DEFAULT '',
            wishlist_ideas TEXT DEFAULT '',
            wishlist_photos TEXT DEFAULT '[]',
            received INTEGER NOT NULL DEFAULT 0,
            task_points INTEGER NOT NULL DEFAULT 0,
            joined_at TEXT NOT NULL,
            PRIMARY KEY (game_id, user_id),
            FOREIGN KEY(game_id) REFERENCES games(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS waitlist (
            game_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            joined_at TEXT NOT NULL,
            PRIMARY KEY (game_id, user_id),
            FOREIGN KEY(game_id) REFERENCES games(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS user_bans (
            user_id INTEGER PRIMARY KEY,
            reason TEXT NOT NULL DEFAULT '',
            banned_at TEXT NOT NULL,
            banned_by INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS broadcast_unreachable_users (
            user_id INTEGER PRIMARY KEY,
            reason TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS referrals (
            referred_user_id INTEGER PRIMARY KEY,
            referrer_user_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            rewarded_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_referrals_referrer ON referrals(referrer_user_id, rewarded_at);
        CREATE TABLE IF NOT EXISTS referral_points_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            delta INTEGER NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_waitlist_game ON waitlist(game_id, joined_at);
        CREATE TABLE IF NOT EXISTS assignments (
            game_id INTEGER NOT NULL,
            giver_id INTEGER NOT NULL,
            receiver_id INTEGER NOT NULL,
            notification_status TEXT NOT NULL DEFAULT 'pending',
            notification_error TEXT DEFAULT '',
            notified_at TEXT,
            PRIMARY KEY (game_id, giver_id),
            UNIQUE(game_id, receiver_id),
            FOREIGN KEY(game_id) REFERENCES games(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS anon_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id INTEGER NOT NULL,
            sender_id INTEGER NOT NULL,
            receiver_id INTEGER NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            UNIQUE(game_id, user_id, kind)
        );
        CREATE TABLE IF NOT EXISTS gift_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            payload TEXT UNIQUE NOT NULL,
            game_id INTEGER NOT NULL,
            buyer_id INTEGER NOT NULL,
            receiver_id INTEGER NOT NULL,
            gift_id TEXT NOT NULL,
            gift_emoji TEXT NOT NULL DEFAULT '🎁',
            price_stars INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            charge_id TEXT UNIQUE,
            created_at TEXT NOT NULL,
            paid_at TEXT,
            sent_at TEXT,
            gift_text TEXT DEFAULT '',
            delivery_error TEXT DEFAULT '',
            payment_status TEXT NOT NULL DEFAULT 'pending',
            delivery_status TEXT NOT NULL DEFAULT 'not_sent',
            checkout_lock_at TEXT,
            delivery_started_at TEXT,
            request_message_id INTEGER
        );
        CREATE TABLE IF NOT EXISTS processed_star_payments (
            charge_id TEXT PRIMARY KEY,
            order_id INTEGER,
            payload TEXT NOT NULL DEFAULT '',
            user_id INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            action TEXT NOT NULL,
            refund_status TEXT NOT NULL DEFAULT 'not_required',
            processed_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_processed_star_order ON processed_star_payments(order_id);
        CREATE TABLE IF NOT EXISTS game_tasks (
            game_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            task_text TEXT NOT NULL,
            reward_points INTEGER NOT NULL DEFAULT 10,
            status TEXT NOT NULL DEFAULT 'assigned',
            assigned_at TEXT NOT NULL,
            completed_at TEXT,
            PRIMARY KEY(game_id,user_id),
            FOREIGN KEY(game_id) REFERENCES games(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_game_tasks_game ON game_tasks(game_id,status);
        CREATE TABLE IF NOT EXISTS quest_rooms (
            game_id INTEGER PRIMARY KEY,
            current_stage INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            completed_at TEXT,
            FOREIGN KEY(game_id) REFERENCES games(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS quest_attempts (
            game_id INTEGER NOT NULL,
            stage INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_answer TEXT DEFAULT '',
            completed_at TEXT,
            PRIMARY KEY(game_id,stage,user_id),
            FOREIGN KEY(game_id) REFERENCES games(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_quest_attempts_game ON quest_attempts(game_id,stage);
        CREATE TABLE IF NOT EXISTS gift_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            details TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL,
            resolved_at TEXT,
            resolved_by INTEGER,
            FOREIGN KEY(game_id) REFERENCES games(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS game_reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            game_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            rating INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 5),
            review TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            UNIQUE(game_id, user_id),
            FOREIGN KEY(game_id) REFERENCES games(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS support_tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT DEFAULT '',
            first_name TEXT DEFAULT '',
            details TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL,
            answered_at TEXT,
            answered_by INTEGER,
            closed_at TEXT,
            closed_by INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_support_tickets_status ON support_tickets(status, id);
        CREATE INDEX IF NOT EXISTS idx_support_tickets_user ON support_tickets(user_id, id);
        CREATE TABLE IF NOT EXISTS community_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT DEFAULT '',
            first_name TEXT DEFAULT '',
            body TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'published',
            created_at TEXT NOT NULL,
            deleted_at TEXT,
            deleted_by INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_community_events_status ON community_events(status, id DESC);
        CREATE INDEX IF NOT EXISTS idx_community_events_user ON community_events(user_id, status, id DESC);
        CREATE INDEX IF NOT EXISTS idx_participants_user ON participants(user_id);
        CREATE INDEX IF NOT EXISTS idx_gift_orders_buyer ON gift_orders(buyer_id);
        CREATE INDEX IF NOT EXISTS idx_gift_orders_status ON gift_orders(status);
        CREATE INDEX IF NOT EXISTS idx_gift_reports_game ON gift_reports(game_id, status);
        CREATE INDEX IF NOT EXISTS idx_game_reviews_game ON game_reviews(game_id);
        """)
        # Safe additive migrations preserve all existing games and users.
        cur = await db.execute("PRAGMA table_info(assignments)")
        assignment_columns_before = {row[1] for row in await cur.fetchall()}
        legacy_assignment_delivery = "notification_status" not in assignment_columns_before
        cur = await db.execute("PRAGMA table_info(gift_orders)")
        order_columns_before = {row[1] for row in await cur.fetchall()}
        legacy_delivery_attempt_tracking = "delivery_started_at" not in order_columns_before
        for table, migrations in {
            "participants": {
                "task_points": "INTEGER NOT NULL DEFAULT 0",
                "wishlist_colors": "TEXT DEFAULT ''",
                "wishlist_links": "TEXT DEFAULT ''",
                "wishlist_ideas": "TEXT DEFAULT ''",
                "wishlist_photos": "TEXT DEFAULT '[]'",
            },
            "users": {
                "points": "INTEGER NOT NULL DEFAULT 0",
                "vip_until": "TEXT",
            },
            "games": {
                "reveal_mode": "TEXT NOT NULL DEFAULT 'secret'",
                "reveal_announced": "INTEGER NOT NULL DEFAULT 0",
                "premium_style": "INTEGER NOT NULL DEFAULT 0",
                "admin_ended_at": "TEXT",
                "admin_end_reason": "TEXT DEFAULT ''",
            },
            "assignments": {
                "notification_status": "TEXT NOT NULL DEFAULT 'pending'",
                "notification_error": "TEXT DEFAULT ''",
                "notified_at": "TEXT",
            },
            "gift_orders": {
                "gift_text": "TEXT DEFAULT ''",
                "delivery_error": "TEXT DEFAULT ''",
                "payment_status": "TEXT NOT NULL DEFAULT 'pending'",
                "delivery_status": "TEXT NOT NULL DEFAULT 'not_sent'",
                "checkout_lock_at": "TEXT",
                "delivery_started_at": "TEXT",
                "request_message_id": "INTEGER",
            },
        }.items():
            cur = await db.execute(f"PRAGMA table_info({table})")
            existing_columns = {row[1] for row in await cur.fetchall()}
            for column, definition in migrations.items():
                if column not in existing_columns:
                    await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_free_gift_source_message "
            "ON gift_orders(buyer_id,request_message_id) WHERE request_message_id IS NOT NULL"
        )
        if legacy_assignment_delivery:
            # Не рассылаем старые результаты повторно после обновления: старые версии уже пытались их отправить.
            await db.execute(
                "UPDATE assignments SET notification_status='sent',notification_error='legacy record',notified_at=COALESCE(notified_at,?)",
                (now_iso(),)
            )
        # Backfill the separated payment/delivery state for orders created by older versions.
        await db.execute("""
            UPDATE gift_orders SET payment_status = CASE
                WHEN gift_id LIKE 'free:%' THEN 'free'
                WHEN status='refunded' THEN 'refunded'
                WHEN status IN ('paid','sent','delivery_issue','sending') OR charge_id IS NOT NULL THEN 'paid'
                WHEN status='cancelled' THEN 'cancelled'
                ELSE 'pending' END
        """)
        await db.execute("""
            UPDATE gift_orders SET delivery_status = CASE
                WHEN status='sent' THEN 'delivered'
                WHEN status='refunded' THEN 'failed'
                WHEN status='delivery_issue' AND gift_id LIKE 'free:%' THEN 'pending'
                WHEN status='delivery_issue' THEN 'unknown'
                WHEN status IN ('paid','sending','pending_delivery') THEN 'pending'
                WHEN status='cancelled' THEN 'cancelled'
                WHEN gift_id LIKE 'free:%' AND status='pending' THEN 'pending'
                ELSE 'not_sent' END
        """)
        if legacy_delivery_attempt_tracking:
            # Старые оплаченные заказы с pending могли уже попасть в Telegram до падения процесса.
            # Не повторяем отправку вслепую: оставляем их на ручную проверку.
            await db.execute(
                "UPDATE gift_orders SET status='delivery_issue',delivery_status='unknown',delivery_error='После обновления требуется проверить результат прежней попытки доставки' "
                "WHERE payment_status='paid' AND delivery_status='pending' AND status='paid'"
            )
            # В старой версии бесплатный подарок оставался status='pending' даже во время sendMessage.
            # Его результат нельзя определить после обновления: не создаём риск повторной доставки.
            await db.execute(
                "UPDATE gift_orders SET status='delivery_issue',delivery_status='unknown',delivery_error='Старая версия не сохраняла момент начала отправки; требуется проверить доставку вручную' "
                "WHERE payment_status='free' AND delivery_status='pending' AND status='pending'"
            )
        # Старые версии создавали бесплатный заказ со status='pending' и лишь затем вызывали sendMessage.
        # Если процесс падал между API-отправкой и отметкой sent, подарок мог быть доставлен.
        # Переводим такие старые pending в unknown, чтобы не продублировать уже полученный подарок.
        await db.execute(
            "UPDATE gift_orders SET status='delivery_issue',delivery_status='unknown',"
            "delivery_error='Старая версия не фиксировала начало отправки; автоматический повтор отключён во избежание дубля' "
            "WHERE gift_id LIKE 'free:%' AND payment_status='free' AND status='pending' AND delivery_status='pending'"
        )

        await repair_multi_game_membership_schema(db)
        await restore_memberships_from_assignments(db)
        repaired_games = await repair_false_finished_games(db)
        if repaired_games:
            log.warning("Some games were reopened for owner review after integrity checks: %s", repaired_games)
        # Удаляем остатки старого каталога коллекционных товаров из прежних баз.
        # Неоплаченные старые счета закрываются; записи об уже прошедших оплатах сохраняются для аудита.
        legacy_gift_prefix = "n" + "ft:"
        await db.execute(
            "UPDATE gift_orders SET status='cancelled',payment_status='cancelled',delivery_status='cancelled' "
            "WHERE gift_id LIKE ? AND status='pending'",
            (legacy_gift_prefix + "%",)
        )
        for legacy_table in ("n" + "ft_inventory", "business_" + "connections"):
            await db.execute(f"DROP TABLE IF EXISTS {legacy_table}")
        cur = await db.execute("PRAGMA table_info(gift_orders)")
        order_columns = {row[1] for row in await cur.fetchall()}
        legacy_column = "n" + "ft_inventory_id"
        if legacy_column in order_columns:
            try:
                await db.execute(f"ALTER TABLE gift_orders DROP COLUMN {legacy_column}")
            except aiosqlite.OperationalError:
                # On older SQLite, the unused column remains inert; the bot no longer reads it.
                pass

        # Sending means the API call may already have reached Telegram. Never retry blindly after restart.
        await db.execute(
            "UPDATE assignments SET notification_status='unknown',notification_error='Процесс остановился во время отправки результата; нужна проверка' "
            "WHERE notification_status='sending'"
        )
        await db.execute(
            "UPDATE gift_orders SET status='delivery_issue',delivery_status='unknown',delivery_error='Процесс остановился во время отправки; автоматический повтор отключён во избежание дубля' "
            "WHERE status='sending' AND gift_id NOT LIKE 'free:%'"
        )
        await db.execute(
            "UPDATE gift_orders SET status='delivery_issue',delivery_status='unknown',delivery_error='Процесс остановился во время отправки бесплатного подарка; нужна проверка' "
            "WHERE status='sending' AND gift_id LIKE 'free:%'"
        )

        # Old Telegram charge IDs are loaded into the idempotency ledger so a replay
        # received after updating cannot send the same gift a second time.
        await db.execute("""
            INSERT OR IGNORE INTO processed_star_payments(
                charge_id,order_id,payload,user_id,amount,action,refund_status,processed_at
            )
            SELECT charge_id,id,payload,buyer_id,price_stars,'accepted','not_required',COALESCE(paid_at,created_at)
            FROM gift_orders WHERE charge_id IS NOT NULL
        """)
        await db.commit()


def main_menu(user_id: int):
    # Компактное главное меню: по 2–3 кнопки в строке.
    rows = [
        [KeyboardButton(text="🎁 Создать игру", style="primary"), KeyboardButton(text="🔗 Присоединиться", style="primary")],
        [KeyboardButton(text="🎄 Мои игры", style="primary"), KeyboardButton(text="📝 Мой вишлист", style="primary"), KeyboardButton(text="❓ Помощь", style="primary")],
        [KeyboardButton(text="🎉 Ивенты", style="primary"), KeyboardButton(text="🎟 Пригласить друзей", style="primary"), KeyboardButton(text="🆘 Техподдержка", style="primary")],
    ]
    if is_owner(user_id):
        rows.append([KeyboardButton(text="🛠 Админ-панель", style="primary")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def game_keyboard(game_id: int, code: str, status: str, is_owner_user: bool, is_participant: bool = True):
    b = InlineKeyboardBuilder()
    if status == "open":
        b.button(text="🎁 Участвовать", callback_data=f"join:{code}", style="primary")
    if is_owner_user and status in ("open", "closed"):
        b.button(text="🎲 Провести жеребьёвку", callback_data=f"draw:{game_id}", style="primary")
        if status == "open":
            b.button(text="🔒 Закрыть регистрацию", callback_data=f"close:{game_id}", style="primary")
        b.button(text="🛑 Отменить игру", callback_data=f"cancelgame:{game_id}", style="primary")
        b.button(text="🗑 Удалить игру", callback_data=f"ownergamedelete:{game_id}", style="danger")
        b.button(text="📥 Список резерва", callback_data=f"waitlist:{game_id}", style="primary")
    if status in ("open", "closed") and is_participant:
        b.button(text="🚪 Выйти из игры", callback_data=f"leave:{game_id}", style="primary")
    if is_participant and status not in ("cancelled", "admin_ended"):
        b.button(text="📝 Расширенный вишлист", callback_data=f"wishlistedit:{game_id}", style="primary")
    if status == "drawn" and is_participant:
        b.button(text="🎁 Подарки за Stars", callback_data=f"giftshop:{game_id}", style="primary")
        b.button(text="💌 Бесплатный подарок", callback_data=f"freegift:{game_id}", style="primary")
        b.button(text="✅ Подтвердить получение", callback_data=f"received:{game_id}", style="primary")
    if status in ("drawn", "finished") and is_participant:
        b.button(text="🔐 Моя секретная миссия", callback_data=f"mytask:{game_id}", style="primary")
        b.button(text="🧩 Квест-комната", callback_data=f"questroom:{game_id}", style="primary")
        b.button(text="🏆 Очки игры", callback_data=f"taskboard:{game_id}", style="primary")
        b.button(text="🚨 Подарок не пришёл", callback_data=f"giftproblem:{game_id}", style="primary")
    if status == "finished" and is_participant:
        b.button(text="🎭 Узнать, кто был моим Сантой", callback_data=f"myreveal:{game_id}", style="primary")
        b.button(text="⭐ Оценить игру", callback_data=f"rategame:{game_id}", style="primary")
    if is_owner_user and status in ("open", "closed", "drawn"):
        b.button(text="🔐 Настройки раскрытия", callback_data=f"revealsettings:{game_id}", style="primary")
    if is_owner_user and status in ("drawn", "finished", "admin_ended"):
        b.button(text="📊 Статистика игры", callback_data=f"gamestats:{game_id}", style="primary")
    if is_owner_user and status in ("finished", "cancelled", "admin_ended"):
        b.button(text="🔁 Повторить игру", callback_data=f"repeatgame:{game_id}", style="primary")
    if status != "cancelled":
        b.button(text="👥 Участники", callback_data=f"members:{game_id}", style="primary")
    b.button(text="📋 Информация", callback_data=f"info:{game_id}", style="primary")
    b.adjust(2)
    return b.as_markup()


async def save_user(user):
    """Persist every user who interacts with the bot, not only /start users."""
    async with open_db() as db:
        await db.execute(
            """INSERT INTO users(user_id, username, first_name, created_at)
            VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
            username=excluded.username, first_name=excluded.first_name""",
            (user.id, user.username, user.first_name or "", now_iso())
        )
        # If an account unblocks/reopens the bot and sends any interaction, it is reachable again.
        await db.execute("DELETE FROM broadcast_unreachable_users WHERE user_id=?", (user.id,))
        await db.commit()


async def mark_broadcast_unreachable(user_id: int, reason: str):
    """Remember Telegram chats that explicitly cannot receive bot messages."""
    await db_exec(
        """INSERT INTO broadcast_unreachable_users(user_id,reason,updated_at) VALUES(?,?,?)
        ON CONFLICT(user_id) DO UPDATE SET reason=excluded.reason,updated_at=excluded.updated_at""",
        (int(user_id), str(reason)[:400], now_iso())
    )


def is_unreachable_chat_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return (
        isinstance(exc, TelegramForbiddenError)
        or "bot was blocked by the user" in text
        or "bot was kicked" in text
        or "chat not found" in text
        or "user is deactivated" in text
    )


def free_gift_text_from_order(order) -> str:
    gift_id = str(order["gift_id"] or "")
    gift_key = gift_id.removeprefix("free:")
    if gift_key.startswith("media:"):
        kind = gift_key.split(":", 1)[1]
        labels = {"photo": "фото", "video": "видео", "voice": "голосовое сообщение", "audio": "аудио", "document": "файл", "animation": "анимацию", "video_note": "видеосообщение", "sticker": "стикер"}
        header = f"🎁 <b>Тебе анонимно отправили {labels.get(kind, 'медиа')}!</b>"
    else:
        gift = FREE_GIFTS.get(gift_key)
        header = gift[2] if gift else "🎁 <b>Тебе подарок от анонима!</b>"
    body = (order["gift_text"] or "").strip()
    suffix = ("\n\n" + escape(body)) if body else ""
    return header + suffix + "\n\n<i>От твоего Тайного Санты — анонимно.</i>"

async def deliver_assignment_notice(game_id: int, giver_id: int):
    """Deliver a saved assignment; ambiguous network outcomes are never retried automatically."""
    async with open_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """SELECT a.receiver_id,a.notification_status,g.title,g.budget,g.event_at,g.status
            FROM assignments a JOIN games g ON g.id=a.game_id
            WHERE a.game_id=? AND a.giver_id=?""",
            (game_id, giver_id)
        )
        row = await cur.fetchone()
        if not row or row["status"] != "drawn" or row["notification_status"] != "pending":
            await db.rollback()
            return False, (row["notification_status"] if row else "missing")
        cur = await db.execute(
            "UPDATE assignments SET notification_status='sending',notification_error='' "
            "WHERE game_id=? AND giver_id=? AND notification_status='pending'",
            (game_id, giver_id)
        )
        if cur.rowcount != 1:
            await db.rollback()
            return False, "claimed"
        receiver_id = int(row["receiver_id"])
        await db.commit()

    recipient = await db_one("SELECT username,first_name FROM users WHERE user_id=?", (receiver_id,))
    display = f"@{recipient['username']}" if recipient and recipient["username"] else (recipient["first_name"] if recipient else "Участник")
    task = await db_one("SELECT task_text,reward_points FROM game_tasks WHERE game_id=? AND user_id=?", (game_id, giver_id))
    task_note = (f"\n\n🔐 <b>Твоя секретная миссия:</b> {escape(task['task_text'])}\n🏆 Награда: {task['reward_points']} очков. Открой кнопку миссии, когда выполнишь её.") if task else ""
    kb = InlineKeyboardBuilder()
    kb.button(text="📝 Посмотреть вишлист", callback_data=f"wish:{game_id}:{receiver_id}", style="primary")
    kb.button(text="💌 Написать анонимно", callback_data=f"anon:{game_id}:{receiver_id}", style="primary")
    kb.button(text="🎁 Подарок за Stars", callback_data=f"giftshop:{game_id}", style="primary")
    kb.button(text="💝 Бесплатный подарок", callback_data=f"freegift:{game_id}", style="primary")
    kb.button(text="🔐 Моя секретная миссия", callback_data=f"mytask:{game_id}", style="primary")
    kb.button(text="🧩 Квест-комната", callback_data=f"questroom:{game_id}", style="primary")
    kb.button(text="🏆 Очки игры", callback_data=f"taskboard:{game_id}", style="primary")
    kb.adjust(2)
    text = (
        "🎉 <b>Жеребьёвка завершена!</b>\n\n"
        f"Ты — Тайный Санта для: <b>{escape(display)}</b>\n"
        f"🎁 Игра: <b>{escape(row['title'])}</b>\n"
        f"💰 Бюджет: {escape(row['budget'])}\n"
        f"📅 Дата раскрытия: {escape(format_event_date(row['event_at'], 'не указана (старая игра)'))}"
        f"{task_note}\n\nСохрани секрет! Имя получателя не раскрывай."
    )
    try:
        await bot.send_message(giver_id, text, reply_markup=kb.as_markup())
        await db_exec(
            "UPDATE assignments SET notification_status='sent',notified_at=?,notification_error='' WHERE game_id=? AND giver_id=? AND notification_status='sending'",
            (now_iso(), game_id, giver_id)
        )
        return True, "sent"
    except (TelegramForbiddenError, TelegramBadRequest) as exc:
        reason = str(exc)[:500]
        # These errors definitively mean the message was not delivered. The next /start can retry.
        retryable = isinstance(exc, TelegramForbiddenError) or "chat not found" in reason.lower() or "bot was blocked" in reason.lower()
        status = "pending" if retryable else "unknown"
        await db_exec(
            "UPDATE assignments SET notification_status=?,notification_error=? WHERE game_id=? AND giver_id=? AND notification_status='sending'",
            (status, reason, game_id, giver_id)
        )
        log.warning("Assignment notice not delivered to %s for game %s: %s", giver_id, game_id, exc)
        return False, status
    except TelegramAPIError as exc:
        reason = str(exc)[:500]
        await db_exec(
            "UPDATE assignments SET notification_status='unknown',notification_error=? WHERE game_id=? AND giver_id=? AND notification_status='sending'",
            (reason, game_id, giver_id)
        )
        log.warning("Assignment delivery result is uncertain for user=%s game=%s: %s", giver_id, game_id, exc)
        return False, "unknown"
    except Exception as exc:
        reason = str(exc)[:500]
        await db_exec(
            "UPDATE assignments SET notification_status='unknown',notification_error=? WHERE game_id=? AND giver_id=? AND notification_status='sending'",
            (reason, game_id, giver_id)
        )
        log.exception("Unexpected assignment delivery failure for user=%s game=%s", giver_id, game_id)
        return False, "unknown"


async def retry_pending_assignments(user_id: int):
    """Send missed draw results only when Telegram previously confirmed non-delivery."""
    rows = await db_all(
        """SELECT a.game_id FROM assignments a JOIN games g ON g.id=a.game_id
        WHERE a.giver_id=? AND a.notification_status='pending' AND g.status='drawn'
        ORDER BY a.game_id""",
        (user_id,)
    )
    for row in rows:
        await deliver_assignment_notice(int(row["game_id"]), user_id)


async def deliver_free_gift_order(order_id: int, notify_buyer: bool = True):
    """Send a saved free gift once; never blindly repeat an ambiguous Telegram result."""
    if bot is None:
        return "unavailable"

    async with open_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT o.*,g.status AS game_status FROM gift_orders o JOIN games g ON g.id=o.game_id WHERE o.id=?", (order_id,))
        order = await cur.fetchone()
        if not order:
            await db.rollback()
            return "skip"
        if order["game_status"] not in ("drawn", "finished"):
            await db.execute(
                "UPDATE gift_orders SET status='cancelled',delivery_status='cancelled',delivery_error='Игра завершена или удалена до отправки' "
                "WHERE id=? AND payment_status='free' AND delivery_status='pending' AND status IN ('queued','delivery_issue','pending_delivery')",
                (order_id,)
            )
            await db.commit()
            return "cancelled"
        if (order["payment_status"] != "free" or order["delivery_status"] != "pending"
                or order["status"] not in ("queued", "delivery_issue", "pending_delivery")):
            await db.rollback()
            return "skip"
        cur = await db.execute(
            "UPDATE gift_orders SET status='sending',delivery_started_at=?,delivery_error='' "
            "WHERE id=? AND payment_status='free' AND delivery_status='pending' "
            "AND status IN ('queued','delivery_issue','pending_delivery')",
            (now_iso(), order_id)
        )
        if cur.rowcount != 1:
            await db.rollback()
            return "skip"
        await db.commit()
        order_data = dict(order)

    media_intro_sent = False
    try:
        gift_id_value = str(order_data["gift_id"] or "")
        if gift_id_value.startswith("free:media:"):
            media_type = gift_id_value.split(":", 2)[2]
            caption_capable = media_type in ("photo", "video", "document", "audio", "animation")
            caption_text = free_gift_text_from_order(order_data)
            if caption_capable:
                await bot.copy_message(
                    chat_id=order_data["receiver_id"],
                    from_chat_id=order_data["buyer_id"],
                    message_id=int(order_data["request_message_id"]),
                    caption=caption_text,
                    parse_mode=ParseMode.HTML,
                )
            else:
                # Voice/video-note/sticker have no copyable caption. Two calls are
                # used, and any ambiguous failure is marked unknown by the handler below.
                await bot.send_message(order_data["receiver_id"], caption_text)
                media_intro_sent = True
                await bot.copy_message(
                    chat_id=order_data["receiver_id"],
                    from_chat_id=order_data["buyer_id"],
                    message_id=int(order_data["request_message_id"]),
                )
        else:
            await bot.send_message(order_data["receiver_id"], free_gift_text_from_order(order_data))
        await db_exec(
            "UPDATE gift_orders SET status='sent',sent_at=?,delivery_status='delivered',payment_status='free',delivery_error='' "
            "WHERE id=? AND status='sending' AND delivery_status='pending'",
            (now_iso(), order_id)
        )
        if notify_buyer:
            try:
                await bot.send_message(
                    order_data["buyer_id"],
                    f"✅ Твой бесплатный подарок из игры #{order_data['game_id']} доставлен!"
                )
            except TelegramAPIError:
                pass
        return "delivered"
    except TelegramForbiddenError as exc:
        reason = str(exc)[:500]
        lower = reason.lower()
        if media_intro_sent:
            await db_exec(
                "UPDATE gift_orders SET status='delivery_issue',delivery_status='unknown',delivery_error=? WHERE id=? AND status='sending'",
                (reason, order_id)
            )
            log.warning("Free media gift #%s partially sent; result unknown: %s", order_id, exc)
            return "unknown"
        blocked = any(token in lower for token in ("blocked by the user", "bot was blocked", "bot is blocked"))
        await db_exec(
            "UPDATE gift_orders SET status='delivery_issue',delivery_status='pending',payment_status='free',delivery_error=? "
            "WHERE id=? AND status='sending'",
            (reason, order_id)
        )
        log.warning("Free gift #%s forbidden for receiver=%s: %s", order_id, order_data["receiver_id"], exc)
        return "blocked" if blocked else "forbidden"
    except TelegramBadRequest as exc:
        reason = str(exc)[:500]
        lower = reason.lower()
        if media_intro_sent:
            await db_exec(
                "UPDATE gift_orders SET status='delivery_issue',delivery_status='unknown',delivery_error=? WHERE id=? AND status='sending'",
                (reason, order_id)
            )
            log.warning("Free media gift #%s partially sent; result unknown: %s", order_id, exc)
            return "unknown"
        if "chat not found" in lower or "bot was blocked" in lower or "bot is blocked" in lower:
            delivery_status = "pending"
            result = "chat_not_found" if "chat not found" in lower else "blocked"
        else:
            delivery_status = "failed"
            result = "rejected"
        await db_exec(
            "UPDATE gift_orders SET status='delivery_issue',delivery_status=?,payment_status='free',delivery_error=? "
            "WHERE id=? AND status='sending'",
            (delivery_status, reason, order_id)
        )
        log.warning("Free gift #%s rejected for receiver=%s: %s", order_id, order_data["receiver_id"], exc)
        return result
    except TelegramAPIError as exc:
        reason = str(exc)[:500]
        await db_exec(
            "UPDATE gift_orders SET status='delivery_issue',delivery_status='unknown',payment_status='free',delivery_error=? "
            "WHERE id=? AND status='sending'",
            (reason, order_id)
        )
        log.warning("Free gift #%s delivery result unknown for receiver=%s: %s", order_id, order_data["receiver_id"], exc)
        return "unknown"
    except Exception as exc:
        reason = str(exc)[:500]
        await db_exec(
            "UPDATE gift_orders SET status='delivery_issue',delivery_status='unknown',payment_status='free',delivery_error=? "
            "WHERE id=? AND status='sending'",
            (reason, order_id)
        )
        log.exception("Unexpected free gift delivery error, order=%s", order_id)
        return "unknown"


async def retry_pending_free_gifts(receiver_id: int):
    """Повторяет только подтверждённо недоставленные бесплатные подарки после /start."""
    if bot is None:
        return
    orders = await db_all(
        "SELECT id FROM gift_orders WHERE receiver_id=? AND gift_id LIKE 'free:%' "
        "AND payment_status='free' AND status IN ('queued','delivery_issue','pending_delivery') "
        "AND delivery_status='pending' ORDER BY id",
        (receiver_id,)
    )
    for order in orders:
        result = await deliver_free_gift_order(int(order["id"]))
        if result == "delivered":
            continue
        if result not in ("skip",):
            log.info("Free gift retry order=%s for receiver=%s result=%s", order["id"], receiver_id, result)


async def recover_unstarted_free_gifts():
    """Recover free orders that were committed but whose Telegram send call never began."""
    rows = await db_all(
        "SELECT id FROM gift_orders WHERE payment_status='free' AND status='queued' "
        "AND delivery_status='pending' AND delivery_started_at IS NULL ORDER BY id LIMIT 100"
    )
    for row in rows:
        result = await deliver_free_gift_order(int(row["id"]))
        log.info("Startup recovery for free gift order=%s result=%s", row["id"], result)


REFERRAL_POINTS_PER_ACTIVE_USER = 10
VIP_REWARD_POINTS = 30
THEME_REWARD_POINTS = 20


async def register_referral(referred_user_id: int, referrer_user_id: int):
    if referred_user_id == referrer_user_id:
        return False
    if not await db_one("SELECT 1 FROM users WHERE user_id=?", (referrer_user_id,)):
        return False
    await db_exec(
        "INSERT OR IGNORE INTO referrals(referred_user_id,referrer_user_id,created_at) VALUES(?,?,?)",
        (referred_user_id, referrer_user_id, now_iso())
    )
    return True


async def reward_active_referral(referred_user_id: int):
    """Pay once when a newly invited user joins a game or its reserve."""
    referrer_id = None
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT referrer_user_id FROM referrals WHERE referred_user_id=? AND rewarded_at IS NULL",
            (referred_user_id,)
        )
        row = await cur.fetchone()
        if row:
            referrer_id = row[0]
            cur = await db.execute(
                "UPDATE referrals SET rewarded_at=? WHERE referred_user_id=? AND rewarded_at IS NULL",
                (now_iso(), referred_user_id)
            )
            if cur.rowcount:
                await db.execute("UPDATE users SET points=points+? WHERE user_id=?",
                                  (REFERRAL_POINTS_PER_ACTIVE_USER, referrer_id))
                await db.execute(
                    "INSERT INTO referral_points_log(user_id,delta,reason,created_at) VALUES(?,?,?,?)",
                    (referrer_id, REFERRAL_POINTS_PER_ACTIVE_USER, f"Активное приглашение: {referred_user_id}", now_iso())
                )
            else:
                referrer_id = None
        await db.commit()
    if referrer_id:
        try:
            await bot.send_message(
                referrer_id,
                f"🎉 Твой приглашённый пользователь присоединился к игре! Начислено <b>{REFERRAL_POINTS_PER_ACTIVE_USER} баллов</b>."
            )
        except TelegramAPIError as exc:
            log.info("Referral reward notification failed for %s: %s", referrer_id, exc)
        return True
    return False


def active_until(value: Optional[str]) -> bool:
    if not value:
        return False
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt > datetime.now().astimezone()
    except (TypeError, ValueError):
        return False


async def referral_dashboard_text(user_id: int) -> str:
    user = await db_one("SELECT points FROM users WHERE user_id=?", (user_id,))
    active = await db_one("SELECT COUNT(*) AS n FROM referrals WHERE referrer_user_id=? AND rewarded_at IS NOT NULL", (user_id,))
    pending = await db_one("SELECT COUNT(*) AS n FROM referrals WHERE referrer_user_id=? AND rewarded_at IS NULL", (user_id,))
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{user_id}"
    points = user["points"] if user else 0
    return (
        "🎟 <b>Пригласительная программа</b>\n\n"
        f"🔗 Твоя ссылка:\n<code>{link}</code>\n\n"
        f"👥 Активных приглашённых: <b>{active['n']}</b>\n"
        f"⏳ Ожидают активности: <b>{pending['n']}</b>\n"
        f"⭐ Баланс: <b>{points}</b> баллов\n\n"
        f"За каждого нового пользователя, который перейдёт по ссылке и вступит в игру или резерв, начисляется {REFERRAL_POINTS_PER_ACTIVE_USER} баллов."
    )


async def gift_recommendations(wishlist_fields: list[str], budget: str = "") -> list[str]:
    """Simple offline suggestions derived from wishlist keywords (no external AI/API)."""
    blob = " ".join(str(x or "") for x in wishlist_fields).lower()
    rules = [
        (("книг", "читать", "литератур", "автор"), ["книга любимого жанра", "красивая закладка", "лампа для чтения"]),
        (("кофе", "кофей", "капучино", "латте"), ["набор необычного кофе", "красивая термокружка", "сиропы для напитков"]),
        (("чай", "матча", "чайник"), ["дегустационный набор чая", "чашка или пиала", "медовый набор"]),
        (("игр", "гейм", "steam", "playstation", "xbox"), ["подарочная карта игровой платформы", "коврик для мыши", "держатель для геймпада"]),
        (("рисован", "арт", "худож", "скетч", "крафт"), ["скетчбук", "набор маркеров", "материалы для творчества"]),
        (("музык", "песн", "гитар", "винил", "пев"), ["мерч любимого исполнителя", "аксессуар для наушников", "пластинка или музыкальный постер"]),
        (("спорт", "фитнес", "бег", "трениров", "йог"), ["спортивная бутылка", "полотенце для тренировок", "эспандер или аксессуар для спорта"]),
        (("путешеств", "поезд", "туризм", "поход"), ["органайзер для поездок", "бирка на багаж", "компактный термос"]),
        (("растен", "цвет", "сад", "суккулент"), ["мини-растение в горшке", "набор семян", "красивое кашпо"]),
        (("кот", "кошк", "собак", "питом", "животн"), ["персонализированная вещь с любимым питомцем", "игрушка или аксессуар для питомца", "фотоальбом с питомцем"]),
        (("уют", "дом", "плед", "свеч", "аромат"), ["мягкий плед", "ароматическая свеча", "уютные носки"]),
        (("космет", "уход", "кож", "макияж"), ["набор уходовых миниатюр", "косметичка", "крем для рук"]),
    ]
    ideas = []
    for keywords, options in rules:
        if any(word in blob for word in keywords):
            ideas.extend(options[:2])
    if not ideas:
        ideas = ["подарочный сертификат по интересам", "персональная кружка или аксессуар", "набор сладостей или небольшой сюрприз"]
    colors = str(wishlist_fields[1] or "").strip() if len(wishlist_fields) > 1 else ""
    if colors and colors != "-":
        ideas.append(f"упаковка или аксессуар в любимом цвете: {colors[:80]}")
    if budget and budget.lower() not in ("не указан", "нет"):
        ideas.append(f"небольшой набор из нескольких вещей в рамках бюджета «{budget}»")
    unique = []
    for idea in ideas:
        if idea not in unique:
            unique.append(idea)
    return unique[:5]


async def get_game_by_code(code: str):
    return await db_one("SELECT * FROM games WHERE code=?", (code,))


async def game_card(game, user_id: int):
    count = await db_one("SELECT COUNT(*) AS n FROM participants WHERE game_id=?", (game["id"],))
    date = format_event_date(game["event_at"])
    progress = ""
    task_score = ""
    if game["status"] in ("drawn", "finished"):
        points_row = await db_one("SELECT task_points FROM participants WHERE game_id=? AND user_id=?", (game["id"], user_id))
        if points_row is not None:
            task_score = f"🎯 Очки за задания: {points_row['task_points']}\n"
        total = await db_one("SELECT COUNT(*) AS n FROM assignments WHERE game_id=?", (game["id"],))
        received = await db_one(
            "SELECT COUNT(*) AS n FROM participants WHERE game_id=? AND received=1",
            (game["id"],)
        )
        progress = f"📬 Подтвердили получение: {received['n']}/{total['n']}\n"
    premium = "🌟 <b>Премиум-оформление</b>\n" if (game["premium_style"] if "premium_style" in game.keys() else 0) else ""
    reveal = ""
    if game["owner_id"] == user_id:
        mode = game["reveal_mode"] if "reveal_mode" in game.keys() else "secret"
        reveal = "🔓 Автоматическое раскрытие" if mode == "auto" else "🔐 Раскрытие по запросу"
        reveal += "\n"
    return (
        f"🎅 <b>{escape(game['title'])}</b>\n"
        f"{premium}\n"
        f"💰 Бюджет: {escape(game['budget'])}\n"
        f"📅 Дата раскрытия: {escape(date)}\n"
        f"👥 Участников: {count['n']}\n"
        f"📌 Статус: {status_label(game['status'])}\n"
        f"{reveal}"
        f"{progress}"
        f"{task_score}"
        f"{escape(game['description'] or '')}"
    )


def escape(value) -> str:
    # HTML-safe text for Telegram.
    from html import escape as html_escape
    return html_escape(str(value or ""))


def status_label(status: str) -> str:
    return {"open": "регистрация открыта", "closed": "регистрация закрыта",
            "drawn": "жеребьёвка проведена", "finished": "завершена",
            "admin_ended": "завершена администратором",
            "cancelled": "отменена"}.get(status, status)


@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    existed = await db_one("SELECT 1 FROM users WHERE user_id=?", (message.from_user.id,))
    await save_user(message.from_user)
    await retry_pending_assignments(message.from_user.id)
    await retry_pending_free_gifts(message.from_user.id)
    args = (message.text or "").split(maxsplit=1)
    if len(args) > 1 and args[1].lower().startswith("join_"):
        code = args[1][5:].strip().split()[0]
        await join_game(message, code)
        return
    if len(args) > 1 and args[1].startswith("ref_") and not existed:
        raw_referrer = args[1][4:]
        if raw_referrer.isdigit():
            await register_referral(message.from_user.id, int(raw_referrer))
    await message.answer(
        "🎅 <b>Добро пожаловать!</b>\n"
        "Ты находишься в боте «Твой Тайный Санта». Расскажу, как играть, "
        "как создать игру и какие здесь правила.\n\n"
        "🎮 <b>Как создать игру?</b>\n"
        "Нажми «Создать игру» и отвечай поэтапно на вопросы. После заполнения "
        "тебе придёт ссылка-приглашение на игру. Отправь её в свой ТГК или чат — "
        "и наслаждайтесь игрой!\n\n"
        "📜 <b>Правила игры</b>\n"
        "• Не раскрывай, кто кому дарит.\n"
        "• Не используй оскорбления и унижения в заголовке или описании игры.",
        reply_markup=main_menu(message.from_user.id)
    )


@dp.message(F.text == "🎟 Пригласить друзей")
@dp.message(Command("invite"))
@dp.message(Command("points"))
async def referral_dashboard(message: Message):
    await save_user(message.from_user)
    kb = InlineKeyboardBuilder()
    kb.button(text="🎁 Магазин баллов", callback_data="refstore:open", style="primary")
    kb.adjust(2)
    await message.answer(await referral_dashboard_text(message.from_user.id), reply_markup=kb.as_markup())


@dp.callback_query(F.data == "refstore:open")
async def referral_store(call: CallbackQuery):
    row = await db_one("SELECT points,vip_until FROM users WHERE user_id=?", (call.from_user.id,))
    points = row["points"] if row else 0
    vip = "активен до " + format_event_date(row["vip_until"]) if row and active_until(row["vip_until"]) else "не активен"
    kb = InlineKeyboardBuilder()
    kb.button(text=f"💎 VIP-профиль на 30 дней — {VIP_REWARD_POINTS} баллов", callback_data="redeemvip", style="primary")
    kb.button(text=f"🌟 Премиум-оформление игры — {THEME_REWARD_POINTS} баллов", callback_data="redeemtheme:list", style="primary")
    kb.adjust(2)
    await call.message.answer(
        f"🎁 <b>Магазин баллов</b>\n\nТвой баланс: <b>{points}</b> баллов\nVIP: {vip}\n\n"
        "💎 VIP добавляет значок к твоему имени в списках участников.\n"
        "🌟 Премиум-оформление выделяет выбранную игру в карточках и приглашениях.",
        reply_markup=kb.as_markup()
    )
    await call.answer()


@dp.callback_query(F.data == "redeemvip")
async def redeem_vip(call: CallbackQuery):
    new_expiry = None
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT points,vip_until FROM users WHERE user_id=?", (call.from_user.id,))
        user = await cur.fetchone()
        if not user or user[0] < VIP_REWARD_POINTS:
            await db.rollback()
            await call.answer(f"Нужно {VIP_REWARD_POINTS} баллов.", show_alert=True)
            return
        now = datetime.now().astimezone()
        base = now
        if user[1]:
            try:
                prior = datetime.fromisoformat(user[1])
                if prior.tzinfo is None:
                    prior = prior.astimezone()
                if prior > base:
                    base = prior
            except ValueError:
                pass
        new_expiry = (base + timedelta(days=30)).isoformat(timespec="seconds")
        await db.execute("UPDATE users SET points=points-?,vip_until=? WHERE user_id=?",
                         (VIP_REWARD_POINTS, new_expiry, call.from_user.id))
        await db.execute("INSERT INTO referral_points_log(user_id,delta,reason,created_at) VALUES(?,?,?,?)",
                         (call.from_user.id, -VIP_REWARD_POINTS, "VIP-профиль на 30 дней", now_iso()))
        await db.commit()
    await call.message.answer(f"💎 VIP активирован до <b>{new_expiry[:10]}</b>! Потрачено {VIP_REWARD_POINTS} баллов.")
    await call.answer("VIP активирован!")


@dp.callback_query(F.data == "redeemtheme:list")
async def redeem_theme_list(call: CallbackQuery):
    games = await db_all(
        "SELECT id,title FROM games WHERE owner_id=? AND status IN ('open','closed','drawn') AND premium_style=0 ORDER BY id DESC LIMIT 20",
        (call.from_user.id,)
    )
    if not games:
        await call.answer("Нет активных игр без премиум-оформления.", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    for game in games:
        kb.button(text=game["title"][:45], callback_data=f"redeemtheme:{game['id']}", style="primary")
    kb.adjust(2)
    await call.message.answer(f"🌟 Выбери игру для премиум-оформления. Стоимость: {THEME_REWARD_POINTS} баллов.", reply_markup=kb.as_markup())
    await call.answer()


@dp.callback_query(F.data.startswith("redeemtheme:"))
async def redeem_theme(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT id,title FROM games WHERE id=? AND owner_id=? AND status IN ('open','closed','drawn') AND premium_style=0",
                               (game_id, call.from_user.id))
        game = await cur.fetchone()
        cur = await db.execute("SELECT points FROM users WHERE user_id=?", (call.from_user.id,))
        user = await cur.fetchone()
        if not game:
            await db.rollback()
            await call.answer("Игра недоступна для оформления.", show_alert=True)
            return
        if not user or user[0] < THEME_REWARD_POINTS:
            await db.rollback()
            await call.answer(f"Нужно {THEME_REWARD_POINTS} баллов.", show_alert=True)
            return
        await db.execute("UPDATE users SET points=points-? WHERE user_id=?", (THEME_REWARD_POINTS, call.from_user.id))
        await db.execute("UPDATE games SET premium_style=1 WHERE id=?", (game_id,))
        await db.execute("INSERT INTO referral_points_log(user_id,delta,reason,created_at) VALUES(?,?,?,?)",
                         (call.from_user.id, -THEME_REWARD_POINTS, f"Премиум-оформление игры {game_id}", now_iso()))
        await db.commit()
    await call.message.answer(f"🌟 Игра «{escape(game[1])}» получила премиум-оформление!")
    await call.answer("Оформление активировано")


# --------------------------- Сообщество: ивенты ---------------------------

EVENTS_PAGE_SIZE = 5
EVENT_MAX_LENGTH = 3500
EVENT_MIN_LENGTH = 10
EVENT_COOLDOWN_SECONDS = 30
EVENTS_PER_USER_LIMIT = 5


def event_author_label(row) -> str:
    username = (row["username"] or "").strip().lstrip("@")
    if username:
        return "@" + escape(username)
    return escape(row["first_name"] or "Участник")


def event_preview(body: str, limit: int = 170) -> str:
    clean = " ".join((body or "").split())
    if len(clean) > limit:
        clean = clean[:limit - 1].rstrip() + "…"
    return escape(clean)


async def build_events_page(offset: int = 0, mine_user_id: int | None = None):
    offset = max(0, int(offset))
    where = "status='published'"
    params = []
    if mine_user_id is not None:
        where += " AND user_id=?"
        params.append(int(mine_user_id))
    total_row = await db_one(f"SELECT COUNT(*) AS n FROM community_events WHERE {where}", tuple(params))
    total = int(total_row["n"])
    if total:
        offset = min(offset, ((total - 1) // EVENTS_PAGE_SIZE) * EVENTS_PAGE_SIZE)
    else:
        offset = 0
    rows = await db_all(
        f"SELECT id,user_id,username,first_name,body,created_at FROM community_events WHERE {where} "
        "ORDER BY id DESC LIMIT ? OFFSET ?",
        tuple(params + [EVENTS_PAGE_SIZE, offset])
    )
    kb = InlineKeyboardBuilder()
    for row in rows:
        label = f"#{row['id']} · {event_preview(row['body'], 48)}"
        kb.button(text=label[:64], callback_data=f"events:view:{row['id']}:{offset}", style="primary")
    if mine_user_id is None:
        kb.button(text="✍️ Создать свой ивент", callback_data="events:create", style="primary")
        kb.button(text="📌 Мои ивенты", callback_data="events:mine:0", style="primary")
    else:
        kb.button(text="✍️ Создать ещё", callback_data="events:create", style="primary")
        kb.button(text="🌍 Все ивенты", callback_data="events:list:0", style="primary")
    if offset > 0:
        kb.button(text="⬅️ Назад", callback_data=f"events:{'mine' if mine_user_id is not None else 'list'}:{max(0, offset - EVENTS_PAGE_SIZE)}", style="primary")
    if offset + EVENTS_PAGE_SIZE < total:
        kb.button(text="Вперёд ➡️", callback_data=f"events:{'mine' if mine_user_id is not None else 'list'}:{offset + EVENTS_PAGE_SIZE}", style="primary")
    kb.adjust(1, 2, 2)
    return rows, total, offset, kb.as_markup()


async def send_events_page(message_or_call, offset: int = 0, mine_user_id: int | None = None, edit: bool = False):
    rows, total, offset, markup = await build_events_page(offset, mine_user_id)
    if not rows:
        body = "📭 У тебя пока нет опубликованных ивентов." if mine_user_id is not None else "🎉 Пока нет опубликованных ивентов. Будь первым!"
    else:
        body = (
            f"🎉 <b>{'Мои ивенты' if mine_user_id is not None else 'Лента ивентов'}</b> · всего: <b>{total}</b>\n\n"
            "Выбери публикацию, чтобы прочитать её полностью.\n\n"
        )
        chunks = []
        for row in rows:
            chunks.append(
                f"<b>#{row['id']}</b> · {event_author_label(row)}\n"
                f"{event_preview(row['body'], 130)}"
            )
        body += "\n\n────────────\n\n".join(chunks)
    if edit:
        try:
            await message_or_call.message.edit_text(body, reply_markup=markup)
        except TelegramBadRequest:
            await message_or_call.message.answer(body, reply_markup=markup)
        await message_or_call.answer()
    else:
        await message_or_call.answer(body, reply_markup=markup)


@dp.message(F.text == "🎉 Ивенты")
@dp.message(Command("events"))
async def events_menu(message: Message):
    if await is_user_banned(message.from_user.id):
        await message.answer("🚫 Доступ к публикациям ограничен. Для апелляции: /support")
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="🌍 Смотреть ивенты", callback_data="events:list:0", style="primary")
    kb.button(text="✍️ Создать свой", callback_data="events:create", style="primary")
    kb.button(text="📌 Мои ивенты", callback_data="events:mine:0", style="primary")
    kb.adjust(2, 1)
    await message.answer(
        "🎉 <b>Ивенты сообщества</b>\n\n"
        "Здесь участники публикуют свои события, встречи, конкурсы и другие активности.\n"
        "Чтобы разместить ивент, нажми «Создать свой» и отправь одним сообщением готовый текст.\n\n"
        f"Ограничение: от {EVENT_MIN_LENGTH} до {EVENT_MAX_LENGTH} символов. Публикация появится в общей ленте сразу после отправки.",
        reply_markup=kb.as_markup()
    )


@dp.callback_query(F.data == "events:create")
async def event_create_start(call: CallbackQuery, state: FSMContext):
    if await is_user_banned(call.from_user.id):
        await call.answer("Доступ ограничен. Для апелляции используйте /support.", show_alert=True)
        return
    await state.set_state(CommunityEventCreate.text)
    await call.message.answer(
        "✍️ <b>Создание ивента</b>\n\n"
        "Отправь одним сообщением весь текст публикации: что за событие, когда и где оно пройдёт, как присоединиться.\n\n"
        f"Текст: {EVENT_MIN_LENGTH}–{EVENT_MAX_LENGTH} символов. Публикация появится сразу после отправки.\n"
        "Для отмены отправь /cancel."
    )
    await call.answer()


@dp.message(CommunityEventCreate.text, F.text, ~Command("cancel"))
async def event_create_save(message: Message, state: FSMContext):
    if await is_user_banned(message.from_user.id):
        await state.clear()
        await message.answer("🚫 Доступ к публикациям ограничен. Для апелляции: /support")
        return
    body = (message.text or "").strip()
    if len(body) < EVENT_MIN_LENGTH or len(body) > EVENT_MAX_LENGTH:
        await message.answer(f"Текст должен содержать от {EVENT_MIN_LENGTH} до {EVENT_MAX_LENGTH} символов. Отправь публикацию ещё раз или /cancel.")
        return
    # Простая защита от спама: максимум 5 активных публикаций и пауза 30 секунд.
    active = await db_one("SELECT COUNT(*) AS n FROM community_events WHERE user_id=? AND status='published'", (message.from_user.id,))
    if int(active["n"]) >= EVENTS_PER_USER_LIMIT:
        await message.answer(f"У тебя уже {EVENTS_PER_USER_LIMIT} активных ивентов. Удали один из своих ивентов, чтобы опубликовать новый.")
        return
    recent = await db_one(
        "SELECT created_at FROM community_events WHERE user_id=? ORDER BY id DESC LIMIT 1",
        (message.from_user.id,)
    )
    if recent:
        try:
            last_at = datetime.fromisoformat(recent["created_at"])
            if last_at.tzinfo is None:
                last_at = last_at.astimezone()
            elapsed = (datetime.now().astimezone() - last_at).total_seconds()
            if elapsed < EVENT_COOLDOWN_SECONDS:
                wait_for = max(1, int(EVENT_COOLDOWN_SECONDS - elapsed))
                await message.answer(f"⏳ Подожди ещё {wait_for} сек. перед следующей публикацией.")
                return
        except (TypeError, ValueError):
            pass
    await save_user(message.from_user)
    async with open_db() as db:
        cur = await db.execute(
            "INSERT INTO community_events(user_id,username,first_name,body,status,created_at) VALUES(?,?,?,?, 'published', ?)",
            (message.from_user.id, message.from_user.username or "", message.from_user.first_name or "", body, now_iso())
        )
        event_id = cur.lastrowid
        await db.commit()
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="👁 Открыть публикацию", callback_data=f"events:view:{event_id}:0", style="primary")
    kb.button(text="📌 Мои ивенты", callback_data="events:mine:0", style="primary")
    kb.adjust(2)
    await message.answer(
        f"✅ <b>Ивент #{event_id} опубликован!</b>\n\n"
        "Он уже доступен всем пользователям в разделе «Ивенты». Ты можешь удалить его в любой момент из своих публикаций.",
        reply_markup=kb.as_markup()
    )


@dp.callback_query(F.data.startswith("events:list:"))
async def events_list_callback(call: CallbackQuery):
    offset = int(call.data.rsplit(":", 1)[1])
    await send_events_page(call, offset, mine_user_id=None, edit=True)


@dp.callback_query(F.data.startswith("events:mine:"))
async def events_mine_callback(call: CallbackQuery):
    offset = int(call.data.rsplit(":", 1)[1])
    await send_events_page(call, offset, mine_user_id=call.from_user.id, edit=True)


@dp.callback_query(F.data.startswith("events:view:"))
async def events_view_callback(call: CallbackQuery):
    try:
        _, _, event_raw, offset_raw = call.data.split(":", 3)
        event_id, offset = int(event_raw), int(offset_raw)
    except (ValueError, TypeError):
        await call.answer("Некорректная публикация.", show_alert=True)
        return
    row = await db_one("SELECT * FROM community_events WHERE id=? AND status='published'", (event_id,))
    if not row:
        await call.answer("Эта публикация уже удалена.", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    if int(row["user_id"]) == call.from_user.id or is_owner(call.from_user.id):
        kb.button(text="🗑 Удалить публикацию", callback_data=f"events:delete:{event_id}:{offset}", style="danger")
    kb.button(text="⬅️ К списку", callback_data=f"events:list:{offset}", style="primary")
    kb.adjust(2)
    author = event_author_label(row)
    await call.message.answer(
        f"🎉 <b>Ивент #{event_id}</b>\n"
        f"Автор: {author}\n"
        f"Опубликовано: {escape(format_event_date(row['created_at']))}\n\n"
        f"{escape(row['body'])}",
        reply_markup=kb.as_markup()
    )
    await call.answer()


@dp.callback_query(F.data.startswith("events:delete:"))
async def events_delete_callback(call: CallbackQuery):
    try:
        parts = call.data.split(":")
        event_id, offset = int(parts[2]), int(parts[3])
    except (ValueError, TypeError):
        await call.answer("Некорректная публикация.", show_alert=True)
        return
    row = await db_one("SELECT user_id FROM community_events WHERE id=? AND status='published'", (event_id,))
    if not row:
        await call.answer("Публикация уже удалена.", show_alert=True)
        return
    if int(row["user_id"]) != call.from_user.id and not is_owner(call.from_user.id):
        await call.answer("Удалить публикацию может только автор или владелец бота.", show_alert=True)
        return
    await db_exec(
        "UPDATE community_events SET status='deleted',deleted_at=?,deleted_by=? WHERE id=? AND status='published'",
        (now_iso(), call.from_user.id, event_id)
    )
    await call.message.edit_text(f"🗑 Ивент #{event_id} удалён.")
    await call.answer("Публикация удалена.")


@dp.callback_query(F.data.startswith("adminevents:list:"))
async def admin_events_list_callback(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    offset = max(0, int(call.data.rsplit(":", 1)[1]))
    total_row = await db_one("SELECT COUNT(*) AS n FROM community_events WHERE status='published'")
    total = int(total_row["n"])
    rows = await db_all(
        "SELECT id,user_id,username,first_name,body,created_at FROM community_events WHERE status='published' ORDER BY id DESC LIMIT 10 OFFSET ?",
        (offset,)
    )
    kb = InlineKeyboardBuilder()
    if not rows:
        body = "🎉 Активных публикаций пока нет."
    else:
        lines = [f"🎉 <b>Модерация ивентов</b> · активных: {total}\n"]
        for row in rows:
            lines.append(
                f"<b>#{row['id']}</b> · {event_author_label(row)} · ID <code>{row['user_id']}</code>\n"
                f"{event_preview(row['body'], 180)}"
            )
            kb.button(text=f"🗑 Удалить #{row['id']}", callback_data=f"adminevents:delete:{row['id']}:{offset}", style="danger")
        if offset > 0:
            kb.button(text="⬅️ Назад", callback_data=f"adminevents:list:{max(0, offset - 10)}", style="primary")
        if offset + 10 < total:
            kb.button(text="Вперёд ➡️", callback_data=f"adminevents:list:{offset + 10}", style="primary")
        kb.adjust(2)
        body = "\n\n────────────\n\n".join(lines)
    await call.message.answer(body, reply_markup=kb.as_markup() if rows else None)
    await call.answer()


@dp.callback_query(F.data.startswith("adminevents:delete:"))
async def admin_event_delete_callback(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    try:
        parts = call.data.split(":")
        event_id, offset = int(parts[2]), int(parts[3])
    except (ValueError, TypeError):
        await call.answer("Некорректная публикация.", show_alert=True)
        return
    await db_exec(
        "UPDATE community_events SET status='deleted',deleted_at=?,deleted_by=? WHERE id=? AND status='published'",
        (now_iso(), call.from_user.id, event_id)
    )
    await call.answer("Ивент удалён из общей ленты.")
    await admin_events_list_callback_refresh(call, offset)


async def admin_events_list_callback_refresh(call: CallbackQuery, offset: int = 0):
    total_row = await db_one("SELECT COUNT(*) AS n FROM community_events WHERE status='published'")
    total = int(total_row["n"])
    rows = await db_all(
        "SELECT id,user_id,username,first_name,body,created_at FROM community_events WHERE status='published' ORDER BY id DESC LIMIT 10 OFFSET ?",
        (max(0, offset),)
    )
    kb = InlineKeyboardBuilder()
    lines = [f"🎉 <b>Модерация ивентов</b> · активных: {total}\n"]
    for row in rows:
        lines.append(f"<b>#{row['id']}</b> · {event_author_label(row)} · ID <code>{row['user_id']}</code>\n{event_preview(row['body'], 180)}")
        kb.button(text=f"🗑 Удалить #{row['id']}", callback_data=f"adminevents:delete:{row['id']}:{offset}", style="danger")
    if offset > 0:
        kb.button(text="⬅️ Назад", callback_data=f"adminevents:list:{max(0, offset - 10)}", style="primary")
    if offset + 10 < total:
        kb.button(text="Вперёд ➡️", callback_data=f"adminevents:list:{offset + 10}", style="primary")
    kb.adjust(2)
    text = "\n\n────────────\n\n".join(lines) if rows else "🎉 Активных публикаций пока нет."
    try:
        await call.message.edit_text(text, reply_markup=kb.as_markup() if rows else None)
    except TelegramBadRequest:
        await call.message.answer(text, reply_markup=kb.as_markup() if rows else None)


@dp.message(Command("help"))
@dp.message(F.text == "❓ Помощь")
async def help_cmd(message: Message):
    await message.answer(
        "🎄 <b>Как играть</b>\n"
        "1. Организатор создаёт игру.\n"
        "2. Участники переходят по ссылке и нажимают «Участвовать».\n"
        "3. Организатор запускает жеребьёвку (минимум 2 участника).\n"
        "4. Каждый получает имя своего получателя в личные сообщения.\n\n"
        "В карточке игры можно заполнить расширенный вишлист (пожелания, цвета, ссылки и фото), "
        "пожаловаться, если подарок не пришёл, и подтвердить получение. После всех подтверждений "
        "игра завершится автоматически; участники смогут поставить оценку и оставить отзыв. "
        "Организатор увидит статистику и сможет повторить игру с новыми участниками.\n\n"
        "За приглашённых друзей можно получать баллы и обменивать их на VIP-профиль или премиум-оформление игры.\n\n"
        "Команды: /start, /help, /mygames, /wishlist, /events, /invite, /points, /support, /paysupport, /cancel"
    )


def flow_cancel_keyboard():
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отменить создание", callback_data="flowcancel", style="danger")
    return kb.as_markup()


@dp.callback_query(F.data == "flowcancel")
async def cancel_creation_flow(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer("Создание отменено.")
    try:
        await call.message.edit_text("❌ Создание игры отменено. Данные не сохранены.")
    except TelegramAPIError:
        await call.message.answer("❌ Создание отменено.", reply_markup=main_menu(call.from_user.id))


@dp.message(F.text == "🎁 Создать игру")
async def create_start(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(CreateGame.title)
    await message.answer("🎄 Как назовём игру?", reply_markup=flow_cancel_keyboard())


@dp.message(CreateGame.title, ~F.successful_payment, ~Command("cancel"))
async def create_title(message: Message, state: FSMContext):
    title = (message.text or "").strip()
    if len(title) < 2 or len(title) > 70:
        await message.answer("Название должно содержать от 2 до 70 символов. Попробуй ещё раз.")
        return
    await state.update_data(title=title)
    await state.set_state(CreateGame.budget)
    await message.answer("💰 Укажи бюджет подарка (например, 500–1000 ₽) или напиши «нет».", reply_markup=flow_cancel_keyboard())


@dp.message(CreateGame.budget, ~F.successful_payment, ~Command("cancel"))
async def create_budget(message: Message, state: FSMContext):
    budget = (message.text or "").strip()
    if not budget or len(budget) > 80:
        await message.answer("Укажи бюджет текстом или напиши «нет».")
        return
    await state.update_data(budget="Не указан" if budget.lower() == "нет" else budget)
    await state.set_state(CreateGame.event_date)
    await message.answer("📅 Укажи обязательную дату раскрытия игры. Формат: ДД ММ ГГ или ДД ММ ГГ ЧЧ:ММ (например, 25 12 26 18:00).", reply_markup=flow_cancel_keyboard())


@dp.message(CreateGame.event_date, ~F.successful_payment, ~Command("cancel"))
async def create_date(message: Message, state: FSMContext):
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("Дата раскрытия обязательна. Пример: 25 12 26 18:00 или 25 12 26.")
        return
    dt = parse_date(raw)
    if not dt:
        await message.answer("Не понял дату. Пример: 25 12 26 18:00 или 25 12 26.")
        return
    if dt < datetime.now().astimezone():
        await message.answer("Дата уже прошла. Укажи будущую дату раскрытия.")
        return
    event_at = dt.isoformat(timespec="minutes")
    await state.update_data(event_at=event_at)
    await state.set_state(CreateGame.description)
    await message.answer("✍️ Добавь описание и правила игры или напиши «нет».", reply_markup=flow_cancel_keyboard())


@dp.message(CreateGame.description, ~F.successful_payment, ~Command("cancel"))
async def create_description(message: Message, state: FSMContext):
    description = (message.text or "").strip()
    if description.lower() == "нет":
        description = ""
    if len(description) > 1000:
        await message.answer("Описание слишком длинное (максимум 1000 символов).")
        return
    data = await state.get_data()
    code = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(8))
    async with open_db() as db:
        cur = await db.execute(
            "INSERT INTO games(code,owner_id,title,budget,event_at,description,created_at) VALUES(?,?,?,?,?,?,?)",
            (code, message.from_user.id, data["title"], data["budget"], data["event_at"], description, now_iso())
        )
        game_id = cur.lastrowid
        await db.execute(
            "INSERT OR IGNORE INTO participants(game_id,user_id,wishlist,joined_at) VALUES(?,?,?,?)",
            (game_id, message.from_user.id, "", now_iso())
        )
        await db.commit()
    await state.clear()
    await reward_active_referral(message.from_user.id)
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=join_{code}"
    game = await db_one("SELECT * FROM games WHERE id=?", (game_id,))
    await message.answer(
        "✅ <b>Игра создана!</b>\n\n" + await game_card(game, message.from_user.id) +
        f"\n\n🔗 <b>Ссылка-приглашение:</b>\n<code>{link}</code>\n\n"
        "Ты уже добавлен(а) как участник. Отправь ссылку друзьям!",
        reply_markup=main_menu(message.from_user.id)
    )
    await message.answer(
        "⚙️ <b>Управление созданной игрой</b>",
        reply_markup=game_keyboard(game_id, code, "open", True, True)
    )


@dp.message(F.text == "🔗 Присоединиться")
async def join_prompt(message: Message):
    await message.answer("Открой ссылку-приглашение от организатора. Если у тебя есть код игры, отправь его командой:\n<code>/join КОД</code>")


@dp.message(Command("join"))
async def join_command(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await message.answer("Использование: /join КОД")
        return
    await join_game(message, parts[1].strip())


async def join_game(message: Message, code: str, user=None):
    # For callback buttons, message.from_user is the bot that posted the card;
    # the actual participant is CallbackQuery.from_user.
    user = user or message.from_user
    game = await get_game_by_code(code.upper())
    if not game:
        await message.answer("Такой игры не существует. Проверь ссылку или код.")
        return
    await save_user(user)
    if await is_user_banned(user.id):
        await message.answer("🚫 Твой доступ к боту ограничен владельцем.")
        return
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT status,title,premium_style FROM games WHERE id=?", (game["id"],))
        current = await cur.fetchone()
        if not current or current[0] not in ("open", "closed"):
            await db.rollback()
            if current and current[0] == "cancelled":
                await message.answer("Организатор отменил эту игру. Присоединиться уже нельзя.")
            else:
                await message.answer("Жеребьёвка уже проведена или игра завершена. Регистрация закрыта.")
            return
        cur = await db.execute(
            "SELECT 1 FROM participants WHERE game_id=? AND user_id=?",
            (game["id"], user.id)
        )
        existing = await cur.fetchone()
        if existing:
            await db.rollback()
            await message.answer("Ты уже участвуешь в этой игре! 🎁")
            return
        cur = await db.execute(
            "SELECT 1 FROM waitlist WHERE game_id=? AND user_id=?",
            (game["id"], user.id)
        )
        queued = await cur.fetchone()
        if queued:
            await db.rollback()
            await message.answer("Ты уже записан(а) в резерв этой игры. Организатор увидит твою заявку.")
            return
        if current[0] == "closed":
            await db.rollback()
            kb = InlineKeyboardBuilder()
            kb.button(text="📥 Записаться в резерв", callback_data=f"reservejoin:{game['code']}", style="primary")
            await message.answer(
                f"🔒 Регистрация в игре <b>{escape(current[1])}</b> уже закрыта.\n\n"
                "Можешь записаться в резерв. Если кто-то выйдет до жеребьёвки, свободное место предложат следующему человеку в очереди.",
                reply_markup=kb.as_markup()
            )
            return
        try:
            await db.execute(
                "INSERT INTO participants(game_id,user_id,wishlist,joined_at) VALUES(?,?,?,?)",
                (game["id"], user.id, "", now_iso())
            )
        except aiosqlite.IntegrityError as exc:
            await db.rollback()
            log.exception("Join failed for user=%s game=%s (database constraint): %s", user.id, game["id"], exc)
            await message.answer(
                "Не удалось записать тебя в эту игру из-за старого ограничения базы. "
                "Сделай резервную копию базы, перезапусти обновлённый бот и попробуй ещё раз. "
                "Если ошибка останется, отправь владельцу время попытки и код игры."
            )
            return
        await db.commit()
    await reward_active_referral(user.id)
    premium_notice = "🌟 Это игра с премиум-оформлением.\n" if current[2] else ""
    await message.answer(
        premium_notice + f"🎉 Ты присоединился(ась) к игре <b>{escape(current[1])}</b>!\n\n"
        "Добавь пожелания командой /wishlist или кнопкой «Мой вишлист». После жеребьёвки бот пришлёт тебе получателя."
    )


@dp.callback_query(F.data.startswith("reservejoin:"))
async def reserve_join_callback(call: CallbackQuery):
    code = call.data.split(":", 1)[1].upper()
    game = await get_game_by_code(code)
    if not game:
        await call.answer("Игра не найдена.", show_alert=True)
        return
    await save_user(call.from_user)
    if await is_user_banned(call.from_user.id):
        await call.answer("Доступ ограничен.", show_alert=True)
        return
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT status,title,owner_id FROM games WHERE id=?", (game["id"],))
        current = await cur.fetchone()
        if not current or current[0] not in ("open", "closed"):
            await db.rollback()
            await call.answer("В эту игру уже нельзя записаться.", show_alert=True)
            return
        cur = await db.execute("SELECT 1 FROM participants WHERE game_id=? AND user_id=?", (game["id"], call.from_user.id))
        if await cur.fetchone():
            await db.rollback()
            await call.answer("Ты уже участник игры.", show_alert=True)
            return
        cur = await db.execute("SELECT joined_at FROM waitlist WHERE game_id=? AND user_id=?", (game["id"], call.from_user.id))
        existing = await cur.fetchone()
        if existing:
            cur = await db.execute(
                "SELECT COUNT(*) FROM waitlist WHERE game_id=? AND (joined_at<? OR (joined_at=? AND user_id<=?))",
                (game["id"], existing[0], existing[0], call.from_user.id)
            )
            position = (await cur.fetchone())[0]
            await db.rollback()
            await call.answer(f"Ты уже в резерве. Место в очереди: {position}.", show_alert=True)
            return
        if current[0] == "open":
            await db.execute(
                "INSERT INTO participants(game_id,user_id,wishlist,joined_at) VALUES(?,?,?,?)",
                (game["id"], call.from_user.id, "", now_iso())
            )
            result = "participant"
        else:
            await db.execute(
                "INSERT INTO waitlist(game_id,user_id,joined_at) VALUES(?,?,?)",
                (game["id"], call.from_user.id, now_iso())
            )
            result = "waitlist"
        await db.commit()
    await reward_active_referral(call.from_user.id)
    if result == "participant":
        await call.message.answer(f"🎉 Регистрация снова открыта — ты присоединился(ась) к игре «{escape(current[1])}»!")
        await call.answer("Ты участник игры.")
    else:
        position = await db_one("SELECT COUNT(*) AS n FROM waitlist WHERE game_id=?", (game["id"],))
        await call.message.answer(
            f"📥 Ты добавлен(а) в резерв игры «{escape(current[1])}».\n"
            f"Текущая очередь: <b>{position['n']}</b>. Если освободится место, бот автоматически добавит тебя в игру."
        )
        await call.answer("Ты в резерве!")
        try:
            await bot.send_message(current[2], f"📥 В резерв игры «{escape(current[1])}» добавился новый желающий: {escape(call.from_user.full_name)} (ID {call.from_user.id}).")
        except TelegramAPIError:
            pass


async def send_my_games_page(target, user_id: int, offset: int = 0, edit: bool = False):
    total_row = await db_one(
        "SELECT COUNT(*) AS n FROM games g WHERE g.owner_id=? OR EXISTS "
        "(SELECT 1 FROM participants p WHERE p.game_id=g.id AND p.user_id=?)",
        (user_id, user_id)
    )
    total = int(total_row["n"])
    page_size = 8
    offset = max(0, min(int(offset), max(0, total - 1)))
    rows = await db_all(
        """SELECT g.id,g.code,g.title,g.status,g.event_at,g.owner_id,
        CASE WHEN EXISTS(SELECT 1 FROM participants p WHERE p.game_id=g.id AND p.user_id=?) THEN 1 ELSE 0 END AS is_participant
        FROM games g
        WHERE g.owner_id=? OR EXISTS(SELECT 1 FROM participants p WHERE p.game_id=g.id AND p.user_id=?)
        ORDER BY g.id DESC LIMIT ? OFFSET ?""",
        (user_id, user_id, user_id, page_size, offset)
    )
    if not rows:
        text = "Пока нет игр. Создай свою или присоединись по приглашению."
        markup = None
    else:
        page = offset // page_size + 1
        pages = (total + page_size - 1) // page_size
        lines = [f"🎄 <b>Мои игры</b> · всего: {total} · страница {page}/{pages}", "", "Выбери игру, чтобы открыть карточку:"]
        kb = InlineKeyboardBuilder()
        for row in rows:
            title = str(row["title"] or "Игра")
            label = title if len(title) <= 42 else title[:39] + "..."
            role = "👑" if int(row["owner_id"]) == user_id else "🎁"
            kb.button(text=f"{role} #{row['id']} · {label}", callback_data=f"mygameopen:{row['id']}", style="primary")
        if offset > 0:
            kb.button(text="⬅️ Назад", callback_data=f"mygamespage:{max(0, offset-page_size)}", style="primary")
        if offset + page_size < total:
            kb.button(text="Вперёд ➡️", callback_data=f"mygamespage:{offset+page_size}", style="primary")
        kb.adjust(1)
        if offset > 0 or offset + page_size < total:
            # Keep pagination controls as the final row.
            pass
        text = "\n".join(lines)
        markup = kb.as_markup()

    if edit:
        try:
            await target.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest:
            await target.message.answer(text, reply_markup=markup)
        await target.answer()
    else:
        await target.answer(text, reply_markup=markup)


@dp.message(F.text == "🎄 Мои игры")
@dp.message(Command("mygames"))
async def my_games(message: Message):
    await send_my_games_page(message, message.from_user.id)


@dp.callback_query(F.data.startswith("mygamespage:"))
async def my_games_page_callback(call: CallbackQuery):
    offset = int(call.data.split(":", 1)[1])
    await send_my_games_page(call, call.from_user.id, offset, edit=True)


@dp.callback_query(F.data.startswith("mygameopen:"))
async def my_game_open_callback(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one(
        "SELECT g.*, CASE WHEN EXISTS(SELECT 1 FROM participants p WHERE p.game_id=g.id AND p.user_id=?) "
        "THEN 1 ELSE 0 END AS is_participant FROM games g WHERE g.id=? AND "
        "(g.owner_id=? OR EXISTS(SELECT 1 FROM participants p WHERE p.game_id=g.id AND p.user_id=?))",
        (call.from_user.id, game_id, call.from_user.id, call.from_user.id)
    )
    if not game:
        await call.answer("Эта игра не найдена в твоём списке.", show_alert=True)
        return
    await call.message.answer(
        await game_card(game, call.from_user.id),
        reply_markup=game_keyboard(
            game["id"], game["code"], game["status"],
            game["owner_id"] == call.from_user.id or is_owner(call.from_user.id), bool(game["is_participant"])
        )
    )
    await call.answer()


@dp.callback_query(F.data.startswith("join:"))
async def join_callback(call: CallbackQuery):
    await call.answer()
    await join_game(call.message, call.data.split(":", 1)[1], user=call.from_user)


@dp.callback_query(F.data.startswith("leave:"))
async def leave_game_start(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT * FROM games WHERE id=?", (game_id,))
    if not game:
        await call.answer("Игра не найдена.", show_alert=True)
        return
    if not await db_one("SELECT 1 FROM participants WHERE game_id=? AND user_id=?", (game_id, call.from_user.id)):
        await call.answer("Ты уже не участвуешь в этой игре.", show_alert=True)
        return
    if game["status"] in ("drawn", "finished"):
        await call.answer("После жеребьёвки выйти нельзя: это нарушит распределение подарков.", show_alert=True)
        return
    if game["status"] == "cancelled":
        await call.answer("Эта игра уже отменена.", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="Да, выйти", callback_data=f"leaveconfirm:{game_id}", style="primary")
    kb.button(text="Нет, остаться", callback_data=f"leavecancel:{game_id}", style="primary")
    kb.adjust(2)
    await call.message.answer(
        f"🚪 <b>Выйти из игры «{escape(game['title'])}»?</b>\n\n"
        "Ты будешь удалён(а) из списка участников. Если ты организатор, права управления игрой сохранятся. "
        "До жеребьёвки ты сможешь присоединиться снова, если регистрация открыта.",
        reply_markup=kb.as_markup()
    )
    await call.answer()


@dp.callback_query(F.data.startswith("leaveconfirm:"))
async def leave_game_confirm(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    promoted_id = None
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT owner_id,status,title FROM games WHERE id=?", (game_id,))
        game = await cur.fetchone()
        cur = await db.execute("SELECT 1 FROM participants WHERE game_id=? AND user_id=?", (game_id, call.from_user.id))
        participant = await cur.fetchone()
        if not game or not participant:
            await db.rollback()
            await call.answer("Участие уже отсутствует.", show_alert=True)
            await call.message.edit_text("Ты уже не участвуешь в этой игре.")
            return
        owner_id, status, title = game
        if status not in ("open", "closed"):
            await db.rollback()
            await call.answer("В этой игре выход уже недоступен.", show_alert=True)
            await call.message.edit_text("В этой игре уже нельзя изменить состав участников.")
            return
        await db.execute("DELETE FROM participants WHERE game_id=? AND user_id=?", (game_id, call.from_user.id))
        promoted_id = await promote_next_waitlisted(db, game_id)
        await db.commit()
    await call.message.edit_text(f"✅ Ты вышел(а) из игры «{escape(title)}».")
    await call.answer("Выход выполнен.")
    if promoted_id:
        try:
            await bot.send_message(promoted_id, f"🎉 В игре «{escape(title)}» освободилось место. Ты автоматически добавлен(а) в основной список участников!")
        except TelegramAPIError:
            pass
    if owner_id != call.from_user.id:
        try:
            notice = f"ℹ️ Участник {escape(call.from_user.full_name)} вышел из игры «{escape(title)}»."
            if promoted_id:
                notice += f"\nРезерв автоматически пополнен участником ID {promoted_id}."
            await bot.send_message(owner_id, notice)
        except TelegramAPIError:
            pass


@dp.callback_query(F.data.startswith("leavecancel:"))
async def leave_game_cancel(call: CallbackQuery):
    await call.message.edit_text("✅ Ты остаёшься участником игры.")
    await call.answer()


@dp.callback_query(F.data.startswith("cancelgame:"))
async def cancel_game_start(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT * FROM games WHERE id=?", (game_id,))
    if not game:
        await call.answer("Игра не найдена.", show_alert=True)
        return
    if game["owner_id"] != call.from_user.id and not is_owner(call.from_user.id):
        await call.answer("Отменить игру может только организатор.", show_alert=True)
        return
    if game["status"] not in ("open", "closed"):
        await call.answer("Отменить можно только игру до жеребьёвки.", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="Да, отменить игру", callback_data=f"cancelgameconfirm:{game_id}", style="primary")
    kb.button(text="Нет, оставить", callback_data=f"cancelgameback:{game_id}", style="primary")
    kb.adjust(2)
    await call.message.answer(
        f"🛑 <b>Отменить игру «{escape(game['title'])}»?</b>\n\n"
        "Игра перестанет принимать участников, жеребьёвка будет недоступна.\n"
        "Запись об игре останется в истории, данные участников не будут удалены.",
        reply_markup=kb.as_markup()
    )
    await call.answer()


@dp.callback_query(F.data.startswith("cancelgameconfirm:"))
async def cancel_game_confirm(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT owner_id,title,status FROM games WHERE id=?", (game_id,))
        game = await cur.fetchone()
        if not game:
            await db.rollback()
            await call.answer("Игра не найдена.", show_alert=True)
            return
        owner_id, title, status = game
        if owner_id != call.from_user.id and not is_owner(call.from_user.id):
            await db.rollback()
            await call.answer("Недостаточно прав.", show_alert=True)
            return
        if status not in ("open", "closed"):
            await db.rollback()
            await call.answer("Игра уже началась или была отменена.", show_alert=True)
            return
        cur = await db.execute("SELECT user_id FROM participants WHERE game_id=?", (game_id,))
        participant_ids = [row[0] for row in await cur.fetchall()]
        cur = await db.execute("SELECT user_id FROM waitlist WHERE game_id=?", (game_id,))
        reserve_ids = [row[0] for row in await cur.fetchall()]
        await db.execute("DELETE FROM waitlist WHERE game_id=?", (game_id,))
        cur = await db.execute(
            "UPDATE games SET status='cancelled' WHERE id=? AND status IN ('open','closed')",
            (game_id,)
        )
        if cur.rowcount != 1:
            await db.rollback()
            await call.answer("Не удалось отменить игру: её статус уже изменился.", show_alert=True)
            return
        await db.commit()

    await call.message.edit_text(f"✅ Игра «{escape(title)}» отменена. Её запись и история сохранены.")
    await call.answer("Игра отменена.")
    notice = (
        f"🛑 <b>Игра отменена организатором</b>\n\n"
        f"Игра: <b>{escape(title)}</b>\n"
        "Жеребьёвка не проводилась. Новых действий от участников не требуется."
    )
    for participant_id in participant_ids + reserve_ids:
        if participant_id == call.from_user.id:
            continue
        try:
            await bot.send_message(participant_id, notice)
        except TelegramAPIError as exc:
            log.info("Could not notify participant %s about cancelled game %s: %s", participant_id, game_id, exc)


@dp.callback_query(F.data.startswith("cancelgameback:"))
async def cancel_game_back(call: CallbackQuery):
    await call.message.edit_text("✅ Отмена игры не выполнена. Игра остаётся активной.")
    await call.answer()


@dp.callback_query(F.data.startswith("info:"))
async def info_callback(call: CallbackQuery):
    game_id = int(call.data.split(":")[1])
    game = await db_one("SELECT * FROM games WHERE id=?", (game_id,))
    if not game:
        await call.answer("Игра не найдена", show_alert=True)
        return
    await call.message.answer(await game_card(game, call.from_user.id))
    await call.answer()


@dp.callback_query(F.data.startswith("members:"))
async def members_callback(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT * FROM games WHERE id=?", (game_id,))
    if not game:
        await call.answer("Игра не найдена.", show_alert=True)
        return
    if call.from_user.id != game["owner_id"] and not is_owner(call.from_user.id):
        await call.answer("Список участников доступен организатору.", show_alert=True)
        return
    rows = await db_all(
        """SELECT p.user_id,u.username,u.first_name,u.vip_until,p.joined_at FROM participants p
        LEFT JOIN users u ON u.user_id=p.user_id WHERE p.game_id=? ORDER BY p.joined_at""",
        (game_id,)
    )
    wait_count = await db_one("SELECT COUNT(*) AS n FROM waitlist WHERE game_id=?", (game_id,))
    editable = game["status"] in ("open", "closed")
    if not rows:
        await call.message.answer("В основном списке пока нет участников.")
    for offset in range(0, len(rows), 10):
        chunk = rows[offset:offset + 10]
        lines = [f"👥 <b>Участники игры «{escape(game['title'])}» ({len(rows)})</b>"]
        kb = InlineKeyboardBuilder()
        for i, row in enumerate(chunk, offset + 1):
            name = f"@{row['username']}" if row["username"] else (row["first_name"] or f"ID {row['user_id']}")
            vip_badge = " 💎" if active_until(row["vip_until"]) else ""
            lines.append(f"{i}. {escape(name)}{vip_badge} · <code>{row['user_id']}</code>")
            if editable:
                kb.button(
                    text=f"🗑 Удалить {name[:18]}",
                    callback_data=f"memberremove:{game_id}:{row['user_id']}",
                    style="primary"
                )
        if editable:
            kb.adjust(2)
        await call.message.answer("\n".join(lines), reply_markup=kb.as_markup() if editable else None)
    kb = InlineKeyboardBuilder()
    if editable:
        kb.button(text=f"📥 Список резерва ({wait_count['n']})", callback_data=f"waitlist:{game_id}", style="primary")
        kb.adjust(2)
    await call.message.answer(
        f"📥 В резерве: <b>{wait_count['n']}</b>\n" + ("Удаление участника автоматически добавит следующего из резерва." if editable else "Состав участников заблокирован после жеребьёвки."),
        reply_markup=kb.as_markup() if editable else None
    )
    await call.answer()


@dp.callback_query(F.data.startswith("memberremove:"))
async def member_remove_start(call: CallbackQuery):
    _, game_raw, user_raw = call.data.split(":", 2)
    game_id, target_id = int(game_raw), int(user_raw)
    game = await db_one("SELECT owner_id,title,status FROM games WHERE id=?", (game_id,))
    if not game or (call.from_user.id != game["owner_id"] and not is_owner(call.from_user.id)):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    if game["status"] not in ("open", "closed"):
        await call.answer("Удалять участников можно только до жеребьёвки.", show_alert=True)
        return
    member = await db_one(
        "SELECT u.username,u.first_name FROM participants p LEFT JOIN users u ON u.user_id=p.user_id WHERE p.game_id=? AND p.user_id=?",
        (game_id, target_id)
    )
    if not member:
        await call.answer("Участник уже отсутствует.", show_alert=True)
        return
    display = f"@{member['username']}" if member['username'] else (member['first_name'] or str(target_id))
    kb = InlineKeyboardBuilder()
    kb.button(text="Да, удалить и заменить", callback_data=f"memberremoveconfirm:{game_id}:{target_id}", style="primary")
    kb.button(text="Не удалять", callback_data=f"memberremovecancel:{game_id}", style="primary")
    kb.adjust(2)
    await call.message.answer(
        f"🗑 Удалить <b>{escape(display)}</b> из игры «{escape(game['title'])}»?\n\n"
        "Если в резерве есть желающие, следующий автоматически займёт освободившееся место.",
        reply_markup=kb.as_markup()
    )
    await call.answer()


@dp.callback_query(F.data.startswith("memberremoveconfirm:"))
async def member_remove_confirm(call: CallbackQuery):
    _, game_raw, user_raw = call.data.split(":", 2)
    game_id, target_id = int(game_raw), int(user_raw)
    promoted_id = None
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT owner_id,title,status FROM games WHERE id=?", (game_id,))
        game = await cur.fetchone()
        if not game or (call.from_user.id != game[0] and not is_owner(call.from_user.id)):
            await db.rollback()
            await call.answer("Недостаточно прав.", show_alert=True)
            return
        if game[2] not in ("open", "closed"):
            await db.rollback()
            await call.answer("Жеребьёвка уже проведена.", show_alert=True)
            return
        cur = await db.execute("DELETE FROM participants WHERE game_id=? AND user_id=?", (game_id, target_id))
        if cur.rowcount != 1:
            await db.rollback()
            await call.answer("Участник уже отсутствует.", show_alert=True)
            return
        promoted_id = await promote_next_waitlisted(db, game_id)
        await db.commit()
    await call.message.edit_text("✅ Участник удалён из игры." + (" Следующий из резерва добавлен автоматически." if promoted_id else " В резерве пока нет желающих."))
    await call.answer("Состав игры обновлён.")
    try:
        await bot.send_message(target_id, f"ℹ️ Организатор удалил тебя из игры «{escape(game[1])}» до проведения жеребьёвки.")
    except TelegramAPIError:
        pass
    if promoted_id:
        try:
            await bot.send_message(promoted_id, f"🎉 В игре «{escape(game[1])}» освободилось место. Ты автоматически добавлен(а) в основной список участников!")
        except TelegramAPIError:
            pass


@dp.callback_query(F.data.startswith("memberremovecancel:"))
async def member_remove_cancel(call: CallbackQuery):
    await call.message.edit_text("✅ Участник остаётся в игре.")
    await call.answer()


@dp.callback_query(F.data.startswith("waitlist:"))
async def waitlist_callback(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT owner_id,title,status FROM games WHERE id=?", (game_id,))
    if not game or (call.from_user.id != game["owner_id"] and not is_owner(call.from_user.id)):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    rows = await db_all(
        """SELECT w.user_id,w.joined_at,u.username,u.first_name,u.vip_until FROM waitlist w
        LEFT JOIN users u ON u.user_id=w.user_id WHERE w.game_id=? ORDER BY w.joined_at,w.user_id""",
        (game_id,)
    )
    if not rows:
        await call.message.answer("📥 Список резерва пуст.")
        await call.answer()
        return
    editable = game["status"] in ("open", "closed")
    for offset in range(0, len(rows), 10):
        chunk = rows[offset:offset + 10]
        lines = [f"📥 <b>Резерв игры «{escape(game['title'])}» ({len(rows)})</b>"]
        kb = InlineKeyboardBuilder()
        for i, row in enumerate(chunk, offset + 1):
            name = f"@{row['username']}" if row["username"] else (row["first_name"] or f"ID {row['user_id']}")
            vip_badge = " 💎" if active_until(row["vip_until"]) else ""
            lines.append(f"{i}. {escape(name)}{vip_badge} · <code>{row['user_id']}</code>")
            if editable:
                kb.button(text=f"➕ Добавить {name[:16]}", callback_data=f"waitpromote:{game_id}:{row['user_id']}", style="primary")
                kb.button(text=f"🗑 Убрать {name[:16]}", callback_data=f"waitremove:{game_id}:{row['user_id']}", style="primary")
        if editable:
            kb.adjust(2)
        await call.message.answer("\n".join(lines), reply_markup=kb.as_markup() if editable else None)
    await call.answer()


@dp.callback_query(F.data.startswith("waitpromote:"))
async def waitlist_promote_callback(call: CallbackQuery):
    _, game_raw, user_raw = call.data.split(":", 2)
    game_id, target_id = int(game_raw), int(user_raw)
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT owner_id,title,status FROM games WHERE id=?", (game_id,))
        game = await cur.fetchone()
        if not game or (call.from_user.id != game[0] and not is_owner(call.from_user.id)):
            await db.rollback()
            await call.answer("Недостаточно прав.", show_alert=True)
            return
        if game[2] not in ("open", "closed"):
            await db.rollback()
            await call.answer("Жеребьёвка уже проведена.", show_alert=True)
            return
        cur = await db.execute("SELECT 1 FROM waitlist WHERE game_id=? AND user_id=?", (game_id, target_id))
        if not await cur.fetchone():
            await db.rollback()
            await call.answer("Человек уже удалён из резерва.", show_alert=True)
            return
        cur = await db.execute("SELECT 1 FROM user_bans WHERE user_id=?", (target_id,))
        if await cur.fetchone():
            await db.execute("DELETE FROM waitlist WHERE game_id=? AND user_id=?", (game_id, target_id))
            await db.commit()
            await call.answer("Этот человек заблокирован и не может быть добавлен в игру.", show_alert=True)
            return
        await db.execute("DELETE FROM waitlist WHERE game_id=? AND user_id=?", (game_id, target_id))
        await db.execute("INSERT OR IGNORE INTO participants(game_id,user_id,wishlist,joined_at) VALUES(?,?,?,?)", (game_id, target_id, "", now_iso()))
        await db.commit()
    try:
        await bot.send_message(target_id, f"🎉 Организатор добавил тебя в основной список участников игры «{escape(game[1])}»!")
    except TelegramAPIError:
        pass
    await call.answer("Участник добавлен в игру.", show_alert=True)
    await call.message.answer(f"✅ Участник ID {target_id} добавлен из резерва в игру «{escape(game[1])}».")


@dp.callback_query(F.data.startswith("waitremove:"))
async def waitlist_remove_callback(call: CallbackQuery):
    _, game_raw, user_raw = call.data.split(":", 2)
    game_id, target_id = int(game_raw), int(user_raw)
    game = await db_one("SELECT owner_id,title,status FROM games WHERE id=?", (game_id,))
    if not game or (call.from_user.id != game["owner_id"] and not is_owner(call.from_user.id)):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    if game["status"] not in ("open", "closed"):
        await call.answer("Изменять резерв можно только до жеребьёвки.", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="Да, убрать", callback_data=f"waitremoveconfirm:{game_id}:{target_id}", style="primary")
    kb.button(text="Оставить", callback_data=f"waitremovecancel:{game_id}", style="primary")
    kb.adjust(2)
    await call.message.answer(f"Убрать ID <code>{target_id}</code> из резерва игры «{escape(game['title'])}»?", reply_markup=kb.as_markup())
    await call.answer()


@dp.callback_query(F.data.startswith("waitremoveconfirm:"))
async def waitlist_remove_confirm(call: CallbackQuery):
    _, game_raw, user_raw = call.data.split(":", 2)
    game_id, target_id = int(game_raw), int(user_raw)
    game = await db_one("SELECT owner_id,status,title FROM games WHERE id=?", (game_id,))
    if not game or (call.from_user.id != game["owner_id"] and not is_owner(call.from_user.id)) or game["status"] not in ("open", "closed"):
        await call.answer("Недостаточно прав или игра уже началась.", show_alert=True)
        return
    await db_exec("DELETE FROM waitlist WHERE game_id=? AND user_id=?", (game_id, target_id))
    await call.message.edit_text("✅ Заявка удалена из резерва.")
    await call.answer("Готово.")
    try:
        await bot.send_message(target_id, f"ℹ️ Организатор удалил твою заявку из резерва игры «{escape(game['title'])}».")
    except TelegramAPIError:
        pass


@dp.callback_query(F.data.startswith("waitremovecancel:"))
async def waitlist_remove_cancel(call: CallbackQuery):
    await call.message.edit_text("✅ Заявка остаётся в резерве.")
    await call.answer()


@dp.callback_query(F.data.startswith("close:"))
async def close_callback(call: CallbackQuery):
    game_id = int(call.data.split(":")[1])
    game = await db_one("SELECT * FROM games WHERE id=?", (game_id,))
    if not game or (game["owner_id"] != call.from_user.id and not is_owner(call.from_user.id)):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    if game["status"] != "open":
        await call.answer("Регистрация уже закрыта.", show_alert=True)
        return
    await db_exec("UPDATE games SET status='closed' WHERE id=?", (game_id,))
    await call.answer("Регистрация закрыта.")
    await call.message.answer("🔒 Регистрация в игре закрыта. Теперь можно провести жеребьёвку.")




async def ensure_game_tasks(game_id: int):
    """Create missing personal tasks (also supports games drawn before this update)."""
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            """SELECT p.user_id FROM participants p
            LEFT JOIN game_tasks t ON t.game_id=p.game_id AND t.user_id=p.user_id
            WHERE p.game_id=? AND t.user_id IS NULL ORDER BY p.joined_at""",
            (game_id,)
        )
        missing = [row[0] for row in await cur.fetchall()]
        for user_id in missing:
            await db.execute(
                "INSERT OR IGNORE INTO game_tasks(game_id,user_id,task_text,reward_points,status,assigned_at) VALUES(?,?,?,?, 'assigned',?)",
                (game_id, user_id, random.choice(GAME_TASKS), random.choice(TASK_POINT_VALUES), now_iso())
            )
        await db.commit()


async def game_reveal_datetime(game_id: int):
    row = await db_one("SELECT event_at FROM games WHERE id=?", (game_id,))
    if not row or not row["event_at"]:
        return None
    try:
        value = datetime.fromisoformat(row["event_at"])
        return value.astimezone() if value.tzinfo else value.astimezone()
    except (TypeError, ValueError):
        return None


class _DrawAbort(Exception):
    """Expected draw refusal; carries a safe message for the organizer."""


def make_derangement(user_ids):
    """Create a random one-to-one assignment for an even-sized group.

    Every participant gives to exactly one different participant and receives
    from exactly one participant. The product rule intentionally requires an
    even number of players before a draw can be committed.
    """
    ids = list(user_ids)
    if len(ids) < 2:
        raise ValueError("Для жеребьёвки нужно минимум два участника")
    if len(ids) % 2:
        raise ValueError("Для жеребьёвки нужно чётное количество участников")
    if len(set(ids)) != len(ids):
        raise ValueError("В списке участников обнаружены повторяющиеся ID")
    # Rejection sampling keeps every valid derangement possible; a 1000-try
    # fallback is practically unreachable but still guarantees a valid result.
    for _ in range(1000):
        shuffled = ids[:]
        random.shuffle(shuffled)
        if all(giver != receiver for giver, receiver in zip(ids, shuffled)):
            return shuffled
    offset = random.randrange(1, len(ids))
    fallback = ids[offset:] + ids[:offset]
    if any(giver == receiver for giver, receiver in zip(ids, fallback)):
        raise RuntimeError("Не удалось построить корректную жеребьёвку")
    return fallback


async def _draw_report_message(call, text):
    """Send a visible result after the callback spinner has been acknowledged."""
    try:
        if call.message:
            await call.message.answer(text)
        else:
            await bot.send_message(call.from_user.id, text)
    except TelegramAPIError:
        log.exception("Could not send draw report to owner=%s", call.from_user.id)


@dp.callback_query(F.data.startswith("draw:"))
async def draw_callback(call: CallbackQuery):
    # Acknowledge immediately. The old implementation answered only after sending
    # every participant's DM; with many participants Telegram could expire the
    # callback query even though the draw had already committed.
    try:
        await call.answer("Проверяю игру и запускаю жеребьёвку…")
    except TelegramAPIError:
        log.info("Draw callback was already expired for owner=%s", call.from_user.id)

    try:
        raw_game_id = call.data.split(":", 1)[1]
        if not raw_game_id.isdigit():
            raise _DrawAbort("Не удалось определить игру. Открой карточку игры и попробуй снова.")
        game_id = int(raw_game_id)
    except (AttributeError, IndexError, ValueError):
        await _draw_report_message(call, "Некорректная кнопка жеребьёвки. Открой актуальную карточку игры.")
        return
    except _DrawAbort as exc:
        await _draw_report_message(call, str(exc))
        return

    try:
        async with open_db() as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute("SELECT * FROM games WHERE id=?", (game_id,))
            game = await cur.fetchone()
            if not game:
                raise _DrawAbort("Игра не найдена. Возможно, она была удалена.")
            if game["owner_id"] != call.from_user.id and not is_owner(call.from_user.id):
                raise _DrawAbort("Недостаточно прав для проведения жеребьёвки этой игры.")
            if game["status"] not in ("open", "closed"):
                raise _DrawAbort(
                    f"Жеребьёвка не запускалась: текущий статус игры — «{status_label(game['status'])}»."
                )

            # Never erase previous assignments to hide an inconsistent game state.
            # Preserve them and require an integrity check if status says not drawn.
            cur = await db.execute("SELECT COUNT(*) FROM assignments WHERE game_id=?", (game_id,))
            existing_assignments = int((await cur.fetchone())[0])
            if existing_assignments:
                log.error(
                    "Draw blocked: stale assignments exist for game_id=%s count=%s",
                    game_id, existing_assignments
                )
                raise _DrawAbort(
                    "⚠️ В базе уже есть назначения для игры, которая отмечена как незапущенная. "
                    "Я не стал их удалять или перезаписывать. Нужна проверка целостности игры владельцем."
                )

            cur = await db.execute(
                "SELECT user_id FROM participants WHERE game_id=? ORDER BY joined_at,user_id",
                (game_id,)
            )
            participants = await cur.fetchall()
            ids = [int(row["user_id"]) for row in participants]
            participant_count = len(ids)
            if participant_count < 2:
                raise _DrawAbort(
                    f"Для жеребьёвки нужно минимум 2 участника. Сейчас в игре: {participant_count}. "
                    "Пригласи ещё людей по ссылке-приглашению."
                )
            if participant_count % 2 != 0:
                raise _DrawAbort(
                    "🎄 Жеребьёвка запускается только при чётном количестве участников.\n"
                    f"Сейчас участников: {participant_count}.\n"
                    "Пригласи ещё одного человека — после регистрации участника можно будет "
                    "провести жеребьёвку. Пока игра не изменена, назначения не создавались."
                )
            if len(set(ids)) != participant_count:
                raise _DrawAbort(
                    "⚠️ В списке участников обнаружены повторяющиеся ID. Жеребьёвка остановлена, "
                    "данные не изменены. Нужна проверка базы."
                )

            shuffled = make_derangement(ids)
            # Validate the complete matching before writing anything. This ensures
            # that each listed player gives exactly once, receives exactly once,
            # nobody is assigned to themselves, and nobody is silently omitted.
            if (
                len(shuffled) != participant_count
                or len(set(shuffled)) != participant_count
                or set(shuffled) != set(ids)
                or any(giver == receiver for giver, receiver in zip(ids, shuffled))
            ):
                raise _DrawAbort(
                    "❌ Не удалось подтвердить корректность распределения. "
                    "Жеребьёвка отменена, назначения не записаны. Попробуй ещё раз или обратись к владельцу."
                )

            assignments = [(game_id, giver, receiver) for giver, receiver in zip(ids, shuffled)]
            await db.executemany(
                "INSERT INTO assignments(game_id,giver_id,receiver_id) VALUES(?,?,?)",
                assignments
            )
            # Verify persisted rows inside the same transaction before changing
            # game status. A failed invariant raises and rolls back the full draw.
            cur = await db.execute(
                "SELECT COUNT(*) AS total, COUNT(DISTINCT giver_id) AS givers, "
                "COUNT(DISTINCT receiver_id) AS receivers, "
                "SUM(CASE WHEN giver_id=receiver_id THEN 1 ELSE 0 END) AS self_assignments "
                "FROM assignments WHERE game_id=?",
                (game_id,)
            )
            persisted = await cur.fetchone()
            if (
                int(persisted["total"] or 0) != participant_count
                or int(persisted["givers"] or 0) != participant_count
                or int(persisted["receivers"] or 0) != participant_count
                or int(persisted["self_assignments"] or 0) != 0
            ):
                raise _DrawAbort(
                    "❌ Проверка сохранённых назначений не пройдена. "
                    "Жеребьёвка отменена без изменения статуса игры. Обратись к владельцу."
                )

            # Player tasks are created in the same transaction as the assignment set.
            await db.execute("DELETE FROM game_tasks WHERE game_id=?", (game_id,))
            await db.execute("UPDATE participants SET task_points=0 WHERE game_id=?", (game_id,))
            task_pool = GAME_TASKS[:]
            random.shuffle(task_pool)
            for index, user_id in enumerate(ids):
                task_text = task_pool[index % len(task_pool)]
                reward_points = random.choice(TASK_POINT_VALUES)
                await db.execute(
                    "INSERT INTO game_tasks(game_id,user_id,task_text,reward_points,status,assigned_at) "
                    "VALUES(?,?,?,?,'assigned',?)",
                    (game_id, user_id, task_text, reward_points, now_iso())
                )

            cur = await db.execute(
                "UPDATE games SET status='drawn',drawn_at=? WHERE id=? AND status IN ('open','closed')",
                (now_iso(), game_id)
            )
            if cur.rowcount != 1:
                raise _DrawAbort(
                    "Состояние игры изменилось во время жеребьёвки. Транзакция отменена; обнови карточку игры."
                )

            await db.execute(
                "INSERT OR IGNORE INTO quest_rooms(game_id,current_stage,status,created_at) "
                "VALUES(?,1,'active',?)",
                (game_id, now_iso())
            )
            cur = await db.execute(
                "SELECT user_id FROM waitlist WHERE game_id=? ORDER BY joined_at,user_id",
                (game_id,)
            )
            reserve_ids = [int(row[0]) for row in await cur.fetchall()]
            await db.execute("DELETE FROM waitlist WHERE game_id=?", (game_id,))
            await db.commit()

    except _DrawAbort as exc:
        await _draw_report_message(call, str(exc))
        return
    except Exception:
        log.exception("Draw transaction failed for game_id=%s owner=%s", game_id, call.from_user.id)
        await _draw_report_message(
            call,
            "❌ Не удалось завершить жеребьёвку из-за ошибки базы данных или внутренней проверки. "
            "Я не буду повторно перезаписывать назначения. Проверь логи и выполни /drawstatus "
            f"{game_id} перед следующей попыткой."
        )
        return

    # Remove the stale "Run draw" button from the organizer's message immediately.
    # The owner sees the updated state even while participant DMs are being delivered.
    try:
        if call.message:
            await call.message.edit_reply_markup(
                reply_markup=game_keyboard(
                    game_id, game["code"], "drawn", True, game["owner_id"] in ids
                )
            )
    except TelegramAPIError as exc:
        log.info("Could not refresh game keyboard after draw game=%s: %s", game_id, exc)

    # Reserve notices are best-effort; assignment rows are already committed and safe.
    for reserve_id in reserve_ids:
        try:
            await bot.send_message(
                reserve_id,
                f"ℹ️ Регистрация в игре «{escape(game['title'])}» завершилась и жеребьёвка уже проведена. "
                "В резерве ты не попал(а) в основной список участников. Спасибо за интерес!"
            )
        except Exception as exc:
            log.info("Could not notify waitlisted user=%s game=%s: %s", reserve_id, game_id, exc)

    # A small concurrency limit speeds up delivery without creating a message burst.
    semaphore = asyncio.Semaphore(3)

    async def deliver_one(giver_id):
        async with semaphore:
            return await deliver_assignment_notice(game_id, giver_id)

    results = await asyncio.gather(
        *(deliver_one(giver_id) for giver_id in ids),
        return_exceptions=True
    )
    delivered = 0
    failed = []
    for giver_id, result in zip(ids, results):
        if isinstance(result, Exception):
            failed.append(giver_id)
            log.error(
                "Unexpected draw notification failure for user=%s game=%s: %r",
                giver_id, game_id, result
            )
            continue
        ok, delivery_state = result
        if ok:
            delivered += 1
        else:
            failed.append(giver_id)

    report = (
        f"🎲 <b>Жеребьёвка завершена и сохранена.</b>\n"
        f"Игра: <b>{escape(game['title'])}</b>\n"
        f"Участников: {len(ids)}\n"
        f"Назначений сохранено: {len(ids)}\n"
        f"Результат доставлен: {delivered}\n"
        f"Требуют внимания: {len(failed)}\n\n"
    )
    if failed:
        report += (
            "Не доставлено или не подтверждено для ID: " + ", ".join(map(str, failed)) +
            ". Попроси этих участников открыть бота командой /start. "
            "Для неопределённых ошибок проверь журналы доставки."
        )
    else:
        report += "✅ Все участники получили результат."
    await _draw_report_message(call, report)


@dp.message(Command("drawstatus"))
async def draw_status_command(message: Message):
    """Owner-only delivery diagnostics without revealing who gives to whom."""
    if not is_owner(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[1].strip().isdigit():
        await message.answer("Использование: /drawstatus ID_ИГРЫ")
        return
    game_id = int(parts[1].strip())
    game = await db_one("SELECT id,title,status,owner_id FROM games WHERE id=?", (game_id,))
    if not game:
        await message.answer("Игра не найдена.")
        return
    if int(game["owner_id"]) != message.from_user.id and not is_owner(message.from_user.id):
        await message.answer("Недостаточно прав.")
        return
    participants = await db_one(
        "SELECT COUNT(*) AS n FROM participants WHERE game_id=?", (game_id,)
    )
    assignments = await db_one(
        "SELECT COUNT(*) AS n FROM assignments WHERE game_id=?", (game_id,)
    )
    matching = await db_one(
        "SELECT "
        "(SELECT COUNT(*) FROM participants p LEFT JOIN assignments a "
        "ON a.game_id=p.game_id AND a.giver_id=p.user_id "
        "WHERE p.game_id=? AND a.giver_id IS NULL) AS missing_givers, "
        "(SELECT COUNT(*) FROM participants p LEFT JOIN assignments a "
        "ON a.game_id=p.game_id AND a.receiver_id=p.user_id "
        "WHERE p.game_id=? AND a.receiver_id IS NULL) AS missing_receivers, "
        "(SELECT COUNT(*) FROM assignments a WHERE a.game_id=? "
        "AND a.giver_id=a.receiver_id) AS self_assignments",
        (game_id, game_id, game_id)
    )
    rows = await db_all(
        "SELECT notification_status,COUNT(*) AS n FROM assignments "
        "WHERE game_id=? GROUP BY notification_status", (game_id,)
    )
    counts = {str(row["notification_status"]): int(row["n"]) for row in rows}
    pending_ids = await db_all(
        "SELECT giver_id FROM assignments WHERE game_id=? AND notification_status='pending' ORDER BY giver_id",
        (game_id,)
    )
    unknown_ids = await db_all(
        "SELECT giver_id FROM assignments WHERE game_id=? AND notification_status='unknown' ORDER BY giver_id",
        (game_id,)
    )
    report = (
        f"🧾 <b>Диагностика жеребьёвки #{game_id}</b>\n"
        f"Игра: {escape(game['title'])}\n"
        f"Статус: {escape(status_label(game['status']))}\n"
        f"Участников: {int(participants['n'])}\n"
        f"Чётность состава: {'чётное' if int(participants['n']) % 2 == 0 else 'нечётное'}\n"
        f"Назначений: {int(assignments['n'])}\n"
        f"Участников без получателя: {int(matching['missing_givers'] or 0)}\n"
        f"Участников без Тайного Санты: {int(matching['missing_receivers'] or 0)}\n"
        f"Назначений самому себе: {int(matching['self_assignments'] or 0)}\n"
        f"Проверка распределения: {'✅ корректно' if int(participants['n']) == int(assignments['n']) and int(participants['n']) % 2 == 0 and not int(matching['missing_givers'] or 0) and not int(matching['missing_receivers'] or 0) and not int(matching['self_assignments'] or 0) else '⚠️ есть несоответствия'}\n"
        f"Доставлено: {counts.get('sent', 0)}\n"
        f"Ожидает /start: {counts.get('pending', 0)}\n"
        f"Неопределённый результат: {counts.get('unknown', 0)}\n"
        f"В процессе: {counts.get('sending', 0)}\n"
    )
    if pending_ids:
        report += "\nОжидают открытия бота: " + ", ".join(str(r["giver_id"]) for r in pending_ids)
    if unknown_ids:
        report += "\nТребуют ручной проверки: " + ", ".join(str(r["giver_id"]) for r in unknown_ids)
    await message.answer(report)


@dp.callback_query(F.data.startswith("wish:"))
async def wish_view(call: CallbackQuery):
    _, game_id, receiver_id = call.data.split(":")
    if not await db_one("SELECT 1 FROM assignments WHERE game_id=? AND giver_id=? AND receiver_id=?",
                        (int(game_id), call.from_user.id, int(receiver_id))):
        await call.answer("Это не твой получатель.", show_alert=True)
        return
    row = await db_one(
        "SELECT wishlist,wishlist_colors,wishlist_links,wishlist_ideas,wishlist_photos "
        "FROM participants WHERE game_id=? AND user_id=?",
        (int(game_id), int(receiver_id))
    )
    if not row:
        await call.answer("Вишлист не найден.", show_alert=True)
        return
    parts = ["📝 <b>Вишлист получателя</b>"]
    fields = [
        ("💭 Пожелания", row["wishlist"]),
        ("🎨 Любимые цвета", row["wishlist_colors"]),
        ("🔗 Ссылки", row["wishlist_links"]),
        ("🎁 Идеи подарков", row["wishlist_ideas"]),
    ]
    for label, value in fields:
        if value:
            parts.append(f"\n<b>{label}:</b>\n{escape(value)}")
    if len(parts) == 1:
        parts.append("\nПока пожеланий нет.")
    ideas = await gift_recommendations(
        [row["wishlist"], row["wishlist_colors"], row["wishlist_links"], row["wishlist_ideas"]],
        (await db_one("SELECT budget FROM games WHERE id=?", (int(game_id),)))["budget"]
    )
    parts.append("\n🤖 <b>Идеи подарков по вишлисту</b>\n" + "\n".join(f"• {escape(x)}" for x in ideas))
    parts.append("\n<i>Это подсказки для вдохновения — выбери то, что подходит получателю и бюджету.</i>")
    await call.message.answer("\n".join(parts))
    try:
        photo_ids = json.loads(row["wishlist_photos"] or "[]")
    except (TypeError, ValueError):
        photo_ids = []
    for file_id in photo_ids[:3]:
        try:
            await bot.send_photo(call.from_user.id, file_id, caption="📷 Фото из вишлиста")
        except TelegramAPIError as exc:
            log.info("Wishlist photo delivery failed for user=%s: %s", call.from_user.id, exc)
    await call.answer()


@dp.message(F.text == "📝 Мой вишлист")
@dp.message(Command("wishlist"))
async def wishlist_start(message: Message, state: FSMContext):
    games = await db_all(
        """SELECT g.id,g.title FROM games g JOIN participants p ON p.game_id=g.id
        WHERE p.user_id=? AND g.status IN ('open','closed','drawn','finished','admin_ended') ORDER BY g.id DESC""",
        (message.from_user.id,)
    )
    if not games:
        await message.answer("Сначала присоединись к игре.")
        return
    if len(games) == 1:
        game_id = games[0]["id"]
        row = await db_one(
            "SELECT wishlist_photos FROM participants WHERE game_id=? AND user_id=?",
            (game_id, message.from_user.id)
        )
        try:
            photos = json.loads(row["wishlist_photos"] or "[]") if row else []
        except (TypeError, ValueError):
            photos = []
        await state.clear()
        await state.update_data(game_id=game_id, photos=photos[:3])
        await state.set_state(ExtendedWishlist.description)
        await message.answer(
            f"📝 <b>Расширенный вишлист для «{escape(games[0]['title'])}»</b>\n\n"
            "Напиши пожелания и интересы. Затем бот спросит любимые цвета, ссылки, идеи подарков и фото.\n"
            "Чтобы очистить поле, отправь <code>-</code>. Отменить заполнение — /cancel."
        )
    else:
        kb = InlineKeyboardBuilder()
        for g in games:
            kb.button(text=g["title"][:50], callback_data=f"wishlistedit:{g['id']}", style="primary")
        kb.adjust(2)
        await message.answer("Для какой игры заполнить расширенный вишлист?", reply_markup=kb.as_markup())


@dp.callback_query(F.data.startswith("setwish:"))
async def set_wish(call: CallbackQuery, state: FSMContext):
    game_id = int(call.data.split(":")[1])
    if not await db_one("SELECT 1 FROM participants WHERE game_id=? AND user_id=?", (game_id, call.from_user.id)):
        await call.answer("Ты не участник этой игры.", show_alert=True)
        return
    await state.update_data(game_id=game_id)
    await state.set_state(Wishlist.text)
    await call.message.answer("Напиши пожелания для своего Тайного Санты. Чтобы очистить — отправь «-».")
    await call.answer()


@dp.message(Wishlist.text, ~F.successful_payment)
async def wishlist_save(message: Message, state: FSMContext):
    data = await state.get_data()
    text = (message.text or "").strip()
    if len(text) > 1500:
        await message.answer("Вишлист слишком длинный. Максимум 1500 символов.")
        return
    await db_exec("UPDATE participants SET wishlist=? WHERE game_id=? AND user_id=?",
                  ("" if text == "-" else text, data["game_id"], message.from_user.id))
    await state.clear()
    await message.answer("✅ Вишлист сохранён! Санта сможет посмотреть его после жеребьёвки.")


@dp.callback_query(F.data.startswith("wishlistedit:"))
async def extended_wishlist_start(call: CallbackQuery, state: FSMContext):
    game_id = int(call.data.split(":", 1)[1])
    row = await db_one(
        "SELECT wishlist_photos FROM participants WHERE game_id=? AND user_id=?",
        (game_id, call.from_user.id)
    )
    if not row:
        await call.answer("Ты не участвуешь в этой игре.", show_alert=True)
        return
    try:
        photos = json.loads(row["wishlist_photos"] or "[]")
    except (TypeError, ValueError):
        photos = []
    await state.clear()
    await state.update_data(game_id=game_id, photos=photos[:3])
    await state.set_state(ExtendedWishlist.description)
    await call.message.answer(
        "📝 <b>Расширенный вишлист</b>\n\n"
        "Сначала напиши пожелания и интересы. Это увидит только твой Тайный Санта.\n"
        "Чтобы очистить поле, отправь <code>-</code>. Чтобы отменить заполнение — /cancel."
    )
    await call.answer()


@dp.message(ExtendedWishlist.description, F.text, ~Command("cancel"))
async def extended_wishlist_description(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if len(value) > 1500:
        await message.answer("Максимум 1500 символов.")
        return
    data = await state.get_data()
    await db_exec(
        "UPDATE participants SET wishlist=? WHERE game_id=? AND user_id=?",
        ("" if value == "-" else value, data["game_id"], message.from_user.id)
    )
    await state.set_state(ExtendedWishlist.colors)
    await message.answer("🎨 Какие у тебя любимые цвета? Напиши их или отправь «-», чтобы очистить.")


@dp.message(ExtendedWishlist.colors, F.text, ~Command("cancel"))
async def extended_wishlist_colors(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if len(value) > 250:
        await message.answer("Укажи цвета короче (до 250 символов).")
        return
    data = await state.get_data()
    await db_exec(
        "UPDATE participants SET wishlist_colors=? WHERE game_id=? AND user_id=?",
        ("" if value == "-" else value, data["game_id"], message.from_user.id)
    )
    await state.set_state(ExtendedWishlist.links)
    await message.answer("🔗 Пришли ссылки на вещи или примеры подарков (каждую с новой строки) или «-».")


@dp.message(ExtendedWishlist.links, F.text, ~Command("cancel"))
async def extended_wishlist_links(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if len(value) > 1200:
        await message.answer("Слишком много текста. Максимум 1200 символов.")
        return
    data = await state.get_data()
    await db_exec(
        "UPDATE participants SET wishlist_links=? WHERE game_id=? AND user_id=?",
        ("" if value == "-" else value, data["game_id"], message.from_user.id)
    )
    await state.set_state(ExtendedWishlist.ideas)
    await message.answer("🎁 Какие подарки тебе хотелось бы получить? Напиши идеи или «-».")


@dp.message(ExtendedWishlist.ideas, F.text, ~Command("cancel"))
async def extended_wishlist_ideas(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if len(value) > 1200:
        await message.answer("Слишком много текста. Максимум 1200 символов.")
        return
    data = await state.get_data()
    await db_exec(
        "UPDATE participants SET wishlist_ideas=? WHERE game_id=? AND user_id=?",
        ("" if value == "-" else value, data["game_id"], message.from_user.id)
    )
    await state.set_state(ExtendedWishlist.photos)
    await message.answer(
        "📷 Теперь можешь отправить до 3 фото с примерами подарков или того, что тебе нравится.\n"
        "Когда закончишь, отправь /done. Пропустить фото — /skip. Очистить старые фото — /clearphotos."
    )


@dp.message(ExtendedWishlist.photos, F.photo)
async def extended_wishlist_photo(message: Message, state: FSMContext):
    data = await state.get_data()
    photos = data.get("photos", [])
    if len(photos) >= 3:
        await message.answer("Можно добавить максимум 3 фото. Отправь /done, чтобы сохранить вишлист.")
        return
    photos.append(message.photo[-1].file_id)
    await state.update_data(photos=photos)
    await db_exec(
        "UPDATE participants SET wishlist_photos=? WHERE game_id=? AND user_id=?",
        (json.dumps(photos, ensure_ascii=False), data["game_id"], message.from_user.id)
    )
    await message.answer(f"✅ Фото добавлено ({len(photos)}/3). Можешь отправить ещё или /done.")


@dp.message(ExtendedWishlist.photos, Command("clearphotos"))
async def extended_wishlist_clear_photos(message: Message, state: FSMContext):
    data = await state.get_data()
    await state.update_data(photos=[])
    await db_exec(
        "UPDATE participants SET wishlist_photos='[]' WHERE game_id=? AND user_id=?",
        (data["game_id"], message.from_user.id)
    )
    await message.answer("Фото удалены из вишлиста. Отправь новые или /done.")


async def finish_extended_wishlist(message: Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    await message.answer("✅ Расширенный вишлист сохранён! Твой Тайный Санта увидит пожелания, ссылки и фото.")


@dp.message(ExtendedWishlist.photos, Command("done"))
@dp.message(ExtendedWishlist.photos, Command("skip"))
async def extended_wishlist_done(message: Message, state: FSMContext):
    await finish_extended_wishlist(message, state)


@dp.callback_query(F.data.startswith("anon:"))
async def anon_start(call: CallbackQuery, state: FSMContext):
    _, game_id, receiver_id = call.data.split(":")
    game_id, receiver_id = int(game_id), int(receiver_id)
    if not await db_one("SELECT 1 FROM assignments WHERE game_id=? AND giver_id=? AND receiver_id=?",
                        (game_id, call.from_user.id, receiver_id)):
        await call.answer("Это не твой получатель.", show_alert=True)
        return
    await state.update_data(game_id=game_id, receiver_id=receiver_id)
    await state.set_state(AnonymousMessage.text)
    await call.message.answer("💌 Напиши сообщение. Получатель увидит его анонимно, без твоего имени. Не отправляй личные данные.")
    await call.answer()


@dp.message(AnonymousMessage.text, ~F.successful_payment)
async def anon_send(message: Message, state: FSMContext):
    body = (message.text or "").strip()
    if not body or len(body) > 1000:
        await message.answer("Сообщение должно быть от 1 до 1000 символов.")
        return
    data = await state.get_data()
    allowed = await db_one(
        "SELECT 1 FROM assignments WHERE game_id=? AND giver_id=? AND receiver_id=?",
        (data["game_id"], message.from_user.id, data["receiver_id"])
    )
    if not allowed:
        await state.clear()
        await message.answer("Не удалось подтвердить адресата. Попробуй снова из карточки игры.")
        return
    await db_exec(
        "INSERT INTO anon_messages(game_id,sender_id,receiver_id,body,created_at) VALUES(?,?,?,?,?)",
        (data["game_id"], message.from_user.id, data["receiver_id"], body, now_iso())
    )
    try:
        await bot.send_message(data["receiver_id"], "💌 <b>Тебе пришло анонимное сообщение от Тайного Санты:</b>\n\n" + escape(body))
        await message.answer("✅ Сообщение отправлено анонимно!")
    except Exception:
        await message.answer("Не получилось доставить сообщение. Получатель должен открыть бота и нажать /start.")
    await state.clear()


async def assigned_receiver(game_id: int, giver_id: int):
    return await db_one(
        "SELECT receiver_id FROM assignments WHERE game_id=? AND giver_id=?",
        (game_id, giver_id)
    )


def gift_is_available(gift) -> bool:
    if getattr(gift, "is_premium", False):
        return False
    if getattr(gift, "remaining_count", None) == 0:
        return False
    if getattr(gift, "personal_remaining_count", None) == 0:
        return False
    return int(getattr(gift, "star_count", 0) or 0) > 0


@dp.callback_query(F.data.startswith("giftshop:"))
async def gift_shop(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT * FROM games WHERE id=?", (game_id,))
    assignment = await assigned_receiver(game_id, call.from_user.id)
    if not game or game["status"] != "drawn" or not assignment:
        await call.answer("Покупка доступна только участнику после жеребьёвки.", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    loaded = False
    try:
        available = await bot.get_available_gifts()
        gifts = [g for g in available.gifts if gift_is_available(g)]
        gifts.sort(key=lambda g: g.star_count)
        for gift in gifts[:25]:
            emoji = getattr(gift.sticker, "emoji", None) or "🎁"
            kb.button(
                text=f"{emoji} Подарок · ⭐ {gift.star_count}",
                callback_data=f"giftbuy:{game_id}:{gift.id}",
                style="primary"
            )
            loaded = True
    except TelegramAPIError as exc:
        log.warning("Не удалось получить каталог стандартных подарков: %s", exc)
    kb.adjust(2)
    intro = (
        "🎁 <b>Выбери подарок для своего Тайного человека</b>\n\n"
        "Оплати подарок Telegram Stars, и бот отправит его твоему Тайному человеку анонимно."
    )
    if not loaded:
        intro += "\n\nСейчас каталог Telegram-подарков временно недоступен. Попробуй позже."
    await call.message.answer(intro, reply_markup=kb.as_markup())
    await call.answer()






@dp.callback_query(F.data.startswith("freegift:"))
async def free_gift_menu(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT status FROM games WHERE id=?", (game_id,))
    assignment = await assigned_receiver(game_id, call.from_user.id)
    if not game or game["status"] != "drawn" or not assignment:
        await call.answer("Бесплатный подарок доступен только после жеребьёвки.", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    for key, (emoji, title, _template) in FREE_GIFTS.items():
        kb.button(text=f"{emoji} {title}", callback_data=f"freegiftpick:{game_id}:{key}", style="primary")
    kb.button(text="📷 Свой медиа-подарок", callback_data=f"freegiftmedia:{game_id}", style="primary")
    kb.adjust(2)
    await call.message.answer(
        "💌 <b>Бесплатные подарки</b>\n\n"
        "Выбери виртуальное поздравление или отправь своё фото, видео, голосовое, аудио, файл, GIF либо стикер. "
        "Бот скопирует медиа получателю анонимно. Это бесплатная отправка, а не платный Telegram Gift.",
        reply_markup=kb.as_markup()
    )
    await call.answer()


@dp.callback_query(F.data.startswith("freegiftmedia:"))
async def free_gift_media_start(call: CallbackQuery, state: FSMContext):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT status FROM games WHERE id=?", (game_id,))
    assignment = await assigned_receiver(game_id, call.from_user.id)
    if not game or game["status"] != "drawn" or not assignment:
        await call.answer("Медиа-подарок доступен только после жеребьёвки.", show_alert=True)
        return
    await state.clear()
    await state.update_data(game_id=game_id, gift_key="media", receiver_id=assignment["receiver_id"])
    await state.set_state(FreeGift.text)
    await call.message.answer(
        "📷 Отправь одно фото, видео, голосовое, аудио, файл, GIF, видеосообщение или стикер. "
        "Можно добавить подпись до 500 символов. Получатель увидит это анонимно. Для отмены — /cancel."
    )
    await call.answer()


@dp.callback_query(F.data.startswith("freegiftpick:"))
async def free_gift_pick(call: CallbackQuery, state: FSMContext):
    _, game_id_raw, gift_key = call.data.split(":", 2)
    game_id = int(game_id_raw)
    gift = FREE_GIFTS.get(gift_key)
    game = await db_one("SELECT status FROM games WHERE id=?", (game_id,))
    assignment = await assigned_receiver(game_id, call.from_user.id)
    if not gift or not game or game["status"] != "drawn" or not assignment:
        await call.answer("Не удалось подтвердить игру или подарок.", show_alert=True)
        return
    await state.update_data(game_id=game_id, gift_key=gift_key, receiver_id=assignment["receiver_id"])
    await state.set_state(FreeGift.text)
    await call.message.answer(
        f"{gift[0]} <b>{escape(gift[1])}</b>\n\n"
        "Напиши короткое пожелание (до 500 символов) или отправь фото, видео, голосовое, аудио, файл, GIF либо стикер. Получатель увидит отправление анонимно.\n"
        "Чтобы отправить без своего текста, напиши /skip. Для отмены — /cancel."
    )
    await call.answer()


@dp.message(FreeGift.text, ~F.successful_payment)
async def free_gift_send(message: Message, state: FSMContext):
    data = await state.get_data()
    gift = FREE_GIFTS.get(data.get("gift_key"))
    body = (message.text or message.caption or "").strip()
    supported_media = {"photo", "video", "voice", "audio", "document", "animation", "video_note", "sticker"}
    media_type = str(message.content_type)
    is_media_gift = media_type in supported_media
    if not gift and data.get("gift_key") != "media":
        await state.clear()
        await message.answer("Не удалось определить подарок. Открой карточку игры и попробуй снова.")
        return
    if message.text and body.lower() == "/cancel":
        await state.clear()
        await message.answer("Отправка бесплатного подарка отменена.")
        return
    if data.get("gift_key") == "media" and not is_media_gift:
        await message.answer("Для этого варианта нужно отправить фото, видео, голосовое, аудио, файл, GIF или стикер. Для отмены — /cancel.")
        return
    if message.text and body.lower() == "/skip":
        body = "Пусть праздник принесёт тебе радость, уют и приятные сюрпризы! 🎄"
    elif is_media_gift:
        if len(body) > 500:
            await message.answer("Подпись к медиа не должна превышать 500 символов.")
            return
    elif not body or len(body) > 500:
        await message.answer("Отправь пожелание (1–500 символов), фото, видео, голосовое, аудио, файл, GIF или стикер. Для стандартного поздравления — /skip; для отмены — /cancel.")
        return

    game = await db_one("SELECT status,title FROM games WHERE id=?", (data["game_id"],))
    assignment = await assigned_receiver(data["game_id"], message.from_user.id)
    if (not game or game["status"] != "drawn" or not assignment
            or assignment["receiver_id"] != data["receiver_id"]):
        await state.clear()
        await message.answer("Не удалось подтвердить получателя. Открой карточку игры и попробуй снова.")
        return

    if is_media_gift:
        media_emojis = {"photo": "📷", "video": "🎬", "voice": "🎤", "audio": "🎵", "document": "📎", "animation": "🎞", "video_note": "⭕", "sticker": "🌟"}
        emoji = media_emojis.get(media_type, "🎁")
        gift_id_value = f"free:media:{media_type}"
    else:
        emoji, gift_title, template = gift
        gift_id_value = f"free:{data['gift_key']}"
    payload = f"free_santa:{secrets.token_urlsafe(18)}"
    async with open_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT id FROM gift_orders WHERE buyer_id=? AND request_message_id=?",
            (message.from_user.id, message.message_id)
        )
        existing_order = await cur.fetchone()
        if existing_order:
            await db.rollback()
            await state.clear()
            await message.answer(
                f"ℹ️ Это сообщение уже обработано как заказ бесплатного подарка #{existing_order[0]}. "
                "Повторная отправка не создана."
            )
            return
        cur = await db.execute(
            """INSERT INTO gift_orders(
                payload,game_id,buyer_id,receiver_id,gift_id,gift_emoji,price_stars,status,created_at,gift_text,
                payment_status,delivery_status,request_message_id
            ) VALUES(?,?,?,?,?,?,0,'queued',?,?, 'free','pending',?)""",
            (payload, data["game_id"], message.from_user.id, data["receiver_id"],
             gift_id_value, emoji, now_iso(), body, message.message_id)
        )
        order_id = int(cur.lastrowid)
        await db.commit()

    # Сбрасываем FSM до обращения к Telegram, чтобы повторное сообщение не создало новый заказ.
    await state.clear()
    result = await deliver_free_gift_order(order_id, notify_buyer=False)
    if result == "delivered":
        await message.answer(f"✅ {emoji} Бесплатный подарок доставлен твоему Тайному человеку анонимно!")
    elif result == "blocked":
        await message.answer(
            "🚫 <b>Подарок не дошёл.</b> Telegram сообщил, что получатель заблокировал этого бота.\n\n"
            "Подарок сохранён. Если получатель разблокирует бота и нажмёт /start, мы повторим отправку."
        )
        await notify_owners(
            f"🚫 Бесплатный подарок в игре #{data['game_id']} не доставлен: получатель {data['receiver_id']} заблокировал бота. "
            f"Отправитель: {message.from_user.id}. Заказ сохранён для возможной повторной отправки."
        )
    elif result in ("chat_not_found", "forbidden"):
        await message.answer(
            "⚠️ <b>Подарок пока не дошёл.</b> Telegram не разрешил отправить сообщение в личный чат. "
            "Получатель мог ещё не запускать бота или заблокировать его. Подарок сохранён; если он откроет бота и нажмёт /start, отправка повторится."
        )
        await notify_owners(
            f"⚠️ Бесплатный подарок в игре #{data['game_id']} пока не доставлен. "
            f"Отправитель: {message.from_user.id}; получатель: {data['receiver_id']}; результат: {result}."
        )
    elif result == "cancelled":
        await message.answer("⛔ Игра была завершена до отправки. Бесплатный подарок не отправлен, заказ закрыт.")
    elif result == "rejected":
        await message.answer("⚠️ Telegram отклонил бесплатный подарок. Он сохранён, но автоматический повтор отключён. Обратись в поддержку: /support.")
        await notify_owners(f"⚠️ Telegram отклонил бесплатный подарок #{payload} в игре #{data['game_id']}: проверь /giftorders.")
    else:
        await message.answer(
            "⚠️ <b>Результат доставки неизвестен.</b> Связь с Telegram могла оборваться после отправки. "
            "Автоматический повтор отключён во избежание дубля. Обратись в поддержку: /support."
        )
        await notify_owners(
            f"🚨 Неоднозначный результат доставки бесплатного подарка в игре #{data['game_id']}. "
            f"Отправитель: {message.from_user.id}; получатель: {data['receiver_id']}; заказ {payload}."
        )


@dp.callback_query(F.data.startswith("giftbuy:"))
async def gift_buy(call: CallbackQuery):
    _, game_id_raw, gift_id = call.data.split(":", 2)
    game_id = int(game_id_raw)
    game = await db_one("SELECT * FROM games WHERE id=?", (game_id,))
    assignment = await assigned_receiver(game_id, call.from_user.id)
    if not game or game["status"] != "drawn" or not assignment:
        await call.answer("Покупка недоступна: нет активного назначения.", show_alert=True)
        return
    receiver_id = assignment["receiver_id"]
    if not await db_one("SELECT 1 FROM participants WHERE game_id=? AND user_id=?", (game_id, receiver_id)):
        await call.answer("Получатель больше не участвует в игре.", show_alert=True)
        return
    unresolved = await db_one(
        "SELECT id FROM gift_orders WHERE game_id=? AND buyer_id=? AND receiver_id=? "
        "AND gift_id=? AND status='delivery_issue' AND payment_status='paid' "
        "AND delivery_status IN ('failed','unknown') ORDER BY id DESC LIMIT 1",
        (game_id, call.from_user.id, receiver_id, gift_id)
    )
    if unresolved:
        await call.answer(
            "Предыдущий заказ ещё не разрешён. Чтобы не списать Stars и не отправить подарок дважды, сначала обратись в поддержку: /paysupport",
            show_alert=True
        )
        return

    existing = await db_one(
        "SELECT * FROM gift_orders WHERE game_id=? AND buyer_id=? AND receiver_id=? AND gift_id=? AND status='pending' ORDER BY id DESC LIMIT 1",
        (game_id, call.from_user.id, receiver_id, gift_id)
    )
    if existing:
        # Reuse the same payload and frozen amount; a double tap cannot create a second order.
        try:
            await bot.send_invoice(
                chat_id=call.from_user.id,
                title=f"{existing['gift_emoji']} Подарок Тайному Санте"[:32],
                description=f"Подарок для участника игры #{game_id}. Цена: {existing['price_stars']} Stars."[:255],
                payload=existing['payload'], provider_token="", currency="XTR",
                prices=[LabeledPrice(label="Подарок", amount=int(existing['price_stars']))]
            )
        except TelegramAPIError as exc:
            log.warning("Could not reissue pending invoice %s: %s", existing['id'], exc)
            await call.answer("Не удалось повторно открыть счёт. Попробуй позже.", show_alert=True)
            return
        await call.answer("У тебя уже есть неоплаченный счёт. Отправил его повторно.", show_alert=True)
        return
    try:
        available = await bot.get_available_gifts()
        gift = next((g for g in available.gifts if g.id == gift_id and gift_is_available(g)), None)
    except TelegramAPIError as exc:
        log.warning("Gift lookup failed: %s", exc)
        await call.answer("Не удалось проверить подарок. Попробуй позже.", show_alert=True)
        return
    if not gift:
        await call.answer("Этот подарок больше недоступен. Открой каталог заново.", show_alert=True)
        return

    emoji = getattr(gift.sticker, "emoji", None) or "🎁"
    payload = f"santa_gift:{secrets.token_urlsafe(18)}"
    async with open_db() as db:
        await db.execute(
            """INSERT INTO gift_orders(payload,game_id,buyer_id,receiver_id,gift_id,gift_emoji,price_stars,status,created_at)
            VALUES(?,?,?,?,?,?,?,'pending',?)""",
            (payload, game_id, call.from_user.id, receiver_id, gift.id, emoji, int(gift.star_count), now_iso())
        )
        await db.commit()
    try:
        await bot.send_invoice(
            chat_id=call.from_user.id,
            title=f"{emoji} Подарок Тайному Санте"[:32],
            description=f"{emoji} Подарок для участника игры «{game['title']}». Цена: {gift.star_count} Stars."[:255],
            payload=payload,
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label="Подарок", amount=int(gift.star_count))]
        )
    except TelegramAPIError as exc:
        await db_exec("UPDATE gift_orders SET status='cancelled' WHERE payload=? AND status='pending'", (payload,))
        log.exception("Could not send gift invoice: %s", exc)
        await call.answer("Не удалось выставить счёт. Попробуй позже.", show_alert=True)
        return
    await call.answer("Счёт отправлен в личные сообщения бота.")


@dp.pre_checkout_query()
async def gift_pre_checkout(query: PreCheckoutQuery):
    """Atomically lock an order during checkout so two open invoices cannot both pass pre-checkout."""
    valid = False
    error_message = "Счёт устарел или не совпадает с заказом. Открой каталог подарков заново."
    async with open_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT o.*,g.status AS game_status,b.user_id AS buyer_banned FROM gift_orders o JOIN games g ON g.id=o.game_id LEFT JOIN user_bans b ON b.user_id=o.buyer_id WHERE o.payload=?", (query.invoice_payload,))
        order = await cur.fetchone()
        valid = bool(
            order
            and order["game_status"] in ("drawn", "finished")
            and order["buyer_banned"] is None
            and order["status"] == "pending"
            and order["payment_status"] == "pending"
            and order["buyer_id"] == query.from_user.id
            and query.currency == "XTR"
            and int(query.total_amount) == int(order["price_stars"])
        )
        if valid:
            lock_at = order["checkout_lock_at"]
            lock_is_fresh = False
            if lock_at:
                try:
                    previous_lock = datetime.fromisoformat(lock_at)
                    if previous_lock.tzinfo is None:
                        previous_lock = previous_lock.astimezone()
                    lock_is_fresh = datetime.now().astimezone() - previous_lock < timedelta(minutes=5)
                except (TypeError, ValueError):
                    lock_is_fresh = False
            if lock_is_fresh:
                valid = False
                error_message = "Оплата этого заказа уже выполняется. Не оплачивай тот же счёт повторно; подожди результат или попробуй через 5 минут."
            else:
                cur = await db.execute(
                    "UPDATE gift_orders SET checkout_lock_at=? WHERE id=? AND status='pending' AND payment_status='pending'",
                    (now_iso(), order["id"])
                )
                valid = cur.rowcount == 1
        if valid:
            await db.commit()
        else:
            await db.rollback()
    await query.answer(ok=valid, error_message=None if valid else error_message)


async def notify_owners(text: str, reply_markup=None):
    for owner_id in OWNER_IDS:
        try:
            await bot.send_message(owner_id, text, reply_markup=reply_markup)
        except TelegramAPIError:
            pass
















async def claim_star_payment(payment, user_id: int):
    """Atomically reserve a Telegram Stars charge for exactly one gift order."""
    charge_id = str(payment.telegram_payment_charge_id)
    payload = str(payment.invoice_payload or "")
    result = "refund"
    order_data = None
    async with open_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT action,order_id,refund_status FROM processed_star_payments WHERE charge_id=?",
            (charge_id,)
        )
        known = await cur.fetchone()
        if known:
            if known["action"] == "accepted" or known["refund_status"] in ("refunded", "not_required"):
                await db.rollback()
                return "duplicate", None
            # A previous refund attempt may have failed or lost its response.
            # Claim it atomically so concurrent update deliveries cannot refund simultaneously.
            cur = await db.execute(
                "UPDATE processed_star_payments SET refund_status='processing' "
                "WHERE charge_id=? AND refund_status IN ('pending','failed')",
                (charge_id,)
            )
            if cur.rowcount == 1:
                await db.commit()
                return "refund_retry", ({"id": known["order_id"]} if known["order_id"] is not None else None)
            await db.rollback()
            return "duplicate", None

        cur = await db.execute("SELECT o.*,g.status AS game_status,b.user_id AS buyer_banned FROM gift_orders o JOIN games g ON g.id=o.game_id LEFT JOIN user_bans b ON b.user_id=o.buyer_id WHERE o.payload=?", (payload,))
        order = await cur.fetchone()
        valid = bool(
            order and order["game_status"] in ("drawn", "finished")
            and order["buyer_banned"] is None
            and order["buyer_id"] == user_id and payment.currency == "XTR"
            and int(payment.total_amount) == int(order["price_stars"])
            and order["status"] == "pending" and order["payment_status"] == "pending"
        )
        if valid:
            cur = await db.execute(
                """UPDATE gift_orders SET status='paid',payment_status='paid',delivery_status='pending',
                charge_id=?,paid_at=?,checkout_lock_at=NULL WHERE id=? AND status='pending' AND payment_status='pending' AND buyer_id=?""",
                (charge_id, now_iso(), order["id"], user_id)
            )
            if cur.rowcount == 1:
                await db.execute(
                    """INSERT INTO processed_star_payments(charge_id,order_id,payload,user_id,amount,action,refund_status,processed_at)
                    VALUES(?,?,?,?,?,'accepted','not_required',?)""",
                    (charge_id, order["id"], payload, user_id, int(payment.total_amount), now_iso())
                )
                order_data = dict(order)
                result = "accepted"
            else:
                await db.execute(
                    """INSERT INTO processed_star_payments(charge_id,order_id,payload,user_id,amount,action,refund_status,processed_at)
                    VALUES(?,?,?,?,?,'duplicate_order_charge','processing',?)""",
                    (charge_id, order["id"], payload, user_id, int(payment.total_amount), now_iso())
                )
                result = "refund"
        else:
            action = "unmatched_or_invalid_charge"
            order_id = order["id"] if order else None
            await db.execute(
                """INSERT INTO processed_star_payments(charge_id,order_id,payload,user_id,amount,action,refund_status,processed_at)
                VALUES(?,?,?,?,?,?, 'processing',?)""",
                (charge_id, order_id, payload, user_id, int(payment.total_amount), action, now_iso())
            )
            result = "refund"
        await db.commit()
    return result, order_data


async def refund_saved_star_charge(charge_id: str, user_id: int, order_id: int | None, reason: str) -> bool:
    """Retry a persisted refund safely; 'already refunded' is treated as success."""
    try:
        await bot.refund_star_payment(user_id=user_id, telegram_payment_charge_id=charge_id)
        refunded = True
    except TelegramAPIError as exc:
        error_text = str(exc).lower()
        already_refunded = any(token in error_text for token in (
            "already refunded", "already returned", "charge already refunded",
            "payment already refunded", "charge_id_already_refunded"
        ))
        if already_refunded:
            log.info("Stars charge %s was already refunded by Telegram", charge_id)
            refunded = True
        else:
            log.exception("Could not refund duplicate/invalid Stars charge %s: %s", charge_id, exc)
            await db_exec("UPDATE processed_star_payments SET refund_status='failed' WHERE charge_id=?", (charge_id,))
            await notify_owners(
                f"🚨 Не удалось вернуть повторный или неподходящий платёж Stars. Пользователь {user_id}, "
                f"заказ {order_id or 'не найден'}, charge_id {charge_id}. Причина: {str(exc)[:400]}"
            )
            return False

    async with open_db() as db:
        await db.execute("UPDATE processed_star_payments SET refund_status='refunded' WHERE charge_id=?", (charge_id,))
        if order_id is not None:
            await db.execute(
                "UPDATE gift_orders SET delivery_error=? WHERE id=? AND payment_status!='paid'",
                (f"Дополнительный/неподходящий платёж возвращён: {reason}"[:500], order_id)
            )
        await db.commit()
    return refunded


async def refund_unmatched_or_duplicate_charge(payment, user_id: int, order_id: int | None, reason: str) -> bool:
    """Refund a distinct second/invalid charge and persist the refund result."""
    return await refund_saved_star_charge(
        str(payment.telegram_payment_charge_id), user_id, order_id, reason
    )


async def retry_pending_star_refunds():
    """Recover refund attempts interrupted by a process/network failure."""
    rows = await db_all(
        "SELECT charge_id,user_id,order_id,action FROM processed_star_payments "
        "WHERE action!='accepted' AND refund_status IN ('pending','failed','processing') "
        "ORDER BY processed_at LIMIT 100"
    )
    for row in rows:
        await refund_saved_star_charge(
            row["charge_id"], int(row["user_id"]), row["order_id"],
            "восстановление незавершённого возврата после перезапуска бота"
        )


async def mark_order_refund(charge_id: str, refunded: bool):
    await db_exec(
        "UPDATE processed_star_payments SET refund_status=? WHERE charge_id=?",
        ("refunded" if refunded else "failed", charge_id)
    )


async def deliver_paid_gift_order(order_id: int, notify_buyer: bool = True):
    """Deliver one already-paid gift exactly once as far as the Bot API response allows."""
    async with open_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT o.*,g.status AS game_status FROM gift_orders o JOIN games g ON g.id=o.game_id WHERE o.id=?", (order_id,))
        order = await cur.fetchone()
        if (not order or order["game_status"] not in ("drawn", "finished")
                or order["payment_status"] != "paid" or order["delivery_status"] != "pending" or order["status"] != "paid"):
            await db.rollback()
            return "skip"
        cur = await db.execute(
            "UPDATE gift_orders SET status='sending',delivery_status='sending',delivery_started_at=? WHERE id=? AND status='paid' AND payment_status='paid' AND delivery_status='pending'",
            (now_iso(), order_id)
        )
        if cur.rowcount != 1:
            await db.rollback()
            return "skip"
        await db.commit()
        order_data = dict(order)

    try:
        await bot.send_gift(
            user_id=order_data["receiver_id"],
            gift_id=order_data["gift_id"],
            text="Вам подарок от анонима 🎁"
        )
        await db_exec(
            "UPDATE gift_orders SET status='sent',payment_status='paid',delivery_status='delivered',sent_at=?,delivery_error='' WHERE id=? AND status='sending' AND delivery_status='sending'",
            (now_iso(), order_id)
        )
        if notify_buyer:
            try:
                await bot.send_message(order_data["buyer_id"], "✅ Оплата подтверждена, доставка Telegram подтверждена. Подарок отправлен твоему Тайному человеку анонимно!")
            except TelegramAPIError:
                pass
        return "delivered"
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        reason = str(exc)[:500]
        log.exception("Telegram rejected gift delivery for order=%s: %s", order_id, exc)
        try:
            await bot.refund_star_payment(
                user_id=order_data["buyer_id"],
                telegram_payment_charge_id=order_data["charge_id"]
            )
            await mark_order_refund(str(order_data["charge_id"]), True)
            await db_exec(
                "UPDATE gift_orders SET status='refunded',payment_status='refunded',delivery_status='failed',delivery_error=? WHERE id=?",
                (reason, order_id)
            )
            if notify_buyer:
                try:
                    await bot.send_message(order_data["buyer_id"], "⚠️ Telegram отклонил доставку подарка. Stars возвращены.")
                except TelegramAPIError:
                    pass
            return "refunded"
        except TelegramAPIError as refund_exc:
            await mark_order_refund(str(order_data["charge_id"]), False)
            await db_exec(
                "UPDATE gift_orders SET status='delivery_issue',payment_status='paid',delivery_status='failed',delivery_error=? WHERE id=?",
                (f"{reason}; возврат: {str(refund_exc)[:250]}", order_id)
            )
            await notify_owners(f"🚨 Заказ #{order_id}: доставка отклонена, возврат Stars не прошёл. Покупатель {order_data['buyer_id']}; получатель {order_data['receiver_id']}.")
            if notify_buyer:
                try:
                    await bot.send_message(order_data["buyer_id"], "🚨 Оплата прошла, но Telegram отклонил доставку и возврат не прошёл. Напиши /paysupport.")
                except TelegramAPIError:
                    pass
            return "refund_failed"
    except TelegramAPIError as exc:
        reason = str(exc)[:500]
        log.exception("Uncertain delivery result for order=%s: %s", order_id, exc)
        await db_exec(
            "UPDATE gift_orders SET status='delivery_issue',payment_status='paid',delivery_status='unknown',delivery_error=? WHERE id=?",
            (reason, order_id)
        )
        await notify_owners(f"🚨 Неоднозначный статус доставки заказа #{order_id}. Оплата подтверждена; покупатель {order_data['buyer_id']}; получатель {order_data['receiver_id']}; проверьте /giftorders.")
        if notify_buyer:
            try:
                await bot.send_message(order_data["buyer_id"], "⚠️ Оплата подтверждена, но результат доставки неизвестен. Повторная отправка отключена во избежание дубля. Напиши /paysupport.")
            except TelegramAPIError:
                pass
        return "unknown"


async def recover_paid_orders():
    """Resume only paid orders whose sendGift call definitely had not started."""
    rows = await db_all(
        "SELECT id FROM gift_orders WHERE status='paid' AND payment_status='paid' AND delivery_status='pending' AND delivery_started_at IS NULL ORDER BY id LIMIT 100"
    )
    for row in rows:
        await deliver_paid_gift_order(int(row["id"]), notify_buyer=True)


@dp.message(F.successful_payment)
async def gift_payment_success(message: Message):
    payment = message.successful_payment
    decision, order = await claim_star_payment(payment, message.from_user.id)

    if decision == "duplicate":
        await message.answer("✅ Этот платёж уже обработан или возврат по нему уже выполняется. Повторная отправка подарка не запускалась.")
        return

    if decision != "accepted" or order is None:
        refunded = await refund_unmatched_or_duplicate_charge(
            payment,
            message.from_user.id,
            order["id"] if order else None,
            "заказ уже был оплачен, отменён или данные платежа не совпали"
        )
        if refunded:
            await message.answer("⚠️ Повторный или неподходящий платёж обнаружен. Stars возвращены; второй подарок не отправлялся.")
        else:
            await message.answer("🚨 Платёж получен, но автоматический возврат не прошёл. Напиши в поддержку: /paysupport")
        return

    result = await deliver_paid_gift_order(int(order["id"]), notify_buyer=False)
    if result == "delivered":
        await message.answer("✅ Оплата подтверждена, доставка Telegram подтверждена. Подарок отправлен твоему Тайному человеку анонимно!")
    elif result == "refunded":
        await message.answer("⚠️ Telegram отклонил доставку подарка. Stars возвращены.")
    elif result == "refund_failed":
        await message.answer("🚨 Оплата прошла, но доставка отклонена и возврат не прошёл. Обратись в поддержку: /paysupport")
    elif result == "unknown":
        await message.answer("⚠️ Оплата подтверждена, но результат доставки неизвестен. Повторная отправка отключена во избежание дубля. Напиши /paysupport.")
    else:
        await message.answer("⏳ Заказ уже обрабатывается. Проверь статус через поддержку, если сообщение не придёт.")


@dp.message(Command("support"))
@dp.message(F.text == "🆘 Техподдержка")
async def tech_support_start(message: Message, state: FSMContext):
    await save_user(message.from_user)
    await state.set_state(TechSupport.message)
    await message.answer(
        "🆘 <b>Техническая поддержка</b>\n\n"
        "Опиши, что случилось или что не работает. Можно приложить скриншот, фото или файл.\n"
        "Сообщение получит владелец бота и сможет ответить тебе здесь же.\n\n"
        "Для отмены отправь /cancel."
    )


@dp.message(TechSupport.message)
async def tech_support_send(message: Message, state: FSMContext):
    if (message.text or "").strip().lower() == "/cancel":
        await state.clear()
        await message.answer("Обращение отменено.", reply_markup=main_menu(message.from_user.id))
        return

    user = message.from_user
    details = (message.text or message.caption or "Пользователь приложил вложение без текста.").strip()
    async with open_db() as db:
        cur = await db.execute(
            "INSERT INTO support_tickets(user_id,username,first_name,details,status,created_at) "
            "VALUES(?,?,?,?, 'open', ?)",
            (user.id, user.username or "", user.full_name or "", details, now_iso())
        )
        ticket_id = cur.lastrowid
        await db.commit()

    kb = InlineKeyboardBuilder()
    kb.button(text="✉️ Ответить", callback_data=f"supportreply:{ticket_id}", style="primary")
    kb.button(text="✅ Закрыть обращение", callback_data=f"supportclose:{ticket_id}", style="primary")
    kb.adjust(2)
    notice = (
        f"🆘 <b>Новое обращение в техподдержку №{ticket_id}</b>\n"
        f"Пользователь: {escape(user.full_name)}"
        + (f" (@{escape(user.username)})" if user.username else "")
        + f"\nID: <code>{user.id}</code>\n\n{escape(details)}"
    )
    delivered = 0
    for owner_id in OWNER_IDS:
        try:
            await bot.send_message(owner_id, notice, reply_markup=kb.as_markup())
            if message.content_type != "text":
                await bot.copy_message(
                    chat_id=owner_id,
                    from_chat_id=message.chat.id,
                    message_id=message.message_id
                )
            delivered += 1
        except TelegramAPIError as exc:
            log.warning("Could not deliver support ticket %s to owner %s: %s", ticket_id, owner_id, exc)

    await state.clear()
    if delivered:
        await message.answer(
            f"✅ Обращение №{ticket_id} отправлено в техподдержку.\n"
            "Ответ придёт сюда, в этот чат.",
            reply_markup=main_menu(user.id)
        )
    else:
        await db_exec("UPDATE support_tickets SET status='delivery_issue' WHERE id=?", (ticket_id,))
        await message.answer(
            "⚠️ Не получилось доставить обращение владельцу. Попробуй ещё раз позже.",
            reply_markup=main_menu(user.id)
        )


@dp.callback_query(F.data.startswith("supportreply:"))
async def support_reply_start(call: CallbackQuery, state: FSMContext):
    if not is_owner(call.from_user.id):
        await call.answer("Эта кнопка доступна только владельцу.", show_alert=True)
        return
    ticket_id = int(call.data.split(":", 1)[1])
    ticket = await db_one("SELECT * FROM support_tickets WHERE id=?", (ticket_id,))
    if not ticket:
        await call.answer("Обращение не найдено.", show_alert=True)
        return
    await state.set_state(SupportReply.text)
    await state.update_data(ticket_id=ticket_id)
    await call.message.answer(
        f"✉️ Напиши ответ пользователю по обращению №{ticket_id}.\n"
        "Можно отправить текст или вложение. Для отмены — /cancel."
    )
    await call.answer()


@dp.message(SupportReply.text)
async def support_reply_send(message: Message, state: FSMContext):
    if not is_owner(message.from_user.id):
        await state.clear()
        return
    if (message.text or "").strip().lower() == "/cancel":
        await state.clear()
        await message.answer("Ответ отменён.")
        return
    data = await state.get_data()
    ticket_id = data.get("ticket_id")
    ticket = await db_one("SELECT * FROM support_tickets WHERE id=?", (ticket_id,))
    if not ticket:
        await state.clear()
        await message.answer("Обращение не найдено или уже удалено.")
        return

    answer_text = (message.text or message.caption or "Ответ от техподдержки.").strip()
    try:
        await bot.send_message(
            ticket["user_id"],
            f"💬 <b>Ответ техподдержки по обращению №{ticket_id}</b>\n\n{escape(answer_text)}"
        )
        if message.content_type != "text":
            await bot.copy_message(
                chat_id=ticket["user_id"],
                from_chat_id=message.chat.id,
                message_id=message.message_id
            )
    except TelegramForbiddenError:
        await message.answer("Не удалось доставить ответ: пользователь заблокировал бота.")
        await state.clear()
        return
    except TelegramAPIError as exc:
        log.warning("Could not send support reply for ticket %s: %s", ticket_id, exc)
        await message.answer("Не удалось отправить ответ. Попробуй ещё раз.")
        return

    await db_exec(
        "UPDATE support_tickets SET status='answered',answered_at=?,answered_by=? WHERE id=?",
        (now_iso(), message.from_user.id, ticket_id)
    )
    await state.clear()
    await message.answer(f"✅ Ответ по обращению №{ticket_id} отправлен пользователю.")


@dp.callback_query(F.data.startswith("supportclose:"))
async def support_close(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Эта кнопка доступна только владельцу.", show_alert=True)
        return
    ticket_id = int(call.data.split(":", 1)[1])
    ticket = await db_one("SELECT * FROM support_tickets WHERE id=?", (ticket_id,))
    if not ticket:
        await call.answer("Обращение не найдено.", show_alert=True)
        return
    await db_exec(
        "UPDATE support_tickets SET status='closed',closed_at=?,closed_by=? WHERE id=?",
        (now_iso(), call.from_user.id, ticket_id)
    )
    try:
        await bot.send_message(ticket["user_id"], f"✅ Обращение №{ticket_id} закрыто. Спасибо за обращение!")
    except TelegramAPIError:
        pass
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except TelegramAPIError:
        pass
    await call.answer("Обращение закрыто.")


@dp.message(Command("supporttickets"))
async def support_tickets_list(message: Message):
    if not is_owner(message.from_user.id):
        return
    rows = await db_all(
        "SELECT id,user_id,first_name,details,status,created_at FROM support_tickets "
        "WHERE status IN ('open','answered','delivery_issue') ORDER BY id DESC LIMIT 20"
    )
    if not rows:
        await message.answer("Активных обращений в техподдержку нет.")
        return
    lines = ["🆘 <b>Активные обращения техподдержки</b>"]
    for row in rows:
        lines.append(
            f"\n№{row['id']} · {escape(row['first_name'])} · ID <code>{row['user_id']}</code>\n"
            f"Статус: {escape(row['status'])} · {escape(format_event_date(row['created_at']))}\n"
            f"{escape(row['details'][:250])}"
        )
    await message.answer("\n".join(lines))


@dp.message(Command("paysupport"))
async def payment_support(message: Message, state: FSMContext):
    await state.set_state(PaymentSupport.message)
    await message.answer(
        "💬 <b>Поддержка по оплате</b>\n\n"
        "Опиши проблему и укажи номер заказа или приложи чек Telegram Stars. "
        "Обращение будет передано владельцу бота. Для отмены отправь /cancel."
    )


@dp.message(PaymentSupport.message, ~F.successful_payment)
async def payment_support_send(message: Message, state: FSMContext):
    if (message.text or "").strip().lower() == "/cancel":
        await state.clear()
        await message.answer("Обращение отменено.")
        return
    details = (message.text or message.caption or "Пользователь отправил вложение.").strip()
    user = message.from_user
    sent = 0
    for owner_id in OWNER_IDS:
        try:
            await bot.send_message(
                owner_id,
                "💬 <b>Новое обращение по оплате</b>\n"
                f"Пользователь: {escape(user.full_name)} · ID <code>{user.id}</code>\n\n"
                f"{escape(details)}"
            )
            if message.content_type != "text":
                await bot.copy_message(
                    chat_id=owner_id,
                    from_chat_id=message.chat.id,
                    message_id=message.message_id
                )
            sent += 1
        except TelegramAPIError as exc:
            log.warning("Could not forward payment support request to owner %s: %s", owner_id, exc)
    await state.clear()
    if sent:
        await message.answer("✅ Обращение передано владельцу бота. Он сможет проверить платёж и ответить тебе.")
    else:
        await message.answer("⚠️ Не удалось отправить обращение. Попробуй позже или свяжись с владельцем бота напрямую.")


@dp.callback_query(F.data.startswith("received:"))
async def received_callback(call: CallbackQuery):
    game_id = int(call.data.split(":")[1])
    completed = False
    participant_ids = []
    title = ""
    owner_id = None
    confirmed = total = 0

    # Serialize confirmations so only one callback can finish a game.
    async with open_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT id,title,owner_id,status,code FROM games WHERE id=?",
            (game_id,)
        )
        game = await cur.fetchone()
        if not game:
            await db.rollback()
            await call.answer("Игра не найдена.", show_alert=True)
            return
        if game["status"] == "finished":
            await db.rollback()
            await call.answer("Эта игра уже завершена. Спасибо за участие! 🎄", show_alert=True)
            return
        if game["status"] != "drawn":
            await db.rollback()
            await call.answer("Подтверждение доступно после жеребьёвки.", show_alert=True)
            return

        cur = await db.execute(
            "SELECT 1 FROM assignments WHERE game_id=? AND receiver_id=?",
            (game_id, call.from_user.id)
        )
        incoming = await cur.fetchone()
        if not incoming:
            await db.rollback()
            await call.answer("Ты не участник этой жеребьёвки.", show_alert=True)
            return

        cur = await db.execute(
            "UPDATE participants SET received=1 WHERE game_id=? AND user_id=?",
            (game_id, call.from_user.id)
        )
        if cur.rowcount != 1:
            await db.rollback()
            await call.answer("Не удалось найти твоё участие в игре.", show_alert=True)
            return

        cur = await db.execute("SELECT COUNT(*) AS n FROM participants WHERE game_id=?", (game_id,))
        total = int((await cur.fetchone())["n"])
        cur = await db.execute("SELECT COUNT(*) AS n FROM assignments WHERE game_id=?", (game_id,))
        assignment_total = int((await cur.fetchone())["n"])
        cur = await db.execute(
            "SELECT COUNT(*) AS n FROM participants p "
            "WHERE p.game_id=? "
            "AND EXISTS(SELECT 1 FROM assignments a WHERE a.game_id=p.game_id AND a.giver_id=p.user_id) "
            "AND EXISTS(SELECT 1 FROM assignments a WHERE a.game_id=p.game_id AND a.receiver_id=p.user_id)",
            (game_id,)
        )
        fully_assigned = int((await cur.fetchone())["n"])
        cur = await db.execute(
            "SELECT COUNT(*) AS n FROM participants WHERE game_id=? AND received=1",
            (game_id,)
        )
        confirmed = int((await cur.fetchone())["n"])
        cur = await db.execute(
            "SELECT COUNT(*) AS n FROM assignments a "
            "WHERE a.game_id=? AND (NOT EXISTS(SELECT 1 FROM participants p WHERE p.game_id=a.game_id AND p.user_id=a.giver_id) "
            "OR NOT EXISTS(SELECT 1 FROM participants p WHERE p.game_id=a.game_id AND p.user_id=a.receiver_id))",
            (game_id,)
        )
        orphan_assignments = int((await cur.fetchone())["n"])

        title = game["title"]
        owner_id = game["owner_id"]
        if total > 0 and assignment_total == total and fully_assigned == total and orphan_assignments == 0 and confirmed == total:
            cur = await db.execute(
                "UPDATE games SET status='finished' WHERE id=? AND status='drawn'",
                (game_id,)
            )
            completed = cur.rowcount == 1
            if completed:
                cur = await db.execute(
                    "SELECT user_id FROM participants WHERE game_id=?",
                    (game_id,)
                )
                participant_ids = [row["user_id"] for row in await cur.fetchall()]
        await db.commit()

    if completed:
        await call.answer("🎄 Все подтвердили получение — игра завершена!", show_alert=True)
        try:
            await call.message.edit_text(
                f"🎅 <b>{escape(title)}</b>\n\n"
                f"📌 Статус: <b>{status_label('finished')}</b>\n"
                f"📬 Подтвердили получение: {confirmed}/{total}\n"
                "🎉 Все подарки получены. Спасибо за участие!",
                reply_markup=game_keyboard(game_id, game["code"], "finished", owner_id == call.from_user.id, True)
            )
        except TelegramAPIError:
            pass
        notice = (
            f"🎄 <b>Игра «{escape(title)}» завершена!</b>\n\n"
            "Все участники подтвердили получение подарков.\n"
            "Спасибо за участие в «Тайном Санте»! 🎁"
        )
        recipients = set(participant_ids)
        if owner_id is not None:
            recipients.add(owner_id)
        participant_set = set(participant_ids)
        for user_id in recipients:
            try:
                await bot.send_message(
                    user_id,
                    notice,
                    reply_markup=game_keyboard(
                        game_id, game["code"], "finished", owner_id == user_id,
                        user_id in participant_set
                    )
                )
            except TelegramAPIError as exc:
                log.info("Could not notify user %s about game %s completion: %s", user_id, game_id, exc)
        await notify_automatic_reveal(game_id)
    else:
        await call.answer("Получение подарка отмечено! 🎁", show_alert=True)
        await call.message.answer(
            "Спасибо! Ты отметил(а), что получил(а) подарок. 🎄\n"
            f"📬 Подтвердили получение: <b>{confirmed}/{total}</b>.\n"
            "Когда подтвердят все участники и у каждого будет корректное назначение, игра автоматически завершится."
        )
        if assignment_total != total or fully_assigned != total or orphan_assignments:
            log.error(
                "Game %s completion blocked by assignment mismatch: participants=%s assignments=%s fully_assigned=%s orphan=%s",
                game_id, total, assignment_total, fully_assigned, orphan_assignments
            )
            try:
                await bot.send_message(
                    owner_id,
                    f"⚠️ В игре «{escape(title)}» обнаружено несоответствие жеребьёвки. "
                    f"Участников: {total}; назначений: {assignment_total}; полностью распределено: {fully_assigned}. "
                    "Игра не будет автоматически завершена, пока распределение не проверено. Обратись в поддержку владельца бота."
                )
            except TelegramAPIError:
                pass


async def notify_automatic_reveal(game_id: int):
    """Reveal each participant's Santa privately, once, when an auto-reveal game finishes."""
    rows = []
    async with open_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT status,reveal_mode,reveal_announced,title,event_at FROM games WHERE id=?", (game_id,)
        )
        game = await cur.fetchone()
        if not game or game["status"] != "finished" or game["reveal_mode"] != "auto" or game["reveal_announced"]:
            await db.rollback()
            return
        if game["event_at"]:
            try:
                reveal_at = datetime.fromisoformat(game["event_at"])
                if reveal_at.tzinfo is None:
                    reveal_at = reveal_at.astimezone()
                if datetime.now().astimezone() < reveal_at:
                    await db.rollback()
                    return
            except ValueError:
                await db.rollback()
                log.error("Invalid reveal date for game %s: %r", game_id, game["event_at"])
                return
        cur = await db.execute("UPDATE games SET reveal_announced=1 WHERE id=? AND reveal_announced=0", (game_id,))
        if cur.rowcount != 1:
            await db.rollback()
            return
        cur = await db.execute(
            """SELECT a.receiver_id AS participant_id, a.giver_id AS santa_id,
            g.username AS santa_username, g.first_name AS santa_name
            FROM assignments a LEFT JOIN users g ON g.user_id=a.giver_id WHERE a.game_id=?""",
            (game_id,)
        )
        rows = [dict(row) for row in await cur.fetchall()]
        title = game["title"]
        await db.commit()
    for row in rows:
        santa = f"@{row['santa_username']}" if row["santa_username"] else (row["santa_name"] or f"ID {row['santa_id']}")
        try:
            await bot.send_message(
                row["participant_id"],
                f"🎭 <b>Анонимность раскрыта!</b>\n\nВ игре «{escape(title)}» твоим Тайным Сантой был(а): <b>{escape(santa)}</b>.\nСпасибо за участие! 🎄"
            )
        except TelegramAPIError as exc:
            log.info("Automatic reveal delivery failed for %s in game %s: %s", row["participant_id"], game_id, exc)


@dp.callback_query(F.data.startswith("revealsettings:"))
async def reveal_settings(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT owner_id,status,reveal_mode FROM games WHERE id=?", (game_id,))
    if not game or (game["owner_id"] != call.from_user.id and not is_owner(call.from_user.id)):
        await call.answer("Настройки доступны только организатору.", show_alert=True)
        return
    if game["status"] in ("finished", "cancelled", "admin_ended"):
        await call.answer("После завершения игры настройки раскрытия менять нельзя.", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="🔓 Раскрыть всем автоматически", callback_data=f"revealset:{game_id}:auto", style="primary")
    kb.button(text="🔐 Оставить тайной (по запросу)", callback_data=f"revealset:{game_id}:secret", style="primary")
    kb.adjust(2)
    mode_text = "автоматически после завершения" if game["reveal_mode"] == "auto" else "по личному запросу участника"
    await call.message.answer(
        f"🔐 <b>Раскрытие личностей</b>\n\nСейчас: <b>{mode_text}</b>.\n"
        "Автоматический режим отправит каждому участнику имя его Санты после завершения игры. "
        "В режиме тайны участник сам сможет узнать своего Санту кнопкой в карточке завершённой игры.",
        reply_markup=kb.as_markup()
    )
    await call.answer()


@dp.callback_query(F.data.startswith("revealset:"))
async def reveal_set(call: CallbackQuery):
    _, game_raw, mode = call.data.split(":", 2)
    game_id = int(game_raw)
    if mode not in ("auto", "secret"):
        await call.answer("Неизвестный режим.", show_alert=True)
        return
    game = await db_one("SELECT owner_id,status FROM games WHERE id=?", (game_id,))
    if not game or (game["owner_id"] != call.from_user.id and not is_owner(call.from_user.id)):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    if game["status"] in ("finished", "cancelled", "admin_ended"):
        await call.answer("Игра уже завершена или отменена.", show_alert=True)
        return
    await db_exec("UPDATE games SET reveal_mode=?,reveal_announced=0 WHERE id=?", (mode, game_id))
    label = "автоматически после завершения" if mode == "auto" else "по личному запросу участников"
    await call.message.edit_text(f"✅ Раскрытие личностей установлено: <b>{label}</b>.")
    await call.answer("Настройка сохранена")


@dp.callback_query(F.data.startswith("myreveal:"))
async def reveal_my_santa(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT title,status,event_at FROM games WHERE id=?", (game_id,))
    participant = await db_one("SELECT 1 FROM participants WHERE game_id=? AND user_id=?", (game_id, call.from_user.id))
    if not game or game["status"] != "finished" or not participant:
        await call.answer("Узнать Санту можно после завершения игры.", show_alert=True)
        return
    if game["event_at"]:
        try:
            reveal_at = datetime.fromisoformat(game["event_at"])
            if reveal_at.tzinfo is None:
                reveal_at = reveal_at.astimezone()
            if datetime.now().astimezone() < reveal_at:
                await call.answer(
                    f"Раскрытие запланировано на {reveal_at.strftime('%d %m %y %H:%M')}. До этой даты имя Санты скрыто.",
                    show_alert=True
                )
                return
        except ValueError:
            await call.answer("Не удалось проверить дату раскрытия. Обратись к организатору.", show_alert=True)
            return
    row = await db_one(
        "SELECT a.giver_id,u.username,u.first_name FROM assignments a LEFT JOIN users u ON u.user_id=a.giver_id WHERE a.game_id=? AND a.receiver_id=?",
        (game_id, call.from_user.id)
    )
    if not row:
        await call.answer("Не удалось найти результат жеребьёвки.", show_alert=True)
        return
    santa = f"@{row['username']}" if row["username"] else (row["first_name"] or f"ID {row['giver_id']}")
    await call.message.answer(
        f"🎭 <b>Твой Тайный Санта раскрыт!</b>\n\nВ игре «{escape(game['title'])}» тебе подарок дарил(а): <b>{escape(santa)}</b>. 🎁"
    )
    await call.answer("Тайна раскрыта!")




def normalize_quest_answer(value: str) -> str:
    value = (value or "").casefold().strip().replace("ё", "е")
    return "".join(ch for ch in value if ch.isalnum())


async def ensure_quest_room(game_id: int):
    await db_exec(
        "INSERT OR IGNORE INTO quest_rooms(game_id,current_stage,status,created_at) VALUES(?,1,'active',?)",
        (game_id, now_iso())
    )


@dp.callback_query(F.data.startswith("questroom:"))
async def quest_room_open(call: CallbackQuery, state: FSMContext):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT title,status FROM games WHERE id=?", (game_id,))
    participant = await db_one("SELECT 1 FROM participants WHERE game_id=? AND user_id=?", (game_id, call.from_user.id))
    if not game or game["status"] not in ("drawn", "finished") or not participant:
        await call.answer("Квест-комната доступна участникам после жеребьёвки.", show_alert=True)
        return
    await ensure_quest_room(game_id)
    room = await db_one("SELECT current_stage,status FROM quest_rooms WHERE game_id=?", (game_id,))
    if not room or room["status"] == "completed" or int(room["current_stage"]) > len(QUEST_STAGES):
        await call.message.answer(f"🏁 <b>Квест-комната «{escape(game['title'])}» пройдена!</b> Все этапы открыты. Спасибо за командную игру!")
        await call.answer("Квест завершён.")
        return
    stage_no = int(room["current_stage"])
    stage = QUEST_STAGES[stage_no - 1]
    await state.clear()
    await state.update_data(quest_game_id=game_id, quest_stage=stage_no)
    await state.set_state(QuestRoom.answer)
    await call.message.answer(
        f"🧩 <b>Квест-комната · {escape(game['title'])}</b>\n"
        f"Этап {stage_no}/{len(QUEST_STAGES)}\n\n"
        f"❓ {escape(stage['question'])}\n\n"
        "Отправь ответ одним сообщением. Если нужна подсказка, напиши <code>подсказка</code>. Для выхода — /cancel."
    )
    await call.answer()


@dp.message(QuestRoom.answer, F.text, ~Command("cancel"))
async def quest_room_answer(message: Message, state: FSMContext):
    data = await state.get_data()
    game_id = int(data.get("quest_game_id", 0))
    requested_stage = int(data.get("quest_stage", 0))
    answer = (message.text or "").strip()
    game = await db_one("SELECT title,status FROM games WHERE id=?", (game_id,))
    participant = await db_one("SELECT 1 FROM participants WHERE game_id=? AND user_id=?", (game_id, message.from_user.id))
    if not game or game["status"] not in ("drawn", "finished") or not participant:
        await state.clear()
        await message.answer("Квест больше недоступен или ты не участник этой игры.")
        return
    await ensure_quest_room(game_id)
    room = await db_one("SELECT current_stage,status FROM quest_rooms WHERE game_id=?", (game_id,))
    if not room or room["status"] == "completed":
        await state.clear()
        await message.answer("🏁 Квест-комната уже пройдена!")
        return
    current_stage = int(room["current_stage"])
    if requested_stage != current_stage:
        await state.clear()
        await message.answer("🔓 Этап уже изменился. Открой квест-комнату снова, чтобы увидеть новый вопрос.")
        return
    stage = QUEST_STAGES[current_stage - 1]
    if normalize_quest_answer(answer) in ("подсказка", "hint"):
        await message.answer(f"💡 Подсказка: {escape(stage['hint'])}.\nТеперь отправь ответ.")
        return
    if not answer or len(answer) > 120:
        await message.answer("Отправь короткий ответ текстом.")
        return
    normalized = normalize_quest_answer(answer)
    correct = normalized in {normalize_quest_answer(x) for x in stage["answers"]}
    completed_all = False
    next_stage = current_stage
    attempts_left = 5
    async with open_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT current_stage,status FROM quest_rooms WHERE game_id=?", (game_id,))
        locked_room = await cur.fetchone()
        if not locked_room or locked_room["status"] != "active" or int(locked_room["current_stage"]) != current_stage:
            await db.rollback()
            await state.clear()
            await message.answer("Кто-то уже открыл следующий этап. Открой квест-комнату снова.")
            return
        cur = await db.execute("SELECT attempts,completed_at FROM quest_attempts WHERE game_id=? AND stage=? AND user_id=?", (game_id, current_stage, message.from_user.id))
        old = await cur.fetchone()
        attempts = int(old["attempts"]) if old else 0
        if old and old["completed_at"]:
            await db.rollback()
            await state.clear()
            await message.answer("Ты уже решил(а) этот этап. Открой квест-комнату, чтобы увидеть общий прогресс.")
            return
        if attempts >= 5:
            await db.rollback()
            await state.clear()
            await message.answer("На этом этапе у тебя закончились попытки. Попроси подсказку у команды или дождись следующего этапа.")
            return
        attempts += 1
        attempts_left = 5 - attempts
        await db.execute(
            """INSERT INTO quest_attempts(game_id,stage,user_id,attempts,last_answer,completed_at)
            VALUES(?,?,?,?,?,?) ON CONFLICT(game_id,stage,user_id) DO UPDATE SET
            attempts=excluded.attempts,last_answer=excluded.last_answer,
            completed_at=COALESCE(quest_attempts.completed_at,excluded.completed_at)""",
            (game_id, current_stage, message.from_user.id, attempts, answer[:120], now_iso() if correct else None)
        )
        if correct:
            next_stage = current_stage + 1
            completed_all = next_stage > len(QUEST_STAGES)
            await db.execute(
                "UPDATE quest_rooms SET current_stage=?,status=?,completed_at=? WHERE game_id=? AND current_stage=? AND status='active'",
                (next_stage, "completed" if completed_all else "active", now_iso() if completed_all else None, game_id, current_stage)
            )
            await db.execute(
                "UPDATE participants SET task_points=task_points+? WHERE game_id=? AND user_id=?",
                (QUEST_STAGE_POINTS, game_id, message.from_user.id)
            )
        await db.commit()
    if not correct:
        await message.answer(f"❌ Пока не получилось. Осталось попыток: {attempts_left}. Подсказка: напиши <code>подсказка</code>.")
        return
    await state.clear()
    score = await db_one("SELECT task_points FROM participants WHERE game_id=? AND user_id=?", (game_id, message.from_user.id))
    await message.answer(
        f"✅ Верно! Ты открыл(а) следующий этап и получил(а) +{QUEST_STAGE_POINTS} очков.\n"
        f"Твои очки в игре: <b>{score['task_points'] if score else QUEST_STAGE_POINTS}</b>."
    )
    participant_rows = await db_all("SELECT user_id FROM participants WHERE game_id=?", (game_id,))
    if completed_all:
        announcement = f"🏁 <b>Команда прошла квест-комнату «{escape(game['title'])}»!</b> Все этапы открыты. Спасибо за совместную игру!"
    else:
        announcement = f"🔓 <b>Открыт этап {next_stage}/{len(QUEST_STAGES)} в квест-комнате «{escape(game['title'])}»!</b> Заходи за новой загадкой."
    for row in participant_rows:
        if int(row["user_id"]) == message.from_user.id:
            continue
        try:
            await bot.send_message(int(row["user_id"]), announcement)
        except TelegramAPIError:
            pass


@dp.callback_query(F.data.startswith("mytask:"))
async def show_my_task(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT title,status,event_at FROM games WHERE id=?", (game_id,))
    participant = await db_one("SELECT 1 FROM participants WHERE game_id=? AND user_id=?", (game_id, call.from_user.id))
    if not game or game["status"] not in ("drawn", "finished") or not participant:
        await call.answer("Личное задание доступно участникам после жеребьёвки.", show_alert=True)
        return
    await ensure_game_tasks(game_id)
    task = await db_one("SELECT * FROM game_tasks WHERE game_id=? AND user_id=?", (game_id, call.from_user.id))
    if not task:
        await call.answer("Задание не найдено. Попробуй ещё раз.", show_alert=True)
        return
    reveal_at = await game_reveal_datetime(game_id)
    expired = bool(reveal_at and datetime.now().astimezone() >= reveal_at)
    kb = InlineKeyboardBuilder()
    if task["status"] != "completed" and not expired:
        kb.button(text=f"✅ Выполнено · +{task['reward_points']} очков", callback_data=f"taskdone:{game_id}", style="primary")
    kb.button(text="🏆 Посмотреть таблицу очков", callback_data=f"taskboard:{game_id}", style="primary")
    kb.adjust(2)
    state_text = "✅ Выполнено" if task["status"] == "completed" else ("⌛ Приём заданий закрыт по дате раскрытия" if expired else "⏳ Ещё не отмечено")
    own = await db_one("SELECT task_points FROM participants WHERE game_id=? AND user_id=?", (game_id, call.from_user.id))
    await call.message.answer(
        f"🔐 <b>Твоя секретная миссия · {escape(game['title'])}</b>\n\n"
        f"{escape(task['task_text'])}\n\n"
        f"Статус: {state_text}\nНаграда: <b>{task['reward_points']} очков</b>\n"
        f"Твои очки в этой игре: <b>{own['task_points'] if own else 0}</b>\n\n"
        "Выполни миссию и нажми кнопку ниже. За одну миссию баллы начисляются только один раз.",
        reply_markup=kb.as_markup()
    )
    await call.answer()


@dp.callback_query(F.data.startswith("taskdone:"))
async def complete_my_task(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    async with open_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT status,event_at FROM games WHERE id=?", (game_id,))
        game = await cur.fetchone()
        cur = await db.execute("SELECT reward_points,status FROM game_tasks WHERE game_id=? AND user_id=?", (game_id, call.from_user.id))
        task = await cur.fetchone()
        cur = await db.execute("SELECT 1 FROM participants WHERE game_id=? AND user_id=?", (game_id, call.from_user.id))
        participant = await cur.fetchone()
        if not game or game["status"] not in ("drawn", "finished") or not task or not participant:
            await db.rollback()
            await call.answer("Не удалось подтвердить задание для этой игры.", show_alert=True)
            return
        if game["event_at"]:
            try:
                reveal_at = datetime.fromisoformat(game["event_at"])
                if reveal_at.tzinfo is None:
                    reveal_at = reveal_at.astimezone()
                if datetime.now().astimezone() >= reveal_at:
                    await db.rollback()
                    await call.answer("Дата раскрытия наступила. Приём заданий закрыт.", show_alert=True)
                    return
            except ValueError:
                await db.rollback()
                await call.answer("Не удалось проверить дату раскрытия. Обратись к организатору.", show_alert=True)
                return
        cur = await db.execute(
            "UPDATE game_tasks SET status='completed',completed_at=? WHERE game_id=? AND user_id=? AND status='assigned'",
            (now_iso(), game_id, call.from_user.id)
        )
        if cur.rowcount != 1:
            await db.rollback()
            await call.answer("Это задание уже отмечено. Повторно очки не начисляются.", show_alert=True)
            return
        await db.execute(
            "UPDATE participants SET task_points=task_points+? WHERE game_id=? AND user_id=?",
            (task["reward_points"], game_id, call.from_user.id)
        )
        cur = await db.execute("SELECT task_points FROM participants WHERE game_id=? AND user_id=?", (game_id, call.from_user.id))
        total_points = (await cur.fetchone())[0]
        await db.commit()
    await call.answer(f"+{task['reward_points']} очков!", show_alert=True)
    await call.message.answer(f"🏆 Задание отмечено как выполненное! Твой результат в этой игре: <b>{total_points} очков</b>.")


@dp.callback_query(F.data.startswith("taskboard:"))
async def show_taskboard(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT title,status FROM games WHERE id=?", (game_id,))
    participant = await db_one("SELECT 1 FROM participants WHERE game_id=? AND user_id=?", (game_id, call.from_user.id))
    if not game or game["status"] not in ("drawn", "finished") or not participant:
        await call.answer("Таблица очков доступна участникам после жеребьёвки.", show_alert=True)
        return
    await ensure_game_tasks(game_id)
    rows = await db_all(
        """SELECT p.user_id,p.task_points,u.username,u.first_name,t.status AS task_status
        FROM participants p LEFT JOIN users u ON u.user_id=p.user_id
        LEFT JOIN game_tasks t ON t.game_id=p.game_id AND t.user_id=p.user_id
        WHERE p.game_id=? ORDER BY p.task_points DESC,p.joined_at ASC LIMIT 30""",
        (game_id,)
    )
    lines = [f"🏆 <b>Очки заданий · {escape(game['title'])}</b>", ""]
    for index, row in enumerate(rows, 1):
        name = f"@{row['username']}" if row["username"] else (row["first_name"] or f"Участник {row['user_id']}")
        marker = "✅" if row["task_status"] == "completed" else "🎯"
        lines.append(f"{index}. {marker} {escape(name)} — <b>{row['task_points']}</b>")
    own = await db_one("SELECT task_points FROM participants WHERE game_id=? AND user_id=?", (game_id, call.from_user.id))
    lines.append(f"\nТвой результат: <b>{own['task_points'] if own else 0} очков</b>.")
    lines.append("\nОчки действуют только внутри этой игры и не списываются как реферальные баллы.")
    await call.message.answer("\n".join(lines))
    await call.answer()


@dp.callback_query(F.data.startswith("giftproblem:"))
async def gift_problem_start(call: CallbackQuery, state: FSMContext):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT title,status,owner_id FROM games WHERE id=?", (game_id,))
    recipient = await db_one(
        "SELECT 1 FROM assignments WHERE game_id=? AND receiver_id=?",
        (game_id, call.from_user.id)
    )
    if not game or game["status"] not in ("drawn", "finished") or not recipient:
        await call.answer("Пожаловаться можно только на подарок, который ты должен был получить.", show_alert=True)
        return
    existing = await db_one(
        "SELECT id FROM gift_reports WHERE game_id=? AND user_id=? AND status='open' ORDER BY id DESC LIMIT 1",
        (game_id, call.from_user.id)
    )
    if existing:
        await call.answer("У тебя уже есть открытое обращение по этой игре.", show_alert=True)
        return
    await state.clear()
    await state.update_data(game_id=game_id)
    await state.set_state(GiftProblem.details)
    await call.message.answer(
        f"🚨 <b>Подарок не пришёл — {escape(game['title'])}</b>\n\n"
        "Опиши, что произошло. Сообщение получит организатор игры. Не указывай чужие пароли или личные данные."
    )
    await call.answer()


@dp.message(GiftProblem.details, F.text, ~Command("cancel"))
async def gift_problem_send(message: Message, state: FSMContext):
    details = (message.text or "").strip()
    if not details or len(details) > 1500:
        await message.answer("Опиши проблему текстом до 1500 символов.")
        return
    data = await state.get_data()
    game = await db_one("SELECT title,owner_id FROM games WHERE id=?", (data["game_id"],))
    assignment = await db_one(
        "SELECT 1 FROM assignments WHERE game_id=? AND receiver_id=?",
        (data["game_id"], message.from_user.id)
    )
    if not game or not assignment:
        await state.clear()
        await message.answer("Не удалось подтвердить игру. Открой карточку игры и попробуй снова.")
        return
    cur_id = None
    async with open_db() as db:
        cur = await db.execute(
            "INSERT INTO gift_reports(game_id,user_id,details,status,created_at) VALUES(?,?,?,'open',?)",
            (data["game_id"], message.from_user.id, details, now_iso())
        )
        cur_id = cur.lastrowid
        await db.commit()
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Отметить решённым", callback_data=f"problemresolve:{cur_id}", style="primary")
    kb.adjust(2)
    user_tag = f"@{message.from_user.username}" if message.from_user.username else message.from_user.full_name
    notice = (
        "🚨 <b>Сообщение: подарок не пришёл</b>\n"
        f"Игра: <b>{escape(game['title'])}</b> (#{data['game_id']})\n"
        f"Участник: {escape(user_tag)} · ID <code>{message.from_user.id}</code>\n\n"
        f"{escape(details)}\n\n"
        "Когда вопрос решён, нажми кнопку ниже."
    )
    notified = False
    try:
        await bot.send_message(game["owner_id"], notice, reply_markup=kb.as_markup())
        notified = True
    except TelegramAPIError as exc:
        log.warning("Could not notify game owner about gift report %s: %s", cur_id, exc)
        await notify_owners(notice, reply_markup=kb.as_markup())
    await state.clear()
    await message.answer(
        "✅ Обращение сохранено и передано организатору." if notified
        else "✅ Обращение сохранено. Не удалось написать организатору напрямую, уведомление передано владельцам бота."
    )


@dp.callback_query(F.data.startswith("problemresolve:"))
async def gift_problem_resolve(call: CallbackQuery):
    report_id = int(call.data.split(":", 1)[1])
    report = await db_one(
        "SELECT r.*,g.owner_id,g.title FROM gift_reports r JOIN games g ON g.id=r.game_id WHERE r.id=?",
        (report_id,)
    )
    if not report:
        await call.answer("Обращение не найдено.", show_alert=True)
        return
    if call.from_user.id != report["owner_id"] and not is_owner(call.from_user.id):
        await call.answer("Отметить обращение решённым может только организатор.", show_alert=True)
        return
    if report["status"] != "open":
        await call.answer("Обращение уже закрыто.", show_alert=True)
        return
    await db_exec(
        "UPDATE gift_reports SET status='resolved',resolved_at=?,resolved_by=? WHERE id=? AND status='open'",
        (now_iso(), call.from_user.id, report_id)
    )
    try:
        await bot.send_message(
            report["user_id"],
            f"✅ Организатор обновил статус твоего обращения по игре «{escape(report['title'])}»: вопрос отмечен как решённый."
        )
    except TelegramAPIError:
        pass
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except TelegramAPIError:
        pass
    await call.answer("Обращение закрыто.")
    await call.message.answer("✅ Обращение отмечено как решённое.")


@dp.callback_query(F.data.startswith("gamestats:"))
async def game_stats_callback(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT * FROM games WHERE id=?", (game_id,))
    if not game:
        await call.answer("Игра не найдена.", show_alert=True)
        return
    if call.from_user.id != game["owner_id"] and not is_owner(call.from_user.id):
        await call.answer("Статистика доступна организатору.", show_alert=True)
        return
    if game["status"] not in ("drawn", "finished", "admin_ended"):
        await call.answer("Статистика подарков появится после жеребьёвки.", show_alert=True)
        return
    participants = await db_one("SELECT COUNT(*) n FROM participants WHERE game_id=?", (game_id,))
    sent = await db_one("SELECT COUNT(*) n FROM gift_orders WHERE game_id=? AND delivery_status='delivered'", (game_id,))
    paid = await db_one("SELECT COALESCE(SUM(price_stars),0) n FROM gift_orders WHERE game_id=? AND payment_status='paid'", (game_id,))
    paid_count = await db_one("SELECT COUNT(*) n FROM gift_orders WHERE game_id=? AND payment_status='paid'", (game_id,))
    refunded_count = await db_one("SELECT COUNT(*) n FROM gift_orders WHERE game_id=? AND payment_status='refunded'", (game_id,))
    delivery_unknown = await db_one("SELECT COUNT(*) n FROM gift_orders WHERE game_id=? AND delivery_status IN ('failed','unknown') AND payment_status='paid'", (game_id,))
    received = await db_one("SELECT COUNT(*) n FROM participants WHERE game_id=? AND received=1", (game_id,))
    reports = await db_one("SELECT COUNT(*) n FROM gift_reports WHERE game_id=? AND status='open'", (game_id,))
    reviews = await db_one("SELECT COUNT(*) n,COALESCE(AVG(rating),0) avg FROM game_reviews WHERE game_id=?", (game_id,))
    free_sent = await db_one("SELECT COUNT(*) n FROM gift_orders WHERE game_id=? AND delivery_status='delivered' AND gift_id LIKE 'free:%'", (game_id,))
    paid_sent = await db_one("SELECT COUNT(*) n FROM gift_orders WHERE game_id=? AND delivery_status='delivered' AND gift_id NOT LIKE 'free:%'", (game_id,))
    text = (
        f"📊 <b>Статистика игры «{escape(game['title'])}»</b>\n\n"
        f"👥 Участников: <b>{participants['n']}</b>\n"
        f"💳 Заказов с подтверждённой оплатой: <b>{paid_count['n']}</b>\n"
        f"↩️ Возвращено заказов: <b>{refunded_count['n']}</b>\n"
        f"📦 Доставка подтверждена: <b>{sent['n']}</b>\n"
        f"⚠️ Оплаченных заказов с ошибкой/неясной доставкой: <b>{delivery_unknown['n']}</b>\n"
        f"　⭐ Telegram-подарков доставлено: {paid_sent['n']}\n"
        f"　💝 Бесплатных подарков: {free_sent['n']}\n"
        f"📬 Получение подтвердили: <b>{received['n']}/{participants['n']}</b>\n"
        f"🚨 Открытых обращений: <b>{reports['n']}</b>\n"
        f"💳 Потрачено Stars по отправленным/оплаченным заказам: <b>{paid['n']}</b> ⭐\n"
        f"⭐ Отзывов: <b>{reviews['n']}</b> · Средняя оценка: <b>{float(reviews['avg']):.1f}/5</b>"
    )
    await call.message.answer(text)
    await call.answer()


@dp.callback_query(F.data.startswith("rategame:"))
async def rate_game_start(call: CallbackQuery, state: FSMContext):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT title,status FROM games WHERE id=?", (game_id,))
    participant = await db_one("SELECT 1 FROM participants WHERE game_id=? AND user_id=?", (game_id, call.from_user.id))
    if not game or game["status"] != "finished" or not participant:
        await call.answer("Оценить можно только завершённую игру, в которой ты участвовал(а).", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    for rating in range(1, 6):
        kb.button(text=f"{rating} ⭐", callback_data=f"ratepick:{game_id}:{rating}", style="primary")
    kb.adjust(3, 2)
    await call.message.answer(f"⭐ <b>Оцени игру «{escape(game['title'])}»</b>\nВыбери оценку от 1 до 5:", reply_markup=kb.as_markup())
    await call.answer()


@dp.callback_query(F.data.startswith("ratepick:"))
async def rate_game_pick(call: CallbackQuery, state: FSMContext):
    _, game_id_raw, rating_raw = call.data.split(":")
    game_id, rating = int(game_id_raw), int(rating_raw)
    game = await db_one("SELECT title,status FROM games WHERE id=?", (game_id,))
    participant = await db_one("SELECT 1 FROM participants WHERE game_id=? AND user_id=?", (game_id, call.from_user.id))
    if not game or game["status"] != "finished" or not participant or rating not in range(1, 6):
        await call.answer("Эту оценку сейчас нельзя сохранить.", show_alert=True)
        return
    await db_exec(
        "INSERT INTO game_reviews(game_id,user_id,rating,review,created_at) VALUES(?,?,?,'',?) "
        "ON CONFLICT(game_id,user_id) DO UPDATE SET rating=excluded.rating,review='',created_at=excluded.created_at",
        (game_id, call.from_user.id, rating, now_iso())
    )
    await state.update_data(game_id=game_id, rating=rating)
    await state.set_state(GameReview.text)
    await call.message.answer("✍️ Напиши короткий отзыв об игре или отправь /skip, чтобы сохранить только оценку.")
    await call.answer("Оценка сохранена")


@dp.message(GameReview.text, F.text, ~Command("cancel"))
async def game_review_save(message: Message, state: FSMContext):
    review = (message.text or "").strip()
    if review.lower() == "/skip":
        review = ""
    if len(review) > 1000:
        await message.answer("Отзыв слишком длинный. Максимум 1000 символов.")
        return
    data = await state.get_data()
    await db_exec(
        "UPDATE game_reviews SET review=? WHERE game_id=? AND user_id=?",
        (review, data["game_id"], message.from_user.id)
    )
    game = await db_one("SELECT title,owner_id FROM games WHERE id=?", (data["game_id"],))
    await state.clear()
    await message.answer("✅ Спасибо! Твоя оценка сохранена.")
    if game and review:
        try:
            await bot.send_message(
                game["owner_id"],
                f"⭐ Новый отзыв по игре «{escape(game['title'])}»: {data['rating']}/5\n\n{escape(review)}"
            )
        except TelegramAPIError:
            pass


@dp.callback_query(F.data.startswith("repeatgame:"))
async def repeat_game_start(call: CallbackQuery, state: FSMContext):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT * FROM games WHERE id=?", (game_id,))
    if not game or (game["owner_id"] != call.from_user.id and not is_owner(call.from_user.id)):
        await call.answer("Повторить игру может только её организатор.", show_alert=True)
        return
    if game["status"] not in ("finished", "cancelled", "admin_ended"):
        await call.answer("Повторить можно завершённую, отменённую или остановленную администратором игру.", show_alert=True)
        return
    await state.clear()
    await state.update_data(source_game_id=game_id)
    await state.set_state(RepeatGame.event_date)
    await call.message.answer(
        f"🔁 <b>Повтор игры «{escape(game['title'])}»</b>\n\n"
        "Настройки, бюджет и описание будут скопированы. Участники и жеребьёвка — нет: новая игра начнётся с чистого списка.\n"
        "Укажи обязательную новую дату раскрытия (ДД ММ ГГ или ДД ММ ГГ ЧЧ:ММ).",
        reply_markup=flow_cancel_keyboard()
    )
    await call.answer()


@dp.message(RepeatGame.event_date, F.text, ~Command("cancel"))
async def repeat_game_create(message: Message, state: FSMContext):
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("Дата раскрытия обязательна. Пример: 25 12 26 18:00 или 25 12 26.")
        return
    dt = parse_date(raw)
    if not dt:
        await message.answer("Не понял дату. Пример: 25 12 26 18:00 или 25 12 26.")
        return
    if dt < datetime.now().astimezone():
        await message.answer("Дата уже прошла. Укажи будущую дату раскрытия.")
        return
    event_at = dt.isoformat(timespec="minutes")
    data = await state.get_data()
    source = await db_one("SELECT * FROM games WHERE id=?", (data["source_game_id"],))
    if not source or (source["owner_id"] != message.from_user.id and not is_owner(message.from_user.id)):
        await state.clear()
        await message.answer("Не удалось найти исходную игру или подтвердить права организатора.")
        return
    code = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(8))
    title = source["title"]
    if len(title) > 61:
        title = title[:61].rstrip()
    title = f"{title} (повтор)"
    async with open_db() as db:
        cur = await db.execute(
            "INSERT INTO games(code,owner_id,title,budget,event_at,description,created_at) VALUES(?,?,?,?,?,?,?)",
            (code, message.from_user.id, title, source["budget"], event_at, source["description"], now_iso())
        )
        new_game_id = cur.lastrowid
        await db.execute(
            "INSERT INTO participants(game_id,user_id,wishlist,joined_at) VALUES(?,?,?,?)",
            (new_game_id, message.from_user.id, "", now_iso())
        )
        await db.commit()
    await state.clear()
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=join_{code}"
    new_game = await db_one("SELECT * FROM games WHERE id=?", (new_game_id,))
    await message.answer(
        "✅ <b>Новая игра создана на основе предыдущей!</b>\n\n"
        + await game_card(new_game, message.from_user.id)
        + f"\n\n🔗 <b>Новая ссылка-приглашение:</b>\n<code>{link}</code>\n\n"
        "Список участников пустой — пригласи друзей заново.",
        reply_markup=main_menu(message.from_user.id)
    )
    await message.answer(
        "⚙️ <b>Управление новой игрой</b>",
        reply_markup=game_keyboard(new_game_id, code, "open", True, True)
    )


async def build_admin_stats_text() -> str:
    users_total = len(await broadcast_recipient_ids(include_banned=True, include_unreachable=True))
    games = await db_one("SELECT COUNT(*) AS n FROM games")
    active = await db_one("SELECT COUNT(*) AS n FROM games WHERE status IN ('open','closed','drawn')")
    registration = await db_one("SELECT COUNT(*) AS n FROM games WHERE status='open'")
    closed_registration = await db_one("SELECT COUNT(*) AS n FROM games WHERE status='closed'")
    in_progress = await db_one("SELECT COUNT(*) AS n FROM games WHERE status='drawn'")
    finished = await db_one("SELECT COUNT(*) AS n FROM games WHERE status='finished'")
    cancelled = await db_one("SELECT COUNT(*) AS n FROM games WHERE status='cancelled'")
    admin_ended = await db_one("SELECT COUNT(*) AS n FROM games WHERE status='admin_ended'")
    banned = await db_one("SELECT COUNT(*) AS n FROM user_bans")
    unreachable = await db_one("SELECT COUNT(*) AS n FROM broadcast_unreachable_users")
    tickets = await db_one("SELECT COUNT(*) AS n FROM support_tickets WHERE status IN ('open','answered','delivery_issue')")
    community_events = await db_one("SELECT COUNT(*) AS n FROM community_events WHERE status='published'")
    return (
        "📊 <b>Общая статистика «Тайного Санты»</b>\n\n"
        f"👤 Всего известных пользователей: <b>{users_total}</b>\n"
        f"  • В чёрном списке: {banned['n']}\n"
        f"  • Чат недоступен: {unreachable['n']}\n"
        f"🎄 Всего игр: <b>{games['n']}</b>\n"
        f"🟢 Активных игр: <b>{active['n']}</b>\n"
        f"  • Регистрация открыта: {registration['n']}\n"
        f"  • Регистрация закрыта: {closed_registration['n']}\n"
        f"  • Жеребьёвка проведена: {in_progress['n']}\n"
        f"🏁 Завершённых игр: {finished['n']}\n"
        f"🛑 Отменённых игр: {cancelled['n']}\n"
        f"⛔ Завершено администратором: {admin_ended['n']}\n"
        f"🎉 Опубликованных ивентов: {community_events['n']}\n"
        f"🆘 Нерешённых обращений в поддержке: {tickets['n']}"
    )


@dp.message(F.text == "🛠 Админ-панель")
async def admin_panel(message: Message):
    if not is_owner(message.from_user.id):
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="📊 Обновить статистику", callback_data="adminstats:refresh", style="primary")
    kb.button(text="🎮 Активные игры", callback_data="admingames:list", style="primary")
    kb.button(text="📚 Все игры", callback_data="admingames:all:0", style="primary")
    kb.button(text="👥 Все пользователи", callback_data="adminusers:0", style="primary")
    kb.button(text="🔎 Найти пользователя", callback_data="adminsearch:start", style="primary")
    kb.button(text="🚨 Жалобы на подарки", callback_data="adminproblems:list", style="primary")
    kb.button(text="🆘 Обращения поддержки", callback_data="adminsupport:list", style="primary")
    kb.button(text="📈 Активность за 7 дней", callback_data="adminactivity:show", style="primary")
    kb.button(text="🧩 Проверка игр", callback_data="admingamecheck:show", style="primary")
    kb.button(text="🎉 Модерация ивентов", callback_data="adminevents:list:0", style="primary")
    kb.button(text="🗄 Диагностика базы", callback_data="admindbinfo:show", style="primary")
    kb.adjust(2)
    await message.answer(
        "🛠 <b>Админ-панель</b>\n\n"
        + await build_admin_stats_text()
        + "\n\nКоманды:\n/adminstats — статистика\n/adminusers — пользователи\n"
        "/finduser — поиск по ID или username\n/activity — график активности\n"
        "/broadcast — рассылка\n/games — активные игры\n/allgames — все игры и управление ими\n/giftorders — заказы подарков\n"
        "/supporttickets — обращения техподдержки",
        reply_markup=kb.as_markup()
    )


@dp.message(Command("adminevents"))
async def admin_events_command(message: Message):
    if not is_owner(message.from_user.id):
        return
    # Use a compact synthetic callback-independent renderer.
    total_row = await db_one("SELECT COUNT(*) AS n FROM community_events WHERE status='published'")
    total = int(total_row["n"])
    rows = await db_all(
        "SELECT id,user_id,username,first_name,body,created_at FROM community_events WHERE status='published' ORDER BY id DESC LIMIT 10"
    )
    if not rows:
        await message.answer("🎉 Активных публикаций пока нет.")
        return
    lines = [f"🎉 <b>Модерация ивентов</b> · активных: {total}\n"]
    kb = InlineKeyboardBuilder()
    for row in rows:
        lines.append(f"<b>#{row['id']}</b> · {event_author_label(row)} · ID <code>{row['user_id']}</code>\n{event_preview(row['body'], 180)}")
        kb.button(text=f"🗑 Удалить #{row['id']}", callback_data=f"adminevents:delete:{row['id']}:0", style="danger")
    kb.adjust(2)
    await message.answer("\n\n────────────\n\n".join(lines), reply_markup=kb.as_markup())


@dp.message(Command("adminstats"))
async def admin_stats(message: Message):
    if not is_owner(message.from_user.id):
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="🔄 Обновить", callback_data="adminstats:refresh", style="primary")
    kb.adjust(2)
    await message.answer(await build_admin_stats_text(), reply_markup=kb.as_markup())


@dp.callback_query(F.data == "adminstats:refresh")
async def admin_stats_refresh(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    try:
        await call.message.edit_text(await build_admin_stats_text(), reply_markup=call.message.reply_markup)
    except TelegramBadRequest:
        pass
    await call.answer("Статистика обновлена.")


@dp.callback_query(F.data == "adminsupport:list")
async def admin_support_list_callback(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    rows = await db_all(
        "SELECT id,user_id,first_name,details,status,created_at FROM support_tickets "
        "WHERE status IN ('open','answered','delivery_issue') ORDER BY id DESC LIMIT 20"
    )
    if not rows:
        await call.message.answer("🆘 Активных обращений в техподдержку нет.")
    else:
        for row in rows:
            kb = InlineKeyboardBuilder()
            kb.button(text="✉️ Ответить", callback_data=f"supportreply:{row['id']}", style="primary")
            kb.button(text="✅ Закрыть", callback_data=f"supportclose:{row['id']}", style="primary")
            kb.adjust(2)
            await call.message.answer(
                f"🆘 <b>Обращение №{row['id']}</b>\n"
                f"Пользователь: {escape(row['first_name'])} · ID <code>{row['user_id']}</code>\n"
                f"Статус: {escape(row['status'])} · {escape(format_event_date(row['created_at']))}\n\n"
                f"{escape(row['details'])}",
                reply_markup=kb.as_markup()
            )
    await call.answer()


async def build_admin_users_page(offset: int = 0):
    all_ids = await broadcast_recipient_ids(include_banned=True, include_unreachable=True)
    stored_rows = await db_all(
        """SELECT u.user_id,u.username,u.first_name,u.created_at,
        CASE WHEN b.user_id IS NULL THEN 0 ELSE 1 END AS banned,
        CASE WHEN x.user_id IS NULL THEN 0 ELSE 1 END AS unreachable
        FROM users u LEFT JOIN user_bans b ON b.user_id=u.user_id
        LEFT JOIN broadcast_unreachable_users x ON x.user_id=u.user_id
        ORDER BY u.created_at DESC,u.user_id DESC"""
    )
    by_id = {int(row["user_id"]): dict(row) for row in stored_rows}
    for user_id in all_ids:
        if user_id not in by_id:
            ban = await db_one("SELECT 1 FROM user_bans WHERE user_id=?", (user_id,))
            by_id[user_id] = {
                "user_id": user_id, "username": None,
                "first_name": "Исторический пользователь",
                "created_at": "", "banned": int(bool(ban)),
                "unreachable": int(bool(await db_one("SELECT 1 FROM broadcast_unreachable_users WHERE user_id=?", (user_id,)))),
            }
    rows_all = list(by_id.values())
    stored_ids = {int(row["user_id"]) for row in stored_rows}
    rows_all.sort(key=lambda row: (
        1 if int(row["user_id"]) in stored_ids else 0,
        str(row.get("created_at") or ""),
        int(row["user_id"]),
    ), reverse=True)
    total = len(rows_all)
    offset = max(0, min(int(offset), max(0, total - 1)))
    rows = rows_all[offset:offset + 10]
    kb = InlineKeyboardBuilder()
    for row in rows:
        name = f"@{row['username']}" if row["username"] else (row["first_name"] or "Без имени")
        flag = (" 🚫" if row["banned"] else "") + (" ⚠️" if row.get("unreachable") else "")
        kb.button(text=f"{name[:22]} · {row['user_id']}{flag}", callback_data=f"adminuser:{row['user_id']}:{offset}", style="primary")
    if offset > 0:
        kb.button(text="⬅️ Назад", callback_data=f"adminusers:{max(0, offset - 10)}", style="primary")
    if offset + 10 < total:
        kb.button(text="Вперёд ➡️", callback_data=f"adminusers:{offset + 10}", style="primary")
    kb.adjust(2)
    return rows, total, kb.as_markup()


async def send_admin_users_page(message_or_call, offset: int = 0, edit: bool = False):
    rows, total, markup = await build_admin_users_page(offset)
    if not rows:
        body = "👥 Список пользователей пока пуст."
    else:
        body = f"👥 <b>Пользователи</b> · всего: {total}\nПоказаны записи {offset + 1}–{offset + len(rows)}.\n\n"
        body += "\n".join(
            f"• {escape('@' + r['username'] if r['username'] else (r['first_name'] or 'Без имени'))} · <code>{r['user_id']}</code>"
            + (" · 🚫 заблокирован" if r["banned"] else "")
            + (" · ⚠️ чат недоступен для рассылки" if r.get("unreachable") else "")
            for r in rows
        )
    if edit:
        try:
            await message_or_call.message.edit_text(body, reply_markup=markup)
        except TelegramBadRequest:
            await message_or_call.message.answer(body, reply_markup=markup)
        await message_or_call.answer()
    else:
        await message_or_call.answer(body, reply_markup=markup)


@dp.message(Command("adminusers"))
async def admin_users_command(message: Message):
    if not is_owner(message.from_user.id):
        return
    await send_admin_users_page(message, 0)


@dp.callback_query(F.data.startswith("adminusers:"))
async def admin_users_page_callback(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    offset = int(call.data.split(":", 1)[1])
    await send_admin_users_page(call, offset, edit=True)


async def show_admin_user(message_or_call, target_id: int, offset: int = 0, edit: bool = False):
    user = await db_one(
        """SELECT u.*,b.reason AS ban_reason,b.banned_at,
        x.reason AS unreachable_reason,x.updated_at AS unreachable_at
        FROM users u LEFT JOIN user_bans b ON b.user_id=u.user_id
        LEFT JOIN broadcast_unreachable_users x ON x.user_id=u.user_id
        WHERE u.user_id=?""",
        (target_id,)
    )
    if not user:
        known_ids = await broadcast_recipient_ids(include_banned=True, include_unreachable=True)
        if target_id not in known_ids:
            text = f"Пользователь ID {target_id} не найден в базе активности."
            if edit:
                await message_or_call.message.edit_text(text)
                await message_or_call.answer()
            else:
                await message_or_call.answer(text)
            return
        ban = await db_one("SELECT reason,banned_at FROM user_bans WHERE user_id=?", (target_id,))
        unreachable = await db_one("SELECT reason,updated_at FROM broadcast_unreachable_users WHERE user_id=?", (target_id,))
        user = {
            "user_id": target_id, "username": None,
            "first_name": "Исторический пользователь", "created_at": "",
            "ban_reason": ban["reason"] if ban else "",
            "banned_at": ban["banned_at"] if ban else None,
            "unreachable_reason": unreachable["reason"] if unreachable else "",
            "unreachable_at": unreachable["updated_at"] if unreachable else None,
        }
    created = await db_one("SELECT COUNT(*) AS n FROM games WHERE owner_id=?", (target_id,))
    participated = await db_one("SELECT COUNT(*) AS n FROM participants WHERE user_id=?", (target_id,))
    reports = await db_one("SELECT COUNT(*) AS n FROM gift_reports WHERE user_id=?", (target_id,))
    tickets = await db_one("SELECT COUNT(*) AS n FROM support_tickets WHERE user_id=?", (target_id,))
    history = await db_all(
        """SELECT g.id,g.title,g.status,g.created_at,
        CASE WHEN g.owner_id=? THEN 'Организатор' ELSE 'Участник' END AS role
        FROM games g WHERE g.owner_id=? OR EXISTS(
          SELECT 1 FROM participants p WHERE p.game_id=g.id AND p.user_id=?
        ) ORDER BY g.id DESC LIMIT 10""",
        (target_id, target_id, target_id)
    )
    username = f"@{user['username']}" if user["username"] else "не указан"
    body = (
        "👤 <b>Карточка пользователя</b>\n\n"
        f"Имя: {escape(user['first_name'])}\nUsername: {escape(username)}\n"
        f"ID: <code>{target_id}</code>\nРегистрация: {escape(format_event_date(user['created_at'])) if user['created_at'] else 'дата неизвестна'}\n\n"
        f"🎄 Создал игр: <b>{created['n']}</b>\n"
        f"👥 Участвовал в играх: <b>{participated['n']}</b>\n"
        f"🚨 Жалоб от пользователя: <b>{reports['n']}</b>\n"
        f"🆘 Обращений в поддержку: <b>{tickets['n']}</b>\n"
    )
    if user["banned_at"]:
        body += f"\n🚫 <b>Заблокирован</b> · {escape(format_event_date(user['banned_at']))}\nПричина: {escape(user['ban_reason']) or 'не указана'}\n"
    if user["unreachable_reason"]:
        body += f"\n⚠️ <b>Чат недоступен для рассылки</b> · {escape(format_event_date(user['unreachable_at']))}\nПричина: {escape(user['unreachable_reason'])}\n"
    body += "\n<b>Последние игры:</b>\n"
    if history:
        body += "\n".join(
            f"• #{r['id']} {escape(r['title'])} — {status_label(r['status'])} ({r['role']})"
            for r in history
        )
    else:
        body += "Пока нет игр."
    kb = InlineKeyboardBuilder()
    if user["banned_at"]:
        kb.button(text="🔓 Разблокировать", callback_data=f"adminunban:{target_id}:{offset}", style="primary")
    else:
        kb.button(text="🚫 Заблокировать", callback_data=f"adminbanask:{target_id}:{offset}", style="primary")
    kb.button(text="⬅️ К списку пользователей", callback_data=f"adminusers:{offset}", style="primary")
    kb.adjust(2)
    if edit:
        try:
            await message_or_call.message.edit_text(body, reply_markup=kb.as_markup())
        except TelegramBadRequest:
            await message_or_call.message.answer(body, reply_markup=kb.as_markup())
        await message_or_call.answer()
    else:
        await message_or_call.answer(body, reply_markup=kb.as_markup())


@dp.callback_query(F.data.startswith("adminuser:"))
async def admin_user_card_callback(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    _, user_raw, offset_raw = call.data.split(":", 2)
    await show_admin_user(call, int(user_raw), int(offset_raw), edit=True)


@dp.callback_query(F.data.startswith("adminbanask:"))
async def admin_ban_ask(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    _, user_raw, offset_raw = call.data.split(":", 2)
    target_id = int(user_raw)
    if is_owner(target_id):
        await call.answer("Нельзя блокировать владельца бота.", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="Да, заблокировать", callback_data=f"adminbanconfirm:{target_id}:{offset_raw}", style="primary")
    kb.button(text="Отмена", callback_data=f"adminuser:{target_id}:{offset_raw}", style="primary")
    kb.adjust(2)
    await call.message.answer(f"🚫 Заблокировать пользователя <code>{target_id}</code>? Он потеряет доступ к боту, но история и покупки сохранятся.", reply_markup=kb.as_markup())
    await call.answer()


@dp.callback_query(F.data.startswith("adminbanconfirm:"))
async def admin_ban_confirm(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    _, user_raw, offset_raw = call.data.split(":", 2)
    target_id = int(user_raw)
    if is_owner(target_id):
        await call.answer("Нельзя блокировать владельца.", show_alert=True)
        return
    ended_owned_games = []
    ended_owned_waitlists = []
    promoted_users = []
    affected_drawn_games = []
    async with open_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        await db.execute(
            "INSERT INTO user_bans(user_id,reason,banned_at,banned_by) VALUES(?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET reason=excluded.reason,banned_at=excluded.banned_at,banned_by=excluded.banned_by",
            (target_id, "Блокировка владельцем бота", now_iso(), call.from_user.id)
        )
        await db.execute(
            "UPDATE gift_orders SET status='cancelled',payment_status='cancelled',delivery_status='cancelled',checkout_lock_at=NULL,"
            "delivery_error='Покупатель заблокирован владельцем бота до оплаты' "
            "WHERE buyer_id=? AND payment_status='pending' AND status='pending'",
            (target_id,)
        )
        await db.execute(
            "UPDATE gift_orders SET status='cancelled',delivery_status='cancelled',"
            "delivery_error='Отправитель заблокирован владельцем бота до доставки бесплатного подарка' "
            "WHERE buyer_id=? AND payment_status='free' AND delivery_status='pending' AND status IN ('queued','delivery_issue','pending_delivery')",
            (target_id,)
        )
        await db.execute(
            "UPDATE gift_orders SET status='delivery_issue',delivery_status='unknown',"
            "delivery_error='Отправитель заблокирован; оплаченная доставка требует ручной проверки владельцем' "
            "WHERE buyer_id=? AND payment_status='paid' AND delivery_status='pending' AND status='paid' AND delivery_started_at IS NULL",
            (target_id,)
        )
        cur = await db.execute(
            "SELECT id,title FROM games WHERE owner_id=? AND status IN ('open','closed')",
            (target_id,)
        )
        ended_owned_games = [(int(r["id"]), r["title"]) for r in await cur.fetchall()]
        for owned_game_id, _owned_title in ended_owned_games:
            cur = await db.execute("SELECT user_id FROM waitlist WHERE game_id=?", (owned_game_id,))
            ended_owned_waitlists.extend((owned_game_id, int(r[0])) for r in await cur.fetchall())
            await db.execute(
                "UPDATE games SET status='admin_ended',admin_ended_at=?,admin_end_reason=? WHERE id=? AND status IN ('open','closed')",
                (now_iso(), "Организатор добавлен в чёрный список", owned_game_id)
            )
            await db.execute("DELETE FROM waitlist WHERE game_id=?", (owned_game_id,))
            await db.execute(
                "UPDATE gift_orders SET status='cancelled',payment_status='cancelled',delivery_status='cancelled',checkout_lock_at=NULL "
                "WHERE game_id=? AND status='pending' AND payment_status='pending'",
                (owned_game_id,)
            )
            await db.execute(
                "UPDATE gift_orders SET status='cancelled',delivery_status='cancelled' "
                "WHERE game_id=? AND payment_status='free' AND delivery_status='pending' AND status IN ('queued','pending','delivery_issue','pending_delivery')",
                (owned_game_id,)
            )
        # После жеребьёвки назначение нельзя менять автоматически: сохраняем схему и предупреждаем организатора.
        cur = await db.execute(
            """SELECT g.id,g.title,g.owner_id FROM games g JOIN participants p ON p.game_id=g.id
            WHERE p.user_id=? AND g.status='drawn'""",
            (target_id,)
        )
        affected_drawn_games = [(int(r["id"]), r["title"], int(r["owner_id"])) for r in await cur.fetchall()]

        # Удаляем заблокированного пользователя из других игр до жеребьёвки и продвигаем резерв.
        cur = await db.execute(
            "SELECT game_id FROM participants WHERE user_id=? AND game_id IN (SELECT id FROM games WHERE status IN ('open','closed') AND owner_id!=?)",
            (target_id, target_id)
        )
        affected_games = [int(r[0]) for r in await cur.fetchall()]
        for affected_game_id in affected_games:
            await db.execute("DELETE FROM participants WHERE game_id=? AND user_id=?", (affected_game_id, target_id))
            promoted = await promote_next_waitlisted(db, affected_game_id)
            if promoted:
                promoted_users.append((affected_game_id, int(promoted)))
        await db.execute("DELETE FROM waitlist WHERE user_id=?", (target_id,))
        await db.commit()
    try:
        await bot.send_message(target_id, "🚫 Владелец бота ограничил твой доступ. Для апелляции обратись в техподдержку: /support")
    except TelegramAPIError:
        pass
    for owned_game_id, owned_title in ended_owned_games:
        participants = await db_all("SELECT user_id FROM participants WHERE game_id=?", (owned_game_id,))
        recipients = {int(member["user_id"]) for member in participants}
        recipients.update(uid for gid, uid in ended_owned_waitlists if gid == owned_game_id)
        for member_id in recipients:
            try:
                await bot.send_message(member_id, f"⛔ Игра «{escape(owned_title)}» завершена: организатор добавлен в чёрный список.")
            except TelegramAPIError:
                pass
    for affected_game_id, promoted_id in promoted_users:
        try:
            await bot.send_message(promoted_id, f"🎉 В игре #{affected_game_id} освободилось место. Ты автоматически добавлен(а) в основной список участников.")
        except TelegramAPIError:
            pass
    drawn_owned = await db_one("SELECT COUNT(*) AS n FROM games WHERE owner_id=? AND status='drawn'", (target_id,))
    if int(drawn_owned["n"]):
        await notify_owners(
            f"⚠️ Заблокирован организатор {target_id}. У него осталось игр после жеребьёвки: {drawn_owned['n']}. "
            "Результаты назначений сохранены; проверь эти игры вручную в /allgames."
        )
    for affected_game_id, affected_title, affected_owner in affected_drawn_games:
        warning = (
            f"⚠️ В игре «{escape(affected_title)}» (#{affected_game_id}) заблокирован участник {target_id}. "
            "Назначения жеребьёвки сохранены, чтобы не перепутать пары. Проверь игру в админ-панели и свяжись с участниками."
        )
        try:
            await bot.send_message(affected_owner, warning)
        except TelegramAPIError:
            pass
        await notify_owners(warning)
    await show_admin_user(call, target_id, int(offset_raw), edit=True)


@dp.callback_query(F.data.startswith("adminunban:"))
async def admin_unban_callback(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    _, user_raw, offset_raw = call.data.split(":", 2)
    target_id = int(user_raw)
    await db_exec("DELETE FROM user_bans WHERE user_id=?", (target_id,))
    try:
        await bot.send_message(target_id, "✅ Владелец восстановил твой доступ к боту. Отправь /start, чтобы открыть меню.")
    except TelegramAPIError:
        pass
    await show_admin_user(call, target_id, int(offset_raw), edit=True)


@dp.callback_query(F.data == "adminsearch:start")
async def admin_search_start(call: CallbackQuery, state: FSMContext):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    await state.set_state(AdminUserSearch.query)
    await call.message.answer("🔎 Отправь Telegram ID или username пользователя (можно с @). Для отмены — /cancel.")
    await call.answer()


@dp.message(Command("finduser"))
async def admin_search_command(message: Message, state: FSMContext):
    if not is_owner(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2:
        await perform_admin_user_search(message, parts[1].strip())
        return
    await state.set_state(AdminUserSearch.query)
    await message.answer("🔎 Отправь Telegram ID или username пользователя (можно с @). Для отмены — /cancel.")


async def perform_admin_user_search(message: Message, query: str):
    value = query.strip().lstrip("@")
    if not value:
        await message.answer("Укажи ID или username.")
        return
    if value.isdigit():
        rows = await db_all("SELECT user_id,username,first_name FROM users WHERE user_id=?", (int(value),))
    else:
        rows = await db_all("SELECT user_id,username,first_name FROM users WHERE LOWER(username) LIKE LOWER(?) ORDER BY user_id DESC LIMIT 20", (f"%{value}%",))
    if not rows:
        await message.answer("Пользователь не найден. Он должен хотя бы раз открыть бота командой /start.")
        return
    kb = InlineKeyboardBuilder()
    for row in rows:
        name = f"@{row['username']}" if row["username"] else (row["first_name"] or "Без имени")
        kb.button(text=f"{name[:22]} · {row['user_id']}", callback_data=f"adminuser:{row['user_id']}:0", style="primary")
    kb.adjust(2)
    await message.answer(f"🔎 Найдено пользователей: {len(rows)}", reply_markup=kb.as_markup())


@dp.message(AdminUserSearch.query, ~Command("cancel"))
async def admin_search_result(message: Message, state: FSMContext):
    if not is_owner(message.from_user.id):
        await state.clear()
        return
    query = (message.text or "").strip()
    await state.clear()
    await perform_admin_user_search(message, query)


async def build_admin_activity_text() -> str:
    lines = ["📈 <b>Активность за последние 7 дней</b>", "", "<b>Новые пользователи</b>"]
    today = datetime.now().date()
    user_counts, game_counts = [], []
    for delta in range(6, -1, -1):
        day = (today - timedelta(days=delta)).isoformat()
        users = await db_one("SELECT COUNT(*) AS n FROM users WHERE date(created_at)=date(?)", (day,))
        games = await db_one("SELECT COUNT(*) AS n FROM games WHERE date(created_at)=date(?)", (day,))
        user_counts.append((day, int(users["n"])))
        game_counts.append((day, int(games["n"])))
    max_users = max([n for _, n in user_counts] or [0]) or 1
    for day, count in user_counts:
        bar = "▰" * min(20, round(count / max_users * 20)) if count else "—"
        lines.append(f"{day[5:]} · {bar} <b>{count}</b>")
    lines += ["", "<b>Новые игры</b>"]
    max_games = max([n for _, n in game_counts] or [0]) or 1
    for day, count in game_counts:
        bar = "▰" * min(20, round(count / max_games * 20)) if count else "—"
        lines.append(f"{day[5:]} · {bar} <b>{count}</b>")
    return "\n".join(lines)


@dp.message(Command("activity"))
async def admin_activity_command(message: Message):
    if not is_owner(message.from_user.id):
        return
    await message.answer(await build_admin_activity_text())


@dp.callback_query(F.data == "adminactivity:show")
async def admin_activity_callback(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    await call.message.answer(await build_admin_activity_text())
    await call.answer()


@dp.callback_query(F.data == "adminproblems:list")
async def admin_problems_list(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    rows = await db_all(
        """SELECT r.id,r.game_id,r.user_id,r.details,r.created_at,g.title,u.username,u.first_name
        FROM gift_reports r JOIN games g ON g.id=r.game_id
        LEFT JOIN users u ON u.user_id=r.user_id WHERE r.status='open' ORDER BY r.id DESC LIMIT 20"""
    )
    if not rows:
        await call.message.answer("🚨 Открытых жалоб на неполученные подарки нет.")
    else:
        for row in rows:
            kb = InlineKeyboardBuilder()
            kb.button(text="✅ Отметить решённым", callback_data=f"problemresolve:{row['id']}", style="primary")
            kb.adjust(2)
            uname = f"@{row['username']}" if row["username"] else (row["first_name"] or "Пользователь")
            await call.message.answer(
                f"🚨 <b>Жалоба №{row['id']}</b> · игра #{row['game_id']} «{escape(row['title'])}»\n"
                f"От: {escape(uname)} · ID <code>{row['user_id']}</code>\n"
                f"Дата: {escape(format_event_date(row['created_at']))}\n\n{escape(row['details'])}",
                reply_markup=kb.as_markup()
            )
    await call.answer()


@dp.message(Command("giftorders"))
async def admin_gift_orders(message: Message):
    if not is_owner(message.from_user.id):
        return
    rows = await db_all(
        "SELECT id,game_id,buyer_id,receiver_id,gift_emoji,price_stars,status,payment_status,delivery_status,created_at FROM gift_orders ORDER BY id DESC LIMIT 20"
    )
    if not rows:
        await message.answer("Заказов подарков пока нет.")
        return
    lines = ["🎁 <b>Последние заказы подарков</b>"]
    for row in rows:
        lines.append(
            f"#{row['id']} · игра {row['game_id']} · {escape(row['gift_emoji'])} {row['price_stars']} ⭐ · "
            f"общий статус: {row['status']} · оплата: {row['payment_status']} · доставка: {row['delivery_status']} · "
            f"покупатель {row['buyer_id']} → получатель {row['receiver_id']}"
        )
    await message.answer("\n".join(lines))


async def send_admin_active_games(message: Message):
    """Показывает владельцу только игры, которые ещё идут, с отдельной кнопкой удаления."""
    rows = await db_all(
        """SELECT g.id,g.title,g.status,g.owner_id,g.event_at,g.created_at,
        COUNT(p.user_id) AS participants_count
        FROM games g LEFT JOIN participants p ON p.game_id=g.id
        WHERE g.status IN ('open','closed','drawn')
        GROUP BY g.id ORDER BY g.id DESC LIMIT 50"""
    )
    if not rows:
        await message.answer("🎮 Сейчас нет активных игр. Завершённые и отменённые игры здесь не показываются.")
        return

    await message.answer(
        f"🎮 <b>Активные игры</b> · {len(rows)}\n\n"
        "Завершённые и отменённые игры скрыты из этого списка. "
        "Для каждой активной игры можно открыть удаление."
    )
    for row in rows:
        waitlist_count = await db_one(
            "SELECT COUNT(*) AS n FROM waitlist WHERE game_id=?", (row["id"],)
        )
        date_text = format_event_date(row["event_at"], "не указана")
        kb = InlineKeyboardBuilder()
        kb.button(
            text="⛔ Завершить игру",
            callback_data=f"adminendask:{row['id']}",
            style="danger"
        )
        kb.button(
            text="🗑 Удалить игру",
            callback_data=f"admindelgame:{row['id']}",
            style="primary"
        )
        owner_ban = await db_one("SELECT 1 FROM user_bans WHERE user_id=?", (row["owner_id"],))
        if owner_ban:
            kb.button(text="🔓 Снять ЧС организатора", callback_data=f"adminunban:{row['owner_id']}:0", style="primary")
        else:
            kb.button(text="🚫 В ЧС организатора", callback_data=f"adminbanask:{row['owner_id']}:0", style="danger")
        kb.adjust(2)
        await message.answer(
            f"🎄 <b>#{row['id']} · {escape(row['title'])}</b>\n"
            f"📌 Статус: {status_label(row['status'])}\n"
            f"👥 Участников: {row['participants_count']}\n"
            f"📥 В резерве: {waitlist_count['n']}\n"
            f"👤 Организатор ID: <code>{row['owner_id']}</code>\n"
            f"📅 Дата раскрытия: {escape(date_text)}",
            reply_markup=kb.as_markup()
        )


@dp.message(Command("games"))
async def admin_games(message: Message):
    if not is_owner(message.from_user.id):
        return
    await send_admin_active_games(message)


@dp.callback_query(F.data == "admingames:list")
async def admin_games_callback(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    await send_admin_active_games(call.message)
    await call.answer()


@dp.callback_query(F.data.startswith("ownergamedelete:"))
async def owner_delete_game_ask(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT id,title,status,owner_id FROM games WHERE id=?", (game_id,))
    if not game or (int(game["owner_id"]) != call.from_user.id and not is_owner(call.from_user.id)):
        await call.answer("Удалить игру может только её организатор.", show_alert=True)
        return
    if game["status"] not in ("open", "closed"):
        await call.answer("Удаление доступно только до жеребьёвки. После жеребьёвки можно отменить игру через поддержку владельца.", show_alert=True)
        return
    paid = await db_one("SELECT COUNT(*) AS n FROM gift_orders WHERE game_id=? AND payment_status='paid'", (game_id,))
    if int(paid["n"] or 0):
        await call.answer("В игре уже есть оплаченные заказы. Для сохранения платёжной истории обратись к владельцу бота.", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="🗑 Да, удалить", callback_data=f"ownergamedeleteconfirm:{game_id}", style="danger")
    kb.button(text="↩️ Не удалять", callback_data=f"ownergamedeletecancel:{game_id}", style="primary")
    kb.adjust(2)
    await call.message.answer(
        f"⚠️ <b>Удалить игру «{escape(game['title'])}»?</b>\n\n"
        "Игра будет удалена из базы вместе с участниками, резервом и настройками. Это действие нельзя отменить.\n"
        "Удаление доступно только до жеребьёвки; оплаченные заказы защищены.",
        reply_markup=kb.as_markup()
    )
    await call.answer()


@dp.callback_query(F.data.startswith("ownergamedeletecancel:"))
async def owner_delete_game_cancel(call: CallbackQuery):
    await call.message.edit_text("✅ Удаление отменено. Игра сохранена.")
    await call.answer()


@dp.callback_query(F.data.startswith("ownergamedeleteconfirm:"))
async def owner_delete_game_confirm(call: CallbackQuery):
    game_id = int(call.data.split(":", 1)[1])
    participant_ids, waitlist_ids = [], []
    async with open_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT id,title,status,owner_id FROM games WHERE id=?", (game_id,))
        game = await cur.fetchone()
        if not game or (int(game["owner_id"]) != call.from_user.id and not is_owner(call.from_user.id)) or game["status"] not in ("open", "closed"):
            await db.rollback()
            await call.answer("Недостаточно прав или игру уже нельзя удалить.", show_alert=True)
            return
        cur = await db.execute("SELECT COUNT(*) FROM gift_orders WHERE game_id=? AND payment_status='paid'", (game_id,))
        if int((await cur.fetchone())[0]):
            await db.rollback()
            await call.answer("В игре есть оплаченные заказы — удаление заблокировано.", show_alert=True)
            return
        cur = await db.execute("SELECT user_id FROM participants WHERE game_id=?", (game_id,))
        participant_ids = [int(r[0]) for r in await cur.fetchall()]
        cur = await db.execute("SELECT user_id FROM waitlist WHERE game_id=?", (game_id,))
        waitlist_ids = [int(r[0]) for r in await cur.fetchall()]
        await db.execute(
            "UPDATE gift_orders SET status='cancelled',payment_status='cancelled',delivery_status='cancelled',checkout_lock_at=NULL "
            "WHERE game_id=? AND payment_status='pending' AND status='pending'", (game_id,)
        )
        await db.execute(
            "UPDATE gift_orders SET status='cancelled',delivery_status='cancelled',delivery_error='Игра удалена организатором' "
            "WHERE game_id=? AND payment_status='free' AND delivery_status='pending'", (game_id,)
        )
        for table in ("quest_attempts", "quest_rooms", "game_tasks", "anon_messages", "reminders", "assignments", "gift_reports", "game_reviews", "waitlist", "participants"):
            await db.execute(f"DELETE FROM {table} WHERE game_id=?", (game_id,))
        await db.execute("DELETE FROM games WHERE id=?", (game_id,))
        await db.commit()
    await call.message.edit_text(f"🗑 Игра «{escape(game['title'])}» удалена.")
    await call.answer("Игра удалена.")
    for uid in set(participant_ids + waitlist_ids):
        if uid == call.from_user.id:
            continue
        try:
            await bot.send_message(uid, f"🛑 Игра «{escape(game['title'])}» удалена организатором. Эта игра больше недоступна.")
        except TelegramAPIError:
            pass


@dp.callback_query(F.data.startswith("admindelgame:"))
async def admin_delete_game_ask(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT id,title,status FROM games WHERE id=?", (game_id,))
    if not game or game["status"] not in ("open", "closed", "drawn"):
        await call.answer("Эта игра уже не активна или не найдена.", show_alert=True)
        return

    participants = await db_one(
        "SELECT COUNT(*) AS n FROM participants WHERE game_id=?", (game_id,)
    )
    orders = await db_one(
        "SELECT COUNT(*) AS n FROM gift_orders WHERE game_id=? AND status IN ('paid','sent','delivery_issue')",
        (game_id,)
    )
    kb = InlineKeyboardBuilder()
    kb.button(text="🗑 Да, удалить игру", callback_data=f"admindelgameconfirm:{game_id}", style="danger")
    kb.button(text="↩️ Не удалять", callback_data=f"admindelgamecancel:{game_id}", style="primary")
    kb.adjust(2)
    await call.message.answer(
        f"⚠️ <b>Удалить игру «{escape(game['title'])}»?</b>\n\n"
        f"Участников: {participants['n']}\n"
        f"Заказов с оплатой/отправкой/проблемой доставки: {orders['n']}\n\n"
        "Будут удалены сама игра, участники, резерв, результаты жеребьёвки, "
        "анонимные сообщения, жалобы и отзывы.\n"
        "История заказов Stars останется в журнале. Уже отправленные Telegram-подарки "
        "нельзя отменить удалением игры.\n\n"
        "Действие необратимо. Подтверди удаление.",
        reply_markup=kb.as_markup()
    )
    await call.answer()


@dp.callback_query(F.data.startswith("admindelgamecancel:"))
async def admin_delete_game_cancel(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    await call.message.edit_text("✅ Удаление отменено. Игра сохранена.")
    await call.answer()


@dp.callback_query(F.data.startswith("admindelgameconfirm:"))
async def admin_delete_game_confirm(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    game_id = int(call.data.split(":", 1)[1])

    participant_ids = []
    waitlist_ids = []
    game_owner_id = None
    title = None
    async with open_db() as db:
        await db.execute("PRAGMA foreign_keys=ON")
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT owner_id,title,status FROM games WHERE id=?", (game_id,)
        )
        game = await cur.fetchone()
        if not game or game[2] not in ("open", "closed", "drawn"):
            await db.rollback()
            await call.answer("Игра уже удалена или больше не активна.", show_alert=True)
            return
        game_owner_id, title, _status = game
        cur = await db.execute("SELECT user_id FROM participants WHERE game_id=?", (game_id,))
        participant_ids = [r[0] for r in await cur.fetchall()]
        cur = await db.execute("SELECT user_id FROM waitlist WHERE game_id=?", (game_id,))
        waitlist_ids = [r[0] for r in await cur.fetchall()]

        # Неиспользованные счета больше нельзя оплатить; завершённые и платёжные записи сохраняем.
        await db.execute(
            "UPDATE gift_orders SET status='cancelled',payment_status='cancelled',delivery_status='cancelled',checkout_lock_at=NULL "
            "WHERE game_id=? AND payment_status='pending' AND status='pending'",
            (game_id,)
        )
        await db.execute(
            "UPDATE gift_orders SET status='cancelled',delivery_status='cancelled',delivery_error='Игра удалена до доставки бесплатного подарка' "
            "WHERE game_id=? AND payment_status='free' AND delivery_status='pending' AND status IN ('queued','delivery_issue','pending_delivery')"
            , (game_id,)
        )
        await db.execute(
            "UPDATE gift_orders SET status='delivery_issue',delivery_status='unknown',delivery_error='Игра удалена владельцем бота до доставки оплаченного подарка; требуется ручная проверка' "
            "WHERE game_id=? AND payment_status='paid' AND delivery_status='pending' AND status='paid' AND delivery_started_at IS NULL",
            (game_id,)
        )
        # Удаляем дочерние данные явно, чтобы работало и на старых SQLite-подключениях
        # с выключенным PRAGMA foreign_keys.
        for table in ("quest_attempts", "quest_rooms", "game_tasks", "anon_messages", "reminders", "assignments", "gift_reports", "game_reviews", "waitlist", "participants"):
            await db.execute(f"DELETE FROM {table} WHERE game_id=?", (game_id,))
        await db.execute("DELETE FROM games WHERE id=?", (game_id,))
        await db.commit()

    await call.message.edit_text(
        f"🗑 <b>Игра «{escape(title)}» удалена.</b>\n\n"
        "Её участники, резерв и игровые данные удалены. История платежей и заказов Stars сохранена."
    )
    await call.answer("Игра удалена.")

    recipients = list(dict.fromkeys(participant_ids + waitlist_ids + [game_owner_id]))
    for user_id in recipients:
        if not user_id or user_id == call.from_user.id:
            continue
        role_note = "Ты участвовал в игре или стоял в резерве. "
        try:
            await bot.send_message(
                user_id,
                f"🛑 <b>Игра «{escape(title)}» удалена владельцем бота.</b>\n\n"
                + role_note + "Эта игра больше недоступна."
            )
        except TelegramAPIError as exc:
            log.info("Could not notify user %s about deleted game %s: %s", user_id, game_id, exc)


async def send_admin_games_page(message_or_call, offset: int = 0, edit: bool = False):
    """Показывает владельцу все игры, включая завершённые и отменённые."""
    total_row = await db_one("SELECT COUNT(*) AS n FROM games")
    total = int(total_row["n"])
    offset = max(0, min(int(offset), max(0, total - 1)))
    rows = await db_all(
        """SELECT g.id,g.title,g.status,g.owner_id,g.event_at,g.created_at,
        u.username AS owner_username,u.first_name AS owner_name,
        CASE WHEN b.user_id IS NULL THEN 0 ELSE 1 END AS owner_banned,
        (SELECT COUNT(*) FROM participants p WHERE p.game_id=g.id) AS participants_count,
        (SELECT COUNT(*) FROM waitlist w WHERE w.game_id=g.id) AS waitlist_count,
        (SELECT COUNT(*) FROM gift_orders o WHERE o.game_id=g.id AND o.payment_status='paid'
            AND o.delivery_status IN ('pending','sending','failed','unknown')) AS paid_unresolved
        FROM games g LEFT JOIN users u ON u.user_id=g.owner_id
        LEFT JOIN user_bans b ON b.user_id=g.owner_id
        ORDER BY g.id DESC LIMIT 5 OFFSET ?""",
        (offset,)
    )
    if not rows:
        text = "📚 Игр пока нет."
        markup = None
    else:
        pages = (total + 4) // 5
        page = offset // 5 + 1
        lines = [f"📚 <b>Все игры</b> · всего: {total} · страница {page}/{pages}", ""]
        kb = InlineKeyboardBuilder()
        for row in rows:
            owner_name = f"@{row['owner_username']}" if row["owner_username"] else (row["owner_name"] or "Без имени")
            lines.append(
                f"🎄 <b>#{row['id']} · {escape(row['title'])}</b>\n"
                f"Статус: <b>{escape(status_label(row['status']))}</b>\n"
                f"Организатор: {escape(owner_name)} · <code>{row['owner_id']}</code>\n"
                f"Участников: {row['participants_count']} · резерв: {row['waitlist_count']}\n"
                f"Дата раскрытия: {escape(format_event_date(row['event_at']))}\n"
                f"Оплаченных заказов с нерешённой доставкой: {row['paid_unresolved']}\n"
            )
            if row["status"] in ("open", "closed", "drawn"):
                kb.button(text=f"⛔ Завершить #{row['id']}", callback_data=f"adminendask:{row['id']}", style="danger")
            else:
                kb.button(text=f"📄 Организатор #{row['id']}", callback_data=f"adminuser:{row['owner_id']}:0", style="primary")
            if row["owner_banned"]:
                kb.button(text=f"🔓 Снять ЧС · {row['owner_id']}", callback_data=f"adminunban:{row['owner_id']}:0", style="primary")
            else:
                kb.button(text=f"🚫 В ЧС · {row['owner_id']}", callback_data=f"adminbanask:{row['owner_id']}:0", style="danger")
            lines.append("────────────")
        if offset > 0:
            kb.button(text="⬅️ Назад", callback_data=f"admingames:all:{max(0, offset - 5)}", style="primary")
        if offset + 5 < total:
            kb.button(text="Вперёд ➡️", callback_data=f"admingames:all:{offset + 5}", style="primary")
        kb.adjust(2)
        text = "\n".join(lines).rstrip()
        markup = kb.as_markup()

    if edit:
        try:
            await message_or_call.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest:
            await message_or_call.message.answer(text, reply_markup=markup)
        await message_or_call.answer()
    else:
        await message_or_call.answer(text, reply_markup=markup)


async def build_game_integrity_report() -> str:
    rows = await db_all(
        """SELECT g.id,g.title,g.status,
        (SELECT COUNT(*) FROM participants p WHERE p.game_id=g.id) AS members,
        (SELECT COUNT(*) FROM waitlist w WHERE w.game_id=g.id) AS reserves,
        (SELECT COUNT(*) FROM assignments a WHERE a.game_id=g.id) AS assignments,
        (SELECT COUNT(*) FROM participants p WHERE p.game_id=g.id AND p.received=1) AS received
        FROM games g ORDER BY g.id DESC LIMIT 100"""
    )
    issues = []
    for row in rows:
        members = int(row["members"] or 0)
        assignments = int(row["assignments"] or 0)
        received = int(row["received"] or 0)
        if row["status"] in ("drawn", "finished") and assignments != members:
            issues.append(
                f"#{row['id']} · {escape(row['title'])} — {status_label(row['status'])}; "
                f"участников {members}, назначений {assignments}, получено {received}"
            )
        elif row["status"] == "finished" and received != members:
            issues.append(
                f"#{row['id']} · {escape(row['title'])} — статус завершена, "
                f"но подтверждений {received}/{members}"
            )
    header = (
        "🧩 <b>Проверка целостности игр</b>\n"
        f"Проверено последних игр: {len(rows)}\n"
    )
    if not issues:
        return header + "\n✅ Несоответствий по количеству участников, назначений и подтверждений не найдено."
    return header + "\n⚠️ <b>Найдены игры для проверки:</b>\n\n" + "\n".join(issues[:30]) + (
        "\n\nПроверка только читает данные. Не запускай новую жеребьёвку, пока не проверены уже отправленные назначения."
    )


@dp.message(Command("gamecheck"))
async def admin_gamecheck_command(message: Message):
    if not is_owner(message.from_user.id):
        return
    await message.answer(await build_game_integrity_report())


@dp.callback_query(F.data == "admingamecheck:show")
async def admin_gamecheck_callback(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    await call.message.answer(await build_game_integrity_report())
    await call.answer()


async def build_database_info_text() -> str:
    games_row = await db_one("SELECT COUNT(*) AS n FROM games")
    users_row = await db_one("SELECT COUNT(*) AS n FROM users")
    participants_row = await db_one("SELECT COUNT(*) AS n FROM participants")
    try:
        size = os.path.getsize(DB_PATH)
        size_text = f"{size:,} байт".replace(",", " ")
    except OSError:
        size_text = "файл ещё не найден"
    return (
        "🗄 <b>Диагностика базы данных</b>\n\n"
        f"Файл: <code>{escape(DB_PATH)}</code>\n"
        f"Размер: {size_text}\n"
        f"Игры: <b>{games_row['n']}</b>\n"
        f"Пользователи: <b>{users_row['n']}</b>\n"
        f"Записи участия: <b>{participants_row['n']}</b>\n\n"
        "Сравни путь и количество игр с прежней базой на хостинге."
    )


@dp.message(Command("dbinfo"))
async def admin_database_info(message: Message):
    if not is_owner(message.from_user.id):
        return
    await message.answer(await build_database_info_text())


@dp.callback_query(F.data == "admindbinfo:show")
async def admin_database_info_callback(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    await call.message.answer(await build_database_info_text())
    await call.answer()


@dp.message(Command("allgames"))
async def admin_all_games_command(message: Message):
    if not is_owner(message.from_user.id):
        return
    await send_admin_games_page(message, 0)


@dp.callback_query(F.data.startswith("admingames:all:"))
async def admin_all_games_page_callback(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    offset = int(call.data.rsplit(":", 1)[1])
    await send_admin_games_page(call, offset, edit=True)


@dp.callback_query(F.data.startswith("adminendask:"))
async def admin_force_end_ask(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    game_id = int(call.data.split(":", 1)[1])
    game = await db_one("SELECT id,title,status,owner_id FROM games WHERE id=?", (game_id,))
    if not game or game["status"] not in ("open", "closed", "drawn"):
        await call.answer("Эту игру нельзя завершить: она уже не активна.", show_alert=True)
        return
    participants = await db_one("SELECT COUNT(*) AS n FROM participants WHERE game_id=?", (game_id,))
    paid_unresolved = await db_one(
        "SELECT COUNT(*) AS n FROM gift_orders WHERE game_id=? AND payment_status='paid' AND delivery_status IN ('pending','sending','failed','unknown')",
        (game_id,)
    )
    kb = InlineKeyboardBuilder()
    kb.button(text="⛔ Да, завершить", callback_data=f"adminendconfirm:{game_id}", style="danger")
    kb.button(text="↩️ Не завершать", callback_data=f"adminendcancel:{game_id}", style="primary")
    kb.adjust(2)
    await call.message.answer(
        f"⛔ <b>Принудительно завершить игру «{escape(game['title'])}»?</b>\n\n"
        f"Игра #{game_id} · организатор <code>{game['owner_id']}</code>\n"
        f"Участников: {participants['n']}\n"
        f"Оплаченных заказов с нерешённой доставкой: {paid_unresolved['n']}\n\n"
        "Регистрация, задания и новые покупки будут остановлены. Неоплаченные счета будут аннулированы. "
        "Оплаченные заказы останутся в журнале для проверки и возможного возврата. "
        "Раскрытие личностей автоматически не запускается.",
        reply_markup=kb.as_markup()
    )
    await call.answer()


@dp.callback_query(F.data.startswith("adminendcancel:"))
async def admin_force_end_cancel(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    await call.message.edit_text("✅ Принудительное завершение отменено. Игра продолжает работать.")
    await call.answer()


@dp.callback_query(F.data.startswith("adminendconfirm:"))
async def admin_force_end_confirm(call: CallbackQuery):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    game_id = int(call.data.split(":", 1)[1])
    participant_ids, waitlist_ids = [], []
    async with open_db() as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT title,status,owner_id FROM games WHERE id=?", (game_id,))
        game = await cur.fetchone()
        if not game or game["status"] not in ("open", "closed", "drawn"):
            await db.rollback()
            await call.answer("Игра уже завершена или изменила статус.", show_alert=True)
            return
        cur = await db.execute("SELECT user_id FROM participants WHERE game_id=?", (game_id,))
        participant_ids = [int(r[0]) for r in await cur.fetchall()]
        cur = await db.execute("SELECT user_id FROM waitlist WHERE game_id=?", (game_id,))
        waitlist_ids = [int(r[0]) for r in await cur.fetchall()]
        cur = await db.execute(
            "UPDATE games SET status='admin_ended',admin_ended_at=?,admin_end_reason=? WHERE id=? AND status IN ('open','closed','drawn')",
            (now_iso(), "Принудительно завершена владельцем бота", game_id)
        )
        if cur.rowcount != 1:
            await db.rollback()
            await call.answer("Не удалось завершить игру: её статус уже изменился.", show_alert=True)
            return
        await db.execute(
            "UPDATE gift_orders SET status='cancelled',payment_status='cancelled',delivery_status='cancelled',checkout_lock_at=NULL "
            "WHERE game_id=? AND payment_status='pending' AND status='pending'",
            (game_id,)
        )
        await db.execute(
            "UPDATE gift_orders SET status='cancelled',delivery_status='cancelled' "
            "WHERE game_id=? AND payment_status='free' AND delivery_status='pending' AND status IN ('queued','delivery_issue','pending_delivery')",
            (game_id,)
        )
        await db.execute(
            "UPDATE gift_orders SET status='delivery_issue',delivery_status='unknown',"
            "delivery_error='Игра принудительно завершена администратором; оплаченную доставку проверь вручную' "
            "WHERE game_id=? AND payment_status='paid' AND delivery_status='pending' AND status='paid' AND delivery_started_at IS NULL",
            (game_id,)
        )
        await db.execute(
            "UPDATE assignments SET notification_status='cancelled',notification_error='Игра завершена администратором' "
            "WHERE game_id=? AND notification_status='pending'",
            (game_id,)
        )
        await db.execute("DELETE FROM waitlist WHERE game_id=?", (game_id,))
        await db.commit()

    paid_unresolved = await db_one(
        "SELECT COUNT(*) AS n FROM gift_orders WHERE game_id=? AND payment_status='paid' AND delivery_status IN ('pending','sending','failed','unknown')",
        (game_id,)
    )
    try:
        await call.message.edit_text(
            f"⛔ <b>Игра «{escape(game['title'])}» принудительно завершена.</b>\n\n"
            "Запись сохранена в истории. Неоплаченные счета аннулированы.\n"
            f"Оплаченных заказов, требующих проверки доставки: {paid_unresolved['n']}."
        )
    except TelegramAPIError:
        pass
    await call.answer("Игра завершена администратором.")
    recipients = set(participant_ids + waitlist_ids + [int(game["owner_id"])])
    for user_id in recipients:
        try:
            await bot.send_message(
                user_id,
                f"⛔ <b>Игра «{escape(game['title'])}» завершена владельцем бота.</b>\n\n"
                "Новые действия в игре остановлены. Если у тебя был оплаченный заказ, его статус будет проверен отдельно."
            )
        except TelegramAPIError as exc:
            log.info("Could not notify user %s about admin-ended game %s: %s", user_id, game_id, exc)
    if int(paid_unresolved["n"]):
        await notify_owners(
            f"⚠️ Игра #{game_id} «{escape(game['title'])}» принудительно завершена. "
            f"Осталось оплаченных заказов с нерешённой доставкой: {paid_unresolved['n']}. Проверь /giftorders."
        )


# Массовая рассылка: подтверждение перед отправкой, единый список адресатов и отмена во время работы.
_BROADCAST_ALBUMS = {}
_BROADCAST_ALBUM_TASKS = {}
_BROADCAST_RUNNING = {}


def broadcast_confirm_keyboard():
    kb = InlineKeyboardBuilder()
    kb.button(text="🚀 Начать рассылку", callback_data="broadcast:confirm", style="primary")
    kb.button(text="❌ Отменить", callback_data="broadcast:cancel", style="danger")
    kb.adjust(2)
    return kb.as_markup()


def broadcast_cancel_keyboard():
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отменить", callback_data="broadcast:cancel", style="danger")
    return kb.as_markup()


async def broadcast_recipient_ids(include_banned: bool = False, include_unreachable: bool = False) -> list[int]:
    """Return unique user IDs known through profiles or any historical bot activity.

    Telegram does not expose a bot's complete subscriber list. We include all users
    whose ID was saved by /start, message/callback interaction, game ownership,
    participation, reserve, payment, support, or other persisted activity.
    """
    rows = await db_all("""
        SELECT user_id FROM users
        UNION SELECT owner_id AS user_id FROM games
        UNION SELECT user_id FROM participants
        UNION SELECT user_id FROM waitlist
        UNION SELECT giver_id AS user_id FROM assignments
        UNION SELECT receiver_id AS user_id FROM assignments
        UNION SELECT buyer_id AS user_id FROM gift_orders
        UNION SELECT receiver_id AS user_id FROM gift_orders
        UNION SELECT user_id FROM processed_star_payments
        UNION SELECT sender_id AS user_id FROM anon_messages
        UNION SELECT receiver_id AS user_id FROM anon_messages
        UNION SELECT user_id FROM game_tasks
        UNION SELECT user_id FROM quest_attempts
        UNION SELECT user_id FROM gift_reports
        UNION SELECT user_id FROM game_reviews
        UNION SELECT user_id FROM support_tickets
        UNION SELECT user_id FROM community_events
        UNION SELECT referrer_user_id AS user_id FROM referrals
        UNION SELECT referred_user_id AS user_id FROM referrals
        UNION SELECT user_id FROM referral_points_log
        UNION SELECT user_id FROM reminders
        UNION SELECT user_id FROM user_bans
        UNION SELECT user_id FROM broadcast_unreachable_users
        ORDER BY user_id
    """)
    ids = {int(row["user_id"]) for row in rows if row["user_id"] is not None}
    if not include_banned:
        banned_rows = await db_all("SELECT user_id FROM user_bans")
        banned = {int(row["user_id"]) for row in banned_rows}
        ids.difference_update(banned)
    if not include_unreachable:
        unreachable_rows = await db_all("SELECT user_id FROM broadcast_unreachable_users")
        unreachable = {int(row["user_id"]) for row in unreachable_rows}
        ids.difference_update(unreachable)
    return sorted(ids)


def _broadcast_type_label(message: Message) -> str:
    labels = {
        "text": "текст", "photo": "фото", "video": "видео",
        "voice": "голосовое сообщение", "audio": "аудио",
        "document": "файл", "animation": "GIF-анимация",
        "video_note": "видеосообщение", "sticker": "стикер",
        "poll": "опрос", "location": "геолокация", "venue": "место",
        "contact": "контакт", "dice": "кубик",
    }
    return labels.get(str(message.content_type), str(message.content_type))


async def _broadcast_single_message(source_chat_id: int, source_message_id: int, stop_event: asyncio.Event):
    recipients = await broadcast_recipient_ids()
    sent = failed = 0
    for index, user_id in enumerate(recipients, 1):
        if stop_event.is_set():
            break
        try:
            await bot.copy_message(chat_id=user_id, from_chat_id=source_chat_id, message_id=source_message_id)
            sent += 1
        except TelegramAPIError as exc:
            failed += 1
            log.info("Broadcast copy failed for user %s: %s", user_id, exc)
            if is_unreachable_chat_error(exc):
                try:
                    await mark_broadcast_unreachable(user_id, str(exc))
                except Exception:
                    log.exception("Could not mark broadcast recipient %s as unreachable", user_id)
            retry_after = getattr(exc, "retry_after", None)
            if retry_after:
                await asyncio.sleep(float(retry_after) + 0.5)
        except Exception as exc:
            failed += 1
            log.exception("Unexpected broadcast failure for user %s: %s", user_id, exc)
        if index % 20 == 0:
            await asyncio.sleep(1)
        else:
            await asyncio.sleep(0.05)
    return sent, failed, len(recipients), stop_event.is_set()


async def _broadcast_album(source_chat_id: int, message_ids: list[int], stop_event: asyncio.Event):
    recipients = await broadcast_recipient_ids()
    sent = failed = 0
    message_ids = sorted(set(int(x) for x in message_ids))
    for index, user_id in enumerate(recipients, 1):
        if stop_event.is_set():
            break
        try:
            copier = getattr(bot, "copy_messages", None)
            if copier and len(message_ids) >= 2:
                await copier(chat_id=user_id, from_chat_id=source_chat_id, message_ids=message_ids)
            else:
                for message_id in message_ids:
                    if stop_event.is_set():
                        break
                    await bot.copy_message(chat_id=user_id, from_chat_id=source_chat_id, message_id=message_id)
                    await asyncio.sleep(0.03)
            if not stop_event.is_set():
                sent += 1
        except TelegramAPIError as exc:
            failed += 1
            log.info("Broadcast album failed for user %s: %s", user_id, exc)
            if is_unreachable_chat_error(exc):
                try:
                    await mark_broadcast_unreachable(user_id, str(exc))
                except Exception:
                    log.exception("Could not mark broadcast recipient %s as unreachable", user_id)
            retry_after = getattr(exc, "retry_after", None)
            if retry_after:
                await asyncio.sleep(float(retry_after) + 0.5)
        except Exception as exc:
            failed += 1
            log.exception("Unexpected broadcast album failure for user %s: %s", user_id, exc)
        if index % 20 == 0:
            await asyncio.sleep(1)
        else:
            await asyncio.sleep(0.05)
    return sent, failed, len(recipients), stop_event.is_set()


async def _run_broadcast(owner_id: int, state: FSMContext, payload: dict, status_message_id: int, stop_event: asyncio.Event):
    try:
        if payload.get("message_ids"):
            sent, failed, total, cancelled = await _broadcast_album(
                int(payload["chat_id"]), payload["message_ids"], stop_event
            )
        else:
            sent, failed, total, cancelled = await _broadcast_single_message(
                int(payload["chat_id"]), int(payload["message_id"]), stop_event
            )
        label = "остановлена по запросу" if cancelled else "завершена"
        report = (
            f"📣 <b>Рассылка {label}</b>\n\n"
            f"Адресатов в выбранной рассылке: {total}\n"
            f"✅ Доставлено: {sent}\n"
            f"⚠️ Ошибок доставки: {failed}\n"
            f"⏸ Не обработано из-за отмены: {max(0, total - sent - failed) if cancelled else 0}"
        )
        await bot.edit_message_text(report, chat_id=owner_id, message_id=status_message_id)
    except Exception:
        log.exception("Broadcast worker failed for owner %s", owner_id)
        try:
            await bot.edit_message_text("⚠️ Рассылка аварийно остановилась. Проверь журнал ошибок.", chat_id=owner_id, message_id=status_message_id)
        except TelegramAPIError:
            pass
    finally:
        try:
            await state.clear()
        except Exception:
            pass
        _BROADCAST_RUNNING.pop(owner_id, None)


async def _flush_broadcast_album(key: tuple[int, int, str], owner_id: int, state: FSMContext):
    try:
        await asyncio.sleep(1.8)
        data = _BROADCAST_ALBUMS.pop(key, None)
        _BROADCAST_ALBUM_TASKS.pop(key, None)
        if not data:
            return
        await state.update_data(broadcast_chat_id=data["chat_id"], broadcast_message_ids=data["message_ids"])
        await state.set_state(AdminBroadcast.confirm)
        recipients = await broadcast_recipient_ids()
        await bot.send_message(
            owner_id,
            f"📣 <b>Альбом собран</b> · элементов: {len(data['message_ids'])}\n"
            f"Доступных получателей: {len(recipients)}. Начать отправку?",
            reply_markup=broadcast_confirm_keyboard()
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Broadcast album collection failed for owner %s", owner_id)
        try:
            await bot.send_message(owner_id, "⚠️ Не удалось собрать альбом для рассылки. Попробуй ещё раз.")
        except TelegramAPIError:
            pass


@dp.message(Command("broadcast"))
async def broadcast_start(message: Message, state: FSMContext):
    if not is_owner(message.from_user.id):
        return
    if message.chat.type != "private":
        await message.answer("Запускай рассылку в личном чате с ботом.")
        return
    if message.from_user.id in _BROADCAST_RUNNING:
        await message.answer("⚠️ У тебя уже идёт рассылка. Сначала останови её кнопкой отмены.")
        return
    await state.clear()
    await state.set_state(AdminBroadcast.text)
    await message.answer(
        "📣 <b>Рассылка</b>\n\n"
        "Отправь сообщение, которое нужно разослать: текст, фото, видео, голосовое, аудио, документ, GIF, стикер, опрос, геолокацию или альбом.\n\n"
        "Сначала покажу количество адресатов и попрошу подтверждение. Отменить можно кнопкой ниже или командой /cancel.",
        reply_markup=broadcast_cancel_keyboard()
    )


@dp.message(AdminBroadcast.text, ~F.successful_payment, ~Command("cancel"))
async def broadcast_send(message: Message, state: FSMContext):
    if not is_owner(message.from_user.id) or message.chat.type != "private":
        await state.clear()
        return
    unsupported = {
        "new_chat_members", "left_chat_member", "new_chat_title", "new_chat_photo",
        "delete_chat_photo", "group_chat_created", "supergroup_chat_created",
        "channel_chat_created", "message_auto_delete_timer_changed", "migrate_to_chat_id",
        "migrate_from_chat_id", "pinned_message", "successful_payment", "refunded_payment",
        "connected_website", "write_access_allowed", "forum_topic_created",
        "forum_topic_closed", "forum_topic_reopened", "general_forum_topic_hidden",
        "general_forum_topic_unhidden", "video_chat_scheduled", "video_chat_started",
        "video_chat_ended", "video_chat_participants_invited", "web_app_data",
    }
    content_type = str(message.content_type)
    if content_type in unsupported or content_type == "unknown":
        await message.answer("Этот тип служебного сообщения нельзя разослать. Отправь обычное сообщение или медиа.")
        return
    if message.media_group_id:
        key = (int(message.from_user.id), int(message.chat.id), str(message.media_group_id))
        data = _BROADCAST_ALBUMS.setdefault(key, {"chat_id": int(message.chat.id), "message_ids": []})
        if int(message.message_id) not in data["message_ids"]:
            data["message_ids"].append(int(message.message_id))
        old_task = _BROADCAST_ALBUM_TASKS.get(key)
        if old_task and not old_task.done():
            old_task.cancel()
        _BROADCAST_ALBUM_TASKS[key] = asyncio.create_task(_flush_broadcast_album(key, int(message.from_user.id), state))
        return
    await state.update_data(broadcast_chat_id=int(message.chat.id), broadcast_message_id=int(message.message_id))
    await state.set_state(AdminBroadcast.confirm)
    recipients = await broadcast_recipient_ids()
    await message.answer(
        f"📣 <b>Сообщение подготовлено</b> · тип: {_broadcast_type_label(message)}\n"
        f"Доступных получателей: <b>{len(recipients)}</b>.\n(Учитываются уникальные ID из профилей, игр и всей сохранённой активности; заблокированные и недоступные чаты исключены.)\n\nОтправить рассылку?",
        reply_markup=broadcast_confirm_keyboard()
    )


@dp.callback_query(F.data == "broadcast:confirm")
async def broadcast_confirm(call: CallbackQuery, state: FSMContext):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    if call.from_user.id in _BROADCAST_RUNNING:
        await call.answer("Рассылка уже выполняется.", show_alert=True)
        return
    if await state.get_state() != AdminBroadcast.confirm.state:
        await call.answer("Нет подготовленной рассылки. Отправь /broadcast заново.", show_alert=True)
        return
    data = await state.get_data()
    if not data.get("broadcast_chat_id") or not (data.get("broadcast_message_id") or data.get("broadcast_message_ids")):
        await call.answer("Сообщение рассылки не найдено. Подготовь его заново.", show_alert=True)
        await state.clear()
        return
    payload = {
        "chat_id": int(data["broadcast_chat_id"]),
        "message_id": int(data["broadcast_message_id"]) if data.get("broadcast_message_id") else None,
        "message_ids": data.get("broadcast_message_ids") or [],
    }
    await state.clear()
    stop_event = asyncio.Event()
    _BROADCAST_RUNNING[call.from_user.id] = stop_event
    try:
        await call.message.edit_text(
            "🚀 <b>Рассылка запущена.</b>\n\nПолучатели обрабатываются по очереди. Нажми кнопку, чтобы остановить дальнейшую отправку.",
            reply_markup=broadcast_cancel_keyboard()
        )
    except TelegramBadRequest:
        pass
    await call.answer("Рассылка запущена.")
    asyncio.create_task(_run_broadcast(call.from_user.id, state, payload, call.message.message_id, stop_event))


@dp.callback_query(F.data == "broadcast:cancel")
async def broadcast_cancel_callback(call: CallbackQuery, state: FSMContext):
    if not is_owner(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    running = _BROADCAST_RUNNING.get(call.from_user.id)
    if running:
        running.set()
        try:
            await call.message.edit_text("⏸ Получена команда остановки. Текущая операция завершится, новые получатели обрабатываться не будут.")
        except TelegramBadRequest:
            pass
        await call.answer("Останавливаю рассылку…")
        return
    cancelled_albums = 0
    for key, task in list(_BROADCAST_ALBUM_TASKS.items()):
        if key[0] == call.from_user.id:
            if not task.done():
                task.cancel()
            _BROADCAST_ALBUM_TASKS.pop(key, None)
            _BROADCAST_ALBUMS.pop(key, None)
            cancelled_albums += 1
    await state.clear()
    try:
        await call.message.edit_text("❌ Рассылка отменена. Ничего не отправлялось.")
    except TelegramBadRequest:
        pass
    await call.answer("Рассылка отменена.")


@dp.message(Command("cancel"))
async def cancel_state(message: Message, state: FSMContext):
    await state.clear()
    owner_id = int(message.from_user.id)
    running = _BROADCAST_RUNNING.get(owner_id)
    if running:
        running.set()
    cancelled_albums = 0
    for key, task in list(_BROADCAST_ALBUM_TASKS.items()):
        if key[0] == owner_id:
            if not task.done():
                task.cancel()
            _BROADCAST_ALBUM_TASKS.pop(key, None)
            _BROADCAST_ALBUMS.pop(key, None)
            cancelled_albums += 1
    suffix = " Сбор альбома для рассылки отменён." if cancelled_albums else ""
    if running:
        await message.answer("⏸ Останавливаю рассылку после текущего запроса." + suffix, reply_markup=main_menu(owner_id))
    else:
        await message.answer("Действие отменено." + suffix, reply_markup=main_menu(owner_id))


async def reminder_loop():
    """Reminds participants about the mandatory reveal date and triggers auto reveal when due."""
    while True:
        try:
            games = await db_all(
                "SELECT * FROM games WHERE status IN ('drawn','finished') AND event_at IS NOT NULL"
            )
            now = datetime.now().astimezone()
            for game in games:
                try:
                    event = datetime.fromisoformat(game["event_at"])
                    if event.tzinfo is None:
                        event = event.astimezone()
                except Exception:
                    continue

                if game["status"] == "finished" and game["reveal_mode"] == "auto" and event <= now:
                    await notify_automatic_reveal(game["id"])
                    continue

                delta = event - now
                kind = None
                if timedelta(hours=23) <= delta <= timedelta(hours=25):
                    kind = "reveal_24h"
                elif timedelta(minutes=50) <= delta <= timedelta(minutes=70):
                    kind = "reveal_1h"
                if not kind:
                    continue
                participants = await db_all("SELECT user_id FROM participants WHERE game_id=?", (game["id"],))
                for participant in participants:
                    try:
                        await db_exec(
                            "INSERT INTO reminders(game_id,user_id,kind,sent_at) VALUES(?,?,?,?)",
                            (game["id"], participant["user_id"], kind, now_iso())
                        )
                    except Exception:
                        continue
                    try:
                        when = "завтра" if kind == "reveal_24h" else "примерно через час"
                        await bot.send_message(
                            participant["user_id"],
                            f"⏰ Напоминание: дата раскрытия игры «{escape(game['title'])}» наступит {when}! "
                            "Подготовься узнать, кто был твоим Тайным Сантой, и успей выполнить своё задание."
                        )
                    except Exception as exc:
                        log.info("Reveal reminder delivery failed for %s: %s", participant["user_id"], exc)
        except Exception:
            log.exception("Reminder loop error")
        await asyncio.sleep(max(30, REMINDER_CHECK_SECONDS))


async def main():
    global bot
    if not BOT_TOKEN or BOT_TOKEN == "PASTE_YOUR_BOT_TOKEN_HERE":
        raise RuntimeError("Укажи BOT_TOKEN в config.py")
    await init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    bot.session.middleware.register(telegram_connection_retry)
    while True:
        try:
            me = await bot.get_me()
            break
        except TelegramNetworkError:
            log.warning("Telegram API пока недоступен. Повтор подключения через 10 секунд.")
            await asyncio.sleep(10)
    log.info("SQLite database: %s", DB_PATH)
    log.info("Бот запущен: @%s", me.username)
    try:
        await retry_pending_star_refunds()
    except Exception:
        log.exception("Не удалось восстановить все незавершённые возвраты Stars при запуске")
    try:
        await recover_paid_orders()
    except Exception:
        log.exception("Не удалось восстановить безопасные к отправке оплаченные заказы при запуске")
    try:
        await recover_unstarted_free_gifts()
    except Exception:
        log.exception("Не удалось восстановить бесплатные подарки, сохранённые до начала отправки")
    reminder_task = asyncio.create_task(reminder_loop())
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        reminder_task.cancel()
        await bot.session.close()


if __name__ == "__main__":
    if acquire_instance_lock():
        try:
            asyncio.run(main())
        except (KeyboardInterrupt, SystemExit):
            log.info("Бот остановлен")
        finally:
            release_instance_lock()
