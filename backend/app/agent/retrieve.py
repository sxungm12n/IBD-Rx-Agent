"""근거 찾기 도구. 메타데이터로 거른 뒤, 남은 쪽 안에서 BM25 → 로컬 재랭커로 순위를 매긴다.

질문 임베딩(API)을 쓰지 않는다. 걸러진 쪽이 많으면 BM25로 먼저 줄이고, 재랭커는 RERANK_POOL개까지만 본다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from app.agent.docs import Doc, Guide
from app.rag.bm25_index import Bm25Index
from app.rag.types import Passage

RERANK_POOL = 30
# 첫 검색에서 받을 쪽 수. 필터(약 표시 없는 쪽 포함) → 재랭커 실험(2026-12-01, 380문항, API 없음)에서
# 핵심 쪽이 모두 들어온 비율이 k=5 0.97, k=8 1.00 (D형 제외 343문항)이라 8로 정함.
FIRST_K = 8


class Scorer(Protocol):
    def scored(self, question: str, passages: list[Passage]) -> list[tuple[Passage, float]]: ...


@dataclass(frozen=True)
class Query:
    """찾기 요청 하나. 비어 있는 칸은 거르지 않는다."""

    text: str
    drugs: tuple[str, ...] = ()
    diseases: tuple[str, ...] = ()
    kinds: tuple[str, ...] = ()
    route: str = ""
    k: int = FIRST_K


@dataclass
class Found:
    docs: list[Doc]
    query: Query
    pool: int  # 필터 뒤 남은 쪽 수
    widened: bool = False  # 필터로 하나도 안 남아 필터를 풀었는지


@dataclass
class Retriever:
    guide: Guide
    scorer: Scorer
    untagged: bool = True  # 약·질환 표시가 없는 쪽도 후보에 넣는다
    log: list[Found] = field(default_factory=list)

    def search(self, q: Query) -> Found:
        pool = self.guide.select(drugs=q.drugs, diseases=q.diseases, kinds=q.kinds, route=q.route, untagged=self.untagged)
        widened = False
        if not pool:
            pool = self.guide.select(kinds=q.kinds) or list(self.guide.docs)
            widened = True
        ranked = self._rank(q.text, pool)[: q.k]
        found = Found(ranked, q, len(pool), widened)
        self.log.append(found)
        return found

    def _rank(self, text: str, pool: list[Doc]) -> list[Doc]:
        if len(pool) > RERANK_POOL:
            bm25 = Bm25Index(tuple(d.passage for d in pool))
            keep = [i for i, _ in bm25.ranked(text, RERANK_POOL)]
            kept = set(keep)
            rest = [i for i in range(len(pool)) if i not in kept]  # BM25 점수 0인 쪽은 순서대로 채운다
            pool = [pool[i] for i in (keep + rest)[:RERANK_POOL]]
        by_id = {d.passage.id: d for d in pool}
        return [by_id[p.id] for p, _ in self.scorer.scored(text, [d.passage for d in pool])]


class Evidence:
    """한 질문(또는 하위 질문)에 모은 근거. 순서를 지키고 중복은 뺀다."""

    def __init__(self) -> None:
        self.docs: list[Doc] = []

    def add(self, docs: list[Doc]) -> int:
        have = {d.passage.id for d in self.docs}
        new = [d for d in docs if d.passage.id not in have]
        self.docs.extend(new)
        return len(new)

    @property
    def pages(self) -> set[int]:
        return {d.page for d in self.docs if d.page is not None}

    def text(self) -> str:
        blocks = []
        for i, d in enumerate(self.docs, start=1):
            p = d.passage
            blocks.append(
                f"[{i}] p.{p.page} · {d.kind} · {p.title}\n약제: {', '.join(p.drugs) or '없음'} / 질환: {', '.join(p.disease) or '없음'}\n{p.text}"
            )
        return "\n\n".join(blocks)

    def raw(self) -> str:
        return "\n".join(d.passage.text for d in self.docs)
