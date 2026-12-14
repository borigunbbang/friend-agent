"""Langfuse 관측(트레이스)을 한곳에 모아 둔다.

한 턴(메시지 하나)은 트레이스 chat-turn 하나로 남고, 그 안의 단계는 아래 관찰 단위로 남는다.
  safety(span), choose-tools(generation), tool:<도구 이름>(span), reply(generation),
  memory-update(generation), memory-summary(generation)
앱을 열 때 먼저 말 걸기는 트레이스 greeting 하나로 남는다.

- LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY 가 없으면 계측을 끄고, 아래 함수는 아무것도 하지 않는다.
- 대화 원문은 접근 권한이 걸린 Langfuse 에만 보낸다. 보내기 전에 전화번호, 이메일, 카드 번호를 가린다.
  서버 로그(app/logs.py)에는 지금처럼 원문을 남기지 않는다.
- run_turn 은 이벤트를 하나씩 내보내는 제너레이터이고, 스트리밍 중에는 이벤트마다 다른 스레드에서 이어서 실행될 수 있다.
  그래서 "지금 실행 중인 관찰 단위"에 기대는 자동 중첩 대신, 트레이스의 루트를 객체로 들고 다니며 자식을 직접 만든다.
- 트레이스 속성(사용자, 세션, 환경, 버전, 태그, metadata)도 같은 이유로 Trace 가 들고 다닌다.
  propagate_attributes 는 같은 스레드에서 그 블록 안에 만든 관찰 단위에만 붙으므로, 자식을 만들 때마다 그 자리에서 감싼다.

근거 문서(Langfuse Python SDK v5):
  https://langfuse.com/docs/observability/sdk/instrumentation
  https://langfuse.com/docs/observability/sdk/advanced-features
  https://langfuse.com/docs/observability/features/masking
  https://langfuse.com/docs/observability/sdk/instrumentation#add-attributes-to-observations (propagate_attributes)
"""
import hashlib
import os
import re
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.logs import log

_client = None
_base = {}  # 모든 트레이스에 붙는 속성: 환경, 버전(리비전), 커밋. init(settings) 가 채운다.
SESSION_TZ = ZoneInfo("Asia/Seoul")  # 세션은 한국 날짜 기준 하루

# 보내기 전에 가릴 패턴. 카드 번호를 전화번호보다 먼저 가린다(숫자가 더 길다).
MASKS = [
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[이메일]"),
    (re.compile(r"\b(?:\d{4}[- ]?){3}\d{4}\b"), "[카드번호]"),
    (re.compile(r"\b01[016789][- ]?\d{3,4}[- ]?\d{4}\b"), "[전화번호]"),
    (re.compile(r"\b0\d{1,2}-\d{3,4}-\d{4}\b"), "[전화번호]"),
]


def mask_text(text):
    for pattern, label in MASKS:
        text = pattern.sub(label, text)
    return text


