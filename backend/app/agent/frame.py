"""1단계: 질문 이해. 질문을 유형으로 나누지 않고, 질문에 든 요소를 칸에 나눠 담는다.

LLM이 칸을 채우고, 약·질환 이름은 사전(lexicon)으로 가이드북 표시 이름에 맞춘다.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.agent import lexicon as L
from app.agent.llm import INT_OR_NULL, NUM_OR_NULL, STR, JsonLLM, arr, enum, obj

CHOICE_NONE, CHOICE_LISTED, CHOICE_ALL = "없음", "나열된 약 중", "가능한 약 모두"

SCHEMA = obj(
    {
        "target_drugs": arr(STR),
        "prior_drugs": arr(STR),
        "diseases": arr(enum("CD", "UC", "GIBD")),
        "route": enum("IV", "SC", "경구", ""),
        "population": enum("성인", "소아", ""),
        "patient": obj(
            {
                "present": {"type": "boolean"},
                "age": INT_OR_NULL,
                "facts": arr(obj({"name": STR, "value": NUM_OR_NULL, "unit": STR, "text": STR})),
                "history": arr(STR),
            }
        ),
        "ask": STR,
        "choice": enum(CHOICE_NONE, CHOICE_LISTED, CHOICE_ALL),
        "topics": arr(STR),
    }
)

SYSTEM = """당신은 염증성장질환(IBD) 보험 급여 질문을 정리하는 도우미입니다. 질문에 답하지 말고, 질문에 든 요소만 JSON 칸에 나눠 담습니다.

칸
- target_drugs: 질문이 급여·투여 기준을 묻는 대상 약. 성분명이든 상품명이든 질문에 쓰인 그대로. 없으면 [].
- prior_drugs: 환자가 이미 썼거나 실패·불내성인 약이나 계열 (예: "항TNF 억제제", "Azathioprine"). 대상 약과 섞지 않습니다.
- diseases: CD(크론병), UC(궤양성 대장염), GIBD(장형 베체트병) 중 질문에 나온 것.
- route: 투여 경로가 질문에 있으면 IV(정맥), SC(피하), 경구. 없으면 "".
- population: 성인 또는 소아라고 질문에 나오면. 나이만 있으면 "".
- patient: 특정 환자 이야기가 있으면 present=true. age는 만 나이. facts는 수치나 소견 하나당 한 줄
  (name은 'CDAI', 'Mayo score', 'ANC', 'Hb', '내시경 하위 점수', '누공' 같은 이름, value는 숫자가 있으면 숫자, unit은 단위, text는 질문의 원래 표현).
  history는 숫자로 못 담는 치료 경과를 문장 그대로.
- ask: 질문이 결국 무엇을 알고 싶은지 한 문장 (예: "이 환자에게 이 약이 급여되는가", "처방 기간은 최대 얼마인가").
- choice: 여러 약 중 골라 달라는 질문이면 "나열된 약 중"(질문에 후보가 나열됨) 또는 "가능한 약 모두"(후보 없이 쓸 수 있는 약을 묻는 경우). 아니면 "없음".
- topics: 찾아야 할 주제어 (예: "처방 기간", "재투여", "투여 전 검사", "분변 칼프로텍틴"). 질문에 쓰인 말 위주로.

질문에 없는 내용은 만들지 않습니다."""


@dataclass
class Fact:
    name: str
    value: float | None
    unit: str
    text: str


@dataclass
class Frame:
    question: str
    target_drugs: list[str]
    prior_drugs: list[str]
    diseases: list[str]
    route: str
    population: str
    patient: bool
    age: int | None
    facts: list[Fact]
    history: list[str]
    ask: str
    choice: str
    topics: list[str]
    unknown_names: list[str] = field(default_factory=list)  # 사전에 없어 맞추지 못한 약 이름

    def summary(self) -> str:
        lines = [f"묻는 것: {self.ask or self.question}"]
        if self.target_drugs:
            lines.append(f"대상 약: {', '.join(self.target_drugs)}")
        if self.diseases:
            lines.append(f"질환: {', '.join(L.DISEASES[d] for d in self.diseases)}")
        if self.route:
            lines.append(f"경로: {self.route}")
        if self.population:
            lines.append(f"대상: {self.population}")
        if self.patient:
            lines.append(f"환자 나이: {self.age if self.age is not None else '모름'}")
            for f in self.facts:
                lines.append(f"환자 소견: {f.text or f.name}" + (f" (값 {f.value:g}{f.unit})" if f.value is not None else ""))
            for h in self.history:
                lines.append(f"치료 경과: {h}")
            if self.prior_drugs:
                lines.append(f"이전에 쓴 약: {', '.join(self.prior_drugs)}")
        return "\n".join(lines)


def understand(question: str, llm: JsonLLM) -> Frame:
    raw = llm.json(SYSTEM, f"질문:\n{question}", SCHEMA, "frame")
    return build_frame(question, raw)


def build_frame(question: str, raw: dict) -> Frame:
    """LLM 출력 + 사전. 사전은 이름을 맞추고, LLM이 빠뜨린 질환·약을 보충한다."""
    prior = L.normalize_drugs(raw.get("prior_drugs") or [])
    target = L.normalize_drugs(raw.get("target_drugs") or [])
    unknown = [n for n in (raw.get("target_drugs") or []) if not L.normalize_drugs([n])]
    choice = raw.get("choice") or CHOICE_NONE
    mentioned = [d for d in L.find_drugs(question) if d not in prior]
    if not target and choice != CHOICE_ALL:
        target = mentioned
    diseases = [d for d in (raw.get("diseases") or []) if d in L.DISEASES]
    for d in L.find_diseases(question):
        if d not in diseases:
            diseases.append(d)
    p = raw.get("patient") or {}
    age = p.get("age")
    population = raw.get("population") or ""
    if not population and isinstance(age, int):
        population = "소아" if age < 19 else "성인"
    facts = [Fact(str(f.get("name") or ""), f.get("value"), str(f.get("unit") or ""), str(f.get("text") or "")) for f in p.get("facts") or []]
    return Frame(
        question=question,
        target_drugs=target,
        prior_drugs=prior,
        diseases=diseases,
        route=raw.get("route") or "",
        population=population,
        patient=bool(p.get("present")),
        age=age if isinstance(age, int) else None,
        facts=facts,
        history=[str(h) for h in p.get("history") or []],
        ask=str(raw.get("ask") or ""),
        choice=choice,
        topics=[str(t) for t in raw.get("topics") or []],
        unknown_names=unknown,
    )
