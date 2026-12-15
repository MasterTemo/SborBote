import os
import random
import sqlite3
import logging
import asyncio
import json
import datetime as dt
import re
import tempfile
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import (
    Update, BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeAllPrivateChats,
    MessageEntity, InlineKeyboardButton, InlineKeyboardMarkup,
    ReplyKeyboardRemove,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler, TypeHandler,
    ContextTypes, filters,
)
import yt_dlp

# ---------- настройки ----------
TOKEN = os.environ["BOT_TOKEN"]
TZ = ZoneInfo("Europe/Moscow")
REPORT_TIME = dt.time(21, 0, tzinfo=TZ)   # когда слать ежедневный лидерборд
DB_PATH = os.environ.get("DB_PATH", "/data/stats.db")
UNIT = "хуев в жопе"
MEDALS = ["🥇", "🥈", "🥉"]
# Чьи сообщения брать для /мудрость по умолчанию: username (без @) или числовой user_id.
# Если пусто — берётся случайное сообщение любого участника.
WISDOM_USER = os.environ.get("WISDOM_USER", "").lstrip("@").lower()
MIN_WISDOM_LEN = 15   # короче этого («ок», «ахах») не сохраняем
BATTLE_SHARE = 25     # сколько процентов хуев соперника забирает победитель батла
FLEE_PENALTY = 50     # сколько процентов своих хуев теряет тот, кто нажал «Слиться»
BATTLE_TIMEOUT = 600  # секунд на то, чтобы оба сделали выбор, иначе батл отменяется
ROULETTE_COLOR_X = 2  # выплата за угаданный цвет (ставка × 2)
ROULETTE_ZERO_X = 5   # выплата за зеро (ставка × 5)
ROULETTE_DAILY = 3    # сколько круток в сутки на человека
PUDGE_MIN, PUDGE_MAX = 1, 10   # сколько может вытащить хук (раз в сутки)
ANNOUNCE_ROLL_MIN = 60          # публиковать особенно удачный ежедневный бросок
ANNOUNCE_PUDGE_MIN = 7          # публиковать особенно удачный хук Пуджа
ANNOUNCE_ROULETTE_DELTA = 25    # публиковать крупный выигрыш или проигрыш
BOSS_TIME = dt.time(21, 0, tzinfo=TZ)   # босс приходит по субботам в это время
BOSS_DAYS = (6,)        # дни недели: 0 = воскресенье … 6 = суббота
BOSS_DURATION = 3600    # секунд на то, чтобы завалить босса
BOSS_HP_MIN, BOSS_HP_MAX = 30, 65   # HP босса = случайно от 30% до 65% всех хуев чата
BOSS_WIN_BONUS = 30     # +% участникам при победе
BOSS_LOSS_FIGHTER = 10  # −% участникам при поражении
BOSS_LOSS_AFK = 20      # −% тем, кто не вписался, при поражении
NEWYEAR_BONUS = 500
NEWYEAR_ADMIN = "m_temo"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

# ---------- база ----------
try:
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    db = sqlite3.connect(DB_PATH, check_same_thread=False)
except (OSError, sqlite3.Error) as exc:
    raise RuntimeError(
        f"Не удалось открыть SQLite по пути {DB_PATH!r}. Проверь, что каталог доступен для записи "
        "и совпадает с run.persistenceMount в amvera.yml."
    ) from exc
db.executescript("""
CREATE TABLE IF NOT EXISTS rolls (
    chat_id INTEGER, user_id INTEGER, name TEXT, day TEXT, value INTEGER,
    PRIMARY KEY (chat_id, user_id, day)
);
CREATE TABLE IF NOT EXISTS chats (chat_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS messages (
    chat_id INTEGER, user_id INTEGER, username TEXT, name TEXT, text TEXT
);
CREATE INDEX IF NOT EXISTS idx_msg ON messages (chat_id, user_id);
CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, username TEXT, name TEXT);
CREATE TABLE IF NOT EXISTS adjustments (
    chat_id INTEGER, user_id INTEGER, day TEXT, delta INTEGER, reason TEXT
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS kb_carriers (chat_id INTEGER, user_id INTEGER, message_id INTEGER,
    PRIMARY KEY (chat_id, user_id));
CREATE TABLE IF NOT EXISTS battles (
    chat_id INTEGER, day TEXT, p1 INTEGER, p2 INTEGER, winner INTEGER, amount INTEGER
);
CREATE TABLE IF NOT EXISTS user_chats (
    chat_id INTEGER, user_id INTEGER, chat_title TEXT NOT NULL DEFAULT '', last_seen TEXT,
    PRIMARY KEY (chat_id, user_id)
);
CREATE TABLE IF NOT EXISTS dm_context (
    user_id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS gathers (
    gather_id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
    owner INTEGER NOT NULL, title TEXT NOT NULL, chat_title TEXT NOT NULL,
    status_json TEXT NOT NULL, names_json TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_active_gather_chat ON gathers(chat_id) WHERE active=1;
""")
# подтянуть ники тех, кто уже писал в чат до появления таблицы users
db.execute("""INSERT OR IGNORE INTO users
              SELECT user_id, username, name FROM messages GROUP BY user_id""")
# Сохранить выбор групп и для пользователей, уже знакомых старой версии бота.
db.execute("""INSERT OR IGNORE INTO user_chats(chat_id, user_id, chat_title)
              SELECT chat_id, user_id, CAST(chat_id AS TEXT) FROM (
                SELECT chat_id, user_id FROM messages
                UNION SELECT chat_id, user_id FROM rolls
                UNION SELECT chat_id, user_id FROM adjustments
                UNION SELECT chat_id, p1 FROM battles
                UNION SELECT chat_id, p2 FROM battles
              )""")
db.execute("INSERT OR IGNORE INTO chats(chat_id) SELECT DISTINCT chat_id FROM user_chats")
db.commit()


def today() -> str:
    return dt.datetime.now(TZ).date().isoformat()


def group_contexts(user_id: int) -> list[tuple[int, str]]:
    return db.execute(
        "SELECT chat_id, chat_title FROM user_chats WHERE user_id=? ORDER BY last_seen DESC, chat_title",
        (user_id,),
    ).fetchall()


def context_keyboard(
    user_id: int, chats: list[tuple[int, str]], selected_id: int | None = None,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            ("✅ " if chat_id == selected_id else "") + (title or str(chat_id))[:47],
            callback_data=f"ctx:{user_id}:{chat_id}",
        )]
        for chat_id, title in chats
    ])


async def selected_chat(update: Update) -> int | None:
    """Выбирает групповой баланс, к которому привязаны ЛС-команды пользователя."""
    user, msg = update.effective_user, update.effective_message
    row = db.execute("SELECT chat_id FROM dm_context WHERE user_id=?", (user.id,)).fetchone()
    chats = group_contexts(user.id)
    valid_ids = {chat_id for chat_id, _ in chats}
    if row and row[0] in valid_ids:
        return row[0]
    if not chats:
        await msg.reply_text("Сначала напиши /chat в нужной группе, потом открой ЛС бота и повтори команду.")
        return None
    if len(chats) == 1:
        db.execute("INSERT OR REPLACE INTO dm_context VALUES (?,?)", (user.id, chats[0][0]))
        db.commit()
        return chats[0][0]
    await msg.reply_text("Для какой группы выполнить команду?", reply_markup=context_keyboard(user.id, chats))
    return None


