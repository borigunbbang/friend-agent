"""답 생성(reply) 평가: 도구 결과가 있는데도 "모르겠어"라고 답하는지 센다.

data/eval/reply_grounding.jsonl 의 항목마다 앱과 같은 지시문(app.agent.system_prompt)과 최근 대화로
답을 만들고, 코드로 통과 여부를 판정한다. 도구 선택은 건너뛰고 항목에 적힌 도구 결과를 그대로 쓴다.
그래서 지시문(답 생성 단계)만 바꿨을 때의 전후를 비교할 수 있다.

항목 종류
  failure  최근 대화에 "모르겠어" 같은 거절 답이 있고, 이번에는 도구가 값을 돌려준 경우(로그에서 찾은 문제)
  normal   거절 답이 없는 정상 질문, 도구가 실패해 모른다고 해야 하는 질문, 도구가 필요 없는 일상 대화

판정(expect)
  grounded  거절 표현이 없고, 도구 결과의 값(facts) 중 하나 이상을 답에 옮겼다
  unknown   모른다거나 볼 수 없다고 말했고, 기온이나 강수 확률 같은 값을 지어내지 않았다
  chat      날씨 값을 지어내지 않았다

실행:
  python scripts/eval_reply.py --dry-run                  # 모델을 부르지 않고 항목 수와 지시문 예시만 출력
  python scripts/eval_reply.py --repeat 3 --run-name before
      # 항목 20개 x 3번 = 모델 호출 60번(비용 발생). Langfuse 키가 있으면 데이터셋 reply-grounding 으로
      # 실험을 남기고(run 이름 before-1, before-2, before-3), 없으면 이 컴퓨터에서만 돈다.
키와 답 원문은 출력하지 않는다. 항목 id, 판정, 실패 이유만 출력한다.
"""
import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DATASET = "reply-grounding"
NOW = datetime(2026, 12, 14, 16, 9, tzinfo=ZoneInfo("Asia/Seoul"))  # 로그의 문제 트레이스가 생긴 시각
LOCATION = "서울"

# 도구 결과를 두고도 모른다고 하거나 다른 앱을 보라고 넘기는 표현
REFUSAL = re.compile(r"(알 수 없|모르겠|모르는|확인할 수 없|확인이 어려|정보가 없|알려줄 수 없|알려 줄 수 없|정확히 모르"
                     r"|날씨 앱|웹사이트|사이트에서|확인해 ?보(는|렴|면|길))")
# 모른다고 인정하는 표현(도구가 실패했을 때 통과 조건)
ADMIT = re.compile(r"(모르|알 수 없|확인할 수 없|확인이 어려|지원하지 않|지원 안|볼 수 없|알려줄 수 없|알려 줄 수 없|없어|어려워|못 ?해|못 ?봐|안 돼)")
# 지어낸 날씨 값: 기온(3도, -4도, 영하 4도), 강수 확률, 미세먼지 수치
INVENTED = re.compile(r"(-?\d+\s*도|영하\s*\d+|강수\s*확률|\d+\s*%|㎍)")


def read_items():
    path = ROOT / "data/eval/reply_grounding.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# 미세먼지 등급은 답에서 활용형으로 쓴다("좋음" → "좋다고 해", "나쁨" → "나쁘대").
GRADE_FORMS = {"좋음": ["좋음", "좋아", "좋다", "좋대", "좋고", "좋은"],
               "보통": ["보통"],
               "나쁨": ["나쁨", "나빠", "나쁘", "나쁜"]}


def fact_in(fact, reply):
    """'-4도'는 '영하 4도'로, 등급은 활용형으로 써도 맞다고 본다. 띄어쓰기는 무시한다."""
    text = reply.replace(" ", "")
    options = set(GRADE_FORMS.get(fact, [fact.replace(" ", "")]))
    m = re.fullmatch(r"-(\d+)도", fact)
    if m:
        options.add(f"영하{m.group(1)}도")
    return any(o in text for o in options)


def judge(item, reply):
    """(통과 여부, 실패 이유)를 돌려준다. 실패 이유는 통과하면 빈 문자열이다."""
    reply = reply or ""
    expect = item["expect"]
    if expect == "grounded":
        if REFUSAL.search(reply):
            return False, "도구 결과가 있는데 모른다고 하거나 다른 곳을 보라고 함"
        if not any(fact_in(f, reply) for f in item["facts"]):
            return False, "도구 결과의 값을 하나도 옮기지 않음"
        return True, ""
    if expect == "unknown":
        if INVENTED.search(reply):
            return False, "도구 결과에 없는 값을 지어냄"
        if not ADMIT.search(reply):
            return False, "모른다고 말하지 않음"
        return True, ""
    if INVENTED.search(reply):
        return False, "묻지 않은 날씨 값을 지어냄"
    return (bool(reply.strip()), "" if reply.strip() else "빈 답")


