"""muse_relay.py (뮤즈·에리카·나주상회·똑똑이용 CLI) 테스트 — 429 재시도와 설정 확인."""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

import muse_relay


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("RELAY_URL", "https://relay.example.com/")
    monkeypatch.setenv("RELAY_SHARED_KEY", "k" * 32)
    return monkeypatch


def test_missing_env_exits(monkeypatch):
    monkeypatch.delenv("RELAY_URL", raising=False)
    monkeypatch.delenv("RELAY_SHARED_KEY", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        muse_relay.relay_config()
    assert "RELAY_URL" in str(excinfo.value)


def test_call_retries_after_429_and_honours_retry_after(env):
    calls = {"count": 0}
    sleeps: list[float] = []

    def fake_urlopen(request, timeout=None):
        calls["count"] += 1
        assert request.full_url == "https://relay.example.com/api/muse-chat/signal"
        assert request.headers["X-api-key"] == "k" * 32
        if calls["count"] == 1:
            raise urllib.error.HTTPError(
                request.full_url,
                429,
                "Too Many Requests",
                {"Retry-After": "3"},
                io.BytesIO(b'{"detail":"slow down"}'),
            )
        return FakeResponse(json.dumps({"has_pending": False, "pending_count": 0, "sources": []}).encode())

    env.setattr(muse_relay.urllib.request, "urlopen", fake_urlopen)
    env.setattr(muse_relay.time, "sleep", lambda seconds: sleeps.append(seconds))

    data = muse_relay.call("GET", "/api/muse-chat/signal")
    assert data["has_pending"] is False
    assert calls["count"] == 2
    assert sleeps == [3]


def test_call_reports_auth_failure(env):
    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(
            request.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"detail":"nope"}')
        )

    env.setattr(muse_relay.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(muse_relay.RelayError) as excinfo:
        muse_relay.call("GET", "/api/muse-chat/signal")
    assert "RELAY_SHARED_KEY" in str(excinfo.value)


def test_pending_command_prints_item(env, capsys):
    def fake_urlopen(request, timeout=None):
        payload = {
            "ok": True,
            "count": 1,
            "items": [
                {
                    "id": "abc123",
                    "message": "[자동 회의 2/4] 주제: 선물세트",
                    "source": "pickle",
                    "status": "pending",
                    "created_at": "2026-12-12T08:00:00.000+00:00",
                    "meeting_id": "m1",
                    "turn_index": 2,
                    "max_turns": 4,
                    "turns_left": 2,
                }
            ],
        }
        return FakeResponse(json.dumps(payload).encode())

    env.setattr(muse_relay.urllib.request, "urlopen", fake_urlopen)
    assert muse_relay.main(["pending", "--source", "pickle"]) == 0
    out = capsys.readouterr().out
    assert "에리카" in out
    assert "회의 2/4" in out
    assert "총 1건" in out


def test_pending_accepts_najusanghoe_and_ddokddoki(env, capsys):
    seen: list[str] = []

    def fake_urlopen(request, timeout=None):
        seen.append(request.full_url)
        return FakeResponse(json.dumps({"ok": True, "count": 0, "items": []}).encode())

    env.setattr(muse_relay.urllib.request, "urlopen", fake_urlopen)
    assert muse_relay.main(["pending", "--source", "najusanghoe"]) == 0
    assert "나주상회" in capsys.readouterr().out
    assert muse_relay.main(["pending", "--source", "ddokddoki"]) == 0
    assert "똑똑이" in capsys.readouterr().out
    assert "source=najusanghoe" in seen[0]
    assert "source=ddokddoki" in seen[1]


def test_unknown_source_choice_is_rejected(env):
    with pytest.raises(SystemExit):
        muse_relay.build_parser().parse_args(["pending", "--source", "nobody"])


def test_reply_command_reports_next_turn(env, capsys):
    def fake_urlopen(request, timeout=None):
        payload = {
            "ok": True,
            "already_done": False,
            "reason": "next-turn",
            "item": {"id": "abc", "turn_index": 1, "max_turns": 4},
            "next": {
                "id": "def",
                "source": "pickle",
                "meeting_id": "m1",
                "turn_index": 2,
                "max_turns": 4,
                "turns_left": 2,
            },
        }
        return FakeResponse(json.dumps(payload).encode())

    env.setattr(muse_relay.urllib.request, "urlopen", fake_urlopen)
    assert muse_relay.main(["reply", "--id", "abc", "--text", "1턴 답변"]) == 0
    out = capsys.readouterr().out
    assert "다음 턴 생성" in out
    assert "에리카" in out


def test_reply_reports_najusanghoe_next_turn(env, capsys):
    def fake_urlopen(request, timeout=None):
        payload = {
            "ok": True,
            "already_done": False,
            "reason": "next-turn",
            "item": {"id": "abc", "turn_index": 2, "max_turns": 4},
            "next": {
                "id": "ghi",
                "source": "najusanghoe",
                "meeting_id": "m1",
                "turn_index": 3,
                "max_turns": 4,
                "turns_left": 1,
            },
        }
        return FakeResponse(json.dumps(payload).encode())

    env.setattr(muse_relay.urllib.request, "urlopen", fake_urlopen)
    assert muse_relay.main(["reply", "--id", "abc", "--text", "2턴 답변"]) == 0
    out = capsys.readouterr().out
    assert "나주상회" in out
    assert "회의 3/4" in out
