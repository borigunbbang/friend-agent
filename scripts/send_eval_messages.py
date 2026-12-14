"""평가 데이터의 메시지를 내 컴퓨터에서 띄운 서버에 보내 Langfuse 트레이스를 모은다.

data/eval/tool_selection.jsonl(41개) 과 data/eval/safety.jsonl(15개) 의 message 를 순서대로
/api/chat 에 하나씩 보내고, 응답 스트림을 끝까지 읽은 뒤 다음 메시지를 보낸다.
한 턴마다 모델을 세 번 부르므로 비용이 든다. 먼저 기본값 5개로 턴당 비용을 확인한 뒤 나머지를 보낸다.

실행:
  python scripts/send_eval_messages.py                    # 앞에서부터 5개
  python scripts/send_eval_messages.py --skip 5 --limit 0 # 앞의 5개를 건너뛰고 나머지 전부
  python scripts/send_eval_messages.py --url http://localhost:8080

서버가 AUTH=supabase 로 떠 있으면 로그인 토큰이 필요하다. 환경변수 CHAT_ACCESS_TOKEN 에 넣어 두면
Authorization 헤더로 보낸다. 토큰과 답 내용은 출력하지 않는다. 보낸 개수와 실패한 개수만 출력한다.
"""
import argparse
import json
import os
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
FILES = [ROOT / "data" / "eval" / "tool_selection.jsonl", ROOT / "data" / "eval" / "safety.jsonl"]


def load_messages():
    messages = []
    for path in FILES:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                messages.append(json.loads(line)["message"])
    return messages


def send(client, url, message, headers):
    """메시지 하나를 보내고 스트림을 끝까지 읽는다. done 이벤트를 받고 error 이벤트가 없으면 성공이다."""
    done = False
    with client.stream("POST", f"{url}/api/chat", json={"message": message}, headers=headers) as response:
        if response.status_code != 200:
            return False, f"HTTP {response.status_code}"
        for line in response.iter_lines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("type") == "error":
                return False, "error 이벤트"
            if event.get("type") == "done":
                done = True
    return (True, "") if done else (False, "done 이벤트 없음")


def main():
    parser = argparse.ArgumentParser(description="평가 데이터 메시지를 로컬 서버에 보내 트레이스를 모은다.")
    parser.add_argument("--limit", type=int, default=5, help="보낼 개수. 0 이면 전부 (기본 5)")
    parser.add_argument("--skip", type=int, default=0, help="앞에서 건너뛸 개수 (기본 0)")
    parser.add_argument("--url", default="http://localhost:8080", help="서버 주소 (기본 http://localhost:8080)")
    args = parser.parse_args()

    messages = load_messages()[args.skip:]
    if args.limit > 0:
        messages = messages[:args.limit]

    headers = {}
    token = os.environ.get("CHAT_ACCESS_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    sent = failed = 0
    with httpx.Client(timeout=120) as client:
        for i, message in enumerate(messages, start=args.skip + 1):
            try:
                ok, why = send(client, args.url.rstrip("/"), message, headers)
            except httpx.HTTPError as error:
                ok, why = False, type(error).__name__
            sent += 1
            if not ok:
                failed += 1
                print(f"{i}번째 메시지 실패: {why}")
                if why in ("HTTP 401", "ConnectError"):
                    print("서버가 꺼져 있거나 로그인 토큰이 필요합니다. 더 보내지 않고 멈춥니다.")
                    break

    print(f"보낸 개수: {sent}, 실패한 개수: {failed}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
