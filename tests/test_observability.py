"""Langfuse 계측을 확인한다. 실제 Langfuse 로 보내지 않고, 기록을 메모리(InMemorySpanExporter)에만 모아 트리 모양을 본다."""
import json

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import observability
from app.main import app

client = TestClient(app)


@pytest.fixture
def spans(monkeypatch):
    """계측을 켜되, 기록은 네트워크 대신 메모리에 쌓는다. 테스트가 끝나면 다시 끈다."""
    from langfuse import Langfuse
    from langfuse.span_filter import is_langfuse_span

    exporter = InMemorySpanExporter()
    lf = Langfuse(public_key="pk-lf-test", secret_key="sk-lf-test", base_url="http://localhost:1",
                  span_exporter=exporter, should_export_span=is_langfuse_span, mask=observability.mask)
    monkeypatch.setattr(observability, "_client", lf)
    # 실제 .env 와 상관없이 늘 같은 값이 붙게, 환경과 버전은 가짜 값으로 둔다
    monkeypatch.setattr(observability, "_base",
                        {"environment": "test", "version": "v-test", "metadata": {"commit": "abc123"}})

    def finished():
        lf.flush()
        return exporter.get_finished_spans()

    yield finished
    # Langfuse 는 공개키마다 내부 자원을 한 번만 만들고 재사용한다. 정리하지 않으면 다음 테스트가 넘긴
    # 새 exporter 는 무시되고 기록이 이번 exporter 로 계속 간다. 테스트마다 새로 만들게 모두 정리한다.
    from langfuse._client.resource_manager import LangfuseResourceManager

    LangfuseResourceManager.reset()
    exporter.clear()


def chat(message):
    r = client.post("/api/chat", json={"message": message})
    assert r.status_code == 200
    return [json.loads(line) for line in r.text.splitlines()]


def test_mask_hides_phone_email_card_in_nested_data():
    data = {"message": "내 번호는 010-1234-5678, 메일은 a.b@example.com 이야",
            "items": ["카드 1234-5678-9012-3456 로 결제", {"memo": "02-123-4567"}]}
    masked = observability.mask(data=data)
    text = json.dumps(masked, ensure_ascii=False)
    assert "[전화번호]" in text and "[이메일]" in text and "[카드번호]" in text
    for secret in ("010-1234-5678", "a.b@example.com", "1234-5678-9012-3456", "02-123-4567"):
        assert secret not in text


def test_chat_turn_tree_has_every_step_under_one_trace(spans):
    chat("내일 서울 날씨 어때?")
    by_name = {s.name: s for s in spans()}
    root = by_name["chat-turn"]
    expected = ["safety", "choose-tools", "tool:get_weather", "reply", "memory-update"]
    for name in expected:
        assert name in by_name, f"{name} 관찰 단위가 없습니다"
        child = by_name[name]
        # 스트리밍 중 스레드가 바뀌어도 모두 같은 트레이스, 같은 부모(chat-turn) 아래에 있어야 한다
        assert child.context.trace_id == root.context.trace_id
        assert child.parent.span_id == root.context.span_id


def test_crisis_turn_has_safety_but_no_reply(spans):
    chat("요즘 너무 죽고 싶어")
    names = [s.name for s in spans()]
    assert "chat-turn" in names and "safety" in names
    assert "reply" not in names and "choose-tools" not in names


def test_no_keys_means_no_tracing():
    # conftest 가 키를 비워 두므로 앱 시작 때 계측이 꺼져 있어야 한다
    assert observability.init() is None
    assert observability.enabled() is False


def test_every_observation_carries_user_session_env_version(spans):
    chat("내일 서울 날씨 어때?")
    finished = spans()
    assert len(finished) >= 6
    for s in finished:
        a = s.attributes
        assert a.get("user.id") == "local-user", s.name
        assert a.get("session.id", "").startswith("local-user-20"), s.name  # 사용자 + 한국 날짜
        assert a.get("langfuse.environment") == "test", s.name
        assert a.get("langfuse.version") == "v-test", s.name
    root = next(s for s in finished if s.name == "chat-turn")
    assert "get_weather" in root.attributes.get("langfuse.trace.tags", ())
    assert "get_weather" in root.attributes.get("langfuse.trace.metadata.tools", "")
    assert "langfuse.trace.metadata.confidence" in root.attributes
    assert "abc123" in root.attributes.get("langfuse.trace.metadata.commit", "")


def test_crisis_turn_is_tagged_safety_reply(spans):
    chat("요즘 너무 죽고 싶어")
    root = next(s for s in spans() if s.name == "chat-turn")
    assert "safety-reply" in root.attributes.get("langfuse.trace.tags", ())


def test_reply_message_keeps_trace_id(spans):
    from app.main import store

    events = chat("오늘 좀 피곤하다")
    message_id = next(e["message_id"] for e in events if e["type"] == "done")
    root = next(s for s in spans() if s.name == "chat-turn")
    saved = store.get_message("local-user", message_id)
    assert saved["meta"]["trace_id"] == format(root.context.trace_id, "032x")


# ── 프롬프트 관리 (4강) ─────────────────────────────────────────────

class _PicksNothing:
    """model_choose 에 도구 없음 JSON 을 돌려주는 가짜 모델. 받은 지시문을 기억한다."""

    def complete_json(self, system, user):
        self.system = system
        return {"tools": [], "confidence": 0.9, "reason": "일상 대화"}


def _now():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime(2026, 12, 14, 14, 0, tzinfo=ZoneInfo("Asia/Seoul"))


def test_router_prompt_from_langfuse_is_linked_to_generation(spans, monkeypatch):
    from langfuse.api import Prompt_Text
    from langfuse.model import TextPromptClient

    from app import router

    stored = TextPromptClient(Prompt_Text(name="router", version=2, prompt="도구:\n{{tools}}\n규칙: v2", config={},
                                          labels=["staging"], tags=[], type="text"))
    asked = {}

    def fake_get_prompt(name, fallback, label=None):
        asked.update(name=name, label=label or observability.prompt_label())
        return stored

    monkeypatch.setattr(observability, "get_prompt", fake_get_prompt)
    llm = _PicksNothing()
    with observability.client().start_as_current_observation(name="choose-tools", as_type="generation"):
        router.model_choose("안녕", [], _now(), "서울", llm)

    assert asked == {"name": "router", "label": "staging"}  # ENV 가 production 이 아니면 staging
    assert llm.system.startswith("도구:\n- get_weather") and llm.system.endswith("규칙: v2")  # {{tools}} 를 채움
    gen = next(s for s in spans() if s.name == "choose-tools")
    assert gen.attributes.get("langfuse.observation.prompt.name") == "router"
    assert gen.attributes.get("langfuse.observation.prompt.version") == 2


def test_router_prompt_falls_back_to_code_text_when_langfuse_unreachable(spans):
    from app import router

    # spans 픽스처의 Langfuse 주소는 닿지 않는 localhost:1 이다
    text, prompt = router.router_prompt()
    assert prompt.is_fallback
    assert text == router.ROUTER_TEMPLATE.replace("{{tools}}", router.tool_lines())

    llm = _PicksNothing()
    with observability.client().start_as_current_observation(name="choose-tools", as_type="generation"):
        router.model_choose("안녕", [], _now(), "서울", llm)
    gen = next(s for s in spans() if s.name == "choose-tools")
    assert "langfuse.observation.prompt.name" not in gen.attributes  # 코드 문장은 버전이 아니므로 연결하지 않는다
