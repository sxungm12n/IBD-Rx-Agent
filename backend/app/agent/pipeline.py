"""고정 단계 파이프라인: 이해 → (나누기) → 근거 찾기 → 판단 → 점검 → (한 번만 더 찾고 다시 판단) → 출력.

LLM 호출 수: 이해 1 + 하위 질문마다 판단 1~2. 하위 질문은 '여러 약 중 고르기'일 때만 생긴다.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from app.agent import lexicon as L
from app.agent.docs import Guide
from app.agent.frame import CHOICE_ALL, CHOICE_LISTED, CHOICE_NONE, Frame, understand
from app.agent.judge import DENY, NO, NOT_PATIENT, UNDECIDED, UNKNOWN, YES, Judgment, judge
from app.agent.llm import JsonLLM
from app.agent.retrieve import FIRST_K, Evidence, Query, Retriever
from app.agent.verify import SAFETY, Issue, check

RETREAT = re.compile(r"재투여|다시 투여|재시작|중단\s*후")


@dataclass
class Sub:
    """하위 질문. 여러 약 중 고르는 질문은 약마다 하나씩 만든다."""

    focus: str
    drugs: list[str]


@dataclass
class SubResult:
    sub: Sub
    judgment: Judgment
    issues: list[Issue]
    evidence_pages: list[int]
    evidence_ids: list[str]
    retried: bool


@dataclass
class AgentResult:
    question: str
    frame: Frame
    results: list[SubResult]
    answer: str
    seconds: float
    trace: list[dict] = field(default_factory=list)


class Agent:
    def __init__(self, guide: Guide, retriever: Retriever, llm: JsonLLM, *, k: int = FIRST_K, max_options: int = 12) -> None:
        self.guide, self.retriever, self.llm = guide, retriever, llm
        self.k, self.max_options = k, max_options

    # ---------------------------------------------------------------- 단계

    def run(self, question: str) -> AgentResult:
        start = time.perf_counter()
        frame = understand(question, self.llm)
        subs = self.plan(frame)
        results = [self.solve(question, frame, s) for s in subs]
        answer = compose(frame, results)
        trace = [
            {"검색": f.query.text, "약": list(f.query.drugs), "질환": list(f.query.diseases), "쪽 종류": list(f.query.kinds),
             "후보 수": f.pool, "필터 풂": f.widened, "쪽": [d.page for d in f.docs]}
            for f in self.retriever.log
        ]
        self.retriever.log.clear()
        return AgentResult(question, frame, results, answer, round(time.perf_counter() - start, 2), trace)

    def plan(self, frame: Frame) -> list[Sub]:
        if frame.choice == CHOICE_NONE:
            return [Sub("", frame.target_drugs)]
        if frame.choice == CHOICE_LISTED and frame.target_drugs:
            options = frame.target_drugs
        else:
            options = []
            for dis in frame.diseases or list(L.DISEASES):
                for drug in self.guide.coverage_drugs(dis):
                    if drug not in options:
                        options.append(drug)
        options = options[: self.max_options]
        return [Sub(f"{drug}에 대해서만 판단: {frame.ask or '이 약이 급여되는가'}", [drug]) for drug in options]

    def solve(self, question: str, frame: Frame, sub: Sub) -> SubResult:
        evidence = Evidence()
        route = frame.route if frame.route in ("IV", "SC") else ""
        drugs, diseases = tuple(sub.drugs), tuple(frame.diseases)
        prefix = " ".join(sub.drugs)
        text = f"{prefix} {question}".strip()
        evidence.add(self.retriever.search(Query(text, drugs, diseases, route=route, k=self.k)).docs)
        for topic in frame.topics[:2]:
            evidence.add(self.retriever.search(Query(f"{prefix} {topic}".strip(), drugs, diseases, route=route, k=2)).docs)
        evidence.add(self.guide.related(evidence.docs, retreat=bool(RETREAT.search(question + " ".join(frame.topics)))))

        j = judge(question, frame, sub.focus, evidence, self.llm, sub.drugs)
        issues = check(j, evidence, question, drugs=sub.drugs, diseases=frame.diseases, guide=self.guide)
        fixes = [i.fix for i in issues if i.fix is not None]
        retried = False
        if fixes:
            added = 0
            for q in fixes:
                found = self.retriever.search(q).docs
                added += evidence.add(found)
                added += evidence.add(self.guide.related(found))
            if added:
                retried = True
                j = judge(question, frame, sub.focus, evidence, self.llm, sub.drugs)
                issues = check(j, evidence, question, drugs=sub.drugs, diseases=frame.diseases, guide=self.guide)
        if any(i.kind == SAFETY for i in issues) and j.verdict == YES:
            j.verdict = UNDECIDED
            j.notes.append("투여 전 체크리스트를 확인하지 못해 '가능' 대신 '판단 불가'로 둠")
        return SubResult(sub, j, issues, sorted(evidence.pages), [d.passage.id for d in evidence.docs], retried)


# ---------------------------------------------------------------- 출력 (코드 템플릿, LLM 호출 없음)


def _pages(r: SubResult) -> list[int]:
    used = set(r.judgment.pages) | {c.page for c in r.judgment.conditions if c.page is not None}
    return sorted(p for p in used if p in set(r.evidence_pages)) or r.evidence_pages[:3]


def _reason(j: Judgment) -> str:
    used = [c for c in j.conditions if c.grounded]
    for c in used:
        if c.status == NO:
            return c.condition
    for c in used:
        if c.status == UNKNOWN:
            return f"{c.condition} (정보 없음)"
    return ""


def _checks(results: list[SubResult]) -> list[str]:
    out: list[str] = []
    for r in results:
        for m in r.judgment.missing_info:
            if m not in out:
                out.append(f"필요한 정보: {m}" if not m.startswith("필요한 정보") else m)
        for n in r.judgment.notes:
            out.append(n)
        for i in r.issues:
            if i.kind != SAFETY or r.judgment.verdict == UNDECIDED:
                out.append(f"{i.kind}: {i.detail}")
    return list(dict.fromkeys(out))


def compose(frame: Frame, results: list[SubResult]) -> str:
    lines: list[str] = []
    if len(results) == 1 and frame.choice == CHOICE_NONE:
        r = results[0]
        j = r.judgment
        head = f"판정: {j.verdict}. " if frame.patient else ""
        lines.append(f"결론: {head}{j.answer}".strip())
        shown = [c for c in j.conditions if c.condition]
        if shown:
            lines.append("기준:")
            for c in shown:
                mark = f" → {c.status}" if frame.patient else ""
                if not c.grounded:
                    mark += " (근거 못 찾음, 판정에서 뺌)"
                page = f" (p.{c.page})" if c.page is not None else ""
                lines.append(f"- {c.condition}{mark}{page}")
        lines.append("근거: " + ", ".join(f"p.{p}" for p in _pages(r)))
    else:
        groups = {YES: [], DENY: [], UNDECIDED: [], NOT_PATIENT: []}
        for r in results:
            groups.setdefault(r.judgment.verdict, []).append(r)
        lines.append("결론: " + " / ".join(f"{k} {len(v)}개" for k, v in groups.items() if v))
        for k, rs in groups.items():
            for r in rs:
                # 환자가 없는 질문은 판정 대신 약마다 LLM의 답을 보여 준다
                reason = r.judgment.answer if k == NOT_PATIENT else _reason(r.judgment) if k != YES else ""
                pages = ", ".join(f"p.{p}" for p in _pages(r))
                lines.append(f"- {k}: {', '.join(r.sub.drugs)}" + (f" — {reason}" if reason else "") + f" ({pages})")
    checks = _checks(results)
    if checks:
        lines.append("확인:")
        lines.extend(f"- {c}" for c in checks)
    if frame.unknown_names:
        lines.append("가이드북 약 이름으로 맞추지 못한 이름: " + ", ".join(frame.unknown_names))
    lines.append("급여 여부는 고시 원문과 환자 상태를 함께 확인해야 합니다.")
    return "\n".join(lines)


def to_dict(res: AgentResult) -> dict:
    f = res.frame
    return {
        "question": res.question,
        "answer": res.answer,
        "seconds": res.seconds,
        "frame": {
            "대상 약": f.target_drugs, "이전 약": f.prior_drugs, "질환": f.diseases, "경로": f.route, "대상": f.population,
            "환자": f.patient, "나이": f.age, "소견": [vars(x) for x in f.facts], "경과": f.history, "묻는 것": f.ask,
            "고르기": f.choice, "주제어": f.topics, "모르는 이름": f.unknown_names,
        },
        "results": [
            {
                "focus": r.sub.focus, "약": r.sub.drugs, "판정": r.judgment.verdict, "LLM 판정": r.judgment.llm_verdict,
                "답": r.judgment.answer, "조건": [vars(c) for c in r.judgment.conditions], "부족한 정보": r.judgment.missing_info,
                "메모": r.judgment.notes, "점검": [{"종류": i.kind, "내용": i.detail} for i in r.issues],
                "받은 쪽": r.evidence_pages, "다시 찾음": r.retried,
            }
            for r in res.results
        ],
        "trace": res.trace,
    }


def build_agent(llm: JsonLLM | None = None, *, k: int = FIRST_K) -> Agent:
    """실제 코퍼스, 로컬 재랭커, OpenAI 호환 LLM으로 에이전트를 만든다."""
    from app.agent.docs import load_passages
    from app.agent.llm import OpenAICompatLLM
    from app.rag.rerank import Reranker

    guide = Guide(load_passages())
    return Agent(guide, Retriever(guide, Reranker()), llm or OpenAICompatLLM(), k=k)
