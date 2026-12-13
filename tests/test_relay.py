"""AI 비서실 릴레이 서버 테스트.

매뉴얼의 점검 항목을 그대로 pytest 로 옮겼습니다.
  - 로그인: 유효 토큰 성공 / 비허용 이메일 403 / 무효 토큰 401
  - 키 인증: X-API-Key 성공 · 누락 401 · 오류 401
  - 자동 회의 4턴: agent-room → pickle → najusanghoe → ddokddoki (4자 순환)
  - 자동 회의 8턴: 같은 순환을 두 바퀴
  - 중복 /reply 시 다음 턴 재생성 금지
  - meeting_turns 범위 밖(0, 11) 422
  - 분당 요청 제한 429 + Retry-After
  - pending?source=najusanghoe · ddokddoki 필터
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

import app as relay
from app import Settings, Store, create_app, issue_session_token

KEY = "test-shared-key-0123456789abcdefghij"
SECRET = "test-session-secret-0123456789abcdef"
EMAIL = "boss@example.com"
OTHER_TOKEN_SECRET = "some-other-secret"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


def make_settings(tmp_path, **overrides) -> Settings:
    base = dict(
        relay_shared_key=KEY,
        session_secret=SECRET,
        google_client_id="client-123.apps.googleusercontent.com",
        allowed_emails={EMAIL},
        allowed_origins=["https://example.github.io"],
        state_file=str(tmp_path / "state.json"),
        rate_limit_per_min=300,
        session_ttl_hours=24,
    )
    base.update(overrides)
    return Settings(**base)


def fake_verifier(credential: str, client_id: str | None = None):
    if credential == "valid-credential":
        return {"email": EMAIL, "email_verified": "true", "aud": client_id}
    if credential == "stranger-credential":
        return {"email": "stranger@example.com", "email_verified": "true"}
    if credential == "unverified-credential":
        return {"email": EMAIL, "email_verified": "false"}
    raise relay.TokenVerificationError("invalid credential")


@pytest.fixture
def settings(tmp_path):
    return make_settings(tmp_path)


@pytest.fixture
def client(settings):
    return TestClient(create_app(settings, verify_token=fake_verifier))


@pytest.fixture
def api(settings):
    return {"X-API-Key": KEY}


def login(client: TestClient) -> str:
    response = client.post("/api/auth/google", json={"credential": "valid-credential"})
    assert response.status_code == 200, response.text
    return response.json()["token"]


def send(client: TestClient, headers, message="지시 본문", **extra):
    payload = {"message": message, **extra}
    return client.post("/api/muse-chat/send", json=payload, headers=headers)


def reply(client: TestClient, headers, item_id: str, text: str):
    return client.post("/api/muse-chat/reply", json={"id": item_id, "reply": text}, headers=headers)


# ---------------------------------------------------------------------------
# 기본 · 헬스 체크
# ---------------------------------------------------------------------------


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_root_lists_endpoints(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "/api/muse-chat/send" in response.json()["endpoints"]


# ---------------------------------------------------------------------------
# 로그인
# ---------------------------------------------------------------------------


def test_login_with_valid_token_issues_working_session(client):
    token = login(client)
    assert isinstance(token, str) and "." in token
    response = client.get("/api/muse-chat/signal", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert response.json()["pending_count"] == 0


def test_login_rejects_unlisted_email(client):
    response = client.post("/api/auth/google", json={"credential": "stranger-credential"})
    assert response.status_code == 403
    assert "허용" in response.json()["detail"]


def test_login_rejects_invalid_token(client):
    response = client.post("/api/auth/google", json={"credential": "garbage"})
    assert response.status_code == 401


def test_login_rejects_unverified_email(client):
    response = client.post("/api/auth/google", json={"credential": "unverified-credential"})
    assert response.status_code == 403


def test_login_requires_credential(client):
    assert client.post("/api/auth/google", json={}).status_code == 422


def test_login_fails_closed_when_allowlist_empty(tmp_path):
    settings = make_settings(tmp_path, allowed_emails=set())
    client = TestClient(create_app(settings, verify_token=fake_verifier))
    assert client.post("/api/auth/google", json={"credential": "valid-credential"}).status_code == 403


def test_expired_session_token_is_rejected(client, settings):
    expired = issue_session_token(settings.session_secret, EMAIL, ttl_seconds=-60)
    response = client.get("/api/muse-chat/signal", headers={"Authorization": f"Bearer {expired}"})
    assert response.status_code == 401


def test_session_token_signed_with_other_secret_is_rejected(client):
    forged = issue_session_token(OTHER_TOKEN_SECRET, EMAIL, ttl_seconds=3600)
    response = client.get("/api/muse-chat/signal", headers={"Authorization": f"Bearer {forged}"})
    assert response.status_code == 401


def test_session_secret_falls_back_to_shared_key(tmp_path):
    settings = Settings(
        relay_shared_key=KEY,
        session_secret="",
        allowed_emails={EMAIL},
        state_file=str(tmp_path / "state.json"),
    ).with_secrets()
    assert settings.session_secret  # 파생됨
    assert KEY not in settings.session_secret  # 원문 노출 없음
    client = TestClient(create_app(settings, verify_token=fake_verifier))
    assert login(client)


# ---------------------------------------------------------------------------
# X-API-Key 인증
# ---------------------------------------------------------------------------


def test_api_key_auth_success(client, api):
    response = send(client, api, "뮤즈에게 보내는 지시")
    assert response.status_code == 200
    item = response.json()["item"]
    assert item["message"] == "뮤즈에게 보내는 지시"
    assert item["source"] == "web"
    assert item["status"] == "pending"
    assert item["acked"] is False
    assert item["meeting_id"] is None
    assert item["turn_index"] == 1
    assert item["max_turns"] == 1
    assert item["turns_left"] == 0
    assert item["created_at"]
    assert item["replied_at"] is None


def test_missing_auth_is_rejected(client):
    assert send(client, {}, "인증 없이").status_code == 401


def test_wrong_api_key_is_rejected(client):
    assert send(client, {"X-API-Key": "not-the-key"}, "틀린 키").status_code == 401


def test_wrong_bearer_token_is_rejected(client):
    response = client.get(
        "/api/muse-chat/pending", headers={"Authorization": "Bearer not.a.token"}
    )
    assert response.status_code == 401


@pytest.mark.parametrize("path", ["/api/muse-chat/signal", "/api/muse-chat/pending", "/api/muse-chat/replies", "/api/agent-chat/feed"])
def test_read_endpoints_require_auth(client, path):
    assert client.get(path).status_code == 401


def test_fails_closed_without_shared_key(tmp_path):
    settings = make_settings(tmp_path, relay_shared_key="", session_secret=SECRET)
    client = TestClient(create_app(settings, verify_token=fake_verifier))
    assert send(client, {"X-API-Key": ""}, "빈 키").status_code == 401
    assert send(client, {"X-API-Key": "anything"}, "아무 키").status_code == 401


# ---------------------------------------------------------------------------
# 자동 회의 4턴
# ---------------------------------------------------------------------------


def test_meeting_four_turns_full_flow(client, api):
    topic = "주말 홍어 프로모션 기획"
    response = send(client, api, topic, meeting_turns=4)
    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "meeting"
    meeting_id = body["meeting_id"]
    first = body["item"]

    assert first["meeting_id"] == meeting_id
    assert first["topic"] == topic
    assert first["source"] == "agent-room"  # 1턴은 항상 뮤즈
    assert first["turn_index"] == 1
    assert first["max_turns"] == 4
    assert first["turns_left"] == 3
    assert first["message"] == f"[자동 회의 1/4] 주제: {topic}"
    assert first["status"] == "pending"

    sources = [first["source"]]
    answers = [
        "뮤즈: 기획 아이디어",
        "에리카: 실행 기능성 검토",
        "나주상회: 매장 재고·발송 확인",
        "똑똑이: 정리 메모",
    ]
    ring = ["agent-room", "pickle", "najusanghoe", "ddokddoki"]

    current = first
    for index in range(1, 4):
        result = reply(client, api, current["id"], answers[index - 1]).json()
        assert result["already_done"] is False
        nxt = result["next"]
        assert nxt is not None, f"{index}턴 답변 뒤 다음 턴이 없습니다"
        assert nxt["source"] == ring[index], f"{index + 1}턴 담당이 {nxt['source']} 입니다"
        assert nxt["meeting_id"] == meeting_id
        assert nxt["topic"] == topic
        assert nxt["turn_index"] == index + 1
        assert nxt["max_turns"] == 4
        assert nxt["turns_left"] == 4 - (index + 1)
        assert nxt["message"] == (
            f"[자동 회의 {index + 1}/4] 주제: {topic}\n\n[상대 직전 답변]\n{answers[index - 1]}"
        )
        sources.append(nxt["source"])
        current = nxt

    # 마지막(4번째) 턴 답변 → 더 이상 다음 턴 없음
    final = reply(client, api, current["id"], answers[3]).json()
    assert final["already_done"] is False
    assert final["next"] is None
    assert final["reason"] == "meeting-finished"
    assert final["item"]["status"] == "done"
    assert final["item"]["reply"] == answers[3]
    assert final["item"]["replied_at"]

    assert sources == ["agent-room", "pickle", "najusanghoe", "ddokddoki"]

    feed = client.get("/api/agent-chat/feed", headers=api).json()
    meeting_items = [item for item in feed["items"] if item["meeting_id"] == meeting_id]
    assert [item["turn_index"] for item in meeting_items] == [1, 2, 3, 4]
    assert [item["source"] for item in meeting_items] == sources
    assert meeting_items[-1]["turns_left"] == 0
    assert feed["pending_count"] == 0


def test_meeting_eight_turns_runs_two_full_cycles(client, api):
    """8턴이면 네 사람 순환을 두 바퀴 돈다."""
    topic = "뷰티 고객 20대에게 홍어 알리기"
    first = send(client, api, topic, meeting_turns=8).json()["item"]
    assert first["source"] == "agent-room"
    assert first["turns_left"] == 7

    ring = ["agent-room", "pickle", "najusanghoe", "ddokddoki"]
    sources = [first["source"]]
    current = first
    for turn in range(2, 9):
        result = reply(client, api, current["id"], f"{turn - 1}턴 답변").json()
        nxt = result["next"]
        assert nxt is not None, f"{turn - 1}턴 답변 뒤 다음 턴이 없습니다"
        assert nxt["turn_index"] == turn
        assert nxt["max_turns"] == 8
        assert nxt["turns_left"] == 8 - turn
        sources.append(nxt["source"])
        current = nxt

    final = reply(client, api, current["id"], "8턴 답변").json()
    assert final["next"] is None
    assert final["reason"] == "meeting-finished"
    assert sources == ring + ring


def test_next_meeting_source_helpers_wraps_ring():
    assert relay.next_meeting_source("agent-room") == "pickle"
    assert relay.next_meeting_source("pickle") == "najusanghoe"
    assert relay.next_meeting_source("najusanghoe") == "ddokddoki"
    assert relay.next_meeting_source("ddokddoki") == "agent-room"
    assert relay.next_meeting_source("web") == "agent-room"
    assert relay.next_meeting_source(None) == "agent-room"


def test_duplicate_reply_does_not_create_another_turn(client, api):
    first = send(client, api, "중복 답변 테스트", meeting_turns=4).json()["item"]
    first_reply = reply(client, api, first["id"], "첫 답변").json()
    assert first_reply["next"] is not None
    second_turn_id = first_reply["next"]["id"]

    before = client.get("/api/agent-chat/feed", headers=api).json()
    assert before["count"] == 2

    again = reply(client, api, first["id"], "같은 id로 다시 보낸 답변").json()
    assert again["already_done"] is True
    assert again["next"] is None

    after = client.get("/api/agent-chat/feed", headers=api).json()
    assert after["count"] == 2, "중복 /reply 로 턴이 더 생겼습니다"
    kept = [item for item in after["items"] if item["id"] == first["id"]][0]
    assert kept["reply"] == "첫 답변", "이미 저장한 답변이 덮어써졌습니다"
    pending = client.get("/api/muse-chat/pending", headers=api).json()["items"]
    assert [item["id"] for item in pending] == [second_turn_id]


def test_pending_turn_guard_blocks_extra_creation(client, api):
    """같은 회의에 pending 턴이 이미 있으면 새 턴을 만들지 않는다 (3중 방지 ③)."""
    application = client.app
    store = application.state.store
    meeting = "white-box-meeting"
    with store.lock:
        store.items.append(
            relay.new_item(
                "[자동 회의 1/4] 주제: 가드 테스트",
                "agent-room",
                meeting_id=meeting,
                topic="가드 테스트",
                turn_index=1,
                max_turns=4,
                turns_left=3,
            )
        )
        store.items.append(
            relay.new_item(
                "[자동 회의 2/4] 주제: 가드 테스트",
                "pickle",
                meeting_id=meeting,
                topic="가드 테스트",
                turn_index=2,
                max_turns=4,
                turns_left=2,
            )
        )
        store._save_locked()
        ids = [item["id"] for item in store.items if item["meeting_id"] == meeting]

    result = reply(client, api, ids[0], "먼저 온 답변").json()
    assert result["next"] is None
    assert result["reason"] == "pending-exists"
    pending = client.get("/api/muse-chat/pending", headers=api).json()["items"]
    assert [item["id"] for item in pending] == [ids[1]]


@pytest.mark.parametrize("turns", [0, 11, -3])
def test_meeting_turns_out_of_range_is_422(client, api, turns):
    response = send(client, api, "범위 밖", meeting_turns=turns)
    assert response.status_code == 422


@pytest.mark.parametrize("turns", [1, 2, 10])
def test_meeting_turns_boundaries_are_accepted(client, api, turns):
    assert send(client, api, f"{turns}턴", meeting_turns=turns).status_code == 200


def test_meeting_turns_rejects_non_number(client, api):
    response = client.post(
        "/api/muse-chat/send",
        json={"message": "문자", "meeting_turns": "네턴"},
        headers=api,
    )
    assert response.status_code == 422


def test_unknown_source_is_422(client, api):
    response = send(client, api, "이상한 출처", source="nobody")
    assert response.status_code == 422


def test_empty_message_is_422(client, api):
    assert send(client, api, "").status_code == 422


def test_single_question_to_each_participant_has_no_followup(client, api):
    for source in ("pickle", "najusanghoe", "ddokddoki"):
        item = send(client, api, f"{source}에게 한 번만 묻기", source=source).json()["item"]
        assert item["source"] == source
        assert item["meeting_id"] is None
        assert item["turns_left"] == 0
        result = reply(client, api, item["id"], "한 번 답").json()
        assert result["next"] is None
        assert result["reason"] == "single-question"


def test_new_participants_can_be_targeted(client, api):
    for source in ("najusanghoe", "ddokddoki"):
        response = send(client, api, "지시", source=source)
        assert response.status_code == 200, response.text
        assert response.json()["item"]["source"] == source


# ---------------------------------------------------------------------------
# 신호 · 대기 · 완료 · 확인 · 피드
# ---------------------------------------------------------------------------


def test_pending_can_filter_najusanghoe_and_ddokddoki(client, api):
    naju = send(client, api, "나주상회 차례", source="najusanghoe").json()["item"]
    ddok = send(client, api, "똑똑이 차례", source="ddokddoki").json()["item"]
    send(client, api, "뮤즈 차례", source="web")

    for source, expected in (("najusanghoe", naju), ("ddokddoki", ddok)):
        body = client.get(f"/api/muse-chat/pending?source={source}", headers=api).json()
        assert body["count"] == 1, body
        assert body["items"][0]["id"] == expected["id"]
        assert body["items"][0]["source"] == source

    both = client.get(
        "/api/muse-chat/pending?source=najusanghoe,ddokddoki", headers=api
    ).json()
    assert {item["id"] for item in both["items"]} == {naju["id"], ddok["id"]}


def test_meeting_turn_can_be_collected_by_its_own_source(client, api):
    """회의 2턴은 에리카(pickle)가 pending?sources 로 집어 간다."""
    first = send(client, api, "4자 회의 수거 테스트", meeting_turns=4).json()["item"]
    second = reply(client, api, first["id"], "1턴 답").json()["next"]
    body = client.get("/api/muse-chat/pending?source=pickle", headers=api).json()
    assert [item["id"] for item in body["items"]] == [second["id"]]
    assert body["items"][0]["turn_index"] == 2


# ---------------------------------------------------------------------------
# 신호 · 대기 · 완료 · 확인 · 피드
# ---------------------------------------------------------------------------


def test_signal_reports_pending_sources(client, api):
    send(client, api, "웹 지시", source="web")
    send(client, api, "피클 지시", source="pickle")
    body = client.get("/api/muse-chat/signal", headers=api).json()
    assert body == {"has_pending": True, "pending_count": 2, "sources": ["pickle", "web"]}

    for item in client.get("/api/muse-chat/pending", headers=api).json()["items"]:
        reply(client, api, item["id"], "처리 완료")
    assert client.get("/api/muse-chat/signal", headers=api).json() == {
        "has_pending": False,
        "pending_count": 0,
        "sources": [],
    }


def test_pending_can_filter_by_source(client, api):
    send(client, api, "웹 지시", source="web")
    pickle_item = client.post(
        "/api/muse-chat/send", json={"message": "피클 지시", "source": "pickle"}, headers=api
    ).json()["item"]
    body = client.get("/api/muse-chat/pending?source=pickle", headers=api).json()
    assert body["count"] == 1
    assert body["items"][0]["id"] == pickle_item["id"]
    assert body["items"][0]["source"] == "pickle"


def test_replies_and_feed_are_chronological(client, api):
    first = send(client, api, "첫 번째").json()["item"]
    time.sleep(0.01)
    second = send(client, api, "두 번째").json()["item"]
    reply(client, api, first["id"], "첫 답")

    feed = client.get("/api/agent-chat/feed", headers=api).json()
    assert [item["id"] for item in feed["items"]] == [first["id"], second["id"]]
    assert feed["pending_count"] == 1
    assert feed["count"] == 2

    replies = client.get("/api/muse-chat/replies", headers=api).json()
    assert [item["id"] for item in replies["items"]] == [first["id"]]
    assert replies["items"][0]["reply"] == "첫 답"


def test_feed_does_not_change_state(client, api):
    item = send(client, api, "읽기 전용").json()["item"]
    before = client.get("/api/agent-chat/feed", headers=api).json()["items"]
    client.get("/api/agent-chat/feed", headers=api)
    after = client.get("/api/agent-chat/feed", headers=api).json()["items"]
    assert before == after
    assert after[0]["id"] == item["id"]
    assert after[0]["status"] == "pending"


def test_ack_single_and_multiple(client, api):
    one = send(client, api, "하나").json()["item"]
    two = send(client, api, "둘").json()["item"]
    reply(client, api, one["id"], "답1")
    reply(client, api, two["id"], "답2")

    single = client.post("/api/muse-chat/ack", json={"id": one["id"]}, headers=api).json()
    assert single["acked"] == [one["id"]]

    many = client.post(
        "/api/muse-chat/ack", json={"ids": [two["id"], "missing-id"]}, headers=api
    ).json()
    assert many["acked"] == [two["id"]]
    assert many["missing"] == ["missing-id"]

    feed = {item["id"]: item for item in client.get("/api/agent-chat/feed", headers=api).json()["items"]}
    assert feed[one["id"]]["acked"] is True
    assert feed[two["id"]]["acked"] is True


def test_ack_requires_id_or_ids(client, api):
    assert client.post("/api/muse-chat/ack", json={}, headers=api).status_code == 422


def test_reply_to_unknown_id_is_404(client, api):
    assert reply(client, api, "nope", "답").status_code == 404


def test_reply_requires_text(client, api):
    item = send(client, api, "빈 답변").json()["item"]
    response = client.post("/api/muse-chat/reply", json={"id": item["id"], "reply": ""}, headers=api)
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# 요청 제한
# ---------------------------------------------------------------------------


def test_rate_limit_returns_429_with_retry_after(tmp_path):
    settings = make_settings(tmp_path, rate_limit_per_min=2)
    client = TestClient(create_app(settings, verify_token=fake_verifier))
    headers = {"X-API-Key": KEY}

    assert client.get("/api/muse-chat/signal", headers=headers).status_code == 200
    assert client.get("/api/muse-chat/signal", headers=headers).status_code == 200
    blocked = client.get("/api/muse-chat/signal", headers=headers)
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    assert "detail" in blocked.json()


def test_health_is_exempt_from_rate_limit(tmp_path):
    settings = make_settings(tmp_path, rate_limit_per_min=1)
    client = TestClient(create_app(settings, verify_token=fake_verifier))
    for _ in range(5):
        assert client.get("/health").status_code == 200


# ---------------------------------------------------------------------------
# 저장 · 정리 · CORS
# ---------------------------------------------------------------------------


def test_state_survives_new_app_instance(tmp_path, settings):
    client = TestClient(create_app(settings, verify_token=fake_verifier))
    item = send(client, {"X-API-Key": KEY}, "재시작 뒤에도 남아야 함").json()["item"]

    restarted = TestClient(create_app(settings, verify_token=fake_verifier))
    feed = restarted.get("/api/agent-chat/feed", headers={"X-API-Key": KEY}).json()
    assert [entry["id"] for entry in feed["items"]] == [item["id"]]


def test_store_keeps_at_most_max_items_and_protects_pending(tmp_path):
    store = Store(str(tmp_path / "state.json"), max_items=10)
    for index in range(6):
        item = relay.new_item(f"완료 {index}", "web")
        item["status"] = "done"
        item["acked"] = True
        store.add(item)
    pending = []
    for index in range(6):
        pending.append(store.add(relay.new_item(f"대기 {index}", "pickle")))

    assert len(store.items) == 10
    assert sum(1 for item in store.items if item["status"] == "pending") == 6
    kept_ids = {item["id"] for item in store.items}
    assert {item["id"] for item in pending} <= kept_ids
    assert sum(1 for item in store.items if item["status"] == "done") == 4


def test_store_uses_atomic_replace(tmp_path):
    path = tmp_path / "state.json"
    store = Store(str(path))
    store.add(relay.new_item("원자적 저장", "web"))
    assert path.exists()
    # 임시 파일이 남지 않아야 한다
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".relay-")] == []
    import json

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["items"][0]["message"] == "원자적 저장"


def test_cors_allows_configured_origin(client):
    response = client.options(
        "/api/muse-chat/send",
        headers={
            "Origin": "https://example.github.io",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert response.status_code in (200, 204)
    assert response.headers["access-control-allow-origin"] == "https://example.github.io"


def test_cors_headers_present_on_429(settings, tmp_path):
    settings = make_settings(tmp_path, rate_limit_per_min=1)
    client = TestClient(create_app(settings, verify_token=fake_verifier))
    headers = {"X-API-Key": KEY, "Origin": "https://example.github.io"}
    client.get("/api/muse-chat/signal", headers=headers)
    blocked = client.get("/api/muse-chat/signal", headers=headers)
    assert blocked.status_code == 429
    assert blocked.headers.get("access-control-allow-origin") == "https://example.github.io"


def test_no_secret_is_hardcoded_in_sources():
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1]
    for name in ("app.py", "muse_relay.py", "render.yaml"):
        text = (root / name).read_text(encoding="utf-8")
        for marker in ("AIza", "GOCSPX", "-----BEGIN"):
            assert marker not in text, f"{name} 에 비밀값으로 보이는 문자열({marker})이 있습니다"
        assert "os.environ" in text or "envVars" in text
