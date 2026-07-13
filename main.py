import os
import logging
from contextlib import asynccontextmanager

import asyncpg
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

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


async def get_usage_stats():
    async with db_pool.acquire() as conn:
        today = await conn.fetchrow(
            """
            SELECT
                COUNT(*) FILTER (WHERE role = 'assistant') AS requests,
                COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                COALESCE(SUM(total_tokens), 0) AS total_tokens
            FROM conversations
            WHERE role = 'assistant' AND created_at >= date_trunc('day', now())
            """
        )
        # Google의 RPD(일일 요청 한도)는 한국시간이 아니라 태평양시간(PT) 자정에 리셋됨.
        # 위 today 값은 화면용(한국시간 기준 '오늘', 모델 무관 전체 합계),
        # 아래 값은 실제 한도 비교용(PT 기준 '오늘' + 현재 모델(GEMINI_MODEL)만) - Google도 모델별로 RPD를 따로 관리함.
        today_pt = await conn.fetchrow(
            """
            SELECT COUNT(*) FILTER (WHERE role = 'assistant') AS requests
            FROM conversations
            WHERE role = 'assistant'
              AND model = $1
              AND created_at >= (
                  date_trunc('day', now() AT TIME ZONE 'America/Los_Angeles')
                  AT TIME ZONE 'America/Los_Angeles'
              )
            """,
            GEMINI_MODEL,
        )
        all_time = await conn.fetchrow(
            """
            SELECT
                COUNT(*) FILTER (WHERE role = 'assistant') AS requests,
                COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                COALESCE(SUM(total_tokens), 0) AS total_tokens
            FROM conversations
            WHERE role = 'assistant'
            """
        )
        daily_breakdown = await conn.fetch(
            """
            SELECT
                date_trunc('day', created_at) AS day,
                COUNT(*) AS requests,
                COALESCE(SUM(total_tokens), 0) AS total_tokens
            FROM conversations
            WHERE role = 'assistant' AND created_at >= now() - interval '7 days'
            GROUP BY day
            ORDER BY day DESC
            """
        )
        # 방금 지난 60초 동안의 요청/토큰 (Google의 RPM·TPM 롤링 윈도우와 동일한 방식).
        # 순간치라서 시간이 지나면 자동으로 내려감 - "지금 당장 너무 몰아쳤나"를 보는 용도.
        # 이것도 RPM/TPM이 모델별로 따로 관리되므로 현재 모델(GEMINI_MODEL)만 집계.
        last_minute = await conn.fetchrow(
            """
            SELECT
                COUNT(*) FILTER (WHERE role = 'assistant') AS requests,
                COALESCE(SUM(total_tokens), 0) AS total_tokens
            FROM conversations
            WHERE role = 'assistant' AND model = $1 AND created_at >= now() - interval '60 seconds'
            """,
            GEMINI_MODEL,
        )
    return today, all_time, daily_breakdown, today_pt, last_minute


# ---------------------------------------------------------------------------
# Gemini 호출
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


