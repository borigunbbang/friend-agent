"""코드에 있는 도구 선택 지시문(app/router.py 의 ROUTER_TEMPLATE)을 Langfuse 프롬프트 router 버전 1로 만든다.

실행:
  python scripts/upload_prompts.py

- 버전 1에는 production 과 staging 라벨을 붙인다. 서비스는 ENV 가 production 이면 production, 그 밖에는 staging 을 가져온다.
- 이미 router 프롬프트가 있으면 새 버전을 만들지 않는다. 내용을 바꾸려면 Langfuse > Prompts > router 에서 New version 을 만든다.
- 키는 .env 에서 읽고 출력하지 않는다.
근거 문서: https://langfuse.com/docs/prompt-management/get-started
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_dotenv  # noqa: E402
from app.router import ROUTER_PROMPT_NAME, ROUTER_TEMPLATE  # noqa: E402


def main():
    load_dotenv(ROOT / ".env")
    from langfuse import Langfuse

    lf = Langfuse()
    existing = lf.api.prompts.list(name=ROUTER_PROMPT_NAME).data
    if existing:
        meta = existing[0]
        print(f"{ROUTER_PROMPT_NAME}: 이미 있습니다. 버전 {meta.versions}, 라벨 {meta.labels}. 새 버전을 만들지 않았습니다.")
        return
    prompt = lf.create_prompt(name=ROUTER_PROMPT_NAME, prompt=ROUTER_TEMPLATE, type="text",
                              labels=["production", "staging"], commit_message="코드의 router_prompt 를 옮긴 버전 1")
    print(f"{ROUTER_PROMPT_NAME}: 버전 {prompt.version} 을 만들었습니다. 라벨 {prompt.labels}")


if __name__ == "__main__":
    main()