async def context_click(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    _, owner_id, chat_id = q.data.split(":")
    if q.from_user.id != int(owner_id):
        await q.answer("Это не твой выбор 👀", show_alert=True)
        return
    if not db.execute("SELECT 1 FROM user_chats WHERE chat_id=? AND user_id=?", (int(chat_id), q.from_user.id)).fetchone():
        await q.answer("Эта группа больше не доступна.", show_alert=True)
        return
    db.execute("INSERT OR REPLACE INTO dm_context VALUES (?,?)", (q.from_user.id, int(chat_id)))
    db.commit()
    await q.answer("Группа выбрана")
    row = db.execute("SELECT chat_title FROM user_chats WHERE chat_id=? AND user_id=?",
                     (int(chat_id), q.from_user.id)).fetchone()
    await q.edit_message_text(f"Готово. Личные команды теперь работают для группы: {escape(row[0] or str(chat_id))}.")


async def chat_link(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat, msg, user = update.effective_chat, update.effective_message, update.effective_user
    if chat.type == "private":
        chats = group_contexts(user.id)
        if not chats:
            await msg.reply_text("Пока не вижу привязанных групп. Напиши /chat в каждой группе, где хочешь играть.")
            return
        row = db.execute("SELECT chat_id FROM dm_context WHERE user_id=?", (user.id,)).fetchone()
        selected_id = row[0] if row else None
        await msg.reply_text(
            "Выбери группу для личных команд. Лимиты и баланс ведутся отдельно в каждой:",
            reply_markup=context_keyboard(user.id, chats, selected_id),
        )
        return
    db.execute("INSERT OR IGNORE INTO chats VALUES (?)", (chat.id,))
    db.execute("INSERT OR REPLACE INTO user_chats VALUES (?,?,?,?)",
               (chat.id, user.id, chat.title or str(chat.id), today()))
    db.execute("INSERT OR REPLACE INTO dm_context VALUES (?,?)", (user.id, chat.id))
    db.commit()
    await msg.reply_text("Готово. Открой ЛС бота — накопления и рулетка теперь доступны там.")


def time_to_reset() -> str:
    """Сколько осталось до полуночи по Москве (сброс дневной попытки)."""
    now = dt.datetime.now(TZ)
    midnight = dt.datetime.combine(now.date() + dt.timedelta(days=1), dt.time(0, 0), TZ)
    secs = int((midnight - now).total_seconds())
    h, m, s = secs // 3600, secs % 3600 // 60, secs % 60
    return f"{h} ч {m} мин" if h or m else f"{s} сек"


def user_total(chat_id: int, user_id: int) -> int:
    """Броски + выигрыши/проигрыши в батлах."""
    return db.execute(
        """SELECT COALESCE((SELECT SUM(value) FROM rolls WHERE chat_id=? AND user_id=?), 0)
                + COALESCE((SELECT SUM(delta) FROM adjustments WHERE chat_id=? AND user_id=?), 0)""",
        (chat_id, user_id, chat_id, user_id),
    ).fetchone()[0]


def comment(v: int) -> str:
    if v == 1:
        return "Скромно, но со вкусом."
    if v == 69:
        return "Nice."
    if v == 100:
        return "💯 АБСОЛЮТНЫЙ МАКСИМУМ. Легенда."
    if v < 15:
        return "Разминка."
    if v < 50:
        return "Держится молодцом."
    if v < 85:
        return "Серьёзная заявка."
    return "Это уже спорт высоких достижений."


# ---------- команды ----------
async def spravlyus(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if chat.type != "private":
        await msg.reply_text("🎲 Управление накоплениями — в ЛС боту. Открой бота и нажми /start.")
        return
    target_chat = await selected_chat(update)
    if target_chat is None:
        return
    name = user.full_name

    row = db.execute(
        "SELECT value FROM rolls WHERE chat_id=? AND user_id=? AND day=?",
        (target_chat, user.id, today()),
    ).fetchone()
    if row:
        await msg.reply_text(
            f"⛔️ СТОП, <b>{escape(name)}</b>! Ты сегодня уже справился: <b>{row[0]}</b>.\n"
            f"Следующая попытка через <b>{time_to_reset()}</b>",
            parse_mode=ParseMode.HTML,
        )
        return

    v = random.randint(1, 100)
    db.execute("INSERT INTO rolls VALUES (?,?,?,?,?)", (target_chat, user.id, name, today(), v))
    db.commit()
    total = user_total(target_chat, user.id)

    await msg.reply_text(
        f"У <b>{escape(name)}</b> {v} {UNIT}! {comment(v)}\n"
        f"Всего за всё время: <b>{total}</b>",
        parse_mode=ParseMode.HTML,
    )
    if v >= ANNOUNCE_ROLL_MIN:
        await ctx.bot.send_message(target_chat,
            f"🎲 <b>{escape(name)}</b> выбросил(а) <b>{v}</b> — {comment(v)}",
            parse_mode=ParseMode.HTML)


def leaderboard_text(chat_id: int) -> str | None:
    rows = db.execute(
        """SELECT t.user_id, SUM(t.v),
                  (SELECT COUNT(*) FROM rolls r WHERE r.chat_id=? AND r.user_id=t.user_id),
                  COALESCE((SELECT name FROM users u WHERE u.user_id=t.user_id),
                           (SELECT name FROM rolls r WHERE r.chat_id=? AND r.user_id=t.user_id
                            ORDER BY day DESC LIMIT 1), '???')
           FROM (SELECT user_id, value AS v FROM rolls WHERE chat_id=?
                 UNION ALL
                 SELECT user_id, delta AS v FROM adjustments WHERE chat_id=?) t
           GROUP BY t.user_id ORDER BY SUM(t.v) DESC""",
        (chat_id, chat_id, chat_id, chat_id),
    ).fetchall()
    if not rows:
        return None
    lines = ["🏆 <b>Лидерборд за всё время</b>"]
    for i, (_, total, days, name) in enumerate(rows):
        place = MEDALS[i] if i < 3 else f"{i + 1}."
        lines.append(f"{place} {escape(name)} — <b>{total}</b> (дней: {days})")
    return "\n".join(lines)


def today_text(chat_id: int) -> str:
    rows = db.execute(
        "SELECT name, value FROM rolls WHERE chat_id=? AND day=? ORDER BY value DESC",
        (chat_id, today()),
    ).fetchall()
    if not rows:
        return "📅 Сегодня никто не справился. Слабаки."
    lines = ["📅 <b>Сегодня</b>"]
    for name, v in rows:
        lines.append(f"• {escape(name)} — {v}")
    lines.append(f"\nКороль дня: <b>{escape(rows[0][0])}</b> 👑")
    fights = db.execute(
        """SELECT (SELECT name FROM users WHERE user_id=winner),
                  (SELECT name FROM users WHERE user_id=CASE WHEN winner=p1 THEN p2 ELSE p1 END),
                  amount
           FROM battles WHERE chat_id=? AND day=?""",
        (chat_id, today()),
    ).fetchall()
    if fights:
        lines.append("\n⚔️ <b>Батлы дня</b>")
        for w, l, a in fights:
            lines.append(f"• {escape(w or '???')} отжал {a} у {escape(l or '???')}")
    return "\n".join(lines)


async def top(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == "private":
        await update.effective_message.reply_text("Топы вызываются в общем чате: /top или /today.")
        return
    text = leaderboard_text(update.effective_chat.id) or "Пока никто не справлялся. Накопить можно в ЛС боту: /chat в группе, затем /spravlyus в ЛС."
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML)


async def today_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == "private":
        await update.effective_message.reply_text("Итоги дня доступны в общем чате: /today.")
        return
    await update.effective_message.reply_text(today_text(update.effective_chat.id), parse_mode=ParseMode.HTML)


async def collect(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Тихо сохраняет обычные текстовые сообщения — из них потом берётся мудрость."""
    msg, user = update.effective_message, update.effective_user
    text = (msg.text or "").strip()
    if not user or user.is_bot or len(text) < MIN_WISDOM_LEN or text.startswith("/"):
        return
    if text.lower().startswith("я справлюсь") or text in BUTTON_TEXTS:
        return
    db.execute(
        "INSERT INTO messages VALUES (?,?,?,?,?)",
        (msg.chat_id, user.id, (user.username or "").lower(), user.full_name, text),
    )
    db.commit()


BOT_USERNAME = ""


def ctx_bot_username() -> str:
    return BOT_USERNAME


def pick_target(update: Update) -> tuple[str, tuple] | None:
    """Кого цитировать: ответ на сообщение > @username в команде > WISDOM_USER > кто угодно."""
    msg = update.effective_message
    if msg.reply_to_message and msg.reply_to_message.from_user:
        return "user_id=?", (msg.reply_to_message.from_user.id,)
    # «/мудрость от @vasya», «/мудрость @vasya» или тег человека без ника
    for ent in msg.entities or ():
        if ent.type == MessageEntity.TEXT_MENTION and ent.user:
            return "user_id=?", (ent.user.id,)
        if ent.type == MessageEntity.MENTION:
            nick = msg.parse_entity(ent).lstrip("@").lower()
            if nick != ctx_bot_username():
                return "username=?", (nick,)
    return pick_default_target()


def pick_default_target() -> tuple[str, tuple] | None:
    if WISDOM_USER:
        if WISDOM_USER.isdigit():
            return "user_id=?", (int(WISDOM_USER),)
        return "username=?", (WISDOM_USER,)
    return None


def wisdom_text(chat_id: int, target: tuple[str, tuple] | None) -> str:
    where, params = target if target else ("1=1", ())
    row = db.execute(
        f"SELECT name, text FROM messages WHERE chat_id=? AND {where} ORDER BY RANDOM() LIMIT 1",
        (chat_id, *params),
    ).fetchone()
    if not row:
        return "Мудрец пока молчит. Пусть сначала скажет что-нибудь умное 🤔"
    name, text = row
    return f"📜 <i>«{escape(text)}»</i>\n\n— {escape(name)}, великий мыслитель современности"


async def wisdom(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if update.effective_chat.type == "private":
        await msg.reply_text("Мудрость вызывается в общем чате: /мудрость.")
        return
    await msg.reply_text(wisdom_text(msg.chat_id, pick_target(update)), parse_mode=ParseMode.HTML)


async def forget_me(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text("Управление сохранёнными сообщениями — в ЛС боту: /zabud.")
        return
    target_chat = await selected_chat(update)
    if target_chat is None:
        return
    cur = db.execute(
        "DELETE FROM messages WHERE chat_id=? AND user_id=?",
        (target_chat, update.effective_user.id),
    )
    db.commit()
    await update.effective_message.reply_text(f"Забыл твои сообщения ({cur.rowcount} шт.). Больше не цитирую... пока ты снова не напишешь.")


# ---------- пересылка публичных Instagram Reels из ЛС в активную группу ----------
MAX_REEL_BYTES = 50 * 1024 * 1024
INSTAGRAM_URL_RE = re.compile(r"https?://(?:www\.)?(?:instagram\.com|instagr\.am)/[^\s<>]+", re.IGNORECASE)


def download_public_reel(url: str, directory: str) -> str:
    options = {
        "outtmpl": str(Path(directory) / "reel.%(ext)s"),
        "format": "best[ext=mp4]/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "max_filesize": MAX_REEL_BYTES,
    }
    with yt_dlp.YoutubeDL(options) as downloader:
        info = downloader.extract_info(url, download=True)
        path = info.get("filepath") or downloader.prepare_filename(info)
    if not Path(path).is_file():
        candidates = list(Path(directory).glob("reel.*"))
        if not candidates:
            raise FileNotFoundError("Загрузчик не сохранил видеофайл.")
        path = str(candidates[0])
    return path


async def instagram_reel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, user = update.effective_message, update.effective_user
    match = INSTAGRAM_URL_RE.search(msg.text or "")
    if not match:
        return
    url = match.group(0).rstrip(".,!?)")
    if not re.match(r"(?i)^https?://(?:www\.)?(?:instagram\.com|instagr\.am)/(?:reel|reels|share/reel)/", url):
        await msg.reply_text("Пока принимаю только ссылки на Instagram Reels.")
        return
    target_chat = await selected_chat(update)
    if target_chat is None:
        return

    status = await msg.reply_text("⏬ Пробую скачать Reel…")
    try:
        with tempfile.TemporaryDirectory(prefix="jopka_reel_") as directory:
            path = await asyncio.to_thread(download_public_reel, url, directory)
            size = Path(path).stat().st_size
            if size > MAX_REEL_BYTES:
                await status.edit_text("Видео больше лимита Telegram в 50 МБ, отправить его не получилось.")
                return
            with open(path, "rb") as video:
                await ctx.bot.send_video(
                    chat_id=target_chat,
                    video=video,
                    filename=Path(path).name,
                    caption=f"🎬 Reel от {escape(user.full_name)}",
                    parse_mode=ParseMode.HTML,
                    supports_streaming=True,
                )
        await status.edit_text("Готово — видео отправлено в выбранный чат.")
    except Exception as exc:
        logging.info("Не удалось скачать или отправить Instagram Reel: %s", exc)
        await status.edit_text(
            "Не получилось скачать этот Reel. Он может быть приватным, недоступным для загрузки "
            "или Instagram мог изменить страницу. Попробуй прислать видеофайл напрямую."
        )


# ---------- батл: камень-ножницы-бумага ----------
RPS = {"rock": "🪨 камень", "scissors": "✂️ ножницы", "paper": "📄 бумага"}
BEATS = {"rock": "scissors", "scissors": "paper", "paper": "rock"}
BATTLES: dict[int, dict] = {}   # активные батлы, живут в памяти
_battle_seq = 0


# ---------- сбор: личный ready check со сводкой в группе ----------
GATHERS: dict[int, dict] = {}       # кэш активных сборов из SQLite
ACTIVE_GATHERS: dict[int, int] = {} # chat_id -> gather_id

for row in db.execute(
    "SELECT gather_id, chat_id, message_id, owner, title, chat_title, status_json, names_json FROM gathers WHERE active=1"
):
    gather_id, chat_id, message_id, owner, title, chat_title, status_json, names_json = row
    g = {
        "id": gather_id,
        "chat": chat_id,
        "message_id": message_id,
        "owner": owner,
        "title": title,
        "chat_title": chat_title,
        "status": {int(uid): status for uid, status in json.loads(status_json).items()},
        "names": {int(uid): name for uid, name in json.loads(names_json).items()},
    }
    GATHERS[gather_id] = g
    ACTIVE_GATHERS[chat_id] = gather_id


def save_gather(g: dict):
    db.execute(
        """INSERT OR REPLACE INTO gathers
           (gather_id, chat_id, message_id, owner, title, chat_title, status_json, names_json, active)
           VALUES (?,?,?,?,?,?,?,?,1)""",
        (g["id"], g["chat"], g["message_id"], g["owner"], g["title"], g["chat_title"],
         json.dumps(g["status"], ensure_ascii=False), json.dumps(g["names"], ensure_ascii=False)),
    )
    db.commit()


def gather_text(g: dict, closed: bool = False) -> str:
    groups = (
        ("ready", "✅ Готовы"),
        ("no", "❌ Не смогут"),
        ("pending", "⏳ Не ответили"),
        ("unreachable", "⚠️ ЛС недоступны"),
    )
    lines = [f"📣 <b>СБОР: {escape(g['title'])}</b>", ""]
    for key, label in groups:
        ids = [uid for uid, status in g["status"].items() if status == key]
        names = [escape(g["names"].get(uid, str(uid))[:32]) for uid in ids[:12]]
        extra = len(ids) - len(names)
        detail = ", ".join(names) + (f" и ещё {extra}" if extra > 0 else "")
        lines.append(f"{label}: <b>{len(ids)}</b>" + (f" — {detail}" if detail else ""))
    lines.extend(["", "Список отмечается по ответам в ЛС. Проверка рассылается участникам, которых бот уже видел."])
    if any(status == "unreachable" for status in g["status"].values()) and not closed:
        lines.append("Чтобы получить ЛС от бота, участникам нужно сначала открыть его и нажать /start.")
    if closed:
        lines.append("\n🔒 <b>Сбор закрыт.</b>")
    return "\n".join(lines)


def gather_keyboard(gather_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("⏹ Закрыть сбор", callback_data=f"gatherclose:{gather_id}")
    ]])


async def update_gather_message(bot, g: dict, closed: bool = False):
    await bot.edit_message_text(
        chat_id=g["chat"],
        message_id=g["message_id"],
        text=gather_text(g, closed=closed),
        parse_mode=ParseMode.HTML,
        reply_markup=None if closed else gather_keyboard(g["id"]),
    )


def gather_reply_keyboard(gather_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Буду", callback_data=f"gather:{gather_id}:ready")],
        [InlineKeyboardButton("❌ Не смогу", callback_data=f"gather:{gather_id}:no")],
    ])


async def gather(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if chat.type == "private":
        await msg.reply_text("Сбор запускается в общем чате: /сбор [название или повод].")
        return
    active_id = ACTIVE_GATHERS.get(chat.id)
    if active_id is not None and active_id in GATHERS:
        await msg.reply_text("В этом чате уже идёт сбор. Закрой его кнопкой в сводке, затем создай новый.")
        return

    title = (msg.text or "").split(maxsplit=1)
    title = title[1].strip() if len(title) > 1 and title[1].strip() else "Кто будет?"
    participants = db.execute(
        """SELECT uc.user_id, COALESCE(u.name, CAST(uc.user_id AS TEXT))
           FROM user_chats uc LEFT JOIN users u ON u.user_id=uc.user_id
           WHERE uc.chat_id=? ORDER BY COALESCE(u.name, '')""",
        (chat.id,),
    ).fetchall()
    if not participants:
        await msg.reply_text("Пока не знаю участников. Пусть каждый напишет /chat в группе, затем повтори сбор.")
        return

    gather_id = random.randrange(100_000_000, 1_000_000_000)
    while gather_id in GATHERS:
        gather_id = random.randrange(100_000_000, 1_000_000_000)
    g = {
        "id": gather_id,
        "chat": chat.id,
        "chat_title": chat.title or str(chat.id),
        "title": title,
        "owner": user.id,
        "status": {uid: "pending" for uid, _ in participants},
        "names": {uid: name for uid, name in participants},
    }
    GATHERS[gather_id] = g
    ACTIVE_GATHERS[chat.id] = gather_id
    status_message = await msg.reply_text(
        gather_text(g), parse_mode=ParseMode.HTML, reply_markup=gather_keyboard(gather_id),
    )
    g["message_id"] = status_message.message_id
    save_gather(g)

    for uid, _ in participants:
        try:
            await ctx.bot.send_message(
                uid,
                f"📣 <b>Проверка готовности</b>\nГруппа: <b>{escape(g['chat_title'])}</b>\nСбор: <b>{escape(title)}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=gather_reply_keyboard(gather_id),
            )
        except Exception as e:
            logging.info("Не удалось отправить ready check пользователю %s: %s", uid, e)
            g["status"][uid] = "unreachable"
    save_gather(g)
    await update_gather_message(ctx.bot, g)


async def gather_click(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    _, gather_id, answer = q.data.split(":")
    if answer not in ("ready", "no"):
        await q.answer("Неизвестный ответ.", show_alert=True)
        return
    g = GATHERS.get(int(gather_id))
    if not g or ACTIVE_GATHERS.get(g["chat"]) != int(gather_id):
        await q.answer("Этот сбор уже закрыт.", show_alert=True)
        return
    uid = q.from_user.id
    if uid not in g["status"]:
        await q.answer("Этот сбор не предназначен для тебя.", show_alert=True)
        return
    g["status"][uid] = answer
    save_gather(g)
    await q.answer("Ответ обновлён" if answer == "ready" else "Ответ записан")
    await update_gather_message(ctx.bot, g)


async def gather_close(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    gather_id = int(q.data.split(":")[1])
    g = GATHERS.get(gather_id)
    if not g or ACTIVE_GATHERS.get(g["chat"]) != gather_id:
        await q.answer("Сбор уже не активен. Убираю старую кнопку.")
        if q.message:
            try:
                old_text = q.message.text_html or q.message.text or "Сбор"
                if "Сбор закрыт" not in old_text:
                    await q.message.edit_text(
                        old_text + "\n\n🔒 <b>Сбор закрыт.</b>", parse_mode=ParseMode.HTML,
                    )
                else:
                    await q.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
        return
    await q.answer("Сбор закрыт")
    await update_gather_message(ctx.bot, g, closed=True)
    db.execute("UPDATE gathers SET active=0 WHERE gather_id=?", (gather_id,))
    db.commit()
    ACTIVE_GATHERS.pop(g["chat"], None)
    GATHERS.pop(gather_id, None)


async def track_user(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Запоминает пользователя и группы, чтобы ЛС-команды знали нужный баланс."""
    u = update.effective_user
    if u and not u.is_bot:
        db.execute(
            "INSERT INTO users VALUES (?,?,?) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, name=excluded.name",
            (u.id, (u.username or "").lower(), u.full_name),
        )
        chat = update.effective_chat
        if chat and chat.type in ("group", "supergroup"):
            db.execute("INSERT OR IGNORE INTO chats VALUES (?)", (chat.id,))
            db.execute("INSERT OR REPLACE INTO user_chats VALUES (?,?,?,?)",
                       (chat.id, u.id, chat.title or str(chat.id), today()))
        db.commit()


def find_opponent(msg) -> tuple[int, str] | str:
    """Возвращает (user_id, имя) соперника или текст ошибки."""
    if msg.reply_to_message and msg.reply_to_message.from_user:
        u = msg.reply_to_message.from_user
        return (u.id, u.full_name) if not u.is_bot else "С ботами не дерёмся."
    for ent in msg.entities or ():
        if ent.type == MessageEntity.TEXT_MENTION and ent.user:
            return ent.user.id, ent.user.full_name
        if ent.type == MessageEntity.MENTION:
            nick = msg.parse_entity(ent).lstrip("@").lower()
            if nick == BOT_USERNAME:
                continue
            row = db.execute("SELECT user_id, name FROM users WHERE username=?", (nick,)).fetchone()
            if row:
                return row[0], row[1]
            return f"Не знаю, кто такой @{nick}. Пусть сначала напишет что-нибудь в чат."
    return "Кого вызываешь? Напиши /батл @ник или ответь командой на сообщение соперника."


def played_today(chat_id: int, user_id: int) -> bool:
    return db.execute(
        "SELECT 1 FROM battles WHERE chat_id=? AND day=? AND (p1=? OR p2=?)",
        (chat_id, today(), user_id, user_id),
    ).fetchone() is not None


def in_active_battle(chat_id: int, user_id: int) -> bool:
    return any(b["chat"] == chat_id and user_id in (b["p1"], b["p2"]) for b in BATTLES.values())


def battle_text(b: dict, note: str = "") -> str:
    def status(uid):
        return "✅ выбрал" if uid in b["choices"] else "🤔 думает"
    return (
        f"⚔️ <b>БАТЛ {UNIT.upper()}!</b>\n"
        f"<b>{escape(b['n1'])}</b> 🆚 <b>{escape(b['n2'])}</b>\n"
        f"Победитель забирает {BATTLE_SHARE}% {UNIT} соперника.\n\n"
        f"{escape(b['n1'])}: {status(b['p1'])}\n"
        f"{escape(b['n2'])}: {status(b['p2'])}"
        + (f"\n\n{note}" if note else "")
        + f"\n\nНа выбор {BATTLE_TIMEOUT // 60} мин. Выбор видишь только ты."
    )


def battle_keyboard(bid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=f"rps:{bid}:{key}") for key, label in RPS.items()],
        [InlineKeyboardButton(f"🏳️ Слиться (−{FLEE_PENALTY}%)", callback_data=f"rps:{bid}:flee")],
    ])


def battle_check(chat_id: int, p1: int, p2: int, n2: str) -> str | None:
    """Текст ошибки, если батл начать нельзя."""
    if p1 == p2:
        return "Сам с собой батлиться — это уже клиника."
    for uid, who_played, who_busy in ((p1, "Ты сегодня уже", "Ты уже"),
                                      (p2, f"{escape(n2)} сегодня уже", f"{escape(n2)} уже")):
        if played_today(chat_id, uid):
            return f"⛔️ {who_played} батлился. Следующий батл через <b>{time_to_reset()}</b>"
        if in_active_battle(chat_id, uid):
            return f"{who_busy} в батле, дождись окончания."
    return None


def new_battle(ctx, chat_id: int, p1: int, n1: str, p2: int, n2: str) -> tuple[int, dict]:
    global _battle_seq
    _battle_seq += 1
    b = {"chat": chat_id, "p1": p1, "n1": n1, "p2": p2, "n2": n2, "choices": {}}
    BATTLES[_battle_seq] = b
    b["job"] = ctx.job_queue.run_once(battle_timeout, BATTLE_TIMEOUT, data=_battle_seq)
    return _battle_seq, b


async def battle(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if chat.type == "private":
        await msg.reply_text("Батлы только в групповом чате.")
        return
    opp = find_opponent(msg)
    if isinstance(opp, str):
        await msg.reply_text(opp)
        return
    opp_id, opp_name = opp
    err = battle_check(chat.id, user.id, opp_id, opp_name)
    if err:
        await msg.reply_text(err, parse_mode=ParseMode.HTML)
        return
    bid, b = new_battle(ctx, chat.id, user.id, user.full_name, opp_id, opp_name)
    b["msg"] = await msg.reply_text(battle_text(b), parse_mode=ParseMode.HTML, reply_markup=battle_keyboard(bid))


async def battle_timeout(ctx: ContextTypes.DEFAULT_TYPE):
    b = BATTLES.pop(ctx.job.data, None)
    if not b:
        return
    slow = [b[n] for p, n in (("p1", "n1"), ("p2", "n2")) if b[p] not in b["choices"]]
    await b["msg"].edit_text(
        f"⌛️ Батл отменён: {escape(', '.join(slow))} так и не решился. Струсил, видимо.",
        parse_mode=ParseMode.HTML,
    )


async def battle_click(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    _, bid, choice = q.data.split(":")
    b = BATTLES.get(int(bid))
    if not b:
        await q.answer("Этот батл уже закончился.")
        return
    uid = q.from_user.id
    if uid not in (b["p1"], b["p2"]):
        await q.answer("Это не твой батл, не лезь 👀", show_alert=True)
        return

    if choice == "flee":
        BATTLES.pop(int(bid))
        b["job"].schedule_removal()
        name = b["n1"] if uid == b["p1"] else b["n2"]
        fine = max(0, user_total(b["chat"], uid)) * FLEE_PENALTY // 100
        if fine:
            db.execute("INSERT INTO adjustments VALUES (?,?,?,?,?)", (b["chat"], uid, today(), -fine, "flee"))
            db.commit()
        await q.answer()
        await q.edit_message_text(
            f"🏳️ <b>{escape(name)}</b> слился и в наказание теряет <b>{fine}</b> {UNIT} ({FLEE_PENALTY}%).\n"
            f"Осталось: <b>{user_total(b['chat'], uid)}</b>. Трусость наказуема.",
            parse_mode=ParseMode.HTML,
        )
        return

    if uid in b["choices"]:
        await q.answer(f"Ты уже выбрал: {RPS[b['choices'][uid]]}")
        return
    b["choices"][uid] = choice
    await q.answer(f"Ты выбрал {RPS[choice]}" + ("" if len(b["choices"]) == 2 else ". Ждём соперника…"))

    if len(b["choices"]) < 2:
        await q.edit_message_text(battle_text(b), parse_mode=ParseMode.HTML, reply_markup=battle_keyboard(int(bid)))
        return

    c1, c2 = b["choices"][b["p1"]], b["choices"][b["p2"]]
    if c1 == c2:
        b["choices"] = {}
        await q.edit_message_text(
            battle_text(b, f"🤝 Ничья: оба выбрали {RPS[c1]}. Переигровка!"),
            parse_mode=ParseMode.HTML, reply_markup=battle_keyboard(int(bid)),
        )
        return

    BATTLES.pop(int(bid))
    b["job"].schedule_removal()
    if BEATS[c1] == c2:
        w, wn, wc, l, ln, lc = b["p1"], b["n1"], c1, b["p2"], b["n2"], c2
    else:
        w, wn, wc, l, ln, lc = b["p2"], b["n2"], c2, b["p1"], b["n1"], c1

    chat_id = b["chat"]
    amount = max(0, user_total(chat_id, l)) * BATTLE_SHARE // 100
    d = today()
    db.execute("INSERT INTO adjustments VALUES (?,?,?,?,?)", (chat_id, w, d, amount, "battle"))
    db.execute("INSERT INTO adjustments VALUES (?,?,?,?,?)", (chat_id, l, d, -amount, "battle"))
    db.execute("INSERT INTO battles VALUES (?,?,?,?,?,?)", (chat_id, d, b["p1"], b["p2"], w, amount))
    db.commit()

    loot = (f"и отжимает <b>{amount}</b> {UNIT}!" if amount
            else "но отжать нечего — у соперника пусто 🤷")
    await q.edit_message_text(
        f"⚔️ <b>ИТОГ БАТЛА</b>\n\n"
        f"{escape(wn)}: {RPS[wc]}\n{escape(ln)}: {RPS[lc]}\n\n"
        f"🏆 <b>{escape(wn)}</b> побеждает {loot}\n\n"
        f"Счёт теперь:\n{escape(wn)} — <b>{user_total(chat_id, w)}</b>\n"
        f"{escape(ln)} — <b>{user_total(chat_id, l)}</b>",
        parse_mode=ParseMode.HTML,
    )


# ---------- рулетка ----------
RED = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}
BET_ALIASES = {
    "red": {"красное", "красный", "красная", "красн", "кр", "к", "red", "r", "🔴"},
    "black": {"черное", "чёрное", "черный", "чёрный", "черн", "чёрн", "ч", "black", "b", "⚫", "⚫️"},
    "zero": {"зеро", "ноль", "0", "zero", "z", "з", "🟢"},
}
BET_LABEL = {"red": "🔴 красное", "black": "⚫️ чёрное", "zero": "🟢 зеро"}
ROULETTE_HELP = (
    "Как играть: <code>/рулетка 5 красное</code>\n"
    f"🔴 красное / ⚫️ чёрное — выигрыш ×{ROULETTE_COLOR_X}\n"
    f"🟢 зеро — выигрыш ×{ROULETTE_ZERO_X}\n"
    f"Не больше {ROULETTE_DAILY} круток в сутки.\n"
    "Вместо числа можно написать <code>все</code> — ва-банк."
)


def parse_bet(words: list[str]) -> tuple[str | None, str | None]:
    """Ищет в словах сумму и на что ставим, в любом порядке."""
    amount = bet = None
    for w in (x.lower().strip(".,!") for x in words):
        if bet is None:
            for key, names in BET_ALIASES.items():
                if w in names:
                    bet = key
                    break
            if bet is not None:
                continue
        if amount is None and (w.isdigit() or w in {"все", "всё", "all", "ва-банк", "вабанк"}):
            amount = w
    return amount, bet


def roulette_check(chat_id: int, user_id: int) -> tuple[int, int] | str:
    """(баланс, круток сегодня) или текст ошибки."""
    spins_today = db.execute(
        "SELECT COUNT(*) FROM adjustments WHERE chat_id=? AND user_id=? AND day=? AND reason='roulette'",
        (chat_id, user_id, today()),
    ).fetchone()[0]
    if spins_today >= ROULETTE_DAILY:
        return (f"⛔️ Казино закрыто: ты уже сделал {ROULETTE_DAILY} крутки сегодня.\n"
                f"Следующая через <b>{time_to_reset()}</b>")
    balance = user_total(chat_id, user_id)
    if balance < 1:
        return "Ставить нечего — ты пуст 🫥"
    return balance, spins_today


async def do_spin(target_msg, chat_id: int, user_id: int, name: str, amount: int, bet: str, spins_today: int):
    """Крутит рулетку, редактируя target_msg (сообщение бота)."""
    await target_msg.edit_text(f"🎰 {escape(name)} ставит {amount} на {BET_LABEL[bet]}… Крутим!", parse_mode=ParseMode.HTML)
    await asyncio.sleep(2)
    n = random.randint(0, 36)
    color = "zero" if n == 0 else ("red" if n in RED else "black")
    if color == bet:
        mult = ROULETTE_ZERO_X if bet == "zero" else ROULETTE_COLOR_X
        delta = amount * (mult - 1)
        verdict = f"🎉 <b>Выигрыш!</b> +{delta} (ставка ×{mult})"
    else:
        delta = -amount
        verdict = f"💀 Мимо. −{amount}"
    db.execute("INSERT INTO adjustments VALUES (?,?,?,?,?)", (chat_id, user_id, today(), delta, "roulette"))
    db.commit()
    await target_msg.edit_text(
        f"🎰 Выпало: <b>{n}</b> {BET_LABEL[color].split()[0]}\n"
        f"{escape(name)} ставил {amount} на {BET_LABEL[bet]}\n\n"
        f"{verdict}\n"
        f"Теперь у тебя: <b>{user_total(chat_id, user_id)}</b>\n"
        f"Круток сегодня осталось: {ROULETTE_DAILY - spins_today - 1}",
        parse_mode=ParseMode.HTML,
    )
    if abs(delta) >= ANNOUNCE_ROULETTE_DELTA:
        result = f"выиграл(а) <b>+{delta}</b>" if delta > 0 else f"проиграл(а) <b>{abs(delta)}</b>"
        await target_msg.get_bot().send_message(
            chat_id,
            f"🎰 <b>{escape(name)}</b> в рулетке {result} {UNIT}.",
            parse_mode=ParseMode.HTML,
        )


async def roulette(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if chat.type != "private":
        await msg.reply_text("🎰 Рулетка доступна только в ЛС боту. Открой бота и используй /roulette.")
        return
    target_chat = await selected_chat(update)
    if target_chat is None:
        return
    amount_s, bet = parse_bet((msg.text or "").split()[1:])
    if amount_s is None or bet is None:
        await roulette_menu(update, ctx)   # без параметров — показываем кнопки
        return
    chk = roulette_check(target_chat, user.id)
    if isinstance(chk, str):
        await msg.reply_text(chk, parse_mode=ParseMode.HTML)
        return
    balance, spins_today = chk
    amount = balance if not amount_s.isdigit() else int(amount_s)
    if amount < 1:
        await msg.reply_text("Ставка должна быть хотя бы 1.")
        return
    if amount > balance:
        await msg.reply_text(f"У тебя всего <b>{balance}</b>, в долг не играем.", parse_mode=ParseMode.HTML)
        return
    spin_msg = await msg.reply_text("🎰 …")
    await do_spin(spin_msg, target_chat, user.id, user.full_name, amount, bet, spins_today)


# ---------- помощь от Пуджа: хук раз в сутки ----------
HOOK_FRAMES = [
    "🪝 Пудж замахивается хуком…",
    "🫲⛓🪝 · · · · · · · · · 🍑",
    "🫲⛓⛓⛓⛓🪝 · · · · · 🍑",
    "🫲⛓⛓⛓⛓⛓⛓⛓⛓🪝🍑\n\n💥 <b>ЕСТЬ ПОПАДАНИЕ!</b>",
    "🫲🪝🍆 ⬅️⬅️⬅️⬅️⬅️ 💨\n\nТянем, тянем…",
]


def pudge_line(v: int) -> str:
    if v == PUDGE_MAX:
        return "🔥 Идеальный хук! Вытащено по максимуму."
    if v == PUDGE_MIN:
        return "Хук задел по касательной… но один всё-таки зацепился."
    if v >= 7:
        return "Мощно зацепил, богатый улов."
    return "Неплохой улов."


async def pudge(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if chat.type != "private":
        await msg.reply_text("🪝 Пудж доступен только в ЛС боту. Открой бота и используй /pudge.")
        return
    target_chat = await selected_chat(update)
    if target_chat is None:
        return
    used = db.execute(
        "SELECT delta FROM adjustments WHERE chat_id=? AND user_id=? AND day=? AND reason='pudge'",
        (target_chat, user.id, today()),
    ).fetchone()
    if used:
        await msg.reply_text(
            f"⛔️ Хук на перезарядке: Пудж сегодня уже вытащил тебе <b>{used[0]}</b>.\n"
            f"Следующий хук через <b>{time_to_reset()}</b>",
            parse_mode=ParseMode.HTML,
        )
        return

    v = random.randint(PUDGE_MIN, PUDGE_MAX)
    # записываем сразу, чтобы двойной клик во время анимации не дал второй хук
    db.execute("INSERT INTO adjustments VALUES (?,?,?,?,?)", (target_chat, user.id, today(), v, "pudge"))
    db.commit()

    anim = await msg.reply_text(HOOK_FRAMES[0])
    for frame in HOOK_FRAMES[1:]:
        await asyncio.sleep(0.8)
        try:
            await anim.edit_text(frame, parse_mode=ParseMode.HTML)
        except Exception:
            pass   # анимация не критична
    await asyncio.sleep(0.8)
    await anim.edit_text(
        f"🪝 <b>Пудж пришёл на помощь!</b> Улов для {escape(user.full_name)}:\n\n"
        f"{'🍆' * v}\n\n"
        f"Вытащено: <b>+{v}</b> {UNIT}. {pudge_line(v)}\n"
        f"Всего теперь: <b>{user_total(target_chat, user.id)}</b>",
        parse_mode=ParseMode.HTML,
    )
    if v >= ANNOUNCE_PUDGE_MIN:
        await ctx.bot.send_message(target_chat,
            f"🪝 <b>{escape(user.full_name)}</b> вытянул(а) Пуджем <b>+{v}</b> {UNIT}! {pudge_line(v)}",
            parse_mode=ParseMode.HTML)


# ---------- рейд-босс по субботам ----------
BOSSES = [
    ("👹", "Повелитель Пустых Жоп"),
    ("🐙", "Щупальцелорд Жопожуй"),
    ("🦖", "Тиранозавр Сухостой"),
    ("👾", "Пожиратель Хуёв из Глубин"),
    ("🧌", "Тролль-Обнулятор"),
]
RAIDS: dict[int, dict] = {}   # chat_id → активный рейд


def chat_member_ids(chat_id: int) -> list[int]:
    rows = db.execute(
        """SELECT user_id FROM rolls WHERE chat_id=:c UNION SELECT user_id FROM messages WHERE chat_id=:c
           UNION SELECT user_id FROM adjustments WHERE chat_id=:c""", {"c": chat_id},
    ).fetchall()
    return [r[0] for r in rows]


def user_name(user_id: int) -> str:
    row = db.execute("SELECT name FROM users WHERE user_id=?", (user_id,)).fetchone()
    return row[0] if row else "???"


def hp_bar(left: int, total: int, width: int = 10) -> str:
    filled = round(width * left / total) if total else 0
    return "🟥" * filled + "⬛️" * (width - filled)


def raid_text(r: dict, footer: str = "") -> str:
    left = max(0, r["hp"] - r["damage"])
    lines = [
        f"{r['emoji']} <b>ПРИШЁЛ БОСС: {escape(r['name']).upper()}</b> {r['emoji']}",
        "",
        f"HP: {hp_bar(left, r['hp'])} {left}/{r['hp']}",
        "",
        f"Чтобы его завалить, нужно всем вместе вложить <b>{r['hp']}</b> {UNIT} "
        f"({r['share']}% от всех хуев чата). Каждый бьёт всем, что у него есть — при этом "
        "<b>ничего не теряет</b>.",
        f"🏆 Победа: участникам <b>+{BOSS_WIN_BONUS}%</b>.",
        f"💀 Поражение: участникам −{BOSS_LOSS_FIGHTER}%, а тем, кто отсиживался, −{BOSS_LOSS_AFK}%.",
    ]
    if r["fighters"]:
        lines += ["", "⚔️ <b>В бою:</b>"]
        lines += [f"• {escape(user_name(u))} — {dmg}" for u, dmg in r["fighters"].items()]
    lines += ["", footer or f"⏳ До конца боя: {BOSS_DURATION // 60} мин с момента появления."]
    return "\n".join(lines)


RAID_KB = InlineKeyboardMarkup([[InlineKeyboardButton("💥 Пизда тебе!", callback_data="boss:hit")]])


async def spawn_boss(bot, job_queue, chat_id: int) -> str | None:
    """Запускает рейд в чате. Возвращает текст ошибки, если не получилось."""
    if chat_id in RAIDS:
        return "Босс уже здесь, бейте его!"
    total = sum(max(0, user_total(chat_id, u)) for u in chat_member_ids(chat_id))
    share = random.randint(BOSS_HP_MIN, BOSS_HP_MAX)
    hp = total * share // 100
    if hp < 1:
        return "В чате слишком мало хуев, босс даже не пришёл."
    emoji, name = random.choice(BOSSES)
    r = {"chat": chat_id, "emoji": emoji, "name": name, "hp": hp, "share": share, "damage": 0, "fighters": {}}
    r["msg"] = await bot.send_message(chat_id, raid_text(r), parse_mode=ParseMode.HTML, reply_markup=RAID_KB)
    r["job"] = job_queue.run_once(boss_timeout, BOSS_DURATION, data=chat_id)
    RAIDS[chat_id] = r
    return None


async def boss_spawn_all(ctx: ContextTypes.DEFAULT_TYPE):
    for (chat_id,) in db.execute("SELECT chat_id FROM chats").fetchall():
        try:
            await spawn_boss(ctx.bot, ctx.job_queue, chat_id)
        except Exception as e:
            logging.warning("Босс не пришёл в %s: %s", chat_id, e)


async def boss_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Ручной вызов босса — только для админов чата (для теста или по настроению)."""
    chat, user, msg = update.effective_chat, update.effective_user, update.effective_message
    if chat.type == "private":
        return
    member = await ctx.bot.get_chat_member(chat.id, user.id)
    if member.status not in ("administrator", "creator"):
        await msg.reply_text(f"Босса призывают только админы. Сам он приходит по субботам в {BOSS_TIME.strftime('%H:%M')}.")
        return
    err = await spawn_boss(ctx.bot, ctx.job_queue, chat.id)
    if err:
        await msg.reply_text(err)


async def newyear_bonus(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Однократный новогодний бонус участникам группы; только @M_Temo-админ."""
    chat, user, msg = update.effective_chat, update.effective_user, update.effective_message
    if chat.type not in ("group", "supergroup"):
        await msg.reply_text("Команда работает только в общем чате.")
        return
    if (user.username or "").lower() != NEWYEAR_ADMIN:
        await msg.reply_text("Эту команду может запустить только @M_Temo.")
        return
    member = await ctx.bot.get_chat_member(chat.id, user.id)
    if member.status not in ("administrator", "creator"):
        await msg.reply_text("Для запуска @M_Temo должен быть администратором этой группы.")
        return

    marker = f"newyear_2027:{chat.id}"
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("SELECT 1 FROM meta WHERE key=?", (marker,)).fetchone():
            db.rollback()
            await msg.reply_text("Новогодние +500 в этой группе уже начисляли 🎄")
            return
        participants = db.execute(
            "SELECT user_id FROM user_chats WHERE chat_id=? ORDER BY user_id", (chat.id,)
        ).fetchall()
        if not participants:
            db.rollback()
            await msg.reply_text("Пока не нашёл участников. Пусть они напишут что-нибудь боту в этой группе.")
            return
        for (user_id,) in participants:
            db.execute(
                "INSERT INTO adjustments VALUES (?,?,?,?,?)",
                (chat.id, user_id, today(), NEWYEAR_BONUS, "newyear_2027"),
            )
        db.execute("INSERT INTO meta VALUES (?, '1')", (marker,))
        db.commit()
    except Exception:
        db.rollback()
        raise

    await msg.reply_text(
        f"🎄 С наступающим Новым 2027 годом! Каждому из {len(participants)} участников, "
        f"которых бот знает в этой группе, начислено по <b>{NEWYEAR_BONUS}</b> хуев. "
        "Пусть запас растёт, а боссов ждёт разгром!",
        parse_mode=ParseMode.HTML,
    )


def finish_raid(r: dict, won: bool) -> list[str]:
    """Начисляет награды/штрафы, возвращает строки с итогами."""
    chat_id, d, out = r["chat"], today(), []
    if won:
        for u in r["fighters"]:
            bonus = max(0, user_total(chat_id, u)) * BOSS_WIN_BONUS // 100
            db.execute("INSERT INTO adjustments VALUES (?,?,?,?,?)", (chat_id, u, d, bonus, "boss_win"))
            out.append(f"• {escape(user_name(u))}: +{bonus}")
    else:
        for u in chat_member_ids(chat_id):
            fighter = u in r["fighters"]
            pct = BOSS_LOSS_FIGHTER if fighter else BOSS_LOSS_AFK
            fine = max(0, user_total(chat_id, u)) * pct // 100
            if fine:
                db.execute("INSERT INTO adjustments VALUES (?,?,?,?,?)",
                           (chat_id, u, d, -fine, "boss_loss" if fighter else "boss_afk"))
            out.append(f"• {escape(user_name(u))}: −{fine}" + ("" if fighter else " (отсиживался 🛋)"))
    db.commit()
    return out


async def boss_click(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    chat_id, u = q.message.chat.id, q.from_user
    r = RAIDS.get(chat_id)
    if not r or r["msg"].message_id != q.message.message_id:
        await q.answer("Этот босс уже всё.")
        return
    if u.id in r["fighters"]:
        await q.answer("Ты уже в бою, зови остальных! 📣")
        return
    dmg = max(0, user_total(chat_id, u.id))
    r["fighters"][u.id] = dmg
    r["damage"] += dmg
    await q.answer(f"💥 Ты вломил боссу на {dmg}! Твои хуи остались при тебе.")

    if r["damage"] >= r["hp"]:
        RAIDS.pop(chat_id)
        r["job"].schedule_removal()
        results = finish_raid(r, won=True)
        await q.edit_message_text(
            raid_text(r, f"🏆 <b>БОСС ПОВЕРЖЕН!</b> {escape(user_name(u.id))} нанёс добивающий удар.\n\n"
                         f"Награда (+{BOSS_WIN_BONUS}%):\n" + "\n".join(results)),
            parse_mode=ParseMode.HTML,
        )
    else:
        await q.edit_message_text(raid_text(r), parse_mode=ParseMode.HTML, reply_markup=RAID_KB)


async def boss_timeout(ctx: ContextTypes.DEFAULT_TYPE):
    r = RAIDS.pop(ctx.job.data, None)
    if not r:
        return
    results = finish_raid(r, won=False)
    await r["msg"].edit_text(
        raid_text(r, f"💀 <b>БОСС ПОБЕДИЛ.</b> {r['emoji']} уходит, довольный.\n\n"
                     f"Потери (участники −{BOSS_LOSS_FIGHTER}%, отсиживавшиеся −{BOSS_LOSS_AFK}%):\n"
                     + "\n".join(results)),
        parse_mode=ParseMode.HTML,
    )


# ---------- кнопки ----------
BTN_ROLL, BTN_ROUL, BTN_BATTLE = "🎲 Я справлюсь", "🎰 Рулетка", "⚔️ Батл"
BTN_PUDGE = "🪝 Пудж"
BTN_HIDE = "🙈 Скрыть меню"
BTN_WISDOM, BTN_TOP, BTN_TODAY, BTN_HELP = "📜 Мудрость", "🏆 Топ", "📅 Сегодня", "❓ Помощь"
CANCEL = "✖️ Отмена"
BUTTON_TEXTS = {BTN_HIDE, BTN_PUDGE, BTN_ROLL, BTN_ROUL, BTN_BATTLE, BTN_WISDOM, BTN_TOP, BTN_TODAY, BTN_HELP}


def chat_people(chat_id: int, exclude: int | None = None, only_with_messages: bool = False) -> list[tuple[int, str]]:
    """Участники, которых бот уже видел в этом чате."""
    src = ("SELECT user_id FROM messages WHERE chat_id=:c" if only_with_messages else
           """SELECT user_id FROM rolls WHERE chat_id=:c UNION SELECT user_id FROM messages WHERE chat_id=:c
              UNION SELECT user_id FROM adjustments WHERE chat_id=:c""")
    rows = db.execute(
        f"SELECT user_id, name FROM users WHERE user_id IN ({src}) ORDER BY name LIMIT 24", {"c": chat_id}
    ).fetchall()
    return [(u, n) for u, n in rows if u != exclude]


def people_keyboard(people, prefix: str, extra_first=None, owner: int | None = None) -> InlineKeyboardMarkup:
    btns = [InlineKeyboardButton(n[:30], callback_data=f"{prefix}:{u}") for u, n in people]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    if extra_first:
        rows.insert(0, [extra_first])
    rows.append([InlineKeyboardButton(CANCEL, callback_data=f"x:{owner or 0}")])
    return InlineKeyboardMarkup(rows)


KEYBOARD_CLEANUP_DELAY = 2   # секунд: даём Telegram доставить клавиатуру, потом подчищаем
# Telegram держит панель кнопок, пока жива сообщение-«носитель», к которому она прикреплена.
# Поэтому при /menu носитель остаётся (один на человека, старые удаляются), а при скрытии
# удаляется всё — без носителя панель пропадает.


async def _cleanup(ctx: ContextTypes.DEFAULT_TYPE):
    chat_id, ids = ctx.job.data
    for mid in ids:
        try:
            await ctx.bot.delete_message(chat_id, mid)
        except Exception:
            pass   # нет прав на удаление чужих сообщений или уже удалено — не страшно


def _old_carrier(chat_id: int, user_id: int) -> list[int]:
    row = db.execute("SELECT message_id FROM kb_carriers WHERE chat_id=? AND user_id=?", (chat_id, user_id)).fetchone()
    return [row[0]] if row else []


async def menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == "private":
        await start(update, ctx)
        return
    await update.effective_message.reply_text("Управление накоплениями переехало в ЛС. Открой бота и нажми /start.")


async def hide_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == "private":
        return
    await update.effective_message.reply_text(
        "👌 Меню скрыто.",
        reply_markup=ReplyKeyboardRemove(selective=True),
        do_quote=True,
    )


async def roulette_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if chat.type != "private":
        await msg.reply_text("🎰 Рулетка доступна только в ЛС боту. Открой бота и используй /roulette.")
        return
    target_chat = await selected_chat(update)
    if target_chat is None:
        return
    chk = roulette_check(target_chat, user.id)
    if isinstance(chk, str):
        await msg.reply_text(chk, parse_mode=ParseMode.HTML)
        return
    balance, spins_today = chk
    u = user.id
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🔴 Красное ×{ROULETTE_COLOR_X}", callback_data=f"rl:{u}:red"),
         InlineKeyboardButton(f"⚫️ Чёрное ×{ROULETTE_COLOR_X}", callback_data=f"rl:{u}:black")],
        [InlineKeyboardButton(f"🟢 Зеро ×{ROULETTE_ZERO_X}", callback_data=f"rl:{u}:zero")],
        [InlineKeyboardButton(CANCEL, callback_data=f"x:{u}")],
    ])
    await msg.reply_text(
        f"🎰 <b>{escape(user.full_name)}</b>, на что ставим?\n"
        f"Баланс: <b>{balance}</b> · круток осталось: {ROULETTE_DAILY - spins_today}",
        parse_mode=ParseMode.HTML, reply_markup=kb,
    )


async def battle_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, user, chat = update.effective_message, update.effective_user, update.effective_chat
    if played_today(chat.id, user.id):
        await msg.reply_text(f"⛔️ Ты сегодня уже батлился. Следующий батл через <b>{time_to_reset()}</b>",
                             parse_mode=ParseMode.HTML)
        return
    people = chat_people(chat.id, exclude=user.id)
    if not people:
        await msg.reply_text("Вызывать некого — бот пока никого тут не видел. Пусть народ что-нибудь напишет.")
        return
    await msg.reply_text(f"⚔️ <b>{escape(user.full_name)}</b>, кого вызываешь?", parse_mode=ParseMode.HTML,
                         reply_markup=people_keyboard(people, f"bt:{user.id}", owner=user.id))


async def wisdom_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    people = chat_people(chat.id, only_with_messages=True)
    first = InlineKeyboardButton("🎲 Мудрец чата" if WISDOM_USER else "🎲 Кто угодно", callback_data="wz:def")
    await update.effective_message.reply_text("📜 Чью мудрость послушаем?",
                                              reply_markup=people_keyboard(people, "wz", extra_first=first))


async def menu_click(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    parts = q.data.split(":")
    kind, clicker = parts[0], q.from_user
    chat_id = q.message.chat.id
    if kind in ("rl", "ra") and q.message.chat.type != "private":
        await q.answer("Рулетка доступна только в ЛС боту.", show_alert=True)
        return
    if q.message.chat.type == "private":
        row = db.execute("SELECT chat_id FROM dm_context WHERE user_id=?", (clicker.id,)).fetchone()
        if not row:
            await q.answer("Сначала привяжи группу командой /chat.", show_alert=True)
            return
        chat_id = row[0]
        if kind == "wz":
            await q.answer("Мудрость вызывается в общем чате.", show_alert=True)
            return

    # меню, привязанные к конкретному человеку
    if kind in ("x", "rl", "ra", "bt"):
        owner = int(parts[1])
        if owner and clicker.id != owner:
            await q.answer("Это не твоё меню 👀", show_alert=True)
            return

    if kind == "x":
        await q.answer()
        await q.message.delete()
        return

    if kind == "wz":
        await q.answer()
        target = pick_default_target() if parts[1] == "def" else ("user_id=?", (int(parts[1]),))
        await q.edit_message_text(wisdom_text(chat_id, target), parse_mode=ParseMode.HTML)
        return

    if kind == "rl":   # выбран цвет → выбираем сумму
        bet = parts[2]
        chk = roulette_check(chat_id, clicker.id)
        if isinstance(chk, str):
            await q.answer()
            await q.edit_message_text(chk, parse_mode=ParseMode.HTML)
            return
        balance, _ = chk
        amounts = [a for a in (1, 5, 10, 25, 50, 100) if a < balance]
        btns = [InlineKeyboardButton(str(a), callback_data=f"ra:{clicker.id}:{bet}:{a}") for a in amounts]
        rows = [btns[i:i + 3] for i in range(0, len(btns), 3)]
        rows.append([InlineKeyboardButton(f"💰 Ва-банк ({balance})", callback_data=f"ra:{clicker.id}:{bet}:all")])
        rows.append([InlineKeyboardButton(CANCEL, callback_data=f"x:{clicker.id}")])
        await q.answer()
        await q.edit_message_text(
            f"🎰 Ставка на {BET_LABEL[bet]}. Сколько ставим?\nБаланс: <b>{balance}</b>",
            parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(rows),
        )
        return

    if kind == "ra":   # выбрана сумма → крутим
        bet, amt = parts[2], parts[3]
        chk = roulette_check(chat_id, clicker.id)
        await q.answer()
        if isinstance(chk, str):
            await q.edit_message_text(chk, parse_mode=ParseMode.HTML)
            return
        balance, spins_today = chk
        amount = balance if amt == "all" else int(amt)
        if amount > balance:
            await q.edit_message_text(f"У тебя всего <b>{balance}</b>, в долг не играем.", parse_mode=ParseMode.HTML)
            return
        await do_spin(q.message, chat_id, clicker.id, clicker.full_name, amount, bet, spins_today)
        return

    if kind == "bt":   # выбран соперник → начинаем батл в этом же сообщении
        opp_id = int(parts[2])
        row = db.execute("SELECT name FROM users WHERE user_id=?", (opp_id,)).fetchone()
        opp_name = row[0] if row else "???"
        err = battle_check(chat_id, clicker.id, opp_id, opp_name)
        await q.answer()
        if err:
            await q.edit_message_text(err, parse_mode=ParseMode.HTML)
            return
        bid, b = new_battle(ctx, chat_id, clicker.id, clicker.full_name, opp_id, opp_name)
        b["msg"] = q.message
        await q.edit_message_text(battle_text(b), parse_mode=ParseMode.HTML, reply_markup=battle_keyboard(bid))
        return


def help_text() -> str:
    t = REPORT_TIME.strftime("%H:%M")
    return (
        f"🍑 <b>Бот «{UNIT}»</b>\n"
        "Личные накопления, броски, Пудж и рулетка работают в ЛС. Баланс отдельный для каждой группы.\n"
        "\n"
        "Напиши /chat в каждой группе, затем в ЛС нажми /chat и выбери активную. Баланс и лимиты отдельные для каждой группы.\n"
        "В общем чате остаются топы, батлы, боссы и мудрости.\n"
        "Ссылку на публичный Instagram Reel можно прислать сюда — бот попробует отправить видео в выбранную группу.\n"
        "\n"
        "🎲 <b>Я справлюсь</b> — раз в сутки\n"
        "В ЛС: <code>/spravlyus</code> — получаешь от 1 до 100, они копятся навсегда. "
        "Повторно — только после полуночи по Москве, бот скажет, сколько ждать.\n"
        "\n"
        "🪝 <b>Помощь от Пуджа</b> — раз в сутки, в дополнение к «Я справлюсь»\n"
        f"В ЛС: <code>/pudge</code> — Пудж закидывает хук и вытаскивает тебе от {PUDGE_MIN} до {PUDGE_MAX}.\n"
        "\n"
        "⚔️ <b>Батл</b> — раз в сутки\n"
        "<code>/батл @ник</code> (или ответь командой на сообщение соперника) — "
        "камень-ножницы-бумага кнопками, свой выбор видишь только ты. Ничья — переигровка. "
        f"Победитель забирает <b>{BATTLE_SHARE}%</b> хуев проигравшего.\n"
        f"🏳️ Слиться можно, но это стоит <b>{FLEE_PENALTY}%</b> твоих хуев — они просто сгорают. "
        f"Если за {BATTLE_TIMEOUT // 60} мин кто-то не выбрал — батл отменяется без штрафа.\n"
        "\n"
        "📣 <b>Сбор</b>\n"
        "В общем чате: <code>/сбор [повод]</code> — бот отправит участникам проверку в ЛС, а ответы обновит в сводке. "
        "Создатель закрывает сбор кнопкой под сводкой.\n"
        "\n"
        f"🎰 <b>Рулетка</b> — {ROULETTE_DAILY} крутки в сутки\n"
        "В ЛС: <code>/roulette 5 red</code> — ставка на 🔴 красное или ⚫️ чёрное "
        f"(×{ROULETTE_COLOR_X}) или на 🟢 зеро (×{ROULETTE_ZERO_X}). "
        "Вместо числа можно <code>все</code> — ва-банк. В долг не играем.\n"
        "\n"
        "📜 <b>Мудрость</b>\n"
        "<code>/мудрость</code> — случайная цитата мудреца чата.\n"
        "<code>/мудрость от @ник</code> (или ответом на сообщение) — цитата конкретного человека.\n"
        "Бот запоминает сообщения чата (длиннее 15 символов) после своего запуска — "
        "старую историю он не видит. <code>/zabud</code> в ЛС — удалить свои сообщения из выбранной группы.\n"
        "\n"
        "👹 <b>Рейд-босс</b> — каждую субботу в 21:00\n"
        f"Приходит босс с HP от {BOSS_HP_MIN}% до {BOSS_HP_MAX}% всех хуев чата (каждый раз по-разному). Жмёшь «💥 Пизда тебе!» и бьёшь всем своим запасом, "
        f"ничего не теряя. Урон всех участников складывается. Есть {BOSS_DURATION // 60} мин.\n"
        f"🏆 Завалили — участникам +{BOSS_WIN_BONUS}%. "
        f"💀 Не успели — участникам −{BOSS_LOSS_FIGHTER}%, а не вписавшимся −{BOSS_LOSS_AFK}%.\n"
        "\n"
        "🏆 <b>Статистика</b>\n"
        "/top — лидерборд за всё время (броски + батлы + рулетка)\n"
        "/today — итоги дня\n"
        f"Громкие результаты: бросок от {ANNOUNCE_ROLL_MIN}, Пудж от {ANNOUNCE_PUDGE_MIN}, рулетка от ±{ANNOUNCE_ROULETTE_DELTA} — бот сообщит о них в группу.\n"
        f"Каждый день в <b>{t}</b> бот сам присылает в чат итоги дня и лидерборд."
    )


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    private = update.effective_chat.type == "private"
    msg = update.effective_message
    if private:
        chats = group_contexts(update.effective_user.id)
        selection = ""
        active = db.execute("SELECT chat_id FROM dm_context WHERE user_id=?",
                            (update.effective_user.id,)).fetchone()
        active_id = active[0] if active else None
        if len(chats) > 1:
            selected = next((title for chat_id, title in chats if chat_id == active_id), None)
            selection = f"\nАктивная группа: <b>{escape(selected or 'не выбрана')}</b>. Сменить: /chat."
        elif len(chats) == 1:
            db.execute("INSERT OR REPLACE INTO dm_context VALUES (?,?)", (update.effective_user.id, chats[0][0]))
            db.commit()
            selection = f"\nТекущая группа: <b>{escape(chats[0][1] or str(chats[0][0]))}</b>"
        else:
            selection = "\nЧтобы привязать группу, напиши в ней /chat."
        await msg.reply_text(help_text() + selection, parse_mode=ParseMode.HTML,
                             reply_markup=context_keyboard(update.effective_user.id, chats, active_id) if len(chats) > 1 else None)
        return
    await msg.reply_text(help_text(), parse_mode=ParseMode.HTML, do_quote=True)


# ---------- ежедневная рассылка ----------
async def daily_report(ctx: ContextTypes.DEFAULT_TYPE):
    for (chat_id,) in db.execute("SELECT chat_id FROM chats").fetchall():
        board = leaderboard_text(chat_id)
        if not board:
            continue
        try:
            await ctx.bot.send_message(chat_id, today_text(chat_id) + "\n\n" + board, parse_mode=ParseMode.HTML)
        except Exception as e:
            logging.warning("Не смог отправить в %s: %s", chat_id, e)


async def clear_shared_keyboard(app: Application):
    """Снимает адресные reply-кнопки у всех известных участников каждой группы."""
    for (chat_id,) in db.execute("SELECT chat_id FROM chats").fetchall():
        marker = f"group_reply_keyboard_removed_v3:{chat_id}"
        if db.execute("SELECT 1 FROM meta WHERE key=?", (marker,)).fetchone():
            continue
        people = db.execute(
            """SELECT uc.user_id, COALESCE(u.name, CAST(uc.user_id AS TEXT))
               FROM user_chats uc LEFT JOIN users u ON u.user_id=uc.user_id
               WHERE uc.chat_id=? ORDER BY uc.user_id""",
            (chat_id,),
        ).fetchall()
        succeeded = True
        try:
            if not people:
                await app.bot.send_message(
                    chat_id,
                    "Устаревшие кнопки управления убраны.",
                    reply_markup=ReplyKeyboardRemove(selective=False),
                )
            else:
                # The old keyboard was selective, so target each known member explicitly.
                for offset in range(0, len(people), 30):
                    chunk = people[offset:offset + 30]
                    mentions = ", ".join(
                        f'<a href="tg://user?id={uid}">{escape(name[:32])}</a>'
                        for uid, name in chunk
                    )
                    await app.bot.send_message(
                        chat_id,
                        f"Убираю старое меню: {mentions}.",
                        parse_mode=ParseMode.HTML,
                        reply_markup=ReplyKeyboardRemove(selective=True),
                    )
        except Exception as e:
            succeeded = False
            logging.warning("Не смог убрать старые кнопки в %s: %s", chat_id, e)
        if succeeded:
            db.execute("INSERT OR REPLACE INTO meta VALUES (?, '1')", (marker,))
            db.commit()


async def post_init(app: Application):
    global BOT_USERNAME
    BOT_USERNAME = (app.bot.username or "").lower()
    await clear_shared_keyboard(app)
    await app.bot.set_my_commands([
        BotCommand("start", "Помощь и подключение группы"),
        BotCommand("chat", "Привязать группу к ЛС"),
        BotCommand("spravlyus", "Я справлюсь (раз в день)"),
        BotCommand("pudge", "Пудж (раз в день)"),
        BotCommand("roulette", "Рулетка"),
        BotCommand("zabud", "Удалить мои сохранённые сообщения"),
    ], scope=BotCommandScopeAllPrivateChats())
    await app.bot.set_my_commands([
        BotCommand("start", "Помощь"),
        BotCommand("chat", "Привязать группу к ЛС"),
        BotCommand("top", "Лидерборд за всё время"),
        BotCommand("today", "Итоги дня"),
        BotCommand("mudrost", "Случайная мудрость из чата"),
        BotCommand("battle", "Вызвать на батл: /battle @ник"),
        BotCommand("gather", "Сбор: разослать проверку готовности"),
        BotCommand("boss", "Призвать босса (админы)"),
        BotCommand("newyear", "Новогодние +500 участникам (@M_Temo)"),
    ], scope=BotCommandScopeAllGroupChats())


def main():
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CommandHandler("menu", menu))
    app.add_handler(CommandHandler(["skryt", "hide"], hide_menu))
    app.add_handler(CommandHandler("chat", chat_link))
    app.add_handler(CallbackQueryHandler(context_click, pattern=r"^ctx:"))
    # Команды накоплений доступны только в ЛС.
    app.add_handler(CommandHandler("pudge", pudge))
    app.add_handler(CommandHandler("boss", boss_cmd))
    app.add_handler(CommandHandler("newyear", newyear_bonus))
    app.add_handler(CallbackQueryHandler(boss_click, pattern=r"^boss:"))
    app.add_handler(CommandHandler("gather", gather))
    app.add_handler(MessageHandler(filters.Regex(r"(?i)^/сбор(?:@\w+)?(?:\s|$)"), gather))
    app.add_handler(CallbackQueryHandler(gather_click, pattern=r"^gather:\d+:(ready|no)$"))
    app.add_handler(CallbackQueryHandler(gather_close, pattern=r"^gatherclose:\d+$"))
    app.add_handler(MessageHandler(filters.Regex(r"(?i)^/пудж"), pudge))
    for text, handler in ((BTN_HIDE, hide_menu), (BTN_BATTLE, battle_menu), (BTN_WISDOM, wisdom_menu),
                          (BTN_TOP, top), (BTN_TODAY, today_cmd), (BTN_HELP, start)):
        app.add_handler(MessageHandler(filters.Text([text]) & filters.ChatType.GROUPS, handler))
    app.add_handler(CallbackQueryHandler(menu_click, pattern=r"^(x|wz|rl|ra|bt):"))
    app.add_handler(CommandHandler(["spravlyus", "ya"], spravlyus))
    app.add_handler(CommandHandler("top", top))
    app.add_handler(CommandHandler("today", today_cmd))
    # кириллица в командах Telegram не поддерживается, поэтому ловим текст
    app.add_handler(MessageHandler(filters.Regex(r"(?i)^/?я\s*справлюсь"), spravlyus))
    app.add_handler(CommandHandler("mudrost", wisdom))
    app.add_handler(MessageHandler(filters.Regex(r"(?i)^/мудрость"), wisdom))
    app.add_handler(CommandHandler("zabud", forget_me))
    app.add_handler(CommandHandler(["battle", "batl"], battle))
    app.add_handler(MessageHandler(filters.Regex(r"(?i)^/батл"), battle))
    app.add_handler(CommandHandler(["roulette", "ruletka"], roulette))
    app.add_handler(MessageHandler(filters.Regex(r"(?i)^/рулетка"), roulette))
    app.add_handler(CallbackQueryHandler(battle_click, pattern=r"^rps:"))
    app.add_handler(MessageHandler(
        filters.Regex(r"(?i)https?://(?:www\.)?(?:instagram\.com|instagr\.am)/") & filters.ChatType.PRIVATE,
        instagram_reel,
    ))
    # любое другое сообщение в личке — показать справку (стоит последним, чтобы не перехватывать команды)
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE, start))
    app.add_handler(TypeHandler(Update, track_user), group=-1)   # раньше всех остальных
    # отдельная группа, чтобы сбор сообщений работал параллельно с остальными обработчиками
    app.add_handler(MessageHandler(filters.TEXT & filters.ChatType.GROUPS, collect), group=1)
    app.job_queue.run_daily(daily_report, time=REPORT_TIME)
    app.job_queue.run_daily(boss_spawn_all, time=BOSS_TIME, days=BOSS_DAYS)
    app.run_polling()


if __name__ == "__main__":
    main()
