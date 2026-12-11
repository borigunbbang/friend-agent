"""테스트는 실제 AI를 부르지 않는다. 가짜 응답(fake)과 서버 메모리 저장소로 실행한다.

실제 AI 호출은 비용이 들고, 느리고, 같은 질문에도 답이 달라서 통과와 실패를 판정할 수 없다.
"""
import os

# Langfuse 키를 비워 둔다. .env 에 실제 키가 있어도 테스트 대화가 Langfuse 로 올라가지 않는다
# (.env 는 이미 있는 환경변수를 덮어쓰지 않는다). 기존 테스트는 "키가 없을 때 앱이 그대로 도는지"도 함께 확인한다.
os.environ.update({"LLM_PROVIDER": "fake", "LLM_API_KEY": "", "STORAGE": "memory", "AUTH": "none",
                   "LANGFUSE_PUBLIC_KEY": "", "LANGFUSE_SECRET_KEY": ""})
os.environ.setdefault("ENV", "test")
