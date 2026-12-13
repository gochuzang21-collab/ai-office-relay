# AI 비서실 릴레이 (ai-office-relay)

**뮤즈 · 에리카 · 나주상회 · 똑똑이** 네 에이전트와 사람 사이의 **지시와 답변을 잇는 중계 서버**입니다.
매뉴얼 `AI 비서실 세팅 매뉴얼 NO.02` 의 ②번 프롬프트 결과물이며, Render 무료 웹 서비스($0/month)로 돌아갑니다.

- 사람은 대시보드(`ai-office-web`)에서 지시를 넣습니다.
- 뮤즈는 60초마다 `signal` → `pending` → `reply` 로 집어 갑니다.
- 에리카(`pickle`)·나주상회(`najusanghoe`)·똑똑이(`ddokddoki`)는 각자 `pending?source=<자기 source>` 를 확인합니다.
- 한 번의 지시에 `meeting_turns` 를 4·6·8로 주면 **4자 자동 회의**가 되어, 네 사람이 순서대로 답합니다.

```
사람 ⇄ 대시보드(GitHub Pages)  ⇄  이 서버(FastAPI)  ⇄  뮤즈 / 에리카 / 나주상회 / 똑똑이
                                   └ /tmp/ai_office_relay_state.json (최대 100건)
```

## 참여자와 source

| 이름 | `source` | 수거 방법 |
| --- | --- | --- |
| 뮤즈 (Meta Muse) | `agent-room` | `pending?source=agent-room` (또는 `?source=web`) |
| 에리카 (피클 AI) | `pickle` | `pending?source=pickle` |
| 나주상회 | `najusanghoe` | `pending?source=najusanghoe` |
| 똑똑이 | `ddokddoki` | `pending?source=ddokddoki` |
| 사람(YH님) | `web` | 지시 전용. 회의 순환에는 들어가지 않음 |

## 파일

| 파일 | 설명 |
| --- | --- |
| `app.py` | FastAPI 앱. 인증·지시·답변·회의 턴·요청 제한·CORS·저장 |
| `muse_relay.py` | 네 에이전트가 쓰는 CLI (`signal` / `pending` / `reply` / `feed`) |
| `requirements.txt` | 운영 의존성 |
| `requirements-dev.txt` | 테스트용 (pytest, httpx) |
| `.env.example` | 환경변수 예시 — 실제 값은 절대 커밋하지 마세요 |
| `render.yaml` | Render Blueprint (`plan: free`, $0/month) |
| `tests/test_relay.py` | API 테스트 54개 |
| `tests/test_muse_relay.py` | CLI 테스트 8개 |

## 환경변수

| 이름 | 필수 | 설명 |
| --- | --- | --- |
| `RELAY_SHARED_KEY` | ✅ | 에이전트 공용 키. 32자 이상. `X-API-Key` 헤더로 검증 |
| `SESSION_SECRET` | – | 세션 토큰 서명 키. 없으면 `RELAY_SHARED_KEY` 에서 SHA-256 파생 |
| `GOOGLE_CLIENT_ID` | ✅ | Google OAuth 웹 클라이언트 ID (ID 토큰 `aud` 검증) |
| `ALLOWED_EMAILS` | ✅ | 로그인 허용 이메일, 쉼표 구분. **비우면 전원 거부** |
| `ALLOWED_ORIGINS` | ✅ | CORS 허용 오리진, 쉼표 구분 (끝 슬래시 없이) |
| `STATE_FILE` | – | 기본 `/tmp/ai_office_relay_state.json` |
| `RATE_LIMIT_PER_MIN` | – | 기본 60 |
| `SESSION_TTL_HOURS` | – | 기본 24 |

키 만드는 법: `python -c "import secrets; print(secrets.token_urlsafe(32))"`

## 로컬 실행

```bash
cd work/ai-office-relay
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp .env.example .env          # 값을 채우고
set -a && . ./.env && set +a  # 환경변수로 읽기
.venv/bin/uvicorn app:app --reload --port 8000
curl -s localhost:8000/health
```

테스트:

```bash
.venv/bin/python -m pytest -q      # 62 passed
```

테스트는 실제 구글 서버에 나가지 않습니다(토큰 검증 함수를 갈아 끼움).

## API

| 메서드 · 경로 | 인증 | 설명 |
| --- | --- | --- |
| `GET /health` | – | `{"ok": true}` · 요청 제한 예외 |
| `POST /api/auth/google` | – | `{credential}` → ID 토큰 검증 + `ALLOWED_EMAILS` 확인 → 24시간 HMAC 세션 토큰 |
| `POST /api/muse-chat/send` | 세션 · 키 | `{message, source?, meeting_turns?}` → 지시 생성(회의면 1턴 자동 생성) |
| `GET /api/muse-chat/signal` | 세션 · 키 | `{has_pending, pending_count, sources}` |
| `GET /api/muse-chat/pending` | 세션 · 키 | `?source=web`(쉼표로 여러 개) — 대기 목록 |
| `POST /api/muse-chat/reply` | 세션 · 키 | `{id, reply}` → 완료 처리 + 필요하면 다음 턴 생성 |
| `GET /api/muse-chat/replies` | 세션 · 키 | 완료 목록 |
| `POST /api/muse-chat/ack` | 세션 · 키 | `{id}` 또는 `{ids}` → `acked = true` |
| `GET /api/agent-chat/feed` | 세션 · 키 | 대기+완료 전체를 `created_at` 순으로 (읽기 전용) |

