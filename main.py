import os
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import asyncpg
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

import usage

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
USAGE_SECRET = os.environ.get("USAGE_SECRET", WEBHOOK_SECRET)

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")
GEMINI_URL = (
    f"https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
)

# Google AI Studio 무료 티어 한도 (2026-07 기준, aistudio.google.com/usage 화면 참고)
# Google이 API로 "잔여 할당량"을 제공하지 않기 때문에, 우리 DB에 쌓인 오늘자 요청 수를
# 아래 RPD(일일 요청 한도)와 비교해서 "추정" 사용률을 보여주는 용도.
# ※ 실제 한도는 Google 정책에 따라 언제든 바뀔 수 있으니 필요시 이 값만 갱신하면 됨.
GEMINI_FREE_TIER_LIMITS = {
    "gemini-3.1-flash-lite": {"rpm": 15, "tpm": 250_000, "rpd": 500},
    "gemini-2.5-flash-lite": {"rpm": 10, "tpm": 250_000, "rpd": 20},
}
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
        # 기존 테이블에 컬럼이 없는 경우를 대비한 자동 마이그레이션
        await conn.execute(
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS prompt_tokens INT NOT NULL DEFAULT 0;"
        )
        await conn.execute(
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS completion_tokens INT NOT NULL DEFAULT 0;"
        )
        await conn.execute(
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS total_tokens INT NOT NULL DEFAULT 0;"
        )
        await conn.execute(
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS model TEXT;"
        )


async def save_message(
    user_id: int,
    role: str,
    message: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    model: str | None = None,
):
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO conversations
                (telegram_user_id, role, message, prompt_tokens, completion_tokens, total_tokens, model)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            """,
            user_id,
            role,
            message,
            prompt_tokens,
            completion_tokens,
            total_tokens,
            model,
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
# Gemini 호출
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
async def call_gemini(user_id: int, user_text: str):
    history = await get_recent_history(user_id)

    contents = []
    for row in history:
        role = "user" if row["role"] == "user" else "model"
        contents.append({"role": role, "parts": [{"text": row["message"]}]})
    contents.append({"role": "user", "parts": [{"text": user_text}]})

    payload = {"contents": contents}

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(GEMINI_URL, json=payload)

    empty_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    if resp.status_code != 200:
        log.error("Gemini error %s: %s", resp.status_code, resp.text[:500])
        return "죄송해요, 지금 응답을 만드는 데 문제가 생겼어요. 잠시 후 다시 시도해주세요.", empty_usage

    data = resp.json()
    usage_meta = data.get("usageMetadata", {})
    usage = {
        "prompt_tokens": usage_meta.get("promptTokenCount", 0),
        "completion_tokens": usage_meta.get("candidatesTokenCount", 0),
        "total_tokens": usage_meta.get("totalTokenCount", 0),
    }

    try:
        return data["candidates"][0]["content"]["parts"][0]["text"], usage
    except (KeyError, IndexError):
        log.error("Unexpected Gemini response shape: %s", data)
        return "죄송해요, 응답을 해석하지 못했어요.", usage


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
app.include_router(usage.router)


@app.get("/healthz")
@app.head("/healthz")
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
    reply, usage = await call_gemini(user_id, text)
    await save_message(
        user_id,
        "assistant",
        reply,
        prompt_tokens=usage["prompt_tokens"],
        completion_tokens=usage["completion_tokens"],
        total_tokens=usage["total_tokens"],
        model=GEMINI_MODEL,
    )
    await send_telegram_message(chat_id, reply)

    return {"ok": True}
