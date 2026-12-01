from __future__ import annotations

import asyncio
import threading

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.agent.llm import LLMError

router = APIRouter(prefix="/api/agent", tags=["agent"])

_lock = threading.Lock()
_agent = None


def _get_agent():
    global _agent
    with _lock:
        if _agent is None:
            from app.agent.pipeline import build_agent

            _agent = build_agent()
        return _agent


class AgentRequest(BaseModel):
    question: str = Field(min_length=2, max_length=2000)


def _run(question: str) -> dict:
    from app.agent.pipeline import to_dict

    agent = _get_agent()
    with _lock:  # 재랭커와 검색 기록은 요청 하나씩
        return to_dict(agent.run(question))


@router.post("/ask")
async def ask(body: AgentRequest) -> dict:
    try:
        return await asyncio.to_thread(_run, body.question.strip())
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
