import logging
from datetime import datetime, timezone
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

log = logging.getLogger("lite-bot")

router = APIRouter()

async def get_usage_stats():
    import main
    async with main.db_pool.acquire() as conn:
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
        today_pt = await conn.fetchrow(
            """
            SELECT COUNT(*) FILTER (WHERE role = 'assistant') AS requests
            FROM conversations
            WHERE role = 'assistant'
              AND lower(trim(model)) = lower(trim($1))
              AND created_at >= (
                  date_trunc('day', now() AT TIME ZONE 'America/Los_Angeles')
                  AT TIME ZONE 'America/Los_Angeles'
              )
            """,
            main.GEMINI_MODEL,
        )
        model_breakdown_today = await conn.fetch(
            """
            SELECT COALESCE(model, '(model 값 없음/NULL)') AS model, COUNT(*) AS requests
            FROM conversations
            WHERE role = 'assistant'
              AND created_at >= (
                  date_trunc('day', now() AT TIME ZONE 'America/Los_Angeles')
                  AT TIME ZONE 'America/Los_Angeles'
              )
            GROUP BY model
            ORDER BY requests DESC
            """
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
            WHERE role = 'assistant'
              AND lower(trim(model)) = lower(trim($1))
              AND created_at >= now() - interval '7 days'
            GROUP BY day
            ORDER BY day DESC
            """,
            main.GEMINI_MODEL,
        )
        last_minute = await conn.fetchrow(
            """
            SELECT
                COUNT(*) FILTER (WHERE role = 'assistant') AS requests,
                COALESCE(SUM(total_tokens), 0) AS total_tokens
            FROM conversations
            WHERE role = 'assistant'
              AND lower(trim(model)) = lower(trim($1))
              AND created_at >= now() - interval '60 seconds'
            """,
            main.GEMINI_MODEL,
        )
        last_message_at = await conn.fetchval(
            """
            SELECT MAX(created_at) FROM conversations
            WHERE role = 'assistant' AND lower(trim(model)) = lower(trim($1))
            """,
            main.GEMINI_MODEL,
        )
    return today, all_time, daily_breakdown, today_pt, last_minute, model_breakdown_today, last_message_at

@router.get("/usage", response_class=HTMLResponse)
async def usage_dashboard(secret: str = ""):
    import main
    if secret != main.USAGE_SECRET:
        return HTMLResponse("<p>Forbidden. Add ?secret=... to the URL.</p>", status_code=403)

    try:
        (
            today,
            all_time,
            daily,
            today_pt,
            last_minute,
            model_breakdown_today,
            last_message_at,
        ) = await get_usage_stats()
    except Exception as e:
        log.exception("usage_dashboard query failed")
        return HTMLResponse(f"<p>DB 조회 중 오류: {e}</p>", status_code=500)

    rows_html = "".join(
        f"<tr><td>{row['day'].strftime('%Y-%m-%d')}</td>"
        f"<td>{row['requests']}</td>"
        f"<td>{row['total_tokens']:,}</td></tr>"
        for row in daily
    )

    limits = main.GEMINI_FREE_TIER_LIMITS.get(main.GEMINI_MODEL)
    rpd_used = today_pt["requests"]
    rpd_limit = limits["rpd"] if limits else None
    rpd_remaining = max(rpd_limit - rpd_used, 0) if rpd_limit else None
    rpd_pct = min(rpd_used / rpd_limit * 100, 100) if rpd_limit else 0
    
    # Calculate colors and options
    rpd_color = "#4a72d1" if rpd_pct < 70 else ("#e0a030" if rpd_pct < 90 else "#d14a4a")

    if last_message_at:
        secs_ago = (datetime.now(timezone.utc) - last_message_at).total_seconds()
        if secs_ago < 60:
            last_msg_note = f"마지막 응답 {int(secs_ago)}초 전 (RPM/TPM 창 안에 있음)"
        else:
            mins_ago = int(secs_ago // 60)
            last_msg_note = f"마지막 응답 {mins_ago}분 전 (60초가 지나서 RPM/TPM이 0으로 보이는 게 정상)"
    else:
        last_msg_note = f"'{main.GEMINI_MODEL}' 모델로 기록된 응답이 아직 없습니다"

    model_debug_rows = "".join(
        f"<tr><td>{row['model']}</td><td>{row['requests']}</td></tr>"
        for row in model_breakdown_today
    )
    model_debug_html = f"""
      <details style="margin-top:14px; font-size:12px; color:#888;">
        <summary style="cursor:pointer;">🔍 RPD 숫자가 안 맞을 때 - 오늘(PT) 구간 model 값 분포 보기</summary>
        <table style="margin-top:8px;">
          <tr><th>DB에 저장된 model 값</th><th>건수</th></tr>
          {model_debug_rows or '<tr><td colspan="2">기록 없음</td></tr>'}
        </table>
        <p style="margin-top:6px;">
          현재 코드가 보고 있는 모델명은 <code>{main.GEMINI_MODEL}</code> 입니다.
          위 표에서 이 값과 철자가 다르거나 "(model 값 없음/NULL)"로 찍히는 행이 있다면
          그 건들이 RPD 집계에서 빠지고 있는 겁니다.
        </p>
      </details>
    """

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
        rpd_bar = bar("RPD (오늘 누적 요청, PT 기준)", rpd_used, rpd_limit, "회")

        quota_html = f"""
      <h2 style="font-size:15px; margin-top:32px;">📊 Gemini 무료 티어 사용률 (모델: {main.GEMINI_MODEL})</h2>
      <div style="border:1px solid #ddd; border-radius:8px; padding:16px;">
        {rpm_bar}
        <p style="font-size:12px; color:#888; margin:-8px 0 14px;">{last_msg_note}</p>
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
        {model_debug_html}
      </div>
        """
    else:
        quota_html = f"""
      <h2 style="font-size:15px; margin-top:32px;">📊 Gemini 무료 티어 사용률</h2>
      <p style="font-size:13px; color:#888;">
        모델 "{main.GEMINI_MODEL}"에 대한 한도 정보가 등록되어 있지 않습니다.
        GEMINI_FREE_TIER_LIMITS 딕셔너리에 값을 추가해주세요.
      </p>
        """

    rpd_card_value = (
        f"{rpd_used} / {rpd_limit}" if rpd_limit else f"{rpd_used}"
    )
    rpd_card_sub = (
        f"{rpd_remaining:,}회 남음" if rpd_remaining is not None else ""
    )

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
        .card.highlight {{ border: 2px solid {rpd_color}; background: #fafcff; }}
        .card.highlight .value {{ font-size: 28px; color: {rpd_color}; }}
        .card.highlight .sub {{ font-size: 14px; font-weight: 700; color: {rpd_color}; margin-top: 2px; }}
        table {{ width: 100%; border-collapse: collapse; margin-top: 16px; }}
        th, td {{ text-align: left; padding: 6px 8px; border-bottom: 1px solid #eee; font-size: 14px; }}
        .note {{ font-size: 13px; color: #888; margin-top: 24px; line-height: 1.6; }}
        a {{ color: #4a72d1; }}
      </style>
    </head>
    <body>
      <h1>🤖 AI 토큰 사용량</h1>
      <p style="font-size:12px; color:#888; margin-top:-8px;">
        첫 카드와 아래 게이지는 <b>현재 모델({main.GEMINI_MODEL})만</b> 집계한 값,
        나머지 카드/7일 표는 <b>모델 구분 없이 전체 합계</b>입니다.
      </p>
      <div class="cards">
        <div class="card highlight">
          <div class="label">오늘 요청 (RPD, {main.GEMINI_MODEL})</div>
          <div class="value">{rpd_card_value}</div>
          <div class="sub">{rpd_card_sub}</div>
        </div>
        <div class="card">
          <div class="label">오늘 사용 토큰 (전체 모델 합계)</div>
          <div class="value">{today['total_tokens']:,}</div>
        </div>
        <div class="card">
          <div class="label">누적 사용 토큰</div>
          <div class="value">{all_time['total_tokens']:,}</div>
        </div>
      </div>

      <h2 style="font-size:15px;">최근 7일 추이 (모델: {main.GEMINI_MODEL} 기준)</h2>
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
