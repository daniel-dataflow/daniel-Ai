import os
import logging
from contextlib import asynccontextmanager

import asyncpg
import httpx
from fastapi import FastAPI, Request

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("lite-bot")

# ---------------------------------------------------------------------------
# 환경변수 (전부 Render 대시보드에서 설정, 코드에 실제 값 없음)
# ---------------------------------------------------------------------------
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
DATABASE_URL = os.environ["DATABASE_URL"]
ALLOWED_USER_ID = int(os.environ["TELEGRAM_ALLOWED_USER_ID"])
PUBLIC_URL = os.environ["PUBLIC_URL"]  # 예: https://daniel-lite-bot.onrender.com
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "hook")

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
GEMINI_URL = (
    f"https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
)
TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"

HISTORY_LIMIT = 10  # Gemini에 넘길 최근 대화 개수

db_pool: asyncpg.Pool | None = None


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------
async def init_db():
    global db_pool
    db_pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=3)
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                id BIGSERIAL PRIMARY KEY,
                telegram_user_id BIGINT NOT NULL,
                role TEXT NOT NULL,          -- 'user' | 'assistant'
                message TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
        )


async def save_message(user_id: int, role: str, message: str):
    async with db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO conversations (telegram_user_id, role, message) VALUES ($1, $2, $3)",
            user_id,
            role,
            message,
        )


async def get_recent_history(user_id: int, limit: int = HISTORY_LIMIT):
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT role, message FROM conversations
            WHERE telegram_user_id = $1
            ORDER BY created_at DESC
            LIMIT $2
            """,
            user_id,
            limit,
        )
    return list(reversed(rows))  # 오래된 순으로 정렬


# ---------------------------------------------------------------------------
# Gemini 호출
# ---------------------------------------------------------------------------
async def call_gemini(user_id: int, user_text: str) -> str:
    history = await get_recent_history(user_id)

    contents = []
    for row in history:
        role = "user" if row["role"] == "user" else "model"
        contents.append({"role": role, "parts": [{"text": row["message"]}]})
    contents.append({"role": "user", "parts": [{"text": user_text}]})

    payload = {"contents": contents}

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(GEMINI_URL, json=payload)

    if resp.status_code != 200:
        log.error("Gemini error %s: %s", resp.status_code, resp.text[:500])
        return "죄송해요, 지금 응답을 만드는 데 문제가 생겼어요. 잠시 후 다시 시도해주세요."

    data = resp.json()
    try:
        return data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError):
        log.error("Unexpected Gemini response shape: %s", data)
        return "죄송해요, 응답을 해석하지 못했어요."


# ---------------------------------------------------------------------------
# Telegram 전송
# ---------------------------------------------------------------------------
async def send_telegram_message(chat_id: int, text: str):
    async with httpx.AsyncClient(timeout=15.0) as client:
        await client.post(
            f"{TELEGRAM_API}/sendMessage",
            json={"chat_id": chat_id, "text": text},
        )


async def set_webhook():
    url = f"{PUBLIC_URL}/webhook/{WEBHOOK_SECRET}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(f"{TELEGRAM_API}/setWebhook", json={"url": url})
    log.info("setWebhook -> %s : %s", url, resp.text[:300])


# ---------------------------------------------------------------------------
# FastAPI 앱
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await set_webhook()
    yield
    await db_pool.close()


app = FastAPI(lifespan=lifespan)


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.post("/webhook/{secret}")
async def telegram_webhook(secret: str, request: Request):
    if secret != WEBHOOK_SECRET:
        return {"ok": False}

    update = await request.json()
    message = update.get("message")
    if not message:
        return {"ok": True}

    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    text = message.get("text", "")

    if user_id != ALLOWED_USER_ID:
        log.warning("Blocked message from unauthorized user_id=%s", user_id)
        return {"ok": True}

    if not text:
        return {"ok": True}

    await save_message(user_id, "user", text)
    reply = await call_gemini(user_id, text)
    await save_message(user_id, "assistant", reply)
    await send_telegram_message(chat_id, reply)

    return {"ok": True}
