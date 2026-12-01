"""4단계: 점검 (코드만, LLM 없음). 모든 답에 같은 규칙을 쓴다.

1. 답에 나온 숫자가 발췌나 질문에 있는가
2. 인용한 쪽이 실제로 받은 발췌에 있는가
3. 조건의 인용구가 발췌 원문에 있는가
4. 안전: 약을 '가능'으로 판정했으면 그 약의 투여 전 체크리스트를 봤는가
5. 근거 부족: 판단 단계가 근거가 모자란다고 했는가

고칠 수 있는 문제(4, 5)는 찾기 요청(Query)을 함께 돌려준다. 파이프라인은 이 요청으로 한 번만 더 찾는다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.agent import lexicon as L
from app.agent.docs import Guide
from app.agent.judge import YES, Judgment
from app.agent.retrieve import Evidence, Query

SAFETY = "안전: 체크리스트 미확인"
UNSUPPORTED_NUMBER = "발췌에 없는 숫자"
BAD_PAGE = "받지 않은 쪽 인용"
BAD_QUOTE = "원문에 없는 인용"
NEED_MORE = "근거 부족"


@dataclass
class Issue:
    kind: str
    detail: str
    fix: Query | None = None


def numbers(text: str) -> set[str]:
    out = set()
    for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text or ""):
        n = n.replace(",", "")
        if "." in n:
            n = n.rstrip("0").rstrip(".")
        out.add(n)
    return out


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def check(
    j: Judgment,
    evidence: Evidence,
    question: str,
    *,
    drugs: list[str],
    diseases: list[str],
    guide: Guide,
) -> list[Issue]:
    issues: list[Issue] = []
    allowed = numbers(evidence.raw()) | numbers(question) | {str(p) for p in evidence.pages}
    extra = sorted(numbers(j.answer) - allowed, key=lambda x: float(x))
    if extra:
        issues.append(Issue(UNSUPPORTED_NUMBER, ", ".join(extra)))
    bad = sorted({p for p in j.pages + [c.page for c in j.conditions if c.page is not None] if p not in evidence.pages})
    if bad:
        issues.append(Issue(BAD_PAGE, ", ".join(f"p.{p}" for p in bad)))
    raw = _squash(evidence.raw())
    for c in j.conditions:
        if c.quote and _squash(c.quote) not in raw:
            issues.append(Issue(BAD_QUOTE, c.quote[:60]))
    if j.verdict == YES:
        for drug in drugs:
            for dis in diseases or [None]:
                need = [d for d in guide.checklists_for(drug, dis) if d.page not in evidence.pages]
                if need:
                    issues.append(
                        Issue(
                            SAFETY,
                            f"{drug} 투여 전 체크리스트 p.{need[0].page}",
                            Query(f"{drug} 투여 전 체크리스트", (drug,), (dis,) if dis else (), ("체크리스트",), k=2),
                        )
                    )
    if not j.enough_evidence:
        for req in j.need_more[:3]:
            drug = L.normalize_drug(req.get("drug", "")) or ""
            dis = L.normalize_disease(req.get("disease", "")) or ""
            kind = req.get("kind", "검색")
            text = req.get("query") or " ".join(x for x in (drug, L.DISEASES.get(dis, ""), kind) if x)
            q = Query(
                text,
                (drug,) if drug else (),
                (dis,) if dis else (),
                () if kind == "검색" else (kind,),
                k=2,
            )
            issues.append(Issue(NEED_MORE, f"{kind} {drug} {dis}".strip(), q))
    return issues
