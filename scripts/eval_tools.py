"""도구 선택 평가. data/eval/tool_selection.jsonl 의 메시지마다 고른 도구와 핵심 인자가 정답과 맞는지 센다.

실행:
  python scripts/eval_tools.py            # .env 의 LLM 으로 모델 선택기를 평가 (호출 41번, 비용 발생)
  python scripts/eval_tools.py --rule     # 키워드 규칙 선택기를 평가 (비용 없음)
  python scripts/eval_tools.py --label staging --run-name router-v2-1
      # Langfuse 프롬프트 router 의 staging 라벨 버전으로, Langfuse 데이터셋 tool-selection 실험을 돌린다
      # (호출 41번, 비용 발생). --run-name 을 빼면 '라벨-버전-시각'으로 정한다.

정답의 날짜와 시각은 '2026-10-12(월) 14:00 한국 시간'을 지금으로 보고 만들었다. 평가도 그 시각을 지금으로 쓴다.

--label 실험의 코드 평가자(항목마다 점수 0 또는 1):
  tool-choice     고른 도구가 정답과 맞는가
  tool-args       도구와 정답에 적힌 인자가 모두 맞는가
  next-holiday    '다음 공휴일' 항목만. get_holidays 의 조회 기간에 다음 공휴일(next_holiday)이 들어가는가
실험 출력에는 안전장치가 값을 고친 기록(guards)도 남겨, 모델이 낸 값과 코드가 고친 값을 구분할 수 있게 한다.
근거 문서: https://langfuse.com/docs/evaluation/experiments/experiments-via-sdk
"""
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import observability  # noqa: E402
from app.config import load_settings  # noqa: E402
from app.llm import make_llm  # noqa: E402
from app.router import model_choose, router_prompt, rule_choose  # noqa: E402

NOW = datetime.fromisoformat("2026-10-12T14:00:00+09:00")
LOCATION = "서울"


def args_match(expected, actual):
    """정답에 적힌 인자만 비교한다. due_at 은 분 단위까지 같은 시각이면 맞다."""
    wrong = []
    for key, want in expected.items():
        got = actual.get(key)
        if key == "due_at":
            try:
                same = datetime.fromisoformat(str(got)).replace(tzinfo=None, second=0) == datetime.fromisoformat(want)
            except ValueError:
                same = False
        elif key in ("from", "to"):
            same = str(got or "")[:7] == want[:7]   # 월까지만 비교
        elif key == "day":   # 정답은 '오늘로부터 며칠 뒤', 결과는 date(YYYY-MM-DD)
            try:
                same = (datetime.fromisoformat(str(actual.get("date"))).date() - NOW.date()).days == want
            except ValueError:
                same = False
            got = actual.get("date")
        else:
            same = want in str(got or "")
        if not same:
            wrong.append(f"{key}: 정답 {want}, 결과 {got}")
    return wrong


def tools_right(expected, picked):
    required, optional = set(expected["expected_tools"]), set(expected["optional_tools"])
    return required <= set(picked) <= required | optional


def option(name):
    if name in sys.argv and sys.argv.index(name) + 1 < len(sys.argv):
        return sys.argv[sys.argv.index(name) + 1]
    return None


# ── Langfuse 실험(--label) ──────────────────────────────────────────

def eval_tool_choice(*, output, expected_output, **kwargs):
    from langfuse import Evaluation
    picked = [t["name"] for t in output["tools"]]
    ok = tools_right(expected_output, picked)
    return Evaluation(name="tool-choice", value=1.0 if ok else 0.0,
                      comment=None if ok else f"정답 {expected_output['expected_tools'] or '도구 없음'}, 결과 {picked or '도구 없음'}")


def eval_tool_args(*, output, expected_output, **kwargs):
    from langfuse import Evaluation
    picked = [t["name"] for t in output["tools"]]
    if not tools_right(expected_output, picked):
        return Evaluation(name="tool-args", value=0.0, comment="도구가 틀려 인자를 비교하지 않음")
    got = {t["name"]: t["args"] for t in output["tools"]}
    wrong = [w for name, want in expected_output["expected_args"].items() for w in args_match(want, got.get(name, {}))]
    return Evaluation(name="tool-args", value=0.0 if wrong else 1.0, comment="; ".join(wrong) or None)


def eval_next_holiday(*, output, expected_output, **kwargs):
    """조회 기간에 다음 공휴일이 들어가는가. 인자를 비우면 공휴일 도구는 오늘부터 1년을 조회한다(app/tools.py)."""
    from langfuse import Evaluation
    target = expected_output.get("next_holiday")
    if not target:
        return []
    call = next((t for t in output["tools"] if t["name"] == "get_holidays"), None)
    if call is None:
        return Evaluation(name="next-holiday", value=0.0, comment="get_holidays 를 고르지 않음")
    start = call["args"].get("from") or NOW.date().isoformat()
    end = call["args"].get("to") or (NOW.date() + timedelta(days=365)).isoformat()
    ok = start <= target <= end
    return Evaluation(name="next-holiday", value=1.0 if ok else 0.0,
                      comment=f"조회 기간 {start}~{end}, 다음 공휴일 {target}")


