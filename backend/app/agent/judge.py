"""3단계: 판단. 근거 쪽에서 조건을 하나씩 뽑고, 조건마다 충족 / 미충족 / 정보 없음을 정한다.

- 숫자 비교(환자 값 vs 기준 값)는 코드가 다시 하되, '충족'을 '미충족'으로 바꾸는 방향으로만 쓴다.
- 환자 질문의 최종 판정도 조건에서 코드가 모은다: 같은 group 안은 '하나만 충족하면 됨', group끼리는 '모두 충족해야 함'.
- 인용구를 발췌에서 찾지 못했거나, 다른 약의 고시/체크리스트 쪽에서 온 조건, 기준 숫자가 인용구에 없는 조건은 판정에서 뺀다.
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
   - condition: 조건 한 줄 (예: "<활성도 지표> <기준값> 이상", "<이전 약제>에 반응 없음", "<검사 항목> <하한> 이상")
   - group: '이 중 하나만 맞으면 되는' 조건끼리는 같은 이름, 모두 맞아야 하는 조건은 서로 다른 이름 (예: "활성도", "이전 치료", "검사")
   - page, quote: 조건이 적힌 쪽 번호와 발췌 원문 그대로의 짧은 구절
   - patient_value, threshold, op: 환자 수치와 기준 수치를 비교하는 조건이면 숫자와 부호 (환자 값 op 기준 값이 참이면 충족)
   - status: 환자 정보로 판단한 결과. 환자 정보에 없으면 '정보 없음'. 환자가 없는 질문이면 '해당 없음'
     질문이 정한 가정(예: "적히지 않은 사항은 문제없는 것으로 본다")은 환자 정보로 받아들입니다. 그 가정으로 판단되는 조건은 '정보 없음'이 아니라 가정대로 정합니다
2. verdict: 환자 질문이면 가능 / 불가 / 판단 불가, 환자가 없는 질문이면 '해당 없음'
3. answer: 질문에 대한 답을 한두 문장으로. 발췌의 수치와 표현을 그대로 씁니다
4. pages: 답에 쓴 쪽 번호
5. missing_info: 판단에 필요한데 환자 정보에 없는 것
6. enough_evidence: 답에 필요한 쪽이 발췌에 다 있으면 true.
   false면 need_more에 더 찾을 곳을 적습니다 (약, 질환, 쪽 종류, 검색어). 쪽 종류로 가리킬 수 없으면 kind='검색'과 검색어.

안전 원칙: 약을 '가능'으로 판정하려면 그 약의 투여 전 체크리스트(검사 하한, 금기)를 발췌에서 확인해야 합니다.
체크리스트가 발췌에 없으면 enough_evidence=false로 두고 need_more에 체크리스트를 요청합니다.
체크리스트 항목도 질문이 정한 가정이 있으면 그 가정에 따라 판단합니다."""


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
    grounded: bool = True  # 발췌(그 약의 쪽)에서 인용구와 기준 숫자를 찾았는지. False면 판정에서 뺀다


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


def judge(question: str, frame: Frame, focus: str, evidence: Evidence, llm: JsonLLM, drugs: list[str] | None = None) -> Judgment:
    user = f"질문:\n{question}\n\n정리한 질문 요소:\n{frame.summary()}\n"
    if focus:
        user += f"\n이번에 판단할 것: {focus}\n"
    user += f"\n가이드북 발췌:\n{evidence.text() or '(없음)'}"
    raw = llm.json(SYSTEM, user, SCHEMA, "judge")
    return build_judgment(raw, patient=frame.patient, evidence=evidence, drugs=drugs or [])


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


_ENUM = re.compile(r"^\s*(?:\d+\)|[가-하]\)|[-•·※]+)\s*")
_PUNCT = re.compile(r"[\s·•※\-–—:;,.()\[\]{}'\"“”‘’/]")


def _norm(text: str) -> str:
    return _PUNCT.sub("", text or "").lower()


def _quote_pieces(quote: str) -> list[str]:
    """인용구를 '...'에서 나누고 앞 번호('1)', '가)', '-')를 뗀다. 짧은 조각은 버린다."""
    pieces = [_norm(_ENUM.sub("", x)) for x in re.split(r"\.{3,}|…", quote or "")]
    return [x for x in pieces if len(x) >= 4]