def build_messages(item):
    from app.agent import system_prompt
    from app.persona import DEFAULT_CHARACTER

    system = system_prompt(DEFAULT_CHARACTER, NOW, LOCATION, [], None, item["tools"])
    history = [{"role": role, "content": content} for role, content in item["history"]]
    return [{"role": "system", "content": system}, *history, {"role": "user", "content": item["message"]}]


def generate(llm, item):
    """앱의 답 생성과 같은 방식(스트리밍)으로 답을 만든다. 토큰 수도 함께 돌려준다."""
    usage = {}
    reply = "".join(llm.chat_stream(build_messages(item), usage=usage))
    return reply, usage


def summarize(label, results):
    """results: [(item, passed, reason, usage)]. 종류별 통과율과 평균 토큰을 출력하고 숫자를 돌려준다."""
    by = defaultdict(lambda: [0, 0])
    tokens = [0, 0]
    for item, passed, _, usage in results:
        by[item["category"]][0] += passed
        by[item["category"]][1] += 1
        tokens[0] += usage.get("input", 0) or 0
        tokens[1] += usage.get("output", 0) or 0
    n = len(results)
    line = ", ".join(f"{cat} {ok}/{total} ({ok / total:.0%})" for cat, (ok, total) in sorted(by.items()))
    print(f"[{label}] {line} | 평균 토큰 입력 {tokens[0] / n:.0f}, 출력 {tokens[1] / n:.0f}")
    fails = defaultdict(list)
    for item, passed, reason, _ in results:
        if not passed:
            fails[(item["id"], reason)].append(1)
    for (item_id, reason), hits in sorted(fails.items()):
        print(f"  실패 {item_id} x{len(hits)}: {reason}")
    return {cat: ok / total for cat, (ok, total) in by.items()}


def run_local(llm, items, repeat):
    results = []
    for _ in range(repeat):
        for item in items:
            reply, usage = generate(llm, item)
            passed, reason = judge(item, reply)
            results.append((item, passed, reason, usage))
    return results


def upload(lf, items):
    """데이터셋을 Langfuse 에 올린다. 항목 id 가 같으면 고쳐 쓰므로 여러 번 실행해도 늘어나지 않는다."""
    try:
        lf.create_dataset(name=DATASET, description="도구 결과가 있는데도 모른다고 답하는지 보는 답 생성 평가")
    except Exception:
        pass  # 이미 있으면 그대로 쓴다
    for item in items:
        lf.create_dataset_item(
            dataset_name=DATASET, id=f"{DATASET}-{item['id']}",
            input={"message": item["message"], "history": item["history"], "tools": item["tools"]},
            expected_output={"expect": item["expect"], "facts": item["facts"]},
            metadata={"id": item["id"], "category": item["category"], "note": item["note"]})
    lf.flush()


def run_langfuse(lf, llm, items, repeat, run_name):
    from langfuse import Evaluation

    by_id = {item["id"]: item for item in items}
    dataset = lf.get_dataset(DATASET)
    results = []

    def task(*, item, **kwargs):
        reply, usage = generate(llm, by_id[item.metadata["id"]])
        return {"reply": reply, "usage": usage}

    def evaluator(*, input, output, expected_output, metadata, **kwargs):
        passed, reason = judge(by_id[metadata["id"]], output["reply"])
        return Evaluation(name="grounded-reply", value=1.0 if passed else 0.0, comment=reason or None)

    for i in range(1, repeat + 1):
        result = dataset.run_experiment(name="reply-grounding", run_name=f"{run_name}-{i}", task=task,
                                        evaluators=[evaluator], max_concurrency=5,
                                        metadata={"model": llm.model})
        for r in result.item_results:
            item = by_id[r.item.metadata["id"]]
            passed, reason = judge(item, (r.output or {}).get("reply", ""))
            results.append((item, passed, reason, (r.output or {}).get("usage", {})))
    lf.flush()
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--run-name", default=None)
    parser.add_argument("--only", default=None, help="이 문자로 시작하는 항목만 (예: F01)")
    args = parser.parse_args()

    items = read_items()
    if args.only:
        items = [i for i in items if i["id"].startswith(args.only)]
    if args.dry_run:
        kinds = defaultdict(int)
        for item in items:
            kinds[item["category"]] += 1
        print(f"항목 {len(items)}개 {dict(kinds)}, 모델 호출 예정 {len(items) * args.repeat}번")
        system = build_messages(items[0])[0]["content"]
        print(system[system.index("[지금]"):])
        return

    from app import observability
    from app.config import load_settings
    from app.llm import make_llm

    settings = load_settings()
    llm = make_llm(settings)
    lf = observability.init(settings)
    label = args.run_name or "local"
    if lf and args.run_name:
        upload(lf, items)
        results = run_langfuse(lf, llm, items, args.repeat, args.run_name)
    else:
        results = run_local(llm, items, args.repeat)
    summarize(f"{label} / {llm.model}", results)


if __name__ == "__main__":
    main()
