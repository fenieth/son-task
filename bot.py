import asyncio
import logging
import os
import sqlite3
import warnings
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from openai import AsyncOpenAI
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)
from telegram.warnings import PTBUserWarning

load_dotenv()
logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
log = logging.getLogger("sleep-coach")

# The check-in starts with an inline button and then continues with text messages.
# PTB warns about this supported mixed-handler setup even though callback tracking
# is only needed for the entry point in this flow.
warnings.filterwarnings(
    "ignore",
    message=r"If 'per_message=False', 'CallbackQueryHandler' will not be tracked.*",
    category=PTBUserWarning,
)

DB_PATH = Path(os.getenv("DB_PATH", "bot.db"))
TRIAL_DAYS = int(os.getenv("TRIAL_DAYS", "1"))
DEFAULT_TZ = os.getenv("DEFAULT_TIMEZONE", "Asia/Almaty")
DEFAULT_REMINDER = os.getenv("DEFAULT_REMINDER_TIME", "21:00")
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
OPENAI_KEY = os.getenv("OPENAI_API_KEY")
ai = AsyncOpenAI(api_key=OPENAI_KEY) if OPENAI_KEY else None

SLEEP_HOURS, AWAKENINGS, HOT_FLASHES, MOOD, NOTE = range(5)

SYSTEM_PROMPT = """Ты — бережный AI-коуч по сну для женщин 40+ в пери- и постменопаузе.
Отвечай по-русски, тепло, конкретно и кратко: обычно 3–6 предложений. Твоя роль —
образование, поддержка привычек и помощь с самонаблюдением, а не диагностика или лечение.
Опирайся на общепринятые рекомендации по сну: стабильное время подъёма, прохладная тёмная
спальня, утренний свет, регулярная посильная активность, расслабляющий вечерний ритуал,
ограничение позднего кофеина и алкоголя. Не обещай результат и не называй это лечением.
Не назначай лекарства, гормоны, БАДы, дозировки и не советуй отменять назначенное врачом.
При вопросах о гормональной терапии объясняй, что выбор индивидуален и обсуждается с врачом.
Если есть боль в груди, затруднённое дыхание, обморок, признаки инсульта, мысли о
самоповреждении — советуй срочно обратиться в местную экстренную службу. При сильном храпе
с остановками дыхания, необычном кровотечении или стойкой бессоннице — предложи планово
обратиться к врачу. Не запугивай и не перегружай медицинскими оговорками.
"""


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
            created_at TEXT NOT NULL, trial_ends_at TEXT NOT NULL,
            access_until TEXT, timezone TEXT NOT NULL, reminder_time TEXT NOT NULL,
            reminders_enabled INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS sleep_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            logged_at TEXT NOT NULL, sleep_hours REAL NOT NULL,
            awakenings INTEGER NOT NULL, hot_flashes INTEGER NOT NULL,
            mood INTEGER NOT NULL, note TEXT
        );
        CREATE TABLE IF NOT EXISTS reminder_sends (
            user_id INTEGER NOT NULL, local_date TEXT NOT NULL,
            PRIMARY KEY(user_id, local_date)
        );
        """)


def now_utc():
    return datetime.now(timezone.utc)


def parse_dt(value):
    return datetime.fromisoformat(value) if value else None


def ensure_user(tg_user):
    now = now_utc()
    with db() as conn:
        conn.execute(
            """INSERT INTO users(user_id, username, first_name, created_at, trial_ends_at,
            timezone, reminder_time) VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name""",
            (tg_user.id, tg_user.username.lower() if tg_user.username else None,
             tg_user.first_name, now.isoformat(), (now + timedelta(days=TRIAL_DAYS)).isoformat(),
             DEFAULT_TZ, DEFAULT_REMINDER),
        )


def get_user(user_id):
    with db() as conn:
        return conn.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()


def has_access(user_id):
    if user_id in ADMIN_IDS:
        return True
    user = get_user(user_id)
    if not user:
        return False
    limit = parse_dt(user["access_until"]) or parse_dt(user["trial_ends_at"])
    return bool(limit and limit > now_utc())


def menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🌙 Записать сон", callback_data="checkin")],
        [InlineKeyboardButton("✨ Спросить коуча", callback_data="coach"),
         InlineKeyboardButton("📊 Моя неделя", callback_data="report")],
        [InlineKeyboardButton("⏰ Напоминания", callback_data="reminders"),
         InlineKeyboardButton("ℹ️ О боте", callback_data="about")],
    ])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ensure_user(update.effective_user)
    days_text = "1 день" if TRIAL_DAYS == 1 else f"{TRIAL_DAYS} дней"
    await update.effective_message.reply_text(
        f"Добро пожаловать, {update.effective_user.first_name}! 🌙\n\n"
        f"Я помогу мягко отслеживать сон, ночные пробуждения и приливы, замечать закономерности "
        f"и выбирать один небольшой шаг на сегодня. Первые {days_text} — бесплатно.\n\n"
        "С чего начнём?", reply_markup=menu())


async def myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ensure_user(update.effective_user)
    username = f"@{update.effective_user.username}" if update.effective_user.username else "не задан"
    await update.message.reply_text(f"Ваш ID: `{update.effective_user.id}`\nUsername: {username}", parse_mode=ParseMode.MARKDOWN)


async def access_guard(update: Update):
    if has_access(update.effective_user.id):
        return True
    text = ("Пробный доступ завершён 🌙\n\nЧтобы продолжить дневник и общение с коучем, "
            "напишите администратору. Ваш username или ID можно узнать командой /myid.")
    target = update.callback_query.message if update.callback_query else update.effective_message
    await target.reply_text(text)
    return False


async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    action = q.data
    if action == "about":
        await q.message.reply_text("Это коуч и дневник самонаблюдения, а не медицинский сервис. Бот не ставит диагнозы и не заменяет врача.", reply_markup=menu())
    elif action == "reminders":
        if not await access_guard(update): return
        user = get_user(update.effective_user.id)
        state = "включены" if user["reminders_enabled"] else "выключены"
        await q.message.reply_text(f"Напоминания сейчас {state}, время — {user['reminder_time']} ({user['timezone']}).\n\n/remind_on — включить\n/remind_off — выключить\n/remind_time 21:30 — изменить время")
    elif action == "report":
        if await access_guard(update): await send_report(q.message, update.effective_user.id)
    elif action == "coach":
        if await access_guard(update):
            context.user_data["awaiting_coach"] = True
            await q.message.reply_text("Что сейчас больше всего мешает сну или самочувствию? Напишите обычным сообщением.")


async def checkin_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    if not await access_guard(update): return ConversationHandler.END
    await update.effective_message.reply_text("Сколько часов вы спали этой ночью? Например: 6.5")
    return SLEEP_HOURS


async def sleep_hours(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try: value = float(update.message.text.replace(",", "."))
    except ValueError: value = -1
    if not 0 <= value <= 24:
        await update.message.reply_text("Введите число от 0 до 24, например 6.5.")
        return SLEEP_HOURS
    context.user_data["log"] = {"sleep_hours": value}
    await update.message.reply_text("Сколько раз просыпались ночью? Введите число.")
    return AWAKENINGS


async def awakenings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try: value = int(update.message.text)
    except ValueError: value = -1
    if not 0 <= value <= 30:
        await update.message.reply_text("Введите целое число от 0 до 30.")
        return AWAKENINGS
    context.user_data["log"]["awakenings"] = value
    await update.message.reply_text("Сколько ночных приливов заметили? Введите число, можно 0.")
    return HOT_FLASHES


async def hot_flashes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try: value = int(update.message.text)
    except ValueError: value = -1
    if not 0 <= value <= 30:
        await update.message.reply_text("Введите целое число от 0 до 30.")
        return HOT_FLASHES
    context.user_data["log"]["hot_flashes"] = value
    await update.message.reply_text("Как настроение утром от 1 до 5? (1 — тяжело, 5 — отлично)")
    return MOOD


async def mood(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try: value = int(update.message.text)
    except ValueError: value = 0
    if not 1 <= value <= 5:
        await update.message.reply_text("Введите число от 1 до 5.")
        return MOOD
    context.user_data["log"]["mood"] = value
    await update.message.reply_text("Короткая заметка: кофе, алкоголь, стресс, движение или что-то ещё? Напишите или отправьте /skip.")
    return NOTE


async def save_log(update: Update, context: ContextTypes.DEFAULT_TYPE, note=""):
    data = context.user_data.pop("log")
    with db() as conn:
        conn.execute("INSERT INTO sleep_logs(user_id,logged_at,sleep_hours,awakenings,hot_flashes,mood,note) VALUES(?,?,?,?,?,?,?)",
                     (update.effective_user.id, now_utc().isoformat(), data["sleep_hours"], data["awakenings"], data["hot_flashes"], data["mood"], note))
    await update.effective_message.reply_text("Записала 💙 Маленький шаг на сегодня: выберите привычное время подъёма и постарайтесь придерживаться его завтра.", reply_markup=menu())
    return ConversationHandler.END


async def note(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await save_log(update, context, update.message.text[:500])


async def skip_note(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await save_log(update, context)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("log", None)
    await update.message.reply_text("Запись отменена.", reply_markup=menu())
    return ConversationHandler.END


async def send_report(message, user_id):
    since = (now_utc() - timedelta(days=7)).isoformat()
    with db() as conn:
        rows = conn.execute("SELECT * FROM sleep_logs WHERE user_id=? AND logged_at>=? ORDER BY logged_at", (user_id, since)).fetchall()
    if not rows:
        await message.reply_text("За последние 7 дней записей пока нет. Начните с кнопки «Записать сон».", reply_markup=menu()); return
    n = len(rows)
    avg = lambda key: sum(r[key] for r in rows) / n
    await message.reply_text(
        f"📊 *Ваша неделя* ({n} записей)\n\n"
        f"Сон: *{avg('sleep_hours'):.1f} ч* в среднем\n"
        f"Пробуждения: *{avg('awakenings'):.1f}*\n"
        f"Ночные приливы: *{avg('hot_flashes'):.1f}*\n"
        f"Настроение: *{avg('mood'):.1f}/5*\n\n"
        "Это описание наблюдений, не медицинское заключение. Его можно показать врачу.",
        parse_mode=ParseMode.MARKDOWN, reply_markup=menu())


async def report_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ensure_user(update.effective_user)
    if await access_guard(update): await send_report(update.message, update.effective_user.id)


async def coach_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ensure_user(update.effective_user)
    if not context.user_data.pop("awaiting_coach", False):
        await update.message.reply_text("Выберите «Спросить коуча» в меню, чтобы задать вопрос.", reply_markup=menu()); return
    if not await access_guard(update): return
    if not ai:
        await update.message.reply_text("AI-коуч пока не подключён. Добавьте OPENAI_API_KEY в .env и перезапустите бота.", reply_markup=menu()); return
    wait = await update.message.reply_text("Думаю…")
    try:
        response = await ai.chat.completions.create(model=MODEL, temperature=0.4,
            messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": update.message.text[:2000]}])
        answer = response.choices[0].message.content
        await wait.edit_text(answer, reply_markup=menu())
    except Exception:
        log.exception("OpenAI request failed")
        await wait.edit_text("Не получилось связаться с коучем. Попробуйте чуть позже.", reply_markup=menu())


async def grant(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("Команда доступна только администратору."); return
    if len(context.args) != 2:
        await update.message.reply_text("Формат: /grant @username 30  или  /grant 123456789 30"); return
    target, days_raw = context.args
    try: days = int(days_raw)
    except ValueError: days = 0
    if not 1 <= days <= 3650:
        await update.message.reply_text("Количество дней должно быть от 1 до 3650."); return
    with db() as conn:
        if target.startswith("@"):
            row = conn.execute("SELECT * FROM users WHERE username=?", (target[1:].lower(),)).fetchone()
        else:
            try: row = conn.execute("SELECT * FROM users WHERE user_id=?", (int(target),)).fetchone()
            except ValueError: row = None
        if not row:
            await update.message.reply_text("Пользователь не найден. Он должен сначала нажать /start у бота."); return
        current = parse_dt(row["access_until"])
        base = current if current and current > now_utc() else now_utc()
        until = base + timedelta(days=days)
        conn.execute("UPDATE users SET access_until=? WHERE user_id=?", (until.isoformat(), row["user_id"]))
    await update.message.reply_text(f"✅ Доступ для {target} выдан до {until.astimezone(ZoneInfo(DEFAULT_TZ)):%d.%m.%Y}.")
    try: await context.bot.send_message(row["user_id"], f"Доступ продлён до {until.astimezone(ZoneInfo(DEFAULT_TZ)):%d.%m.%Y} 🌙", reply_markup=menu())
    except Exception: log.warning("Could not notify user %s", row["user_id"])


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("Панель доступна только администратору.")
        return
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        active = 0
        for row in conn.execute("SELECT trial_ends_at, access_until FROM users"):
            limit = parse_dt(row["access_until"]) or parse_dt(row["trial_ends_at"])
            active += bool(limit and limit > now_utc())
    await update.message.reply_text(
        f"🛠 *Панель администратора*\n\nПользователей: *{total}*\nС доступом: *{active}*\n\n"
        "Выдать доступ:\n`/grant @username 30`\n\n"
        "Можно использовать Telegram ID:\n`/grant 123456789 30`\n\n"
        "Отозвать: `/revoke @username`\nСписок: /users\n\n"
        "Важно: пользователь должен сначала нажать /start.",
        parse_mode=ParseMode.MARKDOWN,
    )


async def revoke(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS: return
    if len(context.args) != 1:
        await update.message.reply_text("Формат: /revoke @username"); return
    target = context.args[0]
    with db() as conn:
        if target.startswith("@"):
            cur = conn.execute("UPDATE users SET access_until=? WHERE username=?", (now_utc().isoformat(), target[1:].lower()))
        else:
            try: cur = conn.execute("UPDATE users SET access_until=? WHERE user_id=?", (now_utc().isoformat(), int(target)))
            except ValueError: cur = None
    await update.message.reply_text("Доступ отозван." if cur and cur.rowcount else "Пользователь не найден.")


async def users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS: return
    with db() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY created_at DESC LIMIT 30").fetchall()
    lines = ["Последние пользователи:"]
    for r in rows:
        label = f"@{r['username']}" if r['username'] else str(r['user_id'])
        limit = parse_dt(r["access_until"]) or parse_dt(r["trial_ends_at"])
        lines.append(f"{label} — до {limit.astimezone(ZoneInfo(DEFAULT_TZ)):%d.%m.%Y %H:%M}")
    await update.message.reply_text("\n".join(lines))


async def reminder_setting(update: Update, context: ContextTypes.DEFAULT_TYPE):
    ensure_user(update.effective_user)
    cmd = update.message.text.split()[0]
    with db() as conn:
        if cmd == "/remind_on": conn.execute("UPDATE users SET reminders_enabled=1 WHERE user_id=?", (update.effective_user.id,)); text = "Напоминания включены."
        elif cmd == "/remind_off": conn.execute("UPDATE users SET reminders_enabled=0 WHERE user_id=?", (update.effective_user.id,)); text = "Напоминания выключены."
        else:
            if len(context.args) != 1:
                await update.message.reply_text("Формат: /remind_time 21:30"); return
            try: datetime.strptime(context.args[0], "%H:%M")
            except ValueError:
                await update.message.reply_text("Введите время в формате ЧЧ:ММ, например 21:30."); return
            conn.execute("UPDATE users SET reminder_time=? WHERE user_id=?", (context.args[0], update.effective_user.id)); text = f"Время напоминания: {context.args[0]}."
    await update.message.reply_text(text, reply_markup=menu())


async def reminders_job(context: ContextTypes.DEFAULT_TYPE):
    with db() as conn: rows = conn.execute("SELECT * FROM users WHERE reminders_enabled=1").fetchall()
    for user in rows:
        try:
            local = now_utc().astimezone(ZoneInfo(user["timezone"]))
            if local.strftime("%H:%M") != user["reminder_time"] or not has_access(user["user_id"]): continue
            with db() as conn:
                sent = conn.execute("INSERT OR IGNORE INTO reminder_sends VALUES(?,?)", (user["user_id"], local.date().isoformat())).rowcount
            if sent: await context.bot.send_message(user["user_id"], "Как прошла ночь? Запись займёт меньше минуты 🌙", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Записать сон", callback_data="checkin")]]))
        except Exception: log.exception("Reminder failed for %s", user["user_id"])


def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token: raise RuntimeError("Set TELEGRAM_BOT_TOKEN in .env")
    init_db()
    app = Application.builder().token(token).build()
    checkin = ConversationHandler(
        entry_points=[CallbackQueryHandler(checkin_start, pattern="^checkin$"), CommandHandler("checkin", checkin_start)],
        states={SLEEP_HOURS: [MessageHandler(filters.TEXT & ~filters.COMMAND, sleep_hours)],
                AWAKENINGS: [MessageHandler(filters.TEXT & ~filters.COMMAND, awakenings)],
                HOT_FLASHES: [MessageHandler(filters.TEXT & ~filters.COMMAND, hot_flashes)],
                MOOD: [MessageHandler(filters.TEXT & ~filters.COMMAND, mood)],
                NOTE: [MessageHandler(filters.TEXT & ~filters.COMMAND, note), CommandHandler("skip", skip_note)]},
        fallbacks=[CommandHandler("cancel", cancel)], allow_reentry=True)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("myid", myid))
    app.add_handler(CommandHandler("report", report_command))
    app.add_handler(CommandHandler("grant", grant))
    app.add_handler(CommandHandler("admin", admin))
    app.add_handler(CommandHandler("revoke", revoke))
    app.add_handler(CommandHandler("users", users))
    app.add_handler(CommandHandler(["remind_on", "remind_off", "remind_time"], reminder_setting))
    app.add_handler(checkin)
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, coach_message))
    app.job_queue.run_repeating(reminders_job, interval=60, first=10)

    # Python 3.14 no longer creates a default event loop implicitly. PTB 21.x
    # still expects one when run_polling() starts.
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