def _quote_numbers(quote: str) -> set[float]:
    """인용구의 숫자. '1x10^9 cells/L'은 1,000 cells/mm³과 같으므로 1000도 넣는다."""
    text = (quote or "").replace(",", "")
    found = {float(n) for n in re.findall(r"\d+(?:\.\d+)?", text)}
    for n in re.findall(r"(\d+(?:\.\d+)?)\s*[x×]\s*10\^?9", text):
        found.add(round(float(n) * 1000, 6))
    return found


_GRAM = 5
_COVER = 0.8


def _grams(text: str) -> set[str]:
    return {text[i : i + _GRAM] for i in range(len(text) - _GRAM + 1)}


def _found(piece: str, text: str, grams: set[str]) -> bool:
    """인용 조각이 조각 원문에 있는가. LLM은 원문을 거의 그대로 옮기면서 몇 글자를 바꾸곤 해서
    (예: '활성크론병(크론병 활성도(CDAI) 220이상' → '활성크론병(CDAI) 220이상'),
    글자 5개 묶음의 80% 이상이 원문에 있으면 찾은 것으로 본다. 짧은 조각은 그대로 있어야 한다."""
    if piece in text:
        return True
    g = _grams(piece)
    return len(piece) >= 2 * _GRAM and len(g & grams) >= _COVER * len(g)


def ground(conditions: list[Condition], evidence: Evidence, drugs: list[str]) -> int:
    """조건마다 발췌에 근거가 있는지 본다. 근거가 없으면 grounded=False. 뺀 조건 수를 돌려준다.

    2026-12-01 시험: LLM이 JAK 억제제 체크리스트의 'ANC 1,000 이상'을 TNF 억제제에 붙이거나
    'AUC 1,500 이상'처럼 없는 조건을 만들어 '불가'로 판정했다. 쪽 번호는 LLM이 자주 틀리므로
    인용구로 조각을 찾는다.
    - 인용구가 어느 발췌 조각에도 없으면 뺀다 (몇 글자 바꾼 것은 찾은 것으로 본다, _found).
    - 인용구가 다른 약의 고시/체크리스트 조각에만 있으면 뺀다(공통 쪽, 약 표시 없는 쪽은 괜찮다).
    - 기준 숫자로 다시 계산하는 조건인데 그 숫자가 인용구에 없으면 뺀다.
    """
    texts = []
    for d in evidence.docs:
        t = _norm(d.passage.text + " " + d.passage.title)
        texts.append((d, t, _grams(t)))
    want = set(drugs)
    dropped = 0
    for c in conditions:
        pieces = _quote_pieces(c.quote)
        hits = [d for d, t, g in texts if pieces and all(_found(x, t, g) for x in pieces)]
        own = [
            d for d in hits
            if not want or not d.passage.drugs or want & set(d.passage.drugs) or d.kind not in ("고시", "체크리스트")
        ]
        ok = bool(own)
        if ok and c.threshold is not None and c.op and _states(c, c.threshold):
            ok = float(c.threshold) in _quote_numbers(c.quote)
        if not ok:
            c.grounded = False
            dropped += 1
    return dropped


def aggregate(conditions: list[Condition]) -> str:
    """group 안은 OR, group끼리는 AND. 해당 없음과 근거 없는 조건은 빼고 본다."""
    groups: dict[str, list[str]] = {}
    for c in conditions:
        if c.status == NA or not c.grounded:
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


def build_judgment(raw: dict, *, patient: bool, evidence: Evidence | None = None, drugs: list[str] | None = None) -> Judgment:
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
            # 코드는 '충족'을 '미충족'으로만 바꾼다 (더 엄격하게만). LLM이 부호를 실제 관계로 적는 일이
            # 잦아서(예: Mayo 5인 환자에 '5 < 6'), 반대 방향으로 바꾸면 맞는 미충족이 충족이 된다 (2026-12-01 튜닝용 235문항).
            if compare(float(cond.patient_value), cond.op, float(cond.threshold)) is False and cond.status == OK:
                cond.status = NO
                cond.recomputed = True
        conditions.append(cond)
    dropped = ground(conditions, evidence, drugs or []) if evidence is not None else 0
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
    if dropped:
        j.notes.append(f"발췌에서 근거를 찾지 못한 조건 {dropped}개를 판정에서 뺌")
    if patient and verdict != llm_verdict:
        j.notes.append(f"조건을 모아 다시 판정함: LLM '{llm_verdict}' → '{verdict}'")
    return j
