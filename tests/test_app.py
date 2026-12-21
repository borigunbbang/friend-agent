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


# ── 프롬프트 관리 (4강) ─────────────────────────────────────────────

def test_router_prompt_without_langfuse_is_code_text():
    from langfuse.model import TemplateParser

    from app.router import ROUTER_TEMPLATE, router_prompt, tool_lines

    text, prompt = router_prompt()
    assert prompt is None  # 테스트는 Langfuse 키를 비워 두므로 코드의 문장을 쓴다
    assert "{{" not in text and "- get_weather:" in text
    # Langfuse 가 {{tools}} 를 채운 결과와 코드가 채운 결과가 같아야, 버전 1과 코드 문장이 같은 지시문이 된다
    assert text == TemplateParser.compile_template(ROUTER_TEMPLATE, {"tools": tool_lines()})


# ── 날짜 계산: 전날, 이틀 전 (4강 코드 수정) ─────────────────────────

def _eval_now():
    from zoneinfo import ZoneInfo

    return datetime(2026, 10, 12, 14, 0, tzinfo=ZoneInfo("Asia/Seoul"))  # 월요일, 평가 기준 시각


def test_parse_when_counts_days_before_a_base_day():
    from app.when import parse_when

    now = _eval_now()
    assert parse_when("금요일 시험 전날 밤에 일찍 자라고 알려 줘", now).isoformat() == "2026-10-15T21:00:00+09:00"
    assert parse_when("다음 주 토요일 이사 이틀 전 저녁에 알려 줘", now).isoformat() == "2026-10-22T19:00:00+09:00"
    assert parse_when("모레 출발이니까 하루 전 아침에 짐 싸라고 알려 줘", now).isoformat() == "2026-10-13T08:00:00+09:00"


def test_parse_when_ignores_before_without_base_day():
    from app.when import parse_when

    now = _eval_now()
    # 어느 날의 전날인지 알 수 없으면 빼지 않는다(지금처럼 오늘 밤)
    assert parse_when("전날 밤에 알려 줘", now).isoformat() == "2026-10-12T21:00:00+09:00"
    # '전 날씨'는 전날이 아니다
    assert parse_when("금요일 출발 전 날씨 보고 아침에 알려 줘", now).isoformat() == "2026-10-16T08:00:00+09:00"


def test_day_before_mistake_is_fixed_by_rule():
    from app.router import model_choose

    choice = model_choose("금요일 시험 전날 밤에 일찍 자라고 알려 줘", [], _eval_now(), "서울",
                          _ModelSays("2026-10-16T21:00:00+09:00"))  # 모델이 금요일로 잘못 냄
    assert choice.tools[0]["args"]["due_at"].startswith("2026-10-15T21:00")
    assert any("create_reminder 의 날짜" in g for g in choice.guards)


def test_day_before_right_answer_is_kept():
    from app.router import model_choose

    choice = model_choose("금요일 시험 전날 밤에 일찍 자라고 알려 줘", [], _eval_now(), "서울",
                          _ModelSays("2026-10-15T21:00:00+09:00"))  # 모델이 맞게 냄
    assert choice.tools[0]["args"]["due_at"] == "2026-10-15T21:00:00+09:00"
    assert not any("create_reminder 의 날짜" in g for g in choice.guards)


# ── 공휴일 도구: 외부 API 대신 캐시에 가짜 공휴일을 넣는다 ──────────────

def _holidays(monkeypatch, args):
    from datetime import date
    from types import SimpleNamespace

    from app import tools

    monkeypatch.setattr(tools, "_holiday_cache", {
        2026: [(date(2026, 10, 3), "개천절"), (date(2026, 10, 9), "한글날"), (date(2026, 12, 25), "크리스마스")],
        2027: [(date(2027, 1, 1), "새해")],
    })
    return tools.get_holidays(args, SimpleNamespace(timezone="Asia/Seoul"))


def test_friday_holiday_is_three_day_break(monkeypatch):
    result = _holidays(monkeypatch, {"from": "2026-12-01", "to": "2026-12-31"})
    assert "12월 25일(금)~27일(일), 사흘 연휴" in result.summary
    assert result.data["breaks"] == [{"from": "2026-12-25", "to": "2026-12-27", "days": 3}]


def test_saturday_holiday_is_not_a_break(monkeypatch):
    result = _holidays(monkeypatch, {"from": "2026-10-01", "to": "2026-10-05"})
    assert "개천절" in result.summary
    assert "연휴" not in result.summary
    assert result.data["breaks"] == []


def test_empty_range_tells_first_holiday_after(monkeypatch):
    result = _holidays(monkeypatch, {"from": "2026-11-02", "to": "2026-11-30"})
    assert result.summary.startswith("2026-11-02부터 2026-11-30까지 공휴일이 없습니다.")
    assert "그 뒤 첫 공휴일은 12월 25일(금) 크리스마스입니다(12월 25일(금)~27일(일), 사흘 연휴)." in result.summary
    assert result.data["holidays"] == []
    assert result.data["next_holiday"] == {"date": "2026-12-25", "name": "크리스마스"}

    # 연말 뒤에는 다음 해 첫 공휴일을 찾는다
    result = _holidays(monkeypatch, {"from": "2026-12-26", "to": "2026-12-31"})
    assert "1월 1일(금) 새해" in result.summary


# ── 프롬프트 A/B 테스트 (5강) ───────────────────────────────────────

def test_ab_variant_is_off_by_default():
    from app import observability

    assert observability.ab_variant("user-1") is None
    assert observability.ab_label(None) is None  # 그룹이 없으면 지금처럼 ENV 에 맞는 라벨을 쓴다


def test_ab_variant_keeps_user_in_one_group(monkeypatch):
    from app import observability

    monkeypatch.setattr(observability, "_ab_test", True)
    groups = {uid: observability.ab_variant(uid) for uid in (f"user-{i}" for i in range(1000))}
    assert all(observability.ab_variant(uid) == g for uid, g in groups.items())  # 다시 물어도 같은 그룹
    share_b = sum(g == "b" for g in groups.values()) / len(groups)
    assert 0.4 < share_b < 0.6  # 기준값 50이면 대략 반씩 나뉜다
    assert {observability.ab_label(g) for g in groups.values()} == {"prod-a", "prod-b"}


class _FakePrompt:
    def __init__(self, label, is_fallback=False):
        self.label, self.is_fallback = label, is_fallback

    def compile(self, **variables):
        return f"router {self.label}"


def test_ab_label_reaches_router_and_falls_back_to_production(monkeypatch):
    from app import observability
    from app.router import choose

    asked = []

    class FakeClient:
        def get_prompt(self, name, label, **kwargs):
            asked.append(label)
            return _FakePrompt(label, is_fallback=(label == "prod-b"))  # prod-b 라벨은 아직 없다

        def update_current_generation(self, **kwargs):
            pass

    class Model(_ModelSays):
        can_reason = True

    monkeypatch.setattr(observability, "_client", FakeClient())
    choose("금요일에 이사 알려 줘", [], _eval_now(), "서울", Model("2026-10-16T09:00:00+09:00"), "prod-a")
    assert asked == ["prod-a"]

    asked.clear()
    prompt = observability.get_prompt("router", "코드 문장", "prod-b")
    assert asked == ["prod-b", "production"] and prompt.label == "production"
