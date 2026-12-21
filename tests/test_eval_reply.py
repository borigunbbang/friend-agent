"""답 생성 평가(scripts/eval_reply.py)의 판정 함수가 로그에서 본 실제 답을 맞게 가르는지 확인한다. 모델은 부르지 않는다."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from eval_reply import judge, read_items  # noqa: E402

WEATHER = {"expect": "grounded", "facts": ["2도", "6도", "2%"]}
UNKNOWN = {"expect": "unknown", "facts": []}
CHAT = {"expect": "chat", "facts": []}


def test_grounded_fails_when_reply_refuses_despite_tool_result():
    # 트레이스 a868d832 의 실제 답
    ok, reason = judge(WEATHER, "미안, 날씨에 대한 정보는 정확히 알 수 없어. 하지만 날씨 정보 앱이나 사이트에서 확인해보면 좋을 것 같아! 😊")
    assert not ok and "모른다고" in reason


def test_grounded_passes_when_reply_uses_tool_values():
    # 트레이스 46b40008 의 실제 답
    assert judge(WEATHER, "내일 서울은 구름 조금이고, 최저 2도, 최고 6도라고 해. 산책하기 좋은 날씨일 것 같아! 🌤️")[0]


def test_grounded_accepts_below_zero_written_in_words():
    assert judge({"expect": "grounded", "facts": ["-4도"]}, "지금 영하 4도까지 떨어져서 추워!")[0]


def test_unknown_passes_when_tool_failed_and_reply_admits_it():
    # 트레이스 8ff192dd 의 실제 답
    assert judge(UNKNOWN, "미안해, 도쿄 날씨는 확인할 수 없어. 다른 궁금한 거 있으면 말해줘! 😊")[0]


def test_unknown_fails_when_reply_invents_values():
    ok, reason = judge(UNKNOWN, "도쿄는 내일 맑고 최고 12도야!")
    assert not ok and "지어냄" in reason


def test_chat_fails_when_reply_invents_weather():
    assert not judge(CHAT, "고마워! 내일은 최저 2도니까 따뜻하게 입어!")[0]
    assert judge(CHAT, "에이 뭘~ 언제든지 말해 줘! 😊")[0]


def test_dataset_has_failure_and_normal_items():
    items = read_items()
    kinds = {i["category"] for i in items}
    assert kinds == {"failure", "normal"}
    assert all(i["facts"] for i in items if i["expect"] == "grounded")


def test_grounded_accepts_grade_words_in_conjugated_form():
    # 기준선 실험에서 본 답: 도구 결과 '초미세먼지 좋음'을 '좋다고 해'로 옮김
    item = {"expect": "grounded", "facts": ["좋음", "7"]}
    assert judge(item, "내일 대구는 초미세먼지가 좋다고 해! 😊")[0]
    assert not judge({"expect": "grounded", "facts": ["-4도", "3도"]}, "겨울이라서 추울 거야!")[0]


def test_reply_prompt_puts_tool_results_ahead_of_earlier_refusals():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app.agent import TOOL_RESULT_RULE, system_prompt
    from app.persona import DEFAULT_CHARACTER

    now = datetime(2026, 12, 14, 16, 9, tzinfo=ZoneInfo("Asia/Seoul"))
    with_tool = system_prompt(DEFAULT_CHARACTER, now, "서울", [], None, ["서울 내일 날씨: 맑음"])
    without_tool = system_prompt(DEFAULT_CHARACTER, now, "서울", [], None, [])
    assert TOOL_RESULT_RULE in with_tool
    assert TOOL_RESULT_RULE not in without_tool