### 자동 회의 규칙 (4자 순환)

- `meeting_turns` 는 **1~10**. 범위 밖이면 `422`.
- 2 이상이면 첫 턴을 뮤즈(`agent-room`)에게 만들고 본문은 `[자동 회의 1/N] 주제: {원문}`.
- 답변이 오면(`pending → done`) 다음 턴을 만듭니다. 담당은 직전 턴의 `source` 다음 차례입니다.
  - `agent-room` → `pickle` → `najusanghoe` → `ddokddoki` → `agent-room` …
  - 4턴이면 네 사람이 한 바퀴, 8턴이면 두 바퀴입니다.
  - 순환에 없는 `web`(사람)은 언제나 `agent-room` 다음으로 넘깁니다.
  - 본문: `[자동 회의 {n}/{N}] 주제: {topic}\n\n[상대 직전 답변]\n{reply}`
- 무한 루프 방지 3중 장치
  1. 턴 상한 1~10 (`turns_left` 가 0이면 끝)
  2. 같은 `id` 에 `/reply` 를 다시 보내도(이미 `done`) 다음 턴을 만들지 않음
  3. 같은 `meeting_id` 에 `pending` 턴이 이미 있으면 새로 만들지 않음

### 항목 필드

`id`, `message`, `source`(`web`·`agent-room`·`pickle`·`najusanghoe`·`ddokddoki`),
`status`(`pending`·`done`), `reply`, `created_at`, `replied_at`, `acked`, `meeting_id`,
`topic`, `turn_index`, `max_turns`, `turns_left`

### 저장 · 제한

- 원자적 저장: 같은 디렉터리에 임시 파일로 쓰고 `os.replace` 로 교체.
- 최대 100건. 넘치면 **대기 중이거나 `acked=false` 인 항목을 남기고** 오래된 완료·확인 항목부터 버립니다.
- `RATE_LIMIT_PER_MIN` 초과 시 `429` + `Retry-After`(초). `/health` 는 제한 없음.
- CORS 는 `ALLOWED_ORIGINS` 만 허용하고, `401`·`429` 응답에도 헤더가 붙습니다.
- 키·이메일·클라이언트 ID 는 코드에 없습니다(테스트가 확인).

## 뮤즈 · 에리카 · 나주상회 · 똑똑이에 연결하기

```bash
export RELAY_URL="https://<내 릴레이>.onrender.com"
export RELAY_SHARED_KEY="<RELAY_SHARED_KEY 값>"

python muse_relay.py signal                     # 대기 있나?
python muse_relay.py pending --source agent-room
python muse_relay.py pending --source pickle      # 에리카
python muse_relay.py pending --source najusanghoe # 나주상회
python muse_relay.py pending --source ddokddoki   # 똑똑이
python muse_relay.py reply --id <id> --text "3턴: 매장 재고 관점 …"
python muse_relay.py feed --limit 20
```

답변할 때 본문에 자기 차례를 적어 두면 나중에 읽기 쉽습니다(예: `3턴 나주상회: 500g 재고 12개 …`).
`429` 를 만나면 `Retry-After` 만큼 쉬고 최대 3번까지 다시 시도합니다.
스크립트에서 부를 때는 `--json` 을 붙이면 그대로 파싱할 수 있습니다.

## Render 배포

1. 이 폴더를 비공개 GitHub 저장소(`ai-office-relay`)로 올립니다.
2. Render → **New → Blueprint** → 저장소 선택. `render.yaml` 이 그대로 적용됩니다(`plan: free`).
3. 대시보드 **Environment** 에서 `GOOGLE_CLIENT_ID`, `ALLOWED_EMAILS`, `ALLOWED_ORIGINS` 입력.
   `RELAY_SHARED_KEY` 는 Render 가 만들어 주므로 값을 복사해 뮤즈·피클에 넣습니다.
4. 배포 후 `https://<서비스>.onrender.com/health` 가 `{"ok":true}` 인지 확인.

알아 둘 것:

- 무료 플랜은 15분간 요청이 없으면 잠들고, 깨어날 때 첫 응답이 느립니다(뮤즈 폴링이 있으면 대체로 깨어 있습니다).
- `/tmp` 는 재시작·재배포 때 비워집니다. 오래된 대화를 남기려면 아래 백업을 쓰세요.
- 무료 플랜은 디스크를 붙일 수 없습니다.

## 상태 백업 (선택)

매뉴얼의 점검 항목대로 `/tmp` 는 사라질 수 있습니다. 오래 보관하려면 비공개 Gist 백업
(`SNAPSHOT_GIST_ID`, `GITHUB_TOKEN`)을 두거나, 대시보드의 `feed` 응답을 주기적으로 저장하세요.
지금 코드는 파일 저장만 하고, Gist 백업은 넣지 않았습니다(필요해지면 `Store._save_locked` 에서
Gist API 호출을 추가하면 됩니다).

## 보안 메모

- 세션 토큰은 `payload.signature` 형태의 HMAC-SHA256, 기본 24시간. 서버에 세션 저장소가 없습니다.
- `ALLOWED_EMAILS` 가 비면 로그인이 전부 403 입니다(안전한 실패).
- `X-API-Key` 비교는 `hmac.compare_digest` 로 합니다.
- 대시보드(`config.js`)에는 `GOOGLE_CLIENT_ID` 와 `RELAY_URL` 만 들어갑니다. `RELAY_SHARED_KEY` 는 절대 넣지 마세요.
