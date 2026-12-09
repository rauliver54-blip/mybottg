import asyncio
import base64
import html
import logging
import os
import random
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, CallbackQuery
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
import secrets
import uvicorn

load_dotenv()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bot-dlya-poli")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
RECIPIENT_CHAT_ID = os.getenv("RECIPIENT_CHAT_ID", "").strip()
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID", "").strip()
TIMEZONE = os.getenv("TIMEZONE", "Europe/Moscow").strip() or "Europe/Moscow"
TIMEZONE = {"Moscow": "Europe/Moscow", "MSK": "Europe/Moscow"}.get(TIMEZONE, TIMEZONE)
SEND_TIMES = [x.strip() for x in os.getenv("SEND_TIMES", "09:00,15:00,21:00").split(",") if x.strip()]
DATABASE_PATH = Path(os.getenv("DATABASE_PATH", "data/bot.sqlite3"))
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

bot: Bot | None = None
dp = Dispatcher()
scheduler: AsyncIOScheduler | None = None
security = HTTPBasic()


def db() -> sqlite3.Connection:
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            text TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'романтика',
            status TEXT NOT NULL DEFAULT 'draft',
            source TEXT NOT NULL DEFAULT 'manual',
            created_at TEXT NOT NULL,
            approved_at TEXT
        );
        CREATE TABLE IF NOT EXISTS send_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            message_id INTEGER,
            chat_id TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            category TEXT,
            FOREIGN KEY(message_id) REFERENCES messages(id)
        );
        CREATE TABLE IF NOT EXISTS media (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_path TEXT NOT NULL,
            original_name TEXT NOT NULL,
            category TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """)
        count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        if count == 0:
            now = datetime.now().isoformat(timespec="seconds")
            seeds = [
                ("Пусть сегодня у тебя будет много поводов улыбнуться. А если вдруг их не хватит — я всегда могу стать одним из них. ☀️💗", "романтика"),
                ("Хочу напомнить тебе, что ты очень дорога мне. Даже на расстоянии я мысленно рядом. ❤️", "романтика"),
                ("Маленькое напоминание посреди дня: ты — моё самое тёплое совпадение. 🥰", "романтика"),
            ]
            conn.executemany(
                "INSERT INTO messages(text,category,status,source,created_at,approved_at) VALUES(?,?,'approved','starter',?,?)",
                [(t, c, now, now) for t, c in seeds],
            )


def is_recipient(chat_id: int | str) -> bool:
    return bool(RECIPIENT_CHAT_ID) and str(chat_id) == RECIPIENT_CHAT_ID


def is_allowed_user(chat_id: int | str) -> bool:
    chat = str(chat_id)
    return (bool(RECIPIENT_CHAT_ID) and chat == RECIPIENT_CHAT_ID) or (bool(ADMIN_CHAT_ID) and chat == ADMIN_CHAT_ID)


def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💌 Послание для меня", callback_data="love:message")],
        [InlineKeyboardButton(text="🐱 Хочу котика", callback_data="media:cat"),
         InlineKeyboardButton(text="🐰 Хочу зайчика", callback_data="media:bunny")],
        [InlineKeyboardButton(text="❤️ Насколько сильно любишь?", callback_data="love:scale")],
        [InlineKeyboardButton(text="✨ Удиви меня", callback_data="love:surprise")],
    ])


async def get_approved_message(category: str | None = None) -> sqlite3.Row | None:
    with db() as conn:
        if category:
            rows = conn.execute(
                "SELECT * FROM messages WHERE status='approved' AND category=? ORDER BY id DESC LIMIT 30",
                (category,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM messages WHERE status='approved' ORDER BY id DESC LIMIT 50").fetchall()
        if not rows:
            return None
        recent = {r[0] for r in conn.execute("SELECT message_id FROM send_log ORDER BY id DESC LIMIT 5").fetchall()}
        fresh = [r for r in rows if r["id"] not in recent] or list(rows)
        return random.choice(fresh)


async def send_approved(chat_id: int, category: str | None = None) -> bool:
    if bot is None:
        return False
    row = await get_approved_message(category)
    if row is None:
        await bot.send_message(chat_id, "💌 Я пока готовлю для тебя новое послание. Загляни чуть позже.")
        return False
    display_text = row["text"].strip()
    # Add affectionate emoji to existing database messages as well as new ones.
    if not any(mark in display_text for mark in ("❤️", "💗", "💕", "🥰", "😍", "😘", "💞")):
        display_text += " 💗🥰"
    await bot.send_message(chat_id, display_text, reply_markup=main_keyboard())
    with db() as conn:
        conn.execute(
            "INSERT INTO send_log(message_id,chat_id,sent_at,category) VALUES(?,?,?,?)",
            (row["id"], str(chat_id), datetime.now().isoformat(timespec="seconds"), row["category"]),
        )
    return True


@dp.message(Command("myid"))
async def myid_handler(message: Message):
    await message.answer(f"Ваш Telegram ID: <code>{message.chat.id}</code>", parse_mode=ParseMode.HTML)


@dp.message(CommandStart())
async def start_handler(message: Message):
    if not is_allowed_user(message.chat.id):
        await message.answer("🔒 Этот бот предназначен для личного использования. Для получения доступа обратитесь к администратору.")
        return
    if ADMIN_CHAT_ID and str(message.chat.id) == ADMIN_CHAT_ID and not is_recipient(message.chat.id):
        await message.answer("🛠️ Режим тестирования администратора. Все действия здесь тестовые; плановые послания отправляются только получателю.", reply_markup=main_keyboard())
        return
    await message.answer(
        "Привет. 💗 Здесь для тебя всегда найдётся немного нежности. Выбирай, что хочется прямо сейчас. 🥰",
        reply_markup=main_keyboard(),
    )


@dp.callback_query(F.data.startswith("love:"))
async def love_handler(callback: CallbackQuery):
    if not is_allowed_user(callback.message.chat.id):
        await callback.answer("🔒 Бот предназначен для личного использования.", show_alert=True)
        return
    action = callback.data.split(":", 1)[1]
    if action == "scale":
        await callback.message.answer("❤️ Сильнее, чем можно измерить. И каждый день — ещё немного сильнее. 💞")
    elif action == "message":
        await send_approved(callback.message.chat.id)
    else:
        await callback.message.answer("🤗 Закрой глазки на секунду. Представь самые тёплые объятия. Это я отправляю их тебе. 💗")
    await callback.answer()


@dp.callback_query(F.data.startswith("media:"))
async def media_handler(callback: CallbackQuery):
    if not is_allowed_user(callback.message.chat.id):
        await callback.answer("Бот предназначен для личного использования.", show_alert=True)
        return
    category = callback.data.split(":", 1)[1]
    with db() as conn:
        rows = conn.execute("SELECT * FROM media WHERE category=? ORDER BY id DESC", (category,)).fetchall()
    if not rows:
        await callback.message.answer("🐾 Я ещё наполняю галерею. Скоро здесь появятся самые милые картинки. 💕")
    else:
        item = random.choice(rows)
        try:
            from aiogram.types import FSInputFile
            await bot.send_photo(callback.message.chat.id, FSInputFile(item["file_path"]))
        except Exception:
            log.exception("Could not send gallery image")
            await callback.message.answer("🙈 Не получилось отправить картинку. Попробуй чуть позже.")
    await callback.answer()


async def scheduled_send():
    if not RECIPIENT_CHAT_ID or bot is None:
        log.info("Scheduled send skipped: RECIPIENT_CHAT_ID is not configured")
        return
    try:
        await send_approved(int(RECIPIENT_CHAT_ID))
    except Exception:
        log.exception("Scheduled message failed")


def require_admin(credentials: HTTPBasicCredentials = Depends(security)):
    ok_user = secrets.compare_digest(credentials.username, ADMIN_USERNAME)
    ok_pass = bool(ADMIN_PASSWORD) and secrets.compare_digest(credentials.password, ADMIN_PASSWORD)
    if not (ok_user and ok_pass):
        from fastapi import status
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized",
                            headers={"WWW-Authenticate": "Basic"})
    return credentials.username


@asynccontextmanager
async def lifespan(app: FastAPI):
    global bot, scheduler
    init_db()
    if BOT_TOKEN:
        bot = Bot(BOT_TOKEN)
        scheduler = AsyncIOScheduler(timezone=ZoneInfo(TIMEZONE))
        for value in SEND_TIMES:
            try:
                hour, minute = map(int, value.split(":"))
                scheduler.add_job(scheduled_send, CronTrigger(hour=hour, minute=minute, timezone=ZoneInfo(TIMEZONE)))
            except Exception:
                log.exception("Invalid SEND_TIMES value: %s", value)
        scheduler.start()
        polling_task = asyncio.create_task(dp.start_polling(bot))
    else:
        polling_task = None
        log.warning("BOT_TOKEN is not configured; Telegram polling is disabled")
    yield
    if scheduler:
        scheduler.shutdown(wait=False)
    if polling_task:
        polling_task.cancel()
        try:
            await polling_task
        except asyncio.CancelledError:
            pass
    if bot:
        await bot.session.close()


app = FastAPI(title="Бот для поли — панель управления", lifespan=lifespan)


@app.get("/health")
async def health():
    return {"status": "ok", "telegram_configured": bool(BOT_TOKEN), "recipient_configured": bool(RECIPIENT_CHAT_ID)}


@app.get("/", include_in_schema=False)
async def root():
    return RedirectResponse("/admin")


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(_: str = Depends(require_admin)):
    with db() as conn:
        messages = conn.execute("SELECT * FROM messages ORDER BY id DESC LIMIT 100").fetchall()
        sent = conn.execute("SELECT COUNT(*) FROM send_log").fetchone()[0]
        approved = conn.execute("SELECT COUNT(*) FROM messages WHERE status='approved'").fetchone()[0]
        drafts = conn.execute("SELECT COUNT(*) FROM messages WHERE status='draft'").fetchone()[0]
    cards = "".join(
        f"""<article class="message"><div class="meta">#{r['id']} · {html.escape(r['category'])} · {html.escape(r['status'])}</div>
        <p>{html.escape(r['text'])}</p>
        <div class="actions">{'<form method="post" action="/admin/approve/'+str(r['id'])+'"><button>Одобрить</button></form>' if r['status']=='draft' else ''}
        <form method="post" action="/admin/delete/{r['id']}" onsubmit="return confirm('Удалить послание?')"><button class="secondary">Удалить</button></form></div></article>"""
        for r in messages
    )
    page = f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Бот для поли</title><style>
    *{{box-sizing:border-box}}body{{margin:0;background:#f6f1f4;color:#342a31;font:16px system-ui,-apple-system,sans-serif}}
    header{{background:#fff;padding:24px max(20px,calc((100% - 980px)/2));border-bottom:1px solid #eee}}
    main{{max-width:980px;margin:28px auto;padding:0 18px}}h1{{margin:0;font-size:25px}}.sub{{color:#887b84;margin-top:6px}}
    .stats{{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-bottom:22px}}.stat,.panel,.message{{background:#fff;border:1px solid #eee4ea;border-radius:16px;padding:18px}}
    .stat b{{display:block;font-size:25px}}.panel{{margin-bottom:20px}}textarea{{width:100%;min-height:110px;padding:12px;border:1px solid #ded2da;border-radius:10px;font:inherit}}
    input,select{{padding:10px;border:1px solid #ded2da;border-radius:9px;font:inherit}}button{{background:#9b5279;color:white;border:0;padding:10px 16px;border-radius:9px;font:inherit;cursor:pointer}}
    button.secondary{{background:#eee8ec;color:#594b54}}.message{{margin:10px 0}}.meta{{color:#907d89;font-size:13px}}.actions{{display:flex;gap:8px}}form.inline{{display:flex;gap:8px;flex-wrap:wrap}}
    .notice{{color:#796a73;font-size:14px}}@media(max-width:600px){{.stats{{grid-template-columns:1fr}}main{{margin-top:18px}}}}
    </style></head><body><header><h1>Бот для поли</h1><div class="sub">Панель управления посланиями</div></header><main>
    <section class="stats"><div class="stat"><b>{approved}</b>Одобрено</div><div class="stat"><b>{drafts}</b>Ожидают одобрения</div><div class="stat"><b>{sent}</b>Отправлено</div></section>
    <section class="panel"><h2>Галерея изображений</h2><form method="post" action="/admin/upload" enctype="multipart/form-data" class="inline">
    <input type="file" name="image" accept="image/*" required><select name="category"><option value="cat">Котик</option><option value="bunny">Зайчик</option></select><button>Загрузить изображение</button></form>
    <p class="notice">Загруженные изображения сохраняются в локальном хранилище сервиса.</p></section>
    <section class="panel"><h2>Добавить послание</h2><form method="post" action="/admin/add">
    <textarea name="text" required placeholder="Напиши нежное послание..."></textarea><p><select name="category"><option value="романтика">Романтика</option><option value="поддержка">Поддержка</option><option value="котик">Котик</option><option value="зайчик">Зайчик</option><option value="сюрприз">Сюрприз</option></select>
    <button type="submit">Сохранить как черновик</button></p></form>
    <form method="post" action="/admin/generate"><button class="secondary">Сгенерировать ИИ-черновик</button></form>
    <form method="post" action="/admin/send"><button class="secondary">Отправить одобренное послание сейчас</button></form>
    <p class="notice">ИИ-генерация доступна после добавления OPENAI_API_KEY в переменные окружения. Все ИИ-тексты сохраняются как черновики.</p></section>
    <h2>Послания</h2>{cards or '<p>Пока посланий нет.</p>'}
    </main></body></html>"""
    return HTMLResponse(page)



@app.post("/admin/upload")
async def upload_media(image: UploadFile = File(...), category: str = Form("cat"), _: str = Depends(require_admin)):
    if category not in {"cat", "bunny"}:
        raise HTTPException(400, "Недопустимая категория")
    if not image.content_type or not image.content_type.startswith("image/"):
        raise HTTPException(400, "Можно загружать только изображения")
    payload = await image.read()
    if not payload or len(payload) > 8 * 1024 * 1024:
        raise HTTPException(400, "Размер изображения должен быть до 8 МБ")
    import uuid
    suffix = Path(image.filename or "image.jpg").suffix.lower()
    if suffix not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        suffix = ".jpg"
    media_dir = DATABASE_PATH.parent / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    target = media_dir / f"{uuid.uuid4().hex}{suffix}"
    target.write_bytes(payload)
    with db() as conn:
        conn.execute("INSERT INTO media(file_path,original_name,category,created_at) VALUES(?,?,?,?)",
                     (str(target), image.filename or "image", category, datetime.now().isoformat(timespec="seconds")))
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/add")
async def add_message(text: str = Form(...), category: str = Form("романтика"), _: str = Depends(require_admin)):
    clean = text.strip()
    if not clean or len(clean) > 4000:
        raise HTTPException(400, "Текст должен содержать от 1 до 4000 символов")
    with db() as conn:
        conn.execute("INSERT INTO messages(text,category,status,source,created_at) VALUES(?,?,'draft','manual',?)",
                     (clean, category, datetime.now().isoformat(timespec="seconds")))
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/approve/{message_id}")
async def approve_message(message_id: int, _: str = Depends(require_admin)):
    with db() as conn:
        cur = conn.execute("UPDATE messages SET status='approved',approved_at=? WHERE id=? AND status='draft'",
                           (datetime.now().isoformat(timespec="seconds"), message_id))
        if cur.rowcount == 0:
            raise HTTPException(404, "Черновик не найден")
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/delete/{message_id}")
async def delete_message(message_id: int, _: str = Depends(require_admin)):
    with db() as conn:
        conn.execute("DELETE FROM messages WHERE id=?", (message_id,))
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/generate")
async def generate_draft(_: str = Depends(require_admin)):
    if not OPENAI_API_KEY:
        raise HTTPException(503, "OPENAI_API_KEY не настроен")
    try:
        from openai import AsyncOpenAI
        client = AsyncOpenAI(api_key=OPENAI_API_KEY)
        result = await client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {"role": "system", "content": "Ты пишешь короткие, искренние, максимально нежные романтические послания на русском от лица любящего партнёра. Без пафоса и шаблонных клише. Добавляй 1–2 уместных милых эмодзи, не перегружая текст. Только текст послания."},
                {"role": "user", "content": "Создай новое оригинальное послание длиной 1–3 предложения. Не используй имена и не упоминай конкретные события."},
            ],
            temperature=0.9,
        )
        text_value = (result.choices[0].message.content or "").strip()
        if not text_value:
            raise ValueError("Пустой ответ модели")
        with db() as conn:
            conn.execute("INSERT INTO messages(text,category,status,source,created_at) VALUES(?,'романтика','draft','ai',?)",
                         (text_value, datetime.now().isoformat(timespec="seconds")))
    except Exception as exc:
        log.exception("AI draft generation failed")
        raise HTTPException(502, f"Не удалось создать черновик: {type(exc).__name__}")
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/send")
async def send_now(_: str = Depends(require_admin)):
    if bot is None or not RECIPIENT_CHAT_ID:
        raise HTTPException(503, "Не настроены BOT_TOKEN или RECIPIENT_CHAT_ID")
    await send_approved(int(RECIPIENT_CHAT_ID))
    return RedirectResponse("/admin", status_code=303)


if __name__ == "__main__":
    uvicorn.run("app.main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=False)
