"""메시지 하나를 처리하는 흐름(한 턴).

① 안전장치: 위기 표현이면 정해진 안전 응답으로 끝낸다(코드 규칙).
② 도구 선택: 모델이 도구를 0~2개 고른다. 확신이 낮으면 되묻는다(router.py).
③ 도구 실행: 날씨, 미세먼지, 공휴일, 약속(tools.py).
④ 답 생성: 캐릭터 지시문 + 기억 + 도구 결과 + 최근 대화로 답을 스트리밍한다.
⑤ 기억 정리: 답을 다 보낸 뒤 같은 요청 안에서 기억 메모와 대화 요약을 갱신한다(memory.py).
   Cloud Run 기본 설정(요청 기반 과금)에서는 응답이 끝난 뒤 CPU가 거의 주어지지 않아서,
   응답 뒤 백그라운드로 돌리면 기억 정리가 멈추거나 늦어진다. 그래서 응답을 닫기 전에 처리한다.

결과는 이벤트(dict)로 하나씩 내보낸다. show_panel 이 꺼져 있으면(production) 개발용 이벤트는 아예 만들지 않는다.

Langfuse 계측: 한 턴은 트레이스 chat-turn 하나이고, 단계마다 관찰 단위를 하나씩 만든다(app/observability.py).
yield 가 없는 구간은 trace.step(...) 으로 감싸고, 답 스트리밍(reply)은 trace.start(...) 로 만들어 직접 닫는다.
trace.step 의 with 블록 안에는 yield 를 넣지 않는다. 스트리밍 중에는 이벤트마다 스레드가 바뀔 수 있기 때문이다.
"""
from datetime import timedelta

from app import memory, observability, when
from app.logs import log
from app.persona import DEFAULT_CHARACTER, build_persona
from app.router import choose
from app.safety import CRISIS_REPLY, is_crisis
from app.tools import TOOLS, Context, run_tool

GREETING_GAP = timedelta(hours=6)  # 마지막 대화 뒤 이만큼 지나면 앱을 열 때 먼저 말을 건다

# 최근 대화에 "날씨는 잘 모르겠어" 같은 앞선 답이 남아 있으면, 모델이 이번 도구 결과를 두고도 그 답을 따라 하는
# 일이 로그에서 반복됐다(REPORT.md 2절 후보 A). 이번 턴의 도구 결과가 앞선 답보다 우선한다고 적어 둔다.
TOOL_RESULT_RULE = "위 결과는 방금 조회한 값이다. 앞에서 모른다고 했어도 이 값으로 답하고, 다른 앱을 보라고 하지 않는다."


def system_prompt(character, now, location, memories, summary, tool_lines=(), clarify=False):
    parts = [build_persona(character),
             f"[지금] {when.label(now)} ({now.tzinfo}), 사용자 지역: {location}\n[달력]\n{when.calendar_hint(now)}"]
    block = memory.memory_block(memories, summary)
    if block:
        parts.append(block)
    if tool_lines:
        parts.append("[도구 결과]\n" + "\n".join(f"- {line}" for line in tool_lines) + "\n" + TOOL_RESULT_RULE)
    if clarify:
        parts.append("[되묻기]\n사용자가 무엇을 원하는지 확실하지 않다. 짧게 되물어서 확인한다.")
    return "\n\n".join(parts)


def run_turn(message, uid, llm, store, show_panel):
    """한 턴을 트레이스 chat-turn 으로 감싼다. 오류가 나거나 중간에 연결이 끊겨도 트레이스를 닫고 보낸다."""
    trace = observability.start_trace("chat-turn", uid, input={"message": message})
    try:
        yield from _turn(message, uid, llm, store, show_panel, trace)
    except Exception as error:
        trace.update(level="ERROR", status_message=type(error).__name__)
        raise
    finally:
        trace.end()  # done 을 보낸 뒤, 응답을 닫기 전에 루트를 닫고 flush 한다