@app.get("/healthz")
@app.head("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/usage", response_class=HTMLResponse)
async def usage_dashboard(secret: str = ""):
    if secret != USAGE_SECRET:
        return HTMLResponse("<p>Forbidden. Add ?secret=... to the URL.</p>", status_code=403)

    try:
        today, all_time, daily, today_pt, last_minute = await get_usage_stats()
    except Exception as e:
        log.exception("usage_dashboard query failed")
        return HTMLResponse(f"<p>DB 조회 중 오류: {e}</p>", status_code=500)

    rows_html = "".join(
        f"<tr><td>{row['day'].strftime('%Y-%m-%d')}</td>"
        f"<td>{row['requests']}</td>"
        f"<td>{row['total_tokens']:,}</td></tr>"
        for row in daily
    )

    # --- Gemini 무료 티어 사용률: RPM / TPM / RPD 3종 ---
    limits = GEMINI_FREE_TIER_LIMITS.get(GEMINI_MODEL)
    if limits:
        def bar(label, used, limit, unit=""):
            pct = min(used / limit * 100, 100) if limit else 0
            color = "#4a72d1" if pct < 70 else ("#e0a030" if pct < 90 else "#d14a4a")
            return f"""
        <div style="margin-bottom:14px;">
          <div style="display:flex; justify-content:space-between; font-size:14px; margin-bottom:4px;">
            <span>{label}: {used:,}{unit} / {limit:,}{unit}</span>
            <span>{pct:.1f}%</span>
          </div>
          <div style="background:#eee; border-radius:6px; height:10px; overflow:hidden;">
            <div style="width:{pct:.1f}%; background:{color}; height:100%;"></div>
          </div>
        </div>
            """

        rpm_bar = bar("RPM (방금 60초간 요청)", last_minute["requests"], limits["rpm"], "회")
        tpm_bar = bar("TPM (방금 60초간 토큰)", last_minute["total_tokens"], limits["tpm"], "토큰")
        rpd_used = today_pt["requests"]
        rpd_limit = limits["rpd"]
        rpd_remaining = max(rpd_limit - rpd_used, 0)
        rpd_bar = bar("RPD (오늘 누적 요청, PT 기준)", rpd_used, rpd_limit, "회")

        quota_html = f"""
      <h2 style="font-size:15px; margin-top:32px;">📊 Gemini 무료 티어 사용률 (모델: {GEMINI_MODEL})</h2>
      <div style="border:1px solid #ddd; border-radius:8px; padding:16px;">
        {rpm_bar}
        {tpm_bar}
        {rpd_bar}
        <p style="font-size:13px; margin:10px 0 0; padding:10px; background:#f5f5f5; border-radius:6px;">
          <b>오늘 진짜로 채팅이 막히는 건 RPD뿐입니다.</b>
          RPM/TPM은 순간(60초 롤링) 지표라 잠깐 초과해도 429 에러 한 번 나고
          다음 순간 바로 자동 회복됩니다 &mdash; 하루 전체가 막히는 게 아니에요.
          반면 RPD(일일 요청 한도, {rpd_limit:,}회)를 다 쓰면 그날은 태평양시간(PT) 자정까지 복구 안 됩니다.
          지금 RPD 남은 횟수: <b>{rpd_remaining:,}회</b>.
        </p>
        <p style="font-size:12px; color:#888; margin-top:10px; line-height:1.5;">
          ※ Google 무료 티어에는 "하루 토큰 총량 한도"라는 항목 자체가 없습니다
          (일부 모델에 한해 TPD가 있지만 현재 모델은 해당 없음). 위 수치는
          <b>우리 DB에 기록된 값</b> 기준 추정치이며, Google이 실시간으로 집계하는 값과
          약간의 지연·오차가 있을 수 있습니다. 정확한 실시간 수치는 아래 링크에서 확인하세요.
        </p>
      </div>
        """
    else:
        quota_html = f"""
      <h2 style="font-size:15px; margin-top:32px;">📊 Gemini 무료 티어 사용률</h2>
      <p style="font-size:13px; color:#888;">
        모델 "{GEMINI_MODEL}"에 대한 한도 정보가 등록되어 있지 않습니다.
        GEMINI_FREE_TIER_LIMITS 딕셔너리에 값을 추가해주세요.
      </p>
        """

    html = f"""
    <html>
    <head>
      <meta charset="utf-8">
      <title>토큰 사용량</title>
      <style>
        body {{ font-family: -apple-system, sans-serif; max-width: 640px; margin: 40px auto; padding: 0 16px; color: #222; }}
        h1 {{ font-size: 20px; }}
        .cards {{ display: flex; gap: 16px; margin: 24px 0; }}
        .card {{ flex: 1; border: 1px solid #ddd; border-radius: 8px; padding: 16px; }}
        .card .label {{ font-size: 12px; color: #888; }}
        .card .value {{ font-size: 22px; font-weight: 600; margin-top: 4px; }}
        table {{ width: 100%; border-collapse: collapse; margin-top: 16px; }}
        th, td {{ text-align: left; padding: 6px 8px; border-bottom: 1px solid #eee; font-size: 14px; }}
        .note {{ font-size: 13px; color: #888; margin-top: 24px; line-height: 1.6; }}
        a {{ color: #4a72d1; }}
      </style>
    </head>
    <body>
      <h1>🤖 AI 토큰 사용량</h1>
      <p style="font-size:12px; color:#888; margin-top:-8px;">
        아래 카드/표는 <b>모델 구분 없이 전체 합계</b>, 그 아래 게이지는
        <b>현재 모델({GEMINI_MODEL})만</b> 따로 집계한 값입니다. Google도 모델별로 한도를
        따로 관리하기 때문에 숫자가 서로 다를 수 있어요.
      </p>
      <div class="cards">
        <div class="card">
          <div class="label">오늘 요청 수</div>
          <div class="value">{today['requests']}</div>
        </div>
        <div class="card">
          <div class="label">오늘 사용 토큰</div>
          <div class="value">{today['total_tokens']:,}</div>
        </div>
        <div class="card">
          <div class="label">누적 사용 토큰</div>
          <div class="value">{all_time['total_tokens']:,}</div>
        </div>
      </div>

      <h2 style="font-size:15px;">최근 7일 추이</h2>
      <table>
        <tr><th>날짜</th><th>요청 수</th><th>토큰</th></tr>
        {rows_html or '<tr><td colspan="3">아직 기록 없음</td></tr>'}
      </table>

      {quota_html}

      <p class="note">
        위 수치는 <b>이 봇이 실제로 사용한 토큰</b>을 우리 DB에서 직접 집계한 값입니다.<br>
        Google 계정에 <b>남은 무료 할당량</b>은 API로 조회가 안 되며, 아래 Google 공식 페이지에서
        실시간으로 확인해야 합니다:<br>
        <a href="https://aistudio.google.com/usage" target="_blank">aistudio.google.com/usage</a>
      </p>
    </body>
    </html>
    """
    return HTMLResponse(html)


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
