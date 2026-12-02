"""LLM 호출. OpenAI 호환 채팅 API 하나만 쓴다(vLLM 로컬 서버, 또는 다른 호환 서버).

환경 변수
- AGENT_LLM_BASE_URL   기본 http://127.0.0.1:8011/v1 (GPU 서버의 vLLM)
- AGENT_LLM_MODEL      기본 Qwen/Qwen3-14B
- AGENT_LLM_API_KEY    기본 'local' (vLLM은 키를 보지 않는다)
- AGENT_THINKING       on / off / 비움(서버 기본값). Qwen3는 chat_template_kwargs.enable_thinking으로 켜고 끈다.
- AGENT_LLM_TIMEOUT    초, 기본 120

모든 단계는 JSON 스키마를 지정해 받는다(vLLM의 guided decoding). 서버가 스키마를 못 받으면 본문에서 JSON을 찾아 읽는다.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Protocol


class LLMError(RuntimeError):
    pass


class JsonLLM(Protocol):
    def json(self, system: str, user: str, schema: dict, name: str) -> dict: ...


@dataclass
class CallLog:
    name: str
    seconds: float
    in_tokens: int | None
    out_tokens: int | None


@dataclass
class OpenAICompatLLM:
    base_url: str = field(default_factory=lambda: os.environ.get("AGENT_LLM_BASE_URL", "http://127.0.0.1:8011/v1"))
    model: str = field(default_factory=lambda: os.environ.get("AGENT_LLM_MODEL", "Qwen/Qwen3-14B"))
    api_key: str = field(default_factory=lambda: os.environ.get("AGENT_LLM_API_KEY", "local"))
    thinking: bool | None = field(default_factory=lambda: {"on": True, "off": False}.get(os.environ.get("AGENT_THINKING", "").strip().lower()))
    timeout: float = field(default_factory=lambda: float(os.environ.get("AGENT_LLM_TIMEOUT", "120")))
    # 출력 상한: 스키마 안에서 같은 항목을 끝없이 반복하는 모델(Gemma-3, EXAONE-4.0 스모크에서 확인)이 멈추도록 한다.
    # 생각(추론) 모드를 모델 기본값으로 두면 생각 글만 수천 토큰이 될 수 있어 16384로 둔다 (2026-12-02)
    max_tokens: int = field(default_factory=lambda: int(os.environ.get("AGENT_LLM_MAX_TOKENS", "16384")))
    calls: list[CallLog] = field(default_factory=list)

    def __post_init__(self) -> None:
        from openai import OpenAI

        self._client = OpenAI(base_url=self.base_url, api_key=self.api_key, timeout=self.timeout)

    def json(self, system: str, user: str, schema: dict, name: str) -> dict:
        extra: dict = {}
        if self.thinking is not None:
            extra["chat_template_kwargs"] = {"enable_thinking": self.thinking}
        start = time.perf_counter()
        try:
            resp = self._client.chat.completions.create(
                model=self.model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                response_format={"type": "json_schema", "json_schema": {"name": name, "schema": schema, "strict": True}},
                temperature=0,
                max_tokens=self.max_tokens,
                extra_body=extra or None,
            )
        except Exception as exc:  # 서버·네트워크 오류는 한 종류로 올린다
            raise LLMError(f"{name}: LLM 호출 실패 ({type(exc).__name__}: {exc})") from exc
        usage = getattr(resp, "usage", None)
        self.calls.append(
            CallLog(name, round(time.perf_counter() - start, 3), getattr(usage, "prompt_tokens", None), getattr(usage, "completion_tokens", None))
        )
        return parse_json(resp.choices[0].message.content or "", name)


_THINK = re.compile(r"<think>.*?</think>", re.S)


def parse_json(text: str, name: str = "") -> dict:
    """생각 블록과 코드 울타리를 걷어내고 첫 JSON 객체를 읽는다."""
    text = _THINK.sub("", text).strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        out = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise LLMError(f"{name}: JSON을 찾지 못함: {text[:200]}")
        try:
            out = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise LLMError(f"{name}: JSON을 읽지 못함: {exc}") from exc
    if not isinstance(out, dict):
        raise LLMError(f"{name}: JSON 객체가 아님")
    return out


def obj(properties: dict, required: list[str] | None = None) -> dict:
    """strict JSON 스키마용 객체 (모든 칸 필수, 추가 칸 금지)."""
    return {"type": "object", "properties": properties, "required": required or list(properties), "additionalProperties": False}


def arr(items: dict) -> dict:
    return {"type": "array", "items": items}


STR = {"type": "string"}
NUM_OR_NULL = {"type": ["number", "null"]}
INT_OR_NULL = {"type": ["integer", "null"]}


def enum(*values: str) -> dict:
    return {"type": "string", "enum": list(values)}
