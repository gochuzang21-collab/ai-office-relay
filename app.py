"""AI 비서실 릴레이 서버.

사람(비서실)과 네 에이전트 — 뮤즈 · 에리카 · 나주상회 · 똑똑이 — 사이의 지시/답변을
중계하는 아주 작은 FastAPI 서버입니다.
무료 호스팅(Render free)을 전제로 상태는 JSON 파일 한 개에만 보관합니다.

환경변수
  RELAY_SHARED_KEY   * 필수. 에이전트(뮤즈·에리카·나주상회·똑똑이)가 쓰는 공용 키 (32자 이상 권장)
  SESSION_SECRET       세션 토큰 서명 키 (없으면 RELAY_SHARED_KEY에서 파생)
  GOOGLE_CLIENT_ID     Google OAuth 웹 클라이언트 ID (ID 토큰 aud 검증)
  ALLOWED_EMAILS       쉼표 구분 허용 이메일. 비어 있으면 전원 거부(fail-closed)
  ALLOWED_ORIGINS      쉼표 구분 CORS 허용 오리진 (예: https://아이디.github.io)
  STATE_FILE           상태 파일 경로 (기본 /tmp/ai_office_relay_state.json)
  RATE_LIMIT_PER_MIN   분당 요청 제한 (기본 60)
  SESSION_TTL_HOURS    세션 유효 시간 (기본 24)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import tempfile
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

SOURCES = ("web", "agent-room", "pickle", "najusanghoe", "ddokddoki")
# 자동 회의는 이 네 사람이 순서대로 이어 답합니다. (web 은 사람 지시 전용이라 순환에 없음)
MEETING_RING = ("agent-room", "pickle", "najusanghoe", "ddokddoki")
MAX_TURNS = 10
MIN_TURNS = 1
DEFAULT_MAX_ITEMS = 100


# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    relay_shared_key: str = ""
    session_secret: str = ""
    google_client_id: str = ""
    allowed_emails: set[str] = field(default_factory=set)
    allowed_origins: list[str] = field(default_factory=list)
    state_file: str = "/tmp/ai_office_relay_state.json"
    rate_limit_per_min: int = 60
    session_ttl_hours: int = 24
    max_items: int = DEFAULT_MAX_ITEMS

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        emails = {
            part.strip().lower()
            for part in env.get("ALLOWED_EMAILS", "").split(",")
            if part.strip()
        }
        origins = [
            part.strip() for part in env.get("ALLOWED_ORIGINS", "").split(",") if part.strip()
        ]
        try:
            rate = int(env.get("RATE_LIMIT_PER_MIN", "60"))
        except ValueError:
            rate = 60
        try:
            ttl = int(env.get("SESSION_TTL_HOURS", "24"))
        except ValueError:
            ttl = 24
        return cls(
            relay_shared_key=env.get("RELAY_SHARED_KEY", "").strip(),
            session_secret=env.get("SESSION_SECRET", "").strip(),
            google_client_id=env.get("GOOGLE_CLIENT_ID", "").strip(),
            allowed_emails=emails,
            allowed_origins=origins,
            state_file=env.get("STATE_FILE", "/tmp/ai_office_relay_state.json").strip()
            or "/tmp/ai_office_relay_state.json",
            rate_limit_per_min=max(1, rate),
            session_ttl_hours=max(1, ttl),
        )

    def with_secrets(self) -> "Settings":
        """SESSION_SECRET이 없으면 RELAY_SHARED_KEY에서 파생한다."""
        if self.session_secret:
            return self
        if not self.relay_shared_key:
            return replace(self, session_secret="")
        derived = hashlib.sha256(f"ai-office-session:{self.relay_shared_key}".encode()).hexdigest()
        return replace(self, session_secret=derived)


# ---------------------------------------------------------------------------
# 시간 · 직렬화 유틸
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def new_item(message: str, source: str, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "message": message,
        "source": source,
        "status": "pending",
        "reply": None,
        "created_at": now_iso(),
        "replied_at": None,
        "acked": False,
        "meeting_id": None,
        "topic": None,
        "turn_index": 1,
        "max_turns": 1,
        "turns_left": 0,
    }
    item.update(extra)
    return item


def next_meeting_source(current: str | None) -> str:
    """회의에서 직전 턴의 출처 다음 차례를 돌려준다.

    agent-room → pickle → najusanghoe → ddokddoki → agent-room …
    순환에 없는 출처(web, 미지정)는 첫 사람(뮤즈)에게 넘긴다.
    """
    if current in MEETING_RING:
        return MEETING_RING[(MEETING_RING.index(current) + 1) % len(MEETING_RING)]
    return MEETING_RING[0]


def protected(item: dict[str, Any]) -> bool:
    """정리(trim)에서 우선 보존할 항목: 아직 답하지 않았거나 아직 확인하지 않은 것."""
    return item.get("status") == "pending" or not item.get("acked", False)


# ---------------------------------------------------------------------------
# 상태 저장소 (JSON + 원자적 교체)
# ---------------------------------------------------------------------------


class Store:
    def __init__(self, path: str, max_items: int = DEFAULT_MAX_ITEMS):
        self.path = Path(path)
        self.max_items = max_items
        self.lock = threading.RLock()
        self.items: list[dict[str, Any]] = []
        self._load()

    # -- 내부 ---------------------------------------------------------------
    def _load(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except (FileNotFoundError, NotADirectoryError):
            self.items = []
            return
        except OSError:
            self.items = []
            return
        try:
            data = json.loads(raw or "{}")
        except json.JSONDecodeError:
            self.items = []
            return
        items = data.get("items") if isinstance(data, dict) else data
        if not isinstance(items, list):
            items = []
        clean: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            clean.append(item)
        clean.sort(key=lambda i: i.get("created_at") or "")
        self.items = clean

    def _trim_locked(self) -> None:
        while len(self.items) > self.max_items:
            victim = None
            for item in self.items:  # 오래된 것부터
                if not protected(item):
                    victim = item
                    break
            if victim is None:
                break  # 전부 보존 대상이면 그대로 둔다
            self.items.remove(victim)

    def _save_locked(self) -> None:
        payload = {"items": self.items, "saved_at": now_iso()}
        directory = self.path.parent
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        tmp_name = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=str(directory), prefix=".relay-", suffix=".json", delete=False
            ) as handle:
                tmp_name = handle.name
                json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        except OSError:
            if tmp_name and os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    # -- 공개 ---------------------------------------------------------------
    def add(self, item: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self.items.append(item)
            self._trim_locked()
            self._save_locked()
            return dict(item)

    def get(self, item_id: str) -> dict[str, Any] | None:
        with self.lock:
            for item in self.items:
                if item.get("id") == item_id:
                    return dict(item)
        return None

    def get_locked(self, item_id: str) -> dict[str, Any] | None:
        for item in self.items:
            if item.get("id") == item_id:
                return item
        return None

    def snapshot(self) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(item) for item in self.items]

    def update(self, item_id: str, **fields: Any) -> dict[str, Any] | None:
        with self.lock:
            item = self.get_locked(item_id)
            if item is None:
                return None
            item.update(fields)
            self._save_locked()
            return dict(item)


# ---------------------------------------------------------------------------
# 세션 토큰 (HMAC-SHA256)
# ---------------------------------------------------------------------------


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def issue_session_token(secret: str, email: str, ttl_seconds: int = 86400) -> str:
    if not secret:
        raise ValueError("session secret is not configured")
    now = int(time.time())
    payload = {"email": email, "iat": now, "exp": now + int(ttl_seconds)}
    body = _b64encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{signature}"


def verify_session_token(secret: str, token: str) -> dict[str, Any] | None:
    if not secret or not token or "." not in token:
        return None
    body, _, signature = token.rpartition(".")
    expected = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        payload = json.loads(_b64decode(body).decode("utf-8"))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if int(payload.get("exp", 0)) < int(time.time()):
        return None
    return payload


# ---------------------------------------------------------------------------
# Google ID 토큰 검증
# ---------------------------------------------------------------------------


class TokenVerificationError(Exception):
    """ID 토큰이 유효하지 않을 때."""


class TokenServiceUnavailable(Exception):
    """구글 검증 서버에 닿지 못했을 때."""


def verify_google_token(credential: str, client_id: str | None = None) -> dict[str, Any]:
    """Google ID 토큰을 검증하고 클레임을 돌려준다.

    1순위: google-auth 라이브러리(설치되어 있으면)
    2순위: oauth2.googleapis.com/tokeninfo
    """
    if not credential:
        raise TokenVerificationError("empty credential")

    try:  # pragma: no cover - 라이브러리가 있을 때만
        from google.auth.transport import requests as google_requests
        from google.oauth2 import id_token as google_id_token
    except Exception:  # ImportError 등
        google_id_token = None

    if google_id_token is not None:  # pragma: no cover - 선택 경로
        try:
            info = google_id_token.verify_oauth2_token(
                credential, google_requests.Request(), client_id or None
            )
        except Exception as exc:  # noqa: BLE001 - 라이브러리 예외 종류가 다양함
            raise TokenVerificationError(str(exc)) from exc
        if not isinstance(info, dict) or not info.get("email"):
            raise TokenVerificationError("no email in token")
        return info

    import requests as http

    try:
        response = http.get(
            "https://oauth2.googleapis.com/tokeninfo",
            params={"id_token": credential},
            timeout=8,
        )
    except Exception as exc:  # noqa: BLE001
        raise TokenServiceUnavailable(str(exc)) from exc

    if response.status_code != 200:
        raise TokenVerificationError(f"tokeninfo status {response.status_code}")
    try:
        info = response.json()
    except ValueError as exc:
        raise TokenVerificationError("tokeninfo returned non-json") from exc
    if not isinstance(info, dict) or not info.get("email"):
        raise TokenVerificationError("no email in tokeninfo response")

    if client_id and info.get("aud") and info.get("aud") != client_id:
        raise TokenVerificationError("audience mismatch")
    try:
        if int(info.get("exp", 0)) < int(time.time()):
            raise TokenVerificationError("token expired")
    except (TypeError, ValueError) as exc:
        raise TokenVerificationError("invalid exp") from exc
    return info


# ---------------------------------------------------------------------------
# 요청 제한
# ---------------------------------------------------------------------------


class RateLimiter:
    def __init__(self, limit: int, window_seconds: float = 60.0):
        self.limit = max(1, int(limit))
        self.window = window_seconds
        self.lock = threading.Lock()
        self.hits: dict[str, deque[float]] = {}

    def check(self, key: str, now: float | None = None) -> tuple[bool, int]:
        """(허용 여부, 초과 시 대기 초)"""
        current = time.monotonic() if now is None else now
        with self.lock:
            bucket = self.hits.setdefault(key, deque())
            cutoff = current - self.window
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.limit:
                retry_after = max(1, int(math.ceil(bucket[0] + self.window - current)))
                return False, retry_after
            bucket.append(current)
            if len(self.hits) > 2000:
                self._prune_locked(current)
            return True, 0

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self.window
        for key in list(self.hits):
            bucket = self.hits[key]
            if not bucket or bucket[-1] <= cutoff:
                self.hits.pop(key, None)


# ---------------------------------------------------------------------------
# 요청 본문 모델
# ---------------------------------------------------------------------------


class GoogleAuthRequest(BaseModel):
    credential: str = Field(..., min_length=1)


class SendRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)
    source: Literal["web", "agent-room", "pickle", "najusanghoe", "ddokddoki"] = "web"
    meeting_turns: int = Field(1, ge=MIN_TURNS, le=MAX_TURNS)


class ReplyRequest(BaseModel):
    id: str = Field(..., min_length=1)
    reply: str = Field(..., min_length=1, max_length=20000)


class AckRequest(BaseModel):
    id: str | None = None
    ids: list[str] | None = None

    @model_validator(mode="after")
    def _need_target(self) -> "AckRequest":
        if not self.id and not self.ids:
            raise ValueError("id 또는 ids 가 필요합니다")
        return self

    def targets(self) -> list[str]:
        result: list[str] = []
        if self.id:
            result.append(self.id)
        for item_id in self.ids or []:
            if item_id and item_id not in result:
                result.append(item_id)
        return result


# ---------------------------------------------------------------------------
# 앱 생성
# ---------------------------------------------------------------------------


def create_app(
    settings: Settings | None = None,
    verify_token: Callable[[str, str | None], dict[str, Any]] | None = None,
) -> FastAPI:
    settings = (settings or Settings.from_env()).with_secrets()
    store = Store(settings.state_file, max_items=settings.max_items)
    limiter = RateLimiter(settings.rate_limit_per_min)
    ttl_seconds = settings.session_ttl_hours * 3600

    application = FastAPI(
        title="AI 비서실 릴레이",
        version="1.1.0",
        description="뮤즈 · 에리카 · 나주상회 · 똑똑이와 사람 사이의 지시와 답변을 잇는 중계 서버",
    )

    # --- 인증 -------------------------------------------------------------
    def authenticate(request: Request) -> str:
        api_key = request.headers.get("x-api-key") or ""
        if api_key and settings.relay_shared_key and hmac.compare_digest(
            api_key, settings.relay_shared_key
        ):
            return "api-key"
        header = request.headers.get("authorization") or ""
        if header.lower().startswith("bearer "):
            token = header[7:].strip()
            payload = verify_session_token(settings.session_secret, token)
            if payload:
                return str(payload.get("email") or "session")
        raise HTTPException(
            status_code=401,
            detail="인증이 필요합니다 (세션 토큰 또는 X-API-Key)",
            headers={"WWW-Authenticate": "Bearer"},
        )

    def client_key(request: Request) -> str:
        api_key = request.headers.get("x-api-key")
        if api_key:
            return f"key:{api_key}"
        header = request.headers.get("authorization") or ""
        if header.lower().startswith("bearer "):
            return f"bearer:{header[7:].strip()[:40]}"
        return f"ip:{request.client.host if request.client else 'unknown'}"

    # --- 요청 제한 미들웨어 (CORS보다 안쪽) --------------------------------
    exempt_paths = {"/health", "/", "/docs", "/openapi.json", "/redoc"}

    async def rate_limit_middleware(request: Request, call_next):
        if request.method == "OPTIONS" or request.url.path in exempt_paths:
            return await call_next(request)
        allowed, retry_after = limiter.check(client_key(request))
        if not allowed:
            return JSONResponse(
                status_code=429,
                content={"detail": "요청이 너무 많습니다. 잠시 후 다시 시도해 주세요."},
                headers={"Retry-After": str(retry_after)},
            )
        return await call_next(request)

    application.middleware("http")(rate_limit_middleware)

    # CORS는 가장 바깥에서 동작해야 429/401 응답에도 헤더가 붙는다.
    origins = settings.allowed_origins
    application.add_middleware(
        CORSMiddleware,
        allow_origins=["*"] if "*" in origins else origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-API-Key"],
        expose_headers=["Retry-After"],
        max_age=600,
    )

    # --- 헬스 체크 --------------------------------------------------------
    @application.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "time": now_iso()}

    @application.get("/")
    def root() -> dict[str, Any]:
        return {
            "ok": True,
            "service": "ai-office-relay",
            "endpoints": [
                "/health",
                "/api/auth/google",
                "/api/muse-chat/send",
                "/api/muse-chat/signal",
                "/api/muse-chat/pending",
                "/api/muse-chat/reply",
                "/api/muse-chat/replies",
                "/api/muse-chat/ack",
                "/api/agent-chat/feed",
            ],
        }

    # --- 로그인 -----------------------------------------------------------
    @application.post("/api/auth/google")
    def auth_google(payload: GoogleAuthRequest) -> dict[str, Any]:
        try:
            if verify_token is not None:
                info = verify_token(payload.credential, settings.google_client_id or None)
            else:
                info = verify_google_token(payload.credential, settings.google_client_id or None)
        except TokenVerificationError:
            raise HTTPException(status_code=401, detail="구글 토큰이 유효하지 않습니다")
        except TokenServiceUnavailable:
            raise HTTPException(status_code=503, detail="구글 토큰 검증 서버에 연결하지 못했습니다")

        email = str(info.get("email") or "").strip().lower()
        if not email:
            raise HTTPException(status_code=401, detail="구글 토큰에 이메일이 없습니다")
        verified = info.get("email_verified", info.get("verified_email", True))
        if str(verified).lower() in ("false", "0"):
            raise HTTPException(status_code=403, detail="이메일 인증이 끝나지 않은 계정입니다")
        if email not in settings.allowed_emails:
            raise HTTPException(status_code=403, detail="허용된 이메일이 아닙니다")
        if not settings.session_secret:
            raise HTTPException(status_code=500, detail="SESSION_SECRET 또는 RELAY_SHARED_KEY가 없습니다")

        token = issue_session_token(settings.session_secret, email, ttl_seconds)
        return {"ok": True, "token": token, "email": email, "expires_in": ttl_seconds}

    # --- 지시 보내기 ------------------------------------------------------
    @application.post("/api/muse-chat/send")
    def muse_chat_send(payload: SendRequest, request: Request) -> dict[str, Any]:
        authenticate(request)
        source = payload.source
        if payload.meeting_turns >= 2:
            turns = payload.meeting_turns
            meeting_id = uuid.uuid4().hex
            topic = payload.message
            item = new_item(
                f"[자동 회의 1/{turns}] 주제: {topic}",
                "agent-room",  # 회의 1턴은 항상 뮤즈가 연다
                meeting_id=meeting_id,
                topic=topic,
                turn_index=1,
                max_turns=turns,
                turns_left=turns - 1,
            )
            item = store.add(item)
            return {"ok": True, "mode": "meeting", "meeting_id": meeting_id, "item": item}

        item = store.add(new_item(payload.message, source))
        return {"ok": True, "mode": "single", "item": item}

    # --- 신호 (뮤즈 60초 폴링) -------------------------------------------
    @application.get("/api/muse-chat/signal")
    def muse_chat_signal(request: Request) -> dict[str, Any]:
        authenticate(request)
        pending = [item for item in store.snapshot() if item.get("status") == "pending"]
        return {
            "has_pending": bool(pending),
            "pending_count": len(pending),
            "sources": sorted({str(item.get("source")) for item in pending}),
        }

    # --- 대기 목록 --------------------------------------------------------
    @application.get("/api/muse-chat/pending")
    def muse_chat_pending(
        request: Request, source: str | None = Query(default=None)
    ) -> dict[str, Any]:
        authenticate(request)
        wanted = {part.strip() for part in source.split(",")} if source else set()
        wanted.discard("")
        items = [
            item
            for item in store.snapshot()
            if item.get("status") == "pending" and (not wanted or item.get("source") in wanted)
        ]
        items.sort(key=lambda i: i.get("created_at") or "")
        return {"ok": True, "count": len(items), "items": items}

    # --- 답변 (턴 이어가기) ----------------------------------------------
    def _reply(item_id: str, reply_text: str) -> dict[str, Any]:
        with store.lock:
            item = store.get_locked(item_id)
            if item is None:
                raise HTTPException(status_code=404, detail="해당 id의 지시가 없습니다")

            # ② 이미 완료된 항목에 다시 답해도 다음 턴을 만들지 않는다.
            if item.get("status") == "done":
                return {
                    "ok": True,
                    "already_done": True,
                    "next": None,
                    "item": dict(item),
                }

            item["status"] = "done"
            item["reply"] = reply_text
            item["replied_at"] = now_iso()
            item["acked"] = False

            nxt: dict[str, Any] | None = None
            reason = "none"
            meeting_id = item.get("meeting_id")
            if not meeting_id:
                reason = "single-question"
            elif int(item.get("turns_left") or 0) <= 0:
                reason = "meeting-finished"  # 마지막 턴
            else:
                # ③ 같은 회의에 대기 중인 턴이 있으면 새로 만들지 않는다.
                if any(
                    other.get("status") == "pending" and other.get("meeting_id") == meeting_id
                    for other in store.items
                ):
                    reason = "pending-exists"
                else:
                    next_turn = int(item.get("turn_index") or 1) + 1
                    max_turns = int(item.get("max_turns") or 1)
                    if next_turn > max_turns or next_turn > MAX_TURNS:
                        reason = "turn-cap"  # ① 턴 상한
                    else:
                        next_source = next_meeting_source(item.get("source"))
                        body = (
                            f"[자동 회의 {next_turn}/{max_turns}] 주제: {item.get('topic')}\n\n"
                            f"[상대 직전 답변]\n{reply_text}"
                        )
                        nxt = new_item(
                            body,
                            next_source,
                            meeting_id=meeting_id,
                            topic=item.get("topic"),
                            turn_index=next_turn,
                            max_turns=max_turns,
                            turns_left=max_turns - next_turn,
                        )
                        store.items.append(nxt)
                        reason = "next-turn"

            store._trim_locked()
            store._save_locked()
            return {
                "ok": True,
                "already_done": False,
                "reason": reason,
                "item": dict(item),
                "next": dict(nxt) if nxt else None,
            }

    @application.post("/api/muse-chat/reply")
    def muse_chat_reply(payload: ReplyRequest, request: Request) -> dict[str, Any]:
        authenticate(request)
        return _reply(payload.id, payload.reply)

    # --- 완료 목록 --------------------------------------------------------
    @application.get("/api/muse-chat/replies")
    def muse_chat_replies(request: Request) -> dict[str, Any]:
        authenticate(request)
        items = [item for item in store.snapshot() if item.get("status") == "done"]
        items.sort(key=lambda i: i.get("created_at") or "")
        return {"ok": True, "count": len(items), "items": items}

    # --- 확인(ack) --------------------------------------------------------
    @application.post("/api/muse-chat/ack")
    def muse_chat_ack(payload: AckRequest, request: Request) -> dict[str, Any]:
        authenticate(request)
        targets = payload.targets()
        updated: list[str] = []
        missing: list[str] = []
        with store.lock:
            for item_id in targets:
                item = store.get_locked(item_id)
                if item is None:
                    missing.append(item_id)
                    continue
                item["acked"] = True
                updated.append(item_id)
            if updated:
                store._save_locked()
        return {"ok": True, "acked": updated, "missing": missing, "count": len(updated)}

    # --- 에이전트 채팅방 피드 (읽기 전용) --------------------------------
    @application.get("/api/agent-chat/feed")
    def agent_chat_feed(request: Request) -> dict[str, Any]:
        authenticate(request)
        items = store.snapshot()
        items.sort(key=lambda i: i.get("created_at") or "")
        pending_count = sum(1 for item in items if item.get("status") == "pending")
        return {
            "ok": True,
            "count": len(items),
            "pending_count": pending_count,
            "updated_at": now_iso(),
            "items": items,
        }

    application.state.settings = settings
    application.state.store = store
    application.state.limiter = limiter
    return application


app = create_app()