def _turn(message, uid, llm, store, show_panel, trace):
    settings = store.get_settings(uid)
    character = store.get_character(uid) or DEFAULT_CHARACTER
    now = when.now_in(settings["timezone"])
    memories, summary, recent = memory.build_context(store, uid)
    history = [{"role": m["role"], "content": m["content"]} for m in recent]
    store.add_message(uid, "user", message)

    # ① 위기 표현
    with trace.step("safety", input={"message": message}) as obs:
        crisis = is_crisis(message)
        obs.update(output={"crisis": crisis})
    if crisis:
        trace.tag(["safety-reply"], safety_reply=True)
        guards = ["위기 표현이 있어 캐릭터 설정과 상관없이 정해진 안전 응답을 보냈습니다."]
        if show_panel:
            yield {"type": "turn", "tools": [], "confidence": None, "reason": "", "decided_by": "rule",
                   "action": "safety", "guards": guards}
        yield {"type": "delta", "text": CRISIS_REPLY}
        saved = store.add_message(uid, "assistant", CRISIS_REPLY, _with_trace({"action": "safety", "guards": guards}, trace))
        log("WARNING", "위기 표현 안전 응답")
        trace.update(output={"reply": CRISIS_REPLY, "message_id": saved["id"]}, metadata={"safety_reply": True})
        yield {"type": "done", "message_id": saved["id"]}
        return

    # ② 도구 선택 (모델을 부르면 LLM 클래스가 모델 이름과 토큰을 이 generation 에 적는다)
    # A/B 테스트가 켜져 있으면 사용자 그룹(a, b)에 맞는 router 프롬프트 라벨을 쓰고, 그룹을 트레이스 metadata 에 남긴다.
    variant = observability.ab_variant(uid)
    if variant:
        trace.tag(ab_variant=variant)
    with trace.step("choose-tools", as_type="generation", input={"message": message}) as obs:
        choice = choose(message, history, now, settings["location"], llm, observability.ab_label(variant))
        obs.update(output={"tools": choice.tools, "confidence": choice.confidence, "reason": choice.reason,
                           "action": choice.action},
                   metadata={"decided_by": choice.decided_by, "guards": choice.guards})
    names = [t["name"] for t in choice.tools]
    # 이후 단계(도구, reply, memory-update)와 루트에 붙는다. 도구별, 확신도별로 트레이스를 걸러 볼 수 있다.
    trace.tag(names, tools=",".join(names) or "none", confidence=choice.confidence, decided_by=choice.decided_by)
    if show_panel:
        yield {"type": "turn", "tools": [{"name": t["name"], "label": TOOLS[t["name"]]["label"], "args": t["args"]}
                                         for t in choice.tools],
               "confidence": choice.confidence, "reason": choice.reason, "decided_by": choice.decided_by,
               "action": choice.action, "guards": choice.guards}

    # ③ 도구 실행
    ctx = Context(store, uid, settings["location"], settings["timezone"])
    results = []
    for t in choice.tools:
        with trace.step(f"tool:{t['name']}", input=t["args"]) as obs:
            r = run_tool(t["name"], t["args"], ctx)
            failed = {} if r.ok else {"level": "WARNING", "status_message": r.summary}
            obs.update(output={"ok": r.ok, "summary": r.summary, "data": r.data}, metadata={"ok": r.ok}, **failed)
        results.append(r)
    for r in results:
        if show_panel:
            yield {"type": "tool", "name": r.name, "label": TOOLS[r.name]["label"], "ok": r.ok,
                   "summary": r.summary, "data": r.data}
        if r.ok and r.name in ("create_reminder", "cancel_reminder"):
            yield {"type": "reminder", "action": r.name, "summary": r.summary}

    # ④ 답 생성
    system = system_prompt(character, now, settings["location"], memories, summary,
                           [r.summary for r in results], clarify=choice.action == "clarify")
    if show_panel:
        yield {"type": "context", "memories": [m["text"] for m in memories],
               "summary": summary["text"] if summary else None, "recent_messages": len(history)}
    messages = [{"role": "system", "content": system}, *history, {"role": "user", "content": message}]
    reply, usage, first = "", {}, None
    gen = trace.start("reply", as_type="generation", model=llm.model, input=messages)
    try:
        for chunk in llm.chat_stream(messages, usage=usage):
            if first is None:
                first = observability.now()  # 첫 글자가 나온 시각: 사용자가 기다린 시간을 볼 때 쓴다
            reply += chunk
            yield {"type": "delta", "text": chunk}
    finally:
        gen.update(output=reply, usage_details=usage or None, completion_start_time=first)
        gen.end()
    meta = {"tools": [t["name"] for t in choice.tools], "confidence": choice.confidence,
            "action": choice.action, "guards": choice.guards}
    saved = store.add_message(uid, "assistant", reply, _with_trace(meta, trace))

    # ⑤ 기억 정리
    yield {"type": "memory_start"}
    with trace.step("memory-update", as_type="generation", input={"user_message": message, "reply": reply}) as obs:
        changes = memory.update_memories(store, uid, message, reply, now, llm)
        obs.update(output={key: [m["text"] for m in items] for key, items in changes.items()})
    memory.maybe_summarize(store, uid, llm, trace)
    yield {"type": "memory", "added": [m["text"] for m in changes["added"]],
           "updated": [m["text"] for m in changes["updated"]], "removed": [m["text"] for m in changes["removed"]]}
    trace.update(output={"reply": reply, "message_id": saved["id"]})
    yield {"type": "done", "message_id": saved["id"]}


