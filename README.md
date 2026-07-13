# Lite Telegram Assistant (Render 무료 배포용)

Render 무료 웹서비스에서 안정적으로 돌아가도록 설계된, 최소 구성 텔레그램 비서입니다.
텔레그램 웹훅 → Gemini API 한 번 호출 → Neon Postgres 로그 저장 → 답장, 이 흐름만 존재합니다.
상시 폴링, 다중 플러그인, WebSocket 등 무거운 요소가 없어서 Render 무료 인스턴스(0.1 vCPU)에서도
요청 하나 처리하는 데 CPU 경합이 생기지 않습니다.

**현재 `gemini-3.1-flash-lite`로 실제 배포 및 정상 동작 확인 완료.**

## 1. 준비물

- Telegram 봇 토큰 (@BotFather에서 발급)
- 본인 Telegram user id (숫자)
- Gemini API 키 (https://aistudio.google.com/apikey)
- Neon Postgres 프로젝트 (connection string)

## 2. GitHub에 이 폴더 커밋

`main.py`, `requirements.txt`, `Dockerfile`을 레포에 올리고 push 합니다.

## 3. Render에서 새 Web Service 생성

- New + → Web Service → 이 레포 선택
- Runtime: Docker (자동 감지됨)
- Instance Type: **Free**

## 4. Render 환경변수 설정

| 키 | 값 | 설명 |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | 봇 토큰 | @BotFather에서 발급 |
| `TELEGRAM_ALLOWED_USER_ID` | 본인 user id | 이 사람만 봇 사용 가능 |
| `GEMINI_API_KEY` | Gemini API 키 | https://aistudio.google.com/apikey 에서 발급 |
| `GEMINI_MODEL` | `gemini-3.1-flash-lite` | 기본값. 아래 "모델 선택" 참고 |
| `DATABASE_URL` | Neon connection string | `postgresql://...` 형태 |
| `PUBLIC_URL` | `https://<서비스명>.onrender.com` | 배포 후 Render가 주는 실제 URL, **첫 배포 후 한 번 업데이트 필요** |
| `WEBHOOK_SECRET` | 아무 랜덤 문자열 | 아무나 웹훅 경로를 못 두드리게 막는 용도 |
| `USAGE_SECRET` | (선택) 별도 랜덤 문자열 | `/usage` 대시보드 접근용. 안 넣으면 `WEBHOOK_SECRET`과 동일하게 사용됨 |

⚠️ `PUBLIC_URL`은 처음 배포하기 전엔 정확한 값을 모릅니다. 아래 순서로 진행하세요:

1. 일단 `PUBLIC_URL`에 아무 값이나 넣고 첫 배포
2. Render가 실제 URL을 보여주면 (`https://xxxx.onrender.com`), 그 값으로 `PUBLIC_URL` 환경변수를 정확히 수정
3. 재배포 (재배포 시 `lifespan` 안에서 자동으로 `setWebhook`이 다시 호출되어 텔레그램에 웹훅 URL이 등록됩니다)

## 5. 모델 선택 (2026년 하반기 기준)

Google이 2026년 내내 무료 티어 정책을 계속 조정하고 있어서, 모델명은 시기에 따라 막힐 수 있습니다.
막히면(404 "no longer available to new users" 또는 429 "limit: 0") 아래 순서로 `GEMINI_MODEL` 값만 바꿔서 재배포해보세요:

1. `gemini-3.1-flash-lite` ← 현재 기본값, 확인된 정상 동작
2. `gemini-3-flash`
3. `gemini-2.5-flash`

로그에서 `ERROR:lite-bot:Gemini error ...` 줄이 정확한 원인(모델 접근 불가/할당량 초과)을 알려줍니다.

## 6. 헬스체크 + 슬립 방지

- Render 대시보드 → Settings → Health Check Path: `/healthz`
- UptimeRobot / cron-job.org에서 `https://<서비스명>.onrender.com/healthz`를 5~10분 간격으로 ping

## 7. 동작 확인

텔레그램에서 봇에게 메시지를 보내보세요. 답장이 오면 성공입니다.
Render 로그에서 아래 흐름이 보이면 정상입니다:

```
INFO: setWebhook -> ... : {"ok":true, ...}
INFO: 127.0.0.1 - "POST /webhook/... HTTP/1.1" 200 OK
```

문제가 생기면 `getWebhookInfo`로 텔레그램 쪽 상태를 직접 확인할 수 있습니다 (브라우저 주소창에 입력):

```
https://api.telegram.org/bot<TOKEN>/getWebhookInfo
```

- `"url"`이 비어있으면 → `PUBLIC_URL` 환경변수 확인 후 재배포
- `pending_update_count`가 계속 쌓이면 → 웹훅이 전달은 되는데 서버가 처리를 못 하고 있다는 뜻, Render 로그 확인

## 8. 토큰 사용량 대시보드

브라우저에서 아래 주소로 접속하면 지금까지의 사용량을 볼 수 있습니다:

```
https://<서비스명>.onrender.com/usage?secret=<USAGE_SECRET 값>
```

보여주는 정보:
- 오늘 요청 수 / 오늘 사용 토큰
- 누적 사용 토큰
- 최근 7일 일별 추이

**주의**: 이 화면은 "우리 봇이 실제로 쓴 토큰"을 Neon DB에서 직접 집계한 값입니다.
Google 계정에 **남은 무료 할당량**(quota)은 API로 조회할 방법이 없어서, 실시간 잔여량은
[aistudio.google.com/usage](https://aistudio.google.com/usage) 에서 직접 확인해야 합니다.
이 봇의 `/usage`는 "내가 얼마나 썼는지"를 보는 용도, Google 페이지는 "얼마나 남았는지"를 보는 용도로 같이 쓰세요.

## 9. 나중에 확장하고 싶다면

- **Neon MCP 연동**: 지금은 대화 로그만 저장하지만, `call_gemini` 함수에 "도구 호출(tool calling)"을 추가하면
  Gemini가 스스로 Neon에 SQL을 실행해서 조사 결과를 구조화해 저장하게 만들 수 있습니다.
- **Notion/Google Drive 저장**: 같은 방식으로 각 서비스의 REST API를 httpx로 호출하는 함수만 추가하면 됩니다.
- **명령어 추가**: `/summary`, `/clear` 같은 명령어는 `text.startswith("/")`로 분기 처리해서 추가할 수 있습니다.
- **비용 환산**: `/usage`에 토큰 수 × 모델별 단가를 곱해서 대략적인 예상 비용(달러)을 같이 보여줄 수도 있습니다.

각 확장은 파일 하나(`main.py`)에 함수 몇 개만 추가하는 수준이라, 필요할 때마다 요청하시면 그때그때 붙여드릴 수 있습니다.
