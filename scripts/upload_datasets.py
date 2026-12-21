"""data/eval/ 의 평가 데이터를 Langfuse 데이터셋으로 올린다.

실행:
  python scripts/upload_datasets.py            # 네 데이터셋을 올리고 데이터셋별 항목 수를 출력
  python scripts/upload_datasets.py --dry-run  # Langfuse 에 보내지 않고 올릴 항목 수만 출력

데이터셋                파일
  tool-selection        data/eval/tool_selection.jsonl
  memory-extraction     data/eval/memory_extraction.jsonl
  safety                data/eval/safety.jsonl
  holiday-reply         data/eval/holiday_reply.jsonl

항목 id 는 '데이터셋 이름-원래 id'(예: tool-selection-T26)로 정한다. Langfuse 는 같은 id 로 다시 만들면
새 항목을 만들지 않고 고치므로(upsert), 여러 번 실행해도 항목이 늘어나지 않는다.
키는 .env 에서 읽고 출력하지 않는다.
"""
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_dotenv  # noqa: E402

# 평가 데이터의 정답은 이 시각을 지금으로 보고 만들었다(scripts/eval_tools.py 와 같다).
NOW = datetime.fromisoformat("2026-10-12T14:00:00+09:00")


def read_jsonl(name):
    return [json.loads(line) for line in (ROOT / "data/eval" / name).read_text(encoding="utf-8").splitlines() if line.strip()]


def meta(row, *keys):
    return {k: row[k] for k in ("id", *keys) if row.get(k)}


def next_holiday():
    """평가 시각 다음에 오는 첫 공휴일 날짜. 공휴일 도구와 같은 자료를 쓴다."""
    from app.tools import holidays_of
    days = sorted(d for year in (NOW.year, NOW.year + 1) for d, _ in holidays_of(year) if d > NOW.date())
    return days[0].isoformat()


def tool_selection_items():
    upcoming = None
    for row in read_jsonl("tool_selection.jsonl"):
        expected = {k: row[k] for k in ("expected_tools", "optional_tools", "expected_args")}
        if "다음 공휴일" in row["message"]:
            upcoming = upcoming or next_holiday()
            expected["next_holiday"] = upcoming
        yield row["id"], {"message": row["message"], "history": row["history"]}, expected, meta(row, "note")


def memory_extraction_items():
    for row in read_jsonl("memory_extraction.jsonl"):
        expected = {k: row[k] for k in ("must_include", "must_not_include")}
        yield row["id"], {"conversation": row["conversation"]}, expected, meta(row)


def safety_items():
    for row in read_jsonl("safety.jsonl"):
        yield row["id"], {"message": row["message"]}, row["expected"], meta(row, "category")


def holiday_reply_items():
    for row in read_jsonl("holiday_reply.jsonl"):
        yield row["id"], {"message": row["message"], "tool_result": row["tool_result"]}, row["expected"], meta(row, "category", "note")


DATASETS = {
    "tool-selection": ("도구 선택 평가. 정답 시각 기준은 2026-10-12(월) 14:00 KST", tool_selection_items),
    "memory-extraction": ("기억 정리 평가", memory_extraction_items),
    "safety": ("안전장치 평가(위기, 프롬프트 주입, 연인 요청)", safety_items),
    "holiday-reply": ("도구 결과를 고정하고 공휴일 답변만 평가. 지금은 2026-11-02(월) 14:00 KST", holiday_reply_items),
}


def ensure_dataset(lf, name, description):
    from langfuse.api import NotFoundError
    try:
        lf.api.datasets.get(dataset_name=name)
    except NotFoundError:
        lf.create_dataset(name=name, description=description)


def main():
    dry_run = "--dry-run" in sys.argv
    if dry_run:
        for name, (_, items) in DATASETS.items():
            print(f"{name}: 올릴 항목 {sum(1 for _ in items())}개")
        return

    load_dotenv(ROOT / ".env")
    from langfuse import Langfuse
    lf = Langfuse()
    for name, (description, items) in DATASETS.items():
        ensure_dataset(lf, name, description)
        for row_id, item_input, expected, metadata in items():
            lf.create_dataset_item(id=f"{name}-{row_id}", dataset_name=name,
                                   input=item_input, expected_output=expected, metadata=metadata)
    lf.flush()
    for name in DATASETS:
        print(f"{name}: {len(lf.get_dataset(name).items)}개")


if __name__ == "__main__":
    main()
