"""3단계: 판단. 근거 쪽에서 조건을 하나씩 뽑고, 조건마다 충족 / 미충족 / 정보 없음을 정한다.

- 숫자 비교(환자 값 vs 기준 값)는 LLM이 아니라 코드가 다시 한다.
- 환자 질문의 최종 판정도 조건에서 코드가 모은다: 같은 group 안은 '하나만 충족하면 됨', group끼리는 '모두 충족해야 함'.
- 환자가 없는 질문(기준, 기간, 검사 등)은 LLM의 답을 그대로 쓰고, 점검 단계에서 숫자와 쪽을 확인한다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.agent.frame import Frame
from app.agent.llm import INT_OR_NULL, NUM_OR_NULL, STR, JsonLLM, arr, enum, obj
from app.agent.retrieve import Evidence

OK, NO, UNKNOWN, NA = "충족", "미충족", "정보 없음", "해당 없음"
YES, DENY, UNDECIDED, NOT_PATIENT = "가능", "불가", "판단 불가", "해당 없음"
KINDS_FOR_REQUEST = ("고시", "체크리스트", "투약간격", "재투여", "모니터링", "약 설명", "검색")

SCHEMA = obj(
    {
        "conditions": arr(
            obj(
                {
                    "condition": STR,
                    "group": STR,
                    "page": INT_OR_NULL,
                    "quote": STR,
                    "patient_value": NUM_OR_NULL,
                    "threshold": NUM_OR_NULL,
                    "op": enum(">=", ">", "<=", "<", "=", ""),
                    "status": enum(OK, NO, UNKNOWN, NA),
                }
            )
        ),
        "verdict": enum(YES, DENY, UNDECIDED, NOT_PATIENT),
        "answer": STR,
        "pages": arr({"type": "integer"}),
        "missing_info": arr(STR),
        "enough_evidence": {"type": "boolean"},
        "need_more": arr(obj({"drug": STR, "disease": enum("CD", "UC", "GIBD", ""), "kind": enum(*KINDS_FOR_REQUEST), "query": STR})),
    }
)

SYSTEM = """당신은 「2024 대한장연구학회 염증성장질환 보험가이드북」의 급여 기준을 확인하는 전문의입니다.
근거는 제공된 발췌뿐입니다. 발췌에 없는 수치, 조건, 금기는 만들지 않습니다.

할 일
1. 질문에 답하는 데 필요한 조건을 발췌에서 찾아 conditions에 하나씩 적습니다.
   - condition: 조건 한 줄 (예: "CDAI 220 이상", "보편적 치료 2가지 이상에 반응 없음", "ANC 1,000 이상")
   - group: '이 중 하나만 맞으면 되는' 조건끼리는 같은 이름, 모두 맞아야 하는 조건은 서로 다른 이름 (예: "활성도", "이전 치료", "검사-ANC")
   - page, quote: 조건이 적힌 쪽 번호와 발췌 원문 그대로의 짧은 구절
   - patient_value, threshold, op: 환자 수치와 기준 수치를 비교하는 조건이면 숫자와 부호 (환자 값 op 기준 값이 참이면 충족)
   - status: 환자 정보로 판단한 결과. 환자 정보에 없으면 '정보 없음'. 환자가 없는 질문이면 '해당 없음'
2. verdict: 환자 질문이면 가능 / 불가 / 판단 불가, 환자가 없는 질문이면 '해당 없음'
3. answer: 질문에 대한 답을 한두 문장으로. 발췌의 수치와 표현을 그대로 씁니다
4. pages: 답에 쓴 쪽 번호
5. missing_info: 판단에 필요한데 환자 정보에 없는 것
6. enough_evidence: 답에 필요한 쪽이 발췌에 다 있으면 true.
   false면 need_more에 더 찾을 곳을 적습니다 (약, 질환, 쪽 종류, 검색어). 쪽 종류로 가리킬 수 없으면 kind='검색'과 검색어.