def mask(*, data, **kwargs):
    """Langfuse 로 보내는 입력, 출력, metadata 안의 글자를 모두 훑어 민감한 패턴을 가린다."""
    if isinstance(data, str):
        return mask_text(data)
    if isinstance(data, dict):
        return {k: mask(data=v) for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [mask(data=v) for v in data]
    return data


def init(settings=None):
    """키가 있으면 Langfuse 클라이언트를 만든다. 키가 없으면 계측을 끈다. 앱 시작 때 한 번 부른다."""
    global _client, _base, _ab_test
    if settings is not None:
        _ab_test = bool(getattr(settings, "ab_test", False))
        # environment 는 소문자, 숫자, -, _ 만 받는다(SDK 제약). 커밋은 짧은 값이라 metadata 에 넣는다.
        _base = {"environment": settings.env.lower(), "version": settings.revision,
                 "metadata": {"commit": settings.commit}}
    if not (os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip() and os.environ.get("LANGFUSE_SECRET_KEY", "").strip()):
        _client = None
        log("INFO", "Langfuse 키가 없어 계측을 끕니다.")
        return None
    from langfuse import Langfuse
    from langfuse.span_filter import is_langfuse_span

    # should_export_span: Anthropic SDK 처럼 라이브러리가 스스로 만드는 OpenTelemetry 기록은 보내지 않는다.
    # 보내면 모델 호출이 generation 과 따로 한 번 더 남아 토큰과 비용이 두 배로 잡힌다.
    _client = Langfuse(should_export_span=is_langfuse_span, mask=mask)
    log("INFO", "Langfuse 계측을 켭니다.", base_url=os.environ.get("LANGFUSE_BASE_URL", "https://cloud.langfuse.com"))
    return _client


def enabled():
    return _client is not None


def client():
    """평가 스크립트처럼 SDK 를 직접 써야 할 때 쓰는 Langfuse 클라이언트. 계측이 꺼져 있으면 None."""
    return _client


# ── 프롬프트 관리 ───────────────────────────────────────────────────
# 근거 문서(Langfuse Python SDK v5):
#   https://langfuse.com/docs/prompt-management/get-started
#   https://langfuse.com/docs/prompt-management/features/guaranteed-availability (fallback)
#   https://langfuse.com/docs/prompt-management/features/link-to-traces
PROMPT_FETCH_TIMEOUT = 3  # 초. Langfuse 에 닿지 않을 때 첫 답이 오래 멈추지 않게 짧게 둔다


def prompt_label():
    """ENV 가 production 이면 production 라벨, 그 밖(local, staging 등)에는 staging 라벨을 가져온다."""
    return "production" if _base.get("environment") == "production" else "staging"


# ── A/B 테스트 ──────────────────────────────────────────────────────
# 근거 문서: https://langfuse.com/docs/prompt-management/features/a-b-testing
# 요청마다 무작위로 고르면 한 사용자의 대화 도중에 지시문이 바뀌므로, 사용자 ID 로 그룹을 정한다.
AB_SPLIT = 50  # user_id 해시값(0~99)이 이보다 작으면 a, 아니면 b. B 그룹을 10%로 시작하려면 90
AB_LABELS = ("prod-a", "prod-b")
_ab_test = False


def ab_variant(uid):
    """AB_TEST 가 켜져 있으면 사용자의 그룹 'a' 또는 'b', 꺼져 있으면 None. 같은 사용자는 늘 같은 그룹이다."""
    if not (_ab_test and uid):
        return None
    bucket = int(hashlib.sha256(str(uid).encode("utf-8")).hexdigest(), 16) % 100
    return "a" if bucket < AB_SPLIT else "b"


def ab_label(variant):
    """그룹에 맞는 프롬프트 라벨(prod-a, prod-b). 그룹이 없으면 None 이라 ENV 에 맞는 라벨을 쓴다."""
    return f"prod-{variant}" if variant else None


def get_prompt(name, fallback, label=None):
    """Langfuse 프롬프트 관리에서 텍스트 프롬프트를 가져온다.

    SDK 는 가져온 프롬프트를 캐시에 두고(기본 60초) 다시 쓴다. 가져오지 못하면 fallback(코드에 남겨 둔 문장)으로
    만든 프롬프트를 돌려주고, 이때 is_fallback 이 True 다. 계측이 꺼져 있으면 None 을 돌려준다.
    A/B 라벨(prod-a, prod-b)을 가져오지 못하면 production 라벨로 한 번 더 가져온다.
    """
    if not _client:
        return None
    try:
        prompt = _fetch_prompt(name, fallback, label or prompt_label())
        if label in AB_LABELS and getattr(prompt, "is_fallback", False):
            log("WARNING", "A/B 라벨 프롬프트가 없어 production 라벨 사용", prompt=name, label=label)
            prompt = _fetch_prompt(name, fallback, "production")
        return prompt
    except Exception as error:  # 프롬프트 때문에 답이 실패하면 안 된다
        log("WARNING", "Langfuse 프롬프트 가져오기 실패, 코드 기본 문장 사용", prompt=name, error=type(error).__name__)
        return None


def _fetch_prompt(name, fallback, label):
    return _client.get_prompt(name, label=label, type="text", fallback=fallback,
                              max_retries=1, fetch_timeout_seconds=PROMPT_FETCH_TIMEOUT)


def link_prompt(prompt):
    """지금 실행 중인 generation 에 가져온 프롬프트를 연결해, 트레이스에서 이름과 버전이 보이게 한다.

    코드 기본 문장(fallback)으로 만든 프롬프트는 Langfuse 에 있는 버전이 아니므로 연결하지 않는다.
    """
    if not (_client and prompt) or getattr(prompt, "is_fallback", False):
        return
    try:
        _client.update_current_generation(prompt=prompt)
    except Exception as error:  # 계측 때문에 답이 실패하면 안 된다
        log("WARNING", "Langfuse 프롬프트 연결 실패", error=type(error).__name__)


def flush():
    if _client:
        _client.flush()


class _Nothing:
    """계측이 꺼져 있을 때 관찰 단위 대신 쓰는 빈 객체."""

    def update(self, **kwargs):
        return self

    def end(self, **kwargs):
        return self

    def start_observation(self, **kwargs):
        return self

    def start_as_current_observation(self, **kwargs):
        return nullcontext(self)


NOTHING = _Nothing()


def _attrs(name, uid):
    """트레이스 하나에 붙일 속성. user_id 는 로그인으로 확인한 ID(이메일 아님), 세션은 사용자 + 한국 날짜."""
    attrs = {"trace_name": name, **_base, "metadata": dict(_base.get("metadata", {}))}
    if uid:
        attrs["user_id"] = str(uid)
        attrs["session_id"] = f"{uid}-{datetime.now(SESSION_TZ).date().isoformat()}"
    return attrs


def _propagate(attrs):
    if not attrs:
        return nullcontext()
    from langfuse import propagate_attributes

    return propagate_attributes(**attrs)


class Trace:
    """트레이스 하나. 루트 관찰 단위와 트레이스 속성을 들고 다니며 자식 관찰 단위를 직접 만든다."""

    def __init__(self, root, attrs=None):
        self.root = root
        self.attrs = attrs or {}

    @property
    def trace_id(self):
        return getattr(self.root, "trace_id", None)

    @contextmanager
    def step(self, name, as_type="span", **fields):
        """이벤트를 내보내지 않는(yield 가 없는) 구간을 자식 관찰 단위로 감싼다.

        구간 안에서는 이 관찰 단위가 '지금 실행 중'이 되므로, LLM 클래스가 update_current_generation 으로
        모델 이름과 토큰을 적어 넣을 수 있다.
        """
        with _propagate(self.attrs), self.root.start_as_current_observation(name=name, as_type=as_type, **fields) as obs:
            yield obs

    def start(self, name, as_type="span", **fields):
        """중간에 이벤트를 내보내는 구간(답 스트리밍)용. 끝날 때 end() 를 직접 부른다."""
        with _propagate(self.attrs):
            return self.root.start_observation(name=name, as_type=as_type, **fields)

    def tag(self, tags=(), **metadata):
        """턴 도중에 알게 된 태그와 metadata(고른 도구, 확신도 등)를 더한다.

        이후 만드는 자식에 붙고, 아직 열려 있는 루트에도 바로 적는다. metadata 값은 200자 이하의 짧은 값만 넣는다.
        """
        if not self.attrs:
            return
        self.attrs["tags"] = sorted(set(self.attrs.get("tags", [])) | set(tags))
        self.attrs["metadata"] = {**self.attrs.get("metadata", {}), **{k: str(v) for k, v in metadata.items()}}
        try:
            from opentelemetry import trace as otel_trace

            # propagate_attributes 는 '지금 실행 중인' 관찰 단위에도 속성을 적는다. 루트를 잠시 실행 중으로 만든다.
            with otel_trace.use_span(self.root._otel_span, end_on_exit=False), _propagate(self.attrs):
                pass
        except Exception as error:  # 계측 때문에 답이 실패하면 안 된다
            log("WARNING", "Langfuse 속성 기록 실패", error=type(error).__name__)

    def update(self, **fields):
        self.root.update(**fields)

    def end(self):
        """루트를 닫고 버퍼를 보낸다. Cloud Run 은 응답이 끝나면 CPU 를 거의 주지 않으므로 응답을 닫기 전에 부른다."""
        self.root.end()
        flush()


NO_TRACE = Trace(NOTHING)


def start_trace(name, uid=None, as_type="span", **fields):
    """새 트레이스를 시작한다. 지금 실행 중인 관찰 단위와 상관없는 루트로 만든다."""
    if not _client:
        return NO_TRACE
    attrs = _attrs(name, uid)
    with _propagate(attrs):
        root = _client.start_observation(name=name, as_type=as_type, **fields)
    return Trace(root, attrs)


@contextmanager
def current_trace(name, uid=None, as_type="span", **fields):
    """제너레이터가 아닌 함수(greet)를 트레이스 하나로 감싼다. 끝나면 flush 한다."""
    if not _client:
        yield NOTHING
        return
    try:
        with _propagate(_attrs(name, uid)), \
                _client.start_as_current_observation(name=name, as_type=as_type, **fields) as root:
            yield root
    finally:
        flush()


def score(trace_id, name, value, comment=None):
    """트레이스에 BOOLEAN 점수(0 또는 1)를 남긴다. 보냈으면 True. 키나 트레이스 ID 가 없으면 건너뛴다.

    점수 ID 를 '트레이스ID-점수이름'으로 고정해, 같은 답에 다시 누르면 새로 쌓이지 않고 덮어쓴다.
    점수에는 트레이스의 자동 마스킹이 적용되지 않으므로 comment 는 직접 가린다.
    근거 문서: https://langfuse.com/docs/evaluation/evaluation-methods/scores-via-sdk
    """
    if not (_client and trace_id):
        return False
    try:
        # environment: 트레이스와 같은 환경으로 보낸다. 생략하면 클라이언트 기본값(default)이 들어가
        # local, staging 트레이스 화면에서 점수가 보이지 않는다.
        _client.create_score(score_id=f"{trace_id}-{name}", trace_id=trace_id, name=name, value=float(value),
                             data_type="BOOLEAN", comment=mask_text(comment) if comment else None,
                             environment=_base.get("environment"))
        _client.flush()  # Cloud Run 은 응답을 보낸 뒤 CPU 를 거의 주지 않는다. 응답 전에 보낸다
        return True
    except Exception as error:  # 점수 때문에 응답이 실패하면 안 된다
        log("WARNING", "Langfuse 점수 기록 실패", error=type(error).__name__)
        return False


def record_generation(model, messages, input_tokens, output_tokens, completion_start_time=None):
    """지금 실행 중인 generation 에 모델 이름, 보낸 메시지, 토큰 수를 적는다. LLM 클래스가 호출마다 부른다."""
    if not _client:
        return
    fields = {"model": model, "input": messages,
              "usage_details": {"input": int(input_tokens or 0), "output": int(output_tokens or 0)}}
    if completion_start_time:
        fields["completion_start_time"] = completion_start_time
    try:
        _client.update_current_generation(**fields)
    except Exception as error:  # 계측 때문에 답이 실패하면 안 된다
        log("WARNING", "Langfuse 기록 실패", error=type(error).__name__)


def now():
    return datetime.now(timezone.utc)
