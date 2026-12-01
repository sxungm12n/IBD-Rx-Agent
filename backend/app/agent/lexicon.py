"""약·질환 이름 사전. 질문 속 표기(성분명, 한글명, 상품명, 약어)를 가이드북 표시 이름으로 맞춘다.

상품명은 가이드북 본문에 적힌 것(예: 'Infliximab (레미케이드, 램시마, 레마로체)')을 옮겼다.
이 사전은 이름을 맞추는 데만 쓰고, 어떤 약이 '대상'인지 '이전 치료'인지는 LLM이 정한다.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

# 표시 이름 → 다른 표기. 표시 이름은 가이드북 조각의 drugs 값과 같다.
DRUG_ALIASES: dict[str, tuple[str, ...]] = {
    "Infliximab": ("인플릭시맙", "인플릭시맵", "레미케이드", "Remicade", "램시마", "Remsima", "레마로체", "Remaloce", "IFX"),
    "Adalimumab": ("아달리무맙", "아달리뮤맙", "휴미라", "Humira", "유플라이마", "Yuflyma", "아달로체", "Adalloce", "ADA"),
    "Golimumab": ("골리무맙", "심퍼니", "Simponi"),
    "Vedolizumab": ("베돌리주맙", "킨텔레스", "Kynteles", "Entyvio", "VDZ"),
    "Ustekinumab": ("우스테키누맙", "스텔라라", "Stelara", "에피즈텍", "Epyztek", "스테키마", "Steqeyma", "UST"),
    "Filgotinib": ("필고티닙", "지셀레카", "Jyseleca"),
    "Upadacitinib": ("우파다시티닙", "유파다시티닙", "린버크", "Rinvoq"),
    "Tofacitinib": ("토파시티닙", "젤잔즈", "Xeljanz"),
    "Ozanimod": ("오자니모드", "제포시아", "Zeposia"),
    "Mesalamine": ("메살라민", "메살라진", "Mesalazine", "아사콜", "Asacol", "펜타사", "Pentasa", "메자반트", "Mezavant"),
    "Sulfasalazine": ("설파살라진", "Zopyrin"),
    "Balsalazide": ("발살라지드", "Basalazide", "Colazal"),
    "Prednisolone": ("프레드니솔론",),
    "Methylprednisolone": ("메틸프레드니솔론",),
    "Hydrocortison": ("하이드로코르티손", "Hydrocortisone"),
    "Budesonide": ("부데소니드",),
    "Azathioprine": ("아자티오프린", "AZA"),
    "Mercaptopurine": ("머캅토퓨린", "6-MP"),
    "Methotrexate": ("메토트렉세이트", "MTX"),
    "Cyclosporine": ("사이클로스포린", "시클로스포린", "Ciclosporin"),
}

# 계열 이름. 질문에 '항TNF 억제제'처럼 계열로 나오면 그 계열 약을 모두 뜻한다.
DRUG_CLASSES: dict[str, tuple[str, ...]] = {
    "TNF": ("Infliximab", "Adalimumab", "Golimumab"),
    "JAK": ("Tofacitinib", "Filgotinib", "Upadacitinib"),
}
_CLASS_PATTERNS = {
    "TNF": re.compile(r"(항\s*-?\s*TNF|TNF\s*-?\s*(α|알파)?\s*(억제제|차단제|저해제)|anti-?TNF)", re.I),
    "JAK": re.compile(r"JAK\s*-?\s*(억제제|저해제|inhibitor)", re.I),
}

DISEASES = {"CD": "크론병", "UC": "궤양성 대장염", "GIBD": "장형 베체트병"}
_DISEASE_PATTERNS = {
    "CD": re.compile(r"크론|crohn|(?<![A-Za-z])CD(?![A-Za-z])", re.I),
    "UC": re.compile(r"궤양성\s*대장염|궤양성대장염|ulcerative\s+colitis|(?<![A-Za-z])UC(?![A-Za-z])", re.I),
    "GIBD": re.compile(r"베체트|behcet|behçet|(?<![A-Za-z])GIBD(?![A-Za-z])", re.I),
}


def _pattern(name: str) -> re.Pattern[str]:
    # 영문은 단어 경계, 한글은 그대로. 대소문자 무시.
    escaped = re.escape(name)
    if re.fullmatch(r"[A-Za-z0-9\-]+", name):
        return re.compile(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])", re.I)
    return re.compile(escaped, re.I)


_DRUG_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (drug, _pattern(name)) for drug, names in DRUG_ALIASES.items() for name in (drug, *names)
]


def find_drugs(text: str) -> list[str]:
    """글에 나온 약을 표시 이름으로. 나온 순서를 지킨다. 계열 이름은 넣지 않는다(classes_in 참고)."""
    hits: list[tuple[int, str]] = []
    for drug, pattern in _DRUG_PATTERNS:
        match = pattern.search(text or "")
        if match:
            hits.append((match.start(), drug))
    seen: dict[str, int] = {}
    for start, drug in sorted(hits):
        seen.setdefault(drug, start)
    return list(seen)


def classes_in(text: str) -> list[str]:
    return [name for name, pattern in _CLASS_PATTERNS.items() if pattern.search(text or "")]


def find_diseases(text: str) -> list[str]:
    return [code for code, pattern in _DISEASE_PATTERNS.items() if pattern.search(text or "")]


def normalize_drug(name: str) -> str | None:
    """LLM이 쓴 약 이름 하나를 표시 이름으로. 모르면 None."""
    name = (name or "").strip()
    if not name:
        return None
    for drug in DRUG_ALIASES:
        if drug.lower() == name.lower():
            return drug
    found = find_drugs(name)
    return found[0] if len(found) == 1 else None


def normalize_drugs(names: Iterable[str]) -> list[str]:
    out: list[str] = []
    for name in names:
        cls = name.strip().upper().replace("항", "").replace("억제제", "").strip()
        expanded = DRUG_CLASSES.get(cls) or ([normalize_drug(name)] if normalize_drug(name) else [])
        for drug in expanded:
            if drug not in out:
                out.append(drug)
    return out


def normalize_disease(name: str) -> str | None:
    name = (name or "").strip()
    if name.upper() in DISEASES:
        return name.upper()
    found = find_diseases(name)
    return found[0] if len(found) == 1 else None
