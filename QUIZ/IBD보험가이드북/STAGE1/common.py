"""STAGE1 스크립트들이 같이 쓰는 작은 도구 (2026-11-30 정리).

여러 파일에 똑같이 복사돼 있던 함수를 한곳에 모았다. 표준 라이브러리만 쓴다
(.venv_cuda의 run_local_batch.py, 시스템 python3로 도는 분석 스크립트에서도 import되도록).
API 클라이언트는 함수 안에서만 openai·anthropic·eval_a를 불러온다.

  read_jsonl(p)                  → 줄마다 dict인 list. 파일이 없으면 오류 (missing_ok=True면 [])
  read_jsonl_by_id(p)            → {id: 줄}. 파일이 없으면 {}
  strip_think(text)              → Qwen3 출력에서 생각 부분(<think>…</think>)을 뗀 답
  openai_output_text(body)       → OpenAI Responses 응답(배치 결과 body)에서 글자만
  openai_client()·anthropic_client()   키는 eval_a.load_env()에서 (.env 우선)
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

_THINK = re.compile(r"<think>.*?</think>", re.S)


def read_jsonl(path: Path | str, *, missing_ok: bool = False) -> list[dict]:
    path = Path(path)
    if missing_ok and not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def read_jsonl_by_id(path: Path | str) -> dict:
    return {r["id"]: r for r in read_jsonl(path, missing_ok=True)}


def strip_think(text: str) -> str:
    """Qwen3 채팅 틀은 '<think>'를 프롬프트 쪽에 넣으므로 출력에는 닫는 '</think>'만 있다.
    그래서 마지막 '</think>' 뒤만 답으로 본다(여는 태그가 있어도 같은 결과)."""
    return (text.rsplit("</think>", 1)[-1] if "</think>" in text else _THINK.sub("", text)).strip()


def openai_output_text(body: dict) -> str:
    """eval_a.openai_text와 같은 규칙으로 응답 본문에서 글자를 꺼낸다."""
    if isinstance(body.get("output_text"), str):
        return body["output_text"]
    return "".join(part.get("text", "") for item in body.get("output", []) if item.get("type") == "message"
                   for part in item.get("content", []) if part.get("type") in ("output_text", "text"))


def _key(name: str) -> str:
    import eval_a  # 늦게 불러옴: eval_a가 없는 환경에서도 이 모듈의 나머지는 쓸 수 있게
    key = eval_a.load_env().get(name, "")
    if not key:
        sys.exit(f"{name} 없음 (STAGE1/.env 또는 IBD보험가이드북/.env에 넣어 주세요)")
    return key


def openai_client(**kw):
    """kw는 OpenAI()에 그대로 (예: timeout=120, max_retries=3)."""
    from openai import OpenAI
    return OpenAI(api_key=_key("OPENAI_API_KEY"), **kw)


def anthropic_client(**kw):
    import anthropic
    return anthropic.Anthropic(api_key=_key("ANTHROPIC_API_KEY"), **kw)