안전 원칙: 약을 '가능'으로 판정하려면 그 약의 투여 전 체크리스트(검사 하한, 금기)를 발췌에서 확인해야 합니다.
체크리스트가 발췌에 없으면 enough_evidence=false로 두고 need_more에 체크리스트를 요청합니다."""


@dataclass
class Condition:
    condition: str
    group: str
    page: int | None
    quote: str
    patient_value: float | None
    threshold: float | None
    op: str
    status: str
    recomputed: bool = False  # 코드가 숫자 비교로 status를 바꿨는지


@dataclass
class Judgment:
    conditions: list[Condition]
    verdict: str
    llm_verdict: str
    answer: str
    pages: list[int]
    missing_info: list[str]
    enough_evidence: bool
    need_more: list[dict]
    notes: list[str] = field(default_factory=list)


def judge(question: str, frame: Frame, focus: str, evidence: Evidence, llm: JsonLLM) -> Judgment:
    user = f"질문:\n{question}\n\n정리한 질문 요소:\n{frame.summary()}\n"
    if focus:
        user += f"\n이번에 판단할 것: {focus}\n"
    user += f"\n가이드북 발췌:\n{evidence.text() or '(없음)'}"
    raw = llm.json(SYSTEM, user, SCHEMA, "judge")
    return build_judgment(raw, patient=frame.patient)


def compare(value: float, op: str, threshold: float) -> bool | None:
    if op == ">=":
        return value >= threshold
    if op == ">":
        return value > threshold
    if op == "<=":
        return value <= threshold
    if op == "<":
        return value < threshold
    if op == "=":
        return abs(value - threshold) < 1e-9
    return None


def _states(cond: Condition, threshold: float) -> bool:
    """기준 값이 조건 문장이나 인용구에 실제로 적혀 있는가.

    숫자가 없는 조건('반응 없음' 등)에 LLM이 0 > 0 같은 값을 채우면 코드가 '충족'을 '미충족'으로
    뒤집는다(2026-12-01 시험). 기준 숫자가 글에 있을 때만 다시 계산한다.
    """
    text = (cond.condition + " " + cond.quote).replace(",", "")
    found = {float(n) for n in re.findall(r"\d+(?:\.\d+)?", text)}
    return float(threshold) in found


def aggregate(conditions: list[Condition]) -> str:
    """group 안은 OR, group끼리는 AND. 해당 없음은 빼고 본다."""
    groups: dict[str, list[str]] = {}
    for c in conditions:
        if c.status == NA:
            continue
        groups.setdefault(c.group or c.condition, []).append(c.status)
    if not groups:
        return UNDECIDED
    results = []
    for statuses in groups.values():
        if OK in statuses:
            results.append(OK)
        elif all(s == NO for s in statuses):
            results.append(NO)
        else:
            results.append(UNKNOWN)
    if NO in results:
        return DENY
    if UNKNOWN in results:
        return UNDECIDED
    return YES


def build_judgment(raw: dict, *, patient: bool) -> Judgment:
    conditions: list[Condition] = []
    for c in raw.get("conditions") or []:
        cond = Condition(
            condition=str(c.get("condition") or ""),
            group=str(c.get("group") or ""),
            page=c.get("page"),
            quote=str(c.get("quote") or ""),
            patient_value=c.get("patient_value"),
            threshold=c.get("threshold"),
            op=str(c.get("op") or ""),
            status=str(c.get("status") or UNKNOWN),
        )
        if patient and cond.patient_value is not None and cond.threshold is not None and cond.op and _states(cond, cond.threshold):
            result = compare(float(cond.patient_value), cond.op, float(cond.threshold))
            if result is not None:
                new = OK if result else NO
                cond.recomputed = new != cond.status
                cond.status = new
        conditions.append(cond)
    llm_verdict = str(raw.get("verdict") or UNDECIDED)
    verdict = aggregate(conditions) if patient else NOT_PATIENT
    j = Judgment(
        conditions=conditions,
        verdict=verdict,
        llm_verdict=llm_verdict,
        answer=str(raw.get("answer") or ""),
        pages=[int(p) for p in raw.get("pages") or [] if isinstance(p, int)],
        missing_info=[str(x) for x in raw.get("missing_info") or []],
        enough_evidence=bool(raw.get("enough_evidence", True)),
        need_more=list(raw.get("need_more") or []),
    )
    if patient and verdict != llm_verdict:
        j.notes.append(f"조건을 모아 다시 판정함: LLM '{llm_verdict}' → '{verdict}'")
    return j
