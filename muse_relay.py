#!/usr/bin/env python3
"""뮤즈·에리카·나주상회·똑똑이용 릴레이 도우미.

릴레이 서버(ai-office-relay)와 이야기할 때 쓰는 작은 CLI입니다.
표준 라이브러리만 쓰고, 주소와 키는 오직 환경변수에서만 읽습니다.

  RELAY_URL         예) https://ai-office-relay.onrender.com
  RELAY_SHARED_KEY  서버의 RELAY_SHARED_KEY 와 같은 값

사용 예
  python muse_relay.py signal
  python muse_relay.py pending --source web
  python muse_relay.py pending --source najusanghoe      # 나주상회 차례
  python muse_relay.py pending --source ddokddoki        # 똑똑이 차례
  python muse_relay.py reply --id 3f2a... --text "1턴: 기획 아이디어 ..."
  python muse_relay.py reply --id 3f2a... --text -      # 본문을 표준입력에서
  python muse_relay.py feed --limit 20
  python muse_relay.py pending --source pickle --json

종료 코드: 0 성공 · 1 요청 실패 · 2 설정 누락
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

LABELS = {
    "web": "비서실(사람)",
    "agent-room": "뮤즈",
    "pickle": "에리카",
    "najusanghoe": "나주상회",
    "ddokddoki": "똑똑이",
}
SOURCE_CHOICES = ["web", "agent-room", "pickle", "najusanghoe", "ddokddoki"]
MAX_RETRIES = 3
TIMEOUT = 20


class RelayError(Exception):
    pass


def relay_config() -> tuple[str, str]:
    url = (os.environ.get("RELAY_URL") or "").strip().rstrip("/")
    key = (os.environ.get("RELAY_SHARED_KEY") or "").strip()
    missing = [name for name, value in (("RELAY_URL", url), ("RELAY_SHARED_KEY", key)) if not value]
    if missing:
        raise SystemExit(
            "환경변수가 없습니다: "
            + ", ".join(missing)
            + "\n예) export RELAY_URL=https://ai-office-relay.onrender.com && "
            "export RELAY_SHARED_KEY=..."
        )
    return url, key


def call(
    method: str,
    path: str,
    *,
    payload: dict[str, Any] | None = None,
    query: dict[str, str] | None = None,
) -> dict[str, Any]:
    base, key = relay_config()
    url = f"{base}{path}"
    if query:
        url = f"{url}?{urllib.parse.urlencode({k: v for k, v in query.items() if v})}"

    data = None
    headers = {"X-API-Key": key, "Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                body = response.read().decode("utf-8") or "{}"
                return json.loads(body)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            detail = body
            try:
                detail = json.loads(body).get("detail", body)
            except json.JSONDecodeError:
                pass
            if exc.code == 429:
                retry_after = int(exc.headers.get("Retry-After") or 60)
                if attempt < MAX_RETRIES:
                    print(
                        f"요청이 몰려 잠시 대기합니다 ({retry_after}초 후 재시도 {attempt}/{MAX_RETRIES - 1})",
                        file=sys.stderr,
                    )
                    time.sleep(max(1, retry_after))
                    last_error = exc
                    continue
                raise RelayError(f"요청 제한에 걸렸습니다. {retry_after}초 후 다시 시도해 주세요.") from exc
            if exc.code == 401:
                raise RelayError("인증 실패: RELAY_SHARED_KEY 값을 확인해 주세요.") from exc
            raise RelayError(f"HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                time.sleep(2 * attempt)
                continue
            raise RelayError(f"서버에 연결하지 못했습니다: {exc.reason}") from exc
        except TimeoutError as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                time.sleep(2 * attempt)
                continue
            raise RelayError("서버 응답이 너무 늦습니다. 잠시 후 다시 시도해 주세요.") from exc
    raise RelayError(f"요청에 실패했습니다: {last_error}")


def fmt_time(value: str | None) -> str:
    if not value:
        return "-"
    try:
        return value.replace("T", " ")[:19] + " UTC"
    except Exception:  # noqa: BLE001
        return value


def short(text: str | None, width: int = 160) -> str:
    text = (text or "").replace("\r", "")
    line = " ".join(text.split())
    return line if len(line) <= width else line[: width - 1] + "…"


def meeting_tag(item: dict[str, Any]) -> str:
    if not item.get("meeting_id"):
        return ""
    return f"회의 {item.get('turn_index')}/{item.get('max_turns')} · 남은 {item.get('turns_left')}"


def cmd_signal(args: argparse.Namespace) -> int:
    data = call("GET", "/api/muse-chat/signal")
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    if not data.get("has_pending"):
        print("대기 중인 지시가 없습니다.")
        return 0
    sources = ", ".join(LABELS.get(s, s) for s in data.get("sources", []))
    print(f"대기 {data.get('pending_count', 0)}건 · 출처: {sources}")
    return 0


def cmd_pending(args: argparse.Namespace) -> int:
    data = call("GET", "/api/muse-chat/pending", query={"source": args.source or ""})
    items = data.get("items", [])
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    if not items:
        scope = LABELS.get(args.source, args.source) if args.source else "전체"
        print(f"대기 중인 지시가 없습니다. ({scope})")
        return 0
    for item in items:
        tag = meeting_tag(item)
        head = f"[{item.get('id')}] {LABELS.get(item.get('source'), item.get('source'))}"
        if tag:
            head += f" · {tag}"
        print(head)
        print(f"  {short(item.get('message'))}")
        print(f"  접수 {fmt_time(item.get('created_at'))}")
    print(f"\n총 {len(items)}건")
    return 0


def cmd_reply(args: argparse.Namespace) -> int:
    text = args.text
    if text == "-":
        text = sys.stdin.read()
    if not text or not text.strip():
        print("답변 본문이 비어 있습니다. --text 로 내용을 넘겨 주세요.", file=sys.stderr)
        return 2
    data = call("POST", "/api/muse-chat/reply", payload={"id": args.id, "reply": text})
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    if data.get("already_done"):
        print(f"[{args.id}] 이미 처리된 지시입니다. 다음 턴은 만들지 않았습니다.")
        return 0
    item = data.get("item") or {}
    print(f"[{args.id}] 답변 저장 완료 · 회의 {item.get('turn_index')}/{item.get('max_turns')}")
    nxt = data.get("next")
    if nxt:
        print(
            f"  다음 턴 생성: [{nxt.get('id')}] {LABELS.get(nxt.get('source'), nxt.get('source'))}"
            f" · {meeting_tag(nxt)}"
        )
    else:
        print(f"  다음 턴 없음 ({data.get('reason')})")
    return 0


def cmd_feed(args: argparse.Namespace) -> int:
    data = call("GET", "/api/agent-chat/feed")
    items = data.get("items", [])
    if args.limit and args.limit > 0:
        items = items[-args.limit :]
    if args.json:
        print(json.dumps({"items": items, "pending_count": data.get("pending_count", 0)}, ensure_ascii=False, indent=2))
        return 0
    if not items:
        print("아직 오간 이야기가 없습니다.")
        return 0
    for item in items:
        mark = "대기" if item.get("status") == "pending" else "완료"
        tag = meeting_tag(item)
        head = f"{fmt_time(item.get('created_at'))} · {LABELS.get(item.get('source'), item.get('source'))} · {mark}"
        if tag:
            head += f" · {tag}"
        print(head)
        print(f"  {short(item.get('message'), 200)}")
        if item.get("reply"):
            print(f"  ↳ {short(item.get('reply'), 200)}")
    print(f"\n총 {len(items)}건 (대기 {data.get('pending_count', 0)}건)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AI 비서실 릴레이 도우미 (뮤즈·에리카·나주상회·똑똑이용)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_signal = sub.add_parser("signal", help="대기 중인 지시가 있는지 확인")
    p_signal.add_argument("--json", action="store_true", help="JSON으로 출력")
    p_signal.set_defaults(func=cmd_signal)

    p_pending = sub.add_parser("pending", help="대기 중인 지시 목록")
    p_pending.add_argument(
        "--source",
        choices=SOURCE_CHOICES,
        help="출처로 거르기 (web · agent-room · pickle · najusanghoe · ddokddoki)",
    )
    p_pending.add_argument("--json", action="store_true", help="JSON으로 출력")
    p_pending.set_defaults(func=cmd_pending)

    p_reply = sub.add_parser("reply", help="지시에 답하고 다음 턴 받기")
    p_reply.add_argument("--id", required=True, help="지시 id")
    p_reply.add_argument("--text", required=True, help="답변 본문 ('-' 이면 표준입력)")
    p_reply.add_argument("--json", action="store_true", help="JSON으로 출력")
    p_reply.set_defaults(func=cmd_reply)

    p_feed = sub.add_parser("feed", help="대화 전체 보기")
    p_feed.add_argument("--limit", type=int, default=0, help="최근 N건만")
    p_feed.add_argument("--json", action="store_true", help="JSON으로 출력")
    p_feed.set_defaults(func=cmd_feed)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except RelayError as exc:
        print(f"실패: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n중단했습니다.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
