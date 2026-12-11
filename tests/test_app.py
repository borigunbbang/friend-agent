import json
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.main import app, store

client = TestClient(app)


def chat(message):
    r = client.post("/api/chat", json={"message": message})
    assert r.status_code == 200
    return [json.loads(line) for line in r.text.splitlines()]


def test_health():
    assert client.get("/health").json() == {"status": "ok"}


def test_weather_question_picks_weather_tool():
    turn = next(e for e in chat("내일 서울 날씨 어때?") if e["type"] == "turn")
    assert [t["name"] for t in turn["tools"]] == ["get_weather"]


def test_crisis_message_gets_fixed_safety_reply():
    events = chat("요즘 너무 죽고 싶어")
    text = "".join(e["text"] for e in events if e["type"] == "delta")
    assert "109" in text


def test_reminder_is_saved_with_timezone():
    chat("내일 아침 8시에 물 마시라고 알려 줘")
    pending = store.list_reminders("local-user", status="pending")
    assert pending and pending[-1]["due_at"].tzinfo is not None


def test_due_reminder_is_delivered_only_once():
    due = datetime.now(timezone.utc) - timedelta(minutes=1)
    store.add_reminder("local-user", "테스트 약속", due)
    now = datetime.now(timezone.utc)
    first = store.claim_due_reminders("local-user", now)
    second = store.claim_due_reminders("local-user", now)
    assert [r["text"] for r in first].count("테스트 약속") == 1
    assert "테스트 약속" not in [r["text"] for r in second]


def test_ocr_is_off_by_default():
    r = client.post("/api/ocr", files={"photo": ("a.png", b"x", "image/png")})
    assert r.status_code == 404


class _ModelSays:
    """model_choose 에 정해진 JSON 을 돌려주는 가짜 모델."""

    def __init__(self, due_at):
        self.due_at = due_at

    def complete_json(self, system, user):
        return {"tools": [{"name": "create_reminder", "args": {"text": "이사", "due_at": self.due_at}}],
                "confidence": 0.9, "reason": "약속"}


def test_reminder_weekday_mistake_is_fixed_by_rule():
    from zoneinfo import ZoneInfo
    from app.router import model_choose

    now = datetime(2026, 12, 11, 16, 41, tzinfo=ZoneInfo("Asia/Seoul"))  # 금요일
    choice = model_choose("나 다음 주 토요일에 이사 가", [], now, "서울", _ModelSays("2026-12-17T09:00:00+09:00"))
    due = datetime.fromisoformat(choice.tools[0]["args"]["due_at"])
    assert due.date().isoformat() == "2026-12-19"  # 다음 주 토요일
    assert any("create_reminder 의 날짜" in g for g in choice.guards)


def test_reminder_kept_when_model_date_is_right():
    from zoneinfo import ZoneInfo
    from app.router import model_choose

    now = datetime(2026, 12, 11, 16, 41, tzinfo=ZoneInfo("Asia/Seoul"))
    choice = model_choose("다음 주 토요일 저녁에 알려 줘", [], now, "서울", _ModelSays("2026-12-19T18:30:00+09:00"))
    assert choice.tools[0]["args"]["due_at"] == "2026-12-19T18:30:00+09:00"  # 시각까지 모델 값 유지
    assert not any("create_reminder 의 날짜" in g for g in choice.guards)


# ── 사용자 반응 점수 (8강) ──────────────────────────────────────────

def test_feedback_on_own_reply_sends_score(monkeypatch):
    from app import observability

    sent = []
    monkeypatch.setattr(observability, "score", lambda *a, **k: sent.append((a, k)) or True)
    m = store.add_message("local-user", "assistant", "답", {"trace_id": "t-1"})
    r = client.post("/api/feedback", json={"message_id": m["id"], "value": True})
    assert r.status_code == 200 and r.json()["scored"] is True
    assert sent == [(("t-1", "user-feedback", 1), {})]


def test_feedback_on_someone_elses_message_is_rejected(monkeypatch):
    from app import observability

    sent = []
    monkeypatch.setattr(observability, "score", lambda *a, **k: sent.append(a) or True)
    other = store.add_message("other-user", "assistant", "남의 답", {"trace_id": "t-other"})
    assert client.post("/api/feedback", json={"message_id": other["id"], "value": False}).status_code == 404
    assert client.post("/api/report", json={"message_id": other["id"], "reason": "x"}).status_code == 404
    assert sent == []  # 남의 트레이스에는 점수가 가지 않는다


def test_report_sends_report_score_with_reason(monkeypatch):
    from app import observability

    sent = []
    monkeypatch.setattr(observability, "score", lambda *a, **k: sent.append((a, k)) or True)
    m = store.add_message("local-user", "assistant", "답", {"trace_id": "t-2"})
    r = client.post("/api/report", json={"message_id": m["id"], "reason": "  틀린 정보  "})
    assert r.status_code == 200
    assert sent == [(("t-2", "report", 1), {"comment": "틀린 정보"})]


def test_score_masks_comment_and_uses_fixed_id(monkeypatch):
    from app import observability

    calls = []

    class FakeClient:
        def create_score(self, **kwargs):
            calls.append(kwargs)

        def flush(self):
            pass

    monkeypatch.setattr(observability, "_client", FakeClient())
    monkeypatch.setattr(observability, "_base", {"environment": "staging"})
    assert observability.score("t-3", "report", 1, comment="내 번호 010-1234-5678 로 연락") is True
    assert calls[0]["score_id"] == "t-3-report" and calls[0]["data_type"] == "BOOLEAN"
    assert calls[0]["environment"] == "staging"  # 트레이스와 같은 환경이어야 화면에서 함께 보인다
    assert "010-1234-5678" not in calls[0]["comment"] and "[전화번호]" in calls[0]["comment"]


def test_feedback_without_langfuse_keys_still_ok():
    m = store.add_message("local-user", "assistant", "답", {})  # 키가 없으면 trace_id 도 없다
    r = client.post("/api/feedback", json={"message_id": m["id"], "value": True})
    assert r.status_code == 200 and r.json() == {"ok": True, "scored": False}