def run_experiment(label, run_name):
    settings = load_settings()
    observability.init(settings)
    lf = observability.client()
    if lf is None:
        print("Langfuse 키가 없어 실험을 돌릴 수 없습니다. .env 의 LANGFUSE 키를 확인하세요.")
        return
    llm = make_llm(settings)
    if not llm.can_reason:
        print("LLM_PROVIDER=fake 에서는 모델 평가를 할 수 없습니다.")
        return
    _, prompt = router_prompt(label)
    if prompt is None or prompt.is_fallback:
        print(f"Langfuse 에서 router 프롬프트({label} 라벨)를 가져오지 못했습니다.")
        return
    run_name = run_name or f"router-{label}-v{prompt.version}-{datetime.now():%m%d-%H%M%S}"

    def task(*, item, **kwargs):
        # 서비스의 choose-tools 와 같은 이름의 generation 으로 감싸, 실험 트레이스에도 프롬프트 버전이 남게 한다
        with lf.start_as_current_observation(name="choose-tools", as_type="generation"):
            choice = model_choose(item.input["message"], item.input.get("history", []), NOW, LOCATION, llm, label=label)
        return {"tools": choice.tools, "confidence": choice.confidence, "reason": choice.reason, "guards": choice.guards}

    dataset = lf.get_dataset("tool-selection")
    result = dataset.run_experiment(
        name=f"router {label}", run_name=run_name,
        description=f"router 프롬프트 버전 {prompt.version}({label} 라벨), 모델 {llm.model}, 기준 시각 {NOW.isoformat()}",
        task=task, evaluators=[eval_tool_choice, eval_tool_args, eval_next_holiday],
        max_concurrency=5, metadata={"prompt_version": str(prompt.version), "label": label, "model": llm.model},
    )
    lf.flush()

    totals, failures = {}, []
    for r in result.item_results:
        scores = {e.name: e.value for e in r.evaluations}
        for name, value in scores.items():
            ok, n = totals.get(name, (0, 0))
            totals[name] = (ok + int(value == 1), n + 1)
        if any(v != 1 for v in scores.values()):
            failures.append((r.item.metadata.get("id", "?"), r.item.input["message"], r.evaluations, r.output))
    print(f"[{run_name}] router 버전 {prompt.version}({label}), 모델 {llm.model}")
    print("  " + ", ".join(f"{name} {ok}/{n}" for name, (ok, n) in totals.items()))
    for row_id, message, evaluations, output in sorted(failures):
        detail = "; ".join(f"{e.name}: {e.comment}" for e in evaluations if e.value != 1 and e.comment)
        guard = f"  [안전장치: {'; '.join(output['guards'])}]" if output and output.get("guards") else ""
        print(f"  {row_id} {message}  →  {detail}{guard}")


def main():
    if "--label" in sys.argv:
        label = option("--label")
        if not label or label.startswith("--"):
            print("--label 다음에 라벨 이름(예: production, staging)을 적으세요.")
            return
        run_experiment(label, option("--run-name"))
        return

    use_rule = "--rule" in sys.argv
    llm = None if use_rule else make_llm(load_settings())
    if llm is not None and not llm.can_reason:
        print("LLM_PROVIDER=fake 에서는 모델 평가를 할 수 없습니다. --rule 로 실행하세요.")
        return

    rows = [json.loads(line) for line in (ROOT / "data/eval/tool_selection.jsonl").read_text(encoding="utf-8").splitlines()]
    tool_ok = args_ok = 0
    failures = []
    for row in rows:
        if use_rule:
            choice = rule_choose(row["message"], NOW, LOCATION)
        else:
            choice = model_choose(row["message"], row["history"], NOW, LOCATION, llm)
        picked = {t["name"] for t in choice.tools}
        required, optional = set(row["expected_tools"]), set(row["optional_tools"])
        tools_right = required <= picked <= required | optional
        wrong = []
        if tools_right:
            tool_ok += 1
            got = {t["name"]: t["args"] for t in choice.tools}
            for name, expected in row["expected_args"].items():
                wrong += args_match(expected, got.get(name, {}))
            if not wrong:
                args_ok += 1
        if not tools_right or wrong:
            failures.append((row, sorted(picked), wrong, choice.confidence))

    n = len(rows)
    print(f"[{'키워드 규칙' if use_rule else '모델 ' + llm.model}] 도구 정답 {tool_ok}/{n}, 도구와 인자 모두 정답 {args_ok}/{n}")
    for row, picked, wrong, conf in failures:
        detail = "; ".join(wrong) if wrong else f"정답 {row['expected_tools'] or '도구 없음'}, 결과 {picked or '도구 없음'}"
        print(f"  {row['id']} {row['message']}  →  {detail}  (확신도 {conf:.2f})")


if __name__ == "__main__":
    main()