def _with_trace(meta, trace):
    """답 메시지의 meta 에 트레이스 ID 를 남긴다. 사용자 반응(좋아요, 신고)을 이 트레이스의 점수로 보낼 때 쓴다."""
    if trace.trace_id:
        meta["trace_id"] = trace.trace_id
    return meta


def greet(uid, llm, store):
    """앱을 열 때 먼저 말 걸기를 트레이스 greeting 하나로 남긴다. 말을 걸었는지는 metadata greeted 로 본다."""
    with observability.current_trace("greeting", uid, as_type="generation") as obs:
        result = _greet(uid, llm, store)
        obs.update(output=result["text"] if result else None,
                   metadata={"greeted": result is not None, "reminders": len(result["reminders"]) if result else 0})
        return result


def _greet(uid, llm, store):
    """앱을 열 때 먼저 말을 건다. 때가 된 약속이 있거나, 대화가 처음이거나, 오래 쉬었을 때만.

    약속은 '전달됨'으로 바꾸는 데 성공한 것만 전한다. 창을 두 개 열어도 같은 약속을 두 번 전하지 않는다.
    """
    settings = store.get_settings(uid)
    character = store.get_character(uid) or DEFAULT_CHARACTER
    now = when.now_in(settings["timezone"])
    due = store.claim_due_reminders(uid, now)
    last = store.recent_messages(uid, 1)
    if not due and last and now - last[-1]["created_at"] < GREETING_GAP:
        return None

    memories, summary, _ = memory.build_context(store, uid)
    lines = [f"약속 알림: '{r['text']}' ({when.label(r['due_at'].astimezone(now.tzinfo))} 예정이었음)" for r in due]
    system = system_prompt(character, now, settings["location"], memories, summary, lines)
    guide = ["사용자가 방금 앱을 열었다. 네가 먼저 1~2문장으로 말을 건다."]
    guide.append("[도구 결과]의 약속 알림을 꼭 전한다." if due else "전할 약속은 없다. 약속이나 알림 이야기를 꺼내지 않는다.")
    guide.append("기억 메모에 오늘이거나 이미 지난 일정이 있으면 어땠는지 물어본다.")
    if not last:
        guide.append("처음 만난 사이다. 이름을 넣어 짧게 자기소개를 한다.")
    system += "\n\n[먼저 말 걸기]\n" + " ".join(guide)
    text = llm.complete_text([{"role": "system", "content": system},
                              {"role": "user", "content": "(앱을 열었다. 먼저 말을 걸어 줘)"}])
    saved = store.add_message(uid, "assistant", text, {"action": "greeting", "reminders": [r["id"] for r in due]})
    log("INFO", "먼저 말 걸기", reminders=len(due))
    return {"id": saved["id"], "text": text, "reminders": [r["text"] for r in due]}
