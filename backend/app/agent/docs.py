"""가이드북 조각과 쪽 종류. 쪽 종류는 장 이름과 제목에서 정한다(쪽 번호를 박지 않는다).

쪽 종류
- 고시: 생물학제제·소분자제제 급여기준 고시문 장의 약·질환별 쪽
- 체크리스트: 투여 전 체크리스트 (검사 하한, 금기 등 안전 조건)
- 투약간격: 투약 일정, 처방 기간
- 재투여: 중단 후 다시 투여하는 기준
- 모니터링: 검사 급여 기준 (분변 칼프로텍틴, MRI, TDM 등)
- 약 설명: 「염증성장질환의 치료」 장
- 기타: 표지, 목차 등
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from app.rag.types import Passage

KINDS = ("고시", "체크리스트", "투약간격", "재투여", "모니터링", "약 설명", "기타")


def default_corpus_path() -> Path:
    return Path(__file__).resolve().parents[3] / "data" / "RAG" / "IBD_insurance_guide_2024.jsonl"


def load_passages(path: Path | None = None) -> tuple[Passage, ...]:
    """임베딩 없는 코퍼스 파일을 읽는다(검색에 임베딩을 쓰지 않는다)."""
    path = path or default_corpus_path()
    out: list[Passage] = []
    with path.open(encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            r = json.loads(line)
            page = r.get("page")
            out.append(
                Passage(
                    id=str(r.get("id") or f"line-{line_no}"),
                    page=page if isinstance(page, int) else None,
                    section=str(r.get("section") or ""),
                    title=str(r.get("title") or ""),
                    text=str(r.get("text") or "").strip(),
                    drugs=tuple(str(x) for x in r.get("drugs") or []),
                    disease=tuple(str(x) for x in r.get("disease") or []),
                    source_title=str(r.get("source_title") or ""),
                )
            )
    return tuple(out)


def kind_of(p: Passage) -> str:
    title, section = p.title, p.section
    if "체크리스트" in title:
        return "체크리스트"
    if "재투여" in title or "재투여" in section:
        return "재투여"
    if "투약간격" in title:
        return "투약간격"
    if "고시" in section:
        return "고시" if p.drugs and len(p.drugs) <= 2 else "기타"
    if "모니터링" in section:
        return "모니터링"
    if "치료" in section:
        return "약 설명"
    return "기타"


def route_of(p: Passage) -> str:
    """고시 쪽의 투여 경로. 제목에 'IV/SC'면 둘 다, 'SC'면 피하, 표시가 없으면 빈 문자열."""
    if re.search(r"IV\s*/\s*SC", p.title):
        return "IV/SC"
    if re.search(r"(?<![A-Za-z])SC(?![A-Za-z])", p.title):
        return "SC"
    return ""


@dataclass(frozen=True)
class Doc:
    """조각 + 미리 계산한 종류·경로."""

    passage: Passage
    kind: str
    route: str

    @property
    def page(self) -> int | None:
        return self.passage.page


class Guide:
    """가이드북 전체. 메타데이터로 거르기, 관련 쪽 따라가기."""

    def __init__(self, passages: tuple[Passage, ...]) -> None:
        self.docs = tuple(Doc(p, kind_of(p), route_of(p)) for p in passages)
        self.by_id = {d.passage.id: d for d in self.docs}
        self.pages = {d.page for d in self.docs if d.page is not None}
        # 같은 약에 경로 표시(SC) 쪽이 따로 있으면, 표시 없는 고시 쪽은 정맥(IV)으로 본다
        self._has_sc = {drug for d in self.docs if d.kind == "고시" and d.route == "SC" for drug in d.passage.drugs}

    def route(self, d: Doc) -> str:
        if d.route:
            return d.route
        if d.kind == "고시" and any(x in self._has_sc for x in d.passage.drugs):
            return "IV"
        return ""

    def select(
        self,
        *,
        drugs: tuple[str, ...] = (),
        diseases: tuple[str, ...] = (),
        kinds: tuple[str, ...] = (),
        route: str = "",
        untagged: bool = True,
    ) -> list[Doc]:
        """메타데이터 필터. 약·질환 표시가 없는 쪽(모니터링, 재투여 등)은 untagged=True면 남긴다."""
        out: list[Doc] = []
        for d in self.docs:
            p = d.passage
            if kinds and d.kind not in kinds:
                continue
            if not (p.drugs or p.disease):
                if untagged:
                    out.append(d)
                continue
            if drugs and p.drugs and not set(drugs) & set(p.drugs):
                continue
            if diseases and p.disease and not set(diseases) & set(p.disease):
                continue
            if route and d.kind == "고시" and self.route(d) not in ("", "IV/SC", route):
                continue
            out.append(d)
        return out

    def related(self, docs: list[Doc], *, retreat: bool = False) -> list[Doc]:
        """고시 쪽에서 같은 약의 체크리스트, 투약간격 쪽으로 따라간다. retreat=True면 재투여 쪽도.

        가이드북이 '고시 → 투여 전 체크리스트 → 투약간격'으로 나뉘어 있어서, 고시 쪽만 보면
        검사 하한 같은 안전 조건을 놓친다(위험 오답의 원인).
        """
        have = {d.passage.id for d in docs}
        out: list[Doc] = []
        for d in docs:
            if d.kind != "고시":
                continue
            drugs, dis = set(d.passage.drugs), set(d.passage.disease)
            for e in self.docs:
                if e.passage.id in have:
                    continue
                if e.kind not in ("체크리스트", "투약간격") and not (retreat and e.kind == "재투여"):
                    continue
                if e.passage.drugs and not drugs & set(e.passage.drugs):
                    continue
                if e.kind == "체크리스트" and e.passage.disease and dis and not dis & set(e.passage.disease):
                    continue
                if e.kind == "투약간격" and len(e.passage.drugs) > 6:
                    continue
                have.add(e.passage.id)
                out.append(e)
        return out

    def checklists_for(self, drug: str, disease: str | None = None) -> list[Doc]:
        return [
            d
            for d in self.docs
            if d.kind == "체크리스트"
            and drug in d.passage.drugs
            and (not disease or not d.passage.disease or disease in d.passage.disease)
        ]

    def coverage_drugs(self, disease: str) -> list[str]:
        """그 질환에 고시 쪽이 있는 약(급여 기준이 정해진 약) 목록. 가이드북 순서."""
        out: list[str] = []
        for d in self.docs:
            if d.kind == "고시" and disease in d.passage.disease:
                for drug in d.passage.drugs:
                    if drug not in out:
                        out.append(drug)
        return out
