"""임상의 문항 검수표 (380문항 전체, xlsx). API 호출 없음.

    python3 make_clinician_checklist.py [out.xlsx]   (openpyxl 필요)

- 시트: 안내 / 요약 / A 급여기준 / A2 추가규칙 / C 환자판정 / D 약고르기
- 노란 칸(판정, 수정안, 코멘트)만 채운다. 판정은 드롭다운, 고른 값에 따라 칸 색이 바뀐다.
- AI 답과 점수는 넣지 않는다(판정에 영향을 주지 않게).
- 채점 열쇠(JSON)는 읽을 수 있는 문장으로 바꾸고, C·D형의 반복 공통 문구는 사례 칸에서 빼 안내에 한 번만 적는다.
  질문 원문 전체는 접힌 열에 그대로 둔다.
"""
from __future__ import annotations

import json
import math
import re
import sys
from datetime import date
from pathlib import Path

from openpyxl import Workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.datavalidation import DataValidation

HERE = Path(__file__).resolve().parent
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "output" / f"임상의검수표_380문항_{date.today():%Y%m%d}.xlsx"

FONT = "맑은 고딕"
F = Font(name=FONT, size=10)
FB = Font(name=FONT, size=10, bold=True)
FH = Font(name=FONT, size=10, bold=True, color="FFFFFF")
FT = Font(name=FONT, size=15, bold=True, color="1F2933")
FS = Font(name=FONT, size=11, bold=True, color="1C64B8")
FG = Font(name=FONT, size=9, color="5F6B76")
HEAD = PatternFill("solid", fgColor="1F2933")
REF = PatternFill("solid", fgColor="F3F5F7")      # 참고용(읽기만) 칸
INPUT = PatternFill("solid", fgColor="FFF4C2")    # 입력 칸
ANS = PatternFill("solid", fgColor="E8F0FA")      # 정답 칸
THIN = Side(style="thin", color="C9CED4")
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
WRAP = Alignment(wrap_text=True, vertical="top")
CENTER = Alignment(horizontal="center", vertical="top", wrap_text=True)

CHOICES = ["맞음", "정답 수정 필요", "질문 수정 필요", "문항 제외 권고", "판단 보류"]
CHOICE_COLOR = {"맞음": "D7F0DD", "정답 수정 필요": "FBE0C3", "질문 수정 필요": "FBE0C3", "문항 제외 권고": "F6CACA", "판단 보류": "E2E5E9"}
DIS = {"CD": "크론병", "UC": "궤양성 대장염", "GIBD": "장형 베체트"}


def jl(name: str) -> list[dict]:
    return [json.loads(l) for l in (HERE / "output" / name).read_text(encoding="utf-8").splitlines() if l.strip()]


# ------------------------------------------------------------------ 읽을 수 있는 글로 바꾸기


def readable_source(text: str) -> str:
    """원문 칸의 코드 표기(age_min=6 등)를 말로."""
    m = re.search(r"age_min=(\w+), age_max=(\w+)", text)
    if m:
        lo, hi = (None if v == "None" else v for v in m.groups())
        age = f"{lo}~{hi}세" if lo and hi else f"{lo}세 이상" if lo else f"{hi}세 이하" if hi else "나이 제한 없음"
        text = text.replace(m.group(0), f"표의 나이 칸: {age}")
    text = re.sub(r"pregnancy_contra=(\S+)", r"표의 임신 금기 칸: \1", text)
    return text.strip()


def alt_text(v) -> str:
    """'함께 써도 정답'을 글로."""
    if not v:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return " / ".join(str(x) for x in v)
    if isinstance(v, dict):
        why = v.get("이유")
        parts = []
        for k, x in v.items():
            if k == "이유":
                continue
            if k == "max":
                parts.append(f"상한 {x}세까지 써도 정답")
            elif k == "min":
                parts.append(f"하한 {x}세부터 써도 정답")
            else:
                parts.append(f"{k}: {x}")
        return "; ".join(parts) + (f"  (이유: {why})" if why else "")
    return str(v)


def ans_text(v) -> str:
    """정답 칸: 목록이면 한 줄에 하나씩."""
    if isinstance(v, list):
        return "\n".join(f"· {x}" for x in v)
    if isinstance(v, dict):
        return "; ".join(f"{k}: {ans_text(x)}" for k, x in v.items())
    return str(v)


def key_notes(key: dict) -> str:
    """채점 메모: 필수 요소 외에 채점자가 알아야 할 것."""
    out = []
    if key.get("비고"):
        out.append(f"비고: {key['비고']}")
    ref = key.get("참고(필수 아님)")
    if ref:
        out.append("참고(없어도 정답): " + (alt_text(ref) if not isinstance(ref, dict) else "; ".join(f"{k} {v}" for k, v in ref.items())))
    return "\n".join(out)


BOILER_C = [
    re.compile(r"\s*사례에 적히지 않은 투여 전 확인사항\(결핵·감염·임신 등\)은 모두 문제없는 것으로 본다\."),
    re.compile(r"\s*가이드북의 급여 기준으로 판단할 때\(사례에 검사 수치·병력이 있으면 투여 전 확인사항도 적용\),\s*"),
    re.compile(r"\s*\(예 / 아니오 / 판단 불가 중 하나와 이유\)"),
]
BOILER_D = [
    re.compile(r"\s*사례에 적히지 않은 투여 전 확인사항\(결핵·감염·임신 등\)은 모두 문제없는 것으로 본다\."),
    re.compile(r"\s*2024 대한장연구학회 보험가이드북의 급여 기준으로 판단할 때\(사례에 검사 수치·병력이 있으면 투여 전 확인사항도 적용\),\s*"),
    re.compile(r"\s*없으면 '없음'이라고 쓰시오\."),
]


def strip_boiler(q: str, pats) -> str:
    for p in pats:
        q = p.sub(" ", q)
    q = re.sub(r"^\[[^\]]+\]\s*", "", q)  # 약·대상은 옆 칸에 있으므로 뺀다
    return re.sub(r"\s{2,}", " ", q).strip()


# ------------------------------------------------------------------ 시트 공통


def setup_table(ws, cols: list[tuple[str, int, str]], title: str, note: str) -> None:
    """cols: (머리글, 너비, 종류: ref/ans/input/id)."""
    ws.sheet_view.showGridLines = False
    ws["A1"] = title
    ws["A1"].font = FT
    ws["A2"] = note
    ws["A2"].font = FG
    ws.row_dimensions[1].height = 24
    for i, (name, width, kind) in enumerate(cols, start=1):
        c = ws.cell(row=4, column=i, value=name)
        c.font, c.alignment, c.border = FH, CENTER, BOX
        c.fill = PatternFill("solid", fgColor="B7791F") if kind == "input" else HEAD
        ws.column_dimensions[c.column_letter].width = width
    ws.row_dimensions[4].height = 32
    ws.freeze_panes = "D5"
    ws.print_title_rows = "4:4"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True


def write_rows(ws, cols, rows: list[list]) -> None:
    widths = [w for _, w, _ in cols]
    for r, row in enumerate(rows, start=5):
        lines = 1
        for i, ((head, w, kind), v) in enumerate(zip(cols, row), start=1):
            c = ws.cell(row=r, column=i, value=v)
            c.font, c.border = F, BOX
            c.alignment = CENTER if kind in ("id", "choice") else WRAP
            c.fill = {"ref": REF, "ans": ANS, "input": INPUT, "choice": INPUT, "id": REF}.get(kind, REF)
            if kind == "ans":
                c.font = FB
            if v and head != "질문 원문 전체":  # 접힌 열은 행 높이 계산에서 뺀다
                text = str(v)
                per = max(4, widths[i - 1] * 0.8)  # 한 줄에 들어가는 대략의 글자 수 (한글·영문 섞임, 미리보기로 맞춤)
                n = sum(max(1, math.ceil(len(seg) / per)) for seg in text.split("\n"))
                lines = max(lines, n)
        ws.row_dimensions[r].height = min(14 * lines + 8, 400)


def add_choice(ws, col_letter: str, n: int) -> None:
    rng = f"{col_letter}5:{col_letter}{n + 4}"
    dv = DataValidation(type="list", formula1='"' + ",".join(CHOICES) + '"', allow_blank=True,
                        showErrorMessage=True, errorTitle="판정", error="목록에서 골라 주세요.",
                        showInputMessage=True, promptTitle="판정", prompt="맞음 / 정답 수정 필요 / 질문 수정 필요 / 문항 제외 권고 / 판단 보류")
    ws.add_data_validation(dv)
    dv.add(rng)
    for choice, color in CHOICE_COLOR.items():
        ws.conditional_formatting.add(rng, FormulaRule(formula=[f'${col_letter}5="{choice}"'], fill=PatternFill("solid", fgColor=color), font=FB))
    ws.auto_filter.ref = f"A4:{ws.cell(row=4, column=ws.max_column).column_letter}{n + 4}"


def hide_cols(ws, letters: list[str]) -> None:
    for L in letters:
        ws.column_dimensions[L].outlineLevel = 1
        ws.column_dimensions[L].hidden = True


# ------------------------------------------------------------------ 유형별 시트


def sheet_a(wb, items: list[dict], name: str, title: str, a2: bool) -> tuple[str, str, int]:
    ws = wb.create_sheet(name)
    cols = [
        ("번호", 6, "id"), ("문항 ID", 17, "id"), ("약 · 대상", 18, "ref"), ("묻는 기준", 11, "ref"),
        ("질문", 40, "ref"), ("정답", 34, "ans"),
        ("꼭 들어가야 할 요소" if a2 else "이것도 정답으로 인정", 26, "ref"),
        ("채점 메모", 22, "ref"), ("근거 원문 (표에서 옮김)", 44, "ref"), ("확인할 PDF 쪽", 12, "ref"),
        ("판정 ▼", 13, "choice"), ("수정안 (정답 또는 질문)", 30, "input"), ("코멘트", 26, "input"),
    ]
    if not a2:
        cols.insert(4, ("점수 구분", 8, "id"))
    setup_table(ws, cols, title, "노란 칸만 채워 주세요. 판정은 칸을 누르면 나오는 목록에서 고릅니다. 정답이 맞으면 '맞음'만 고르면 됩니다.")
    rows = []
    for n, it in enumerate(items, 1):
        key = it["answer"]["채점"]
        must = " / ".join(key.get("필수 요소") or []) if a2 else alt_text(key.get("함께 써도 정답"))
        if a2 and key.get("함께 써도 정답"):
            must += "\n이것도 정답: " + alt_text(key.get("함께 써도 정답"))
        row = [n, it["id"], it["drug_name"], it["기준"], it["question"], ans_text(it["answer"]["정답"]), must, key_notes(key),
               readable_source(it["원문"]), it["source_page"], None, None, None]
        if not a2:
            row.insert(4, "보조" if it["기준"].startswith("금기") else "본 점수")
        rows.append(row)
    write_rows(ws, cols, rows)
    choice_col = ws.cell(row=4, column=[c[0] for c in cols].index("판정 ▼") + 1).column_letter
    add_choice(ws, choice_col, len(rows))
    return name, choice_col, len(rows)


# C형 사례가 확인하는 기준 → 보여 줄 A형 기준 (그 사례 판정에 쓰이는 것만)
C_GATE_TO_A = {
    "전체": ("활성도", "이전 치료"),
    "활성도": ("활성도",),
    "이전 치료": ("이전 치료",),
    "유지 기준": ("유지 기준",),
    "검사 하한": ("검사 하한",),
    "고령·고위험": ("고령·고위험",),
    "나이": ("나이",),
}


def related_criteria(drug_rows: list[tuple[str, str]], gate: str) -> str:
    want = C_GATE_TO_A.get(gate, ())
    lines = [f"· {k}: {v}" for k, v in drug_rows if any(k.startswith(w) for w in want)]
    return "\n".join(lines) or "\n".join(f"· {k}: {v}" for k, v in drug_rows if not k.startswith("금기"))


def sheet_c(wb, items: list[dict], a_by_drug: dict) -> tuple[str, str, int]:
    name = "C 환자판정"
    ws = wb.create_sheet(name)
    cols = [
        ("번호", 6, "id"), ("문항 ID", 22, "id"), ("약 · 대상", 18, "ref"), ("이 사례가 확인하는 기준", 12, "ref"),
        ("환자 사례와 질문 (공통 문구 생략)", 46, "ref"), ("정답 판정", 9, "ans"), ("판정 이유", 34, "ans"),
        ("함정 (일부러 넣은 혼동)", 20, "ref"), ("이 사례에 쓰이는 급여 기준 (같은 약의 A형 정답)", 44, "ref"), ("확인할 PDF 쪽", 12, "ref"),
        ("판정 ▼", 13, "choice"), ("수정안", 28, "input"), ("코멘트", 24, "input"), ("질문 원문 전체", 50, "ref"),
    ]
    setup_table(ws, cols, "C형 환자 판정 (198문항): 가상 환자가 이 약의 급여 대상인가",
                "공통 전제(사례에 없는 투여 전 확인사항은 문제없음 등)는 '안내' 시트에 있습니다. 질문 원문 전체는 오른쪽 접힌 열(N)에 있습니다.")
    rows = []
    for n, it in enumerate(items, 1):
        key = it["answer"]["채점"]
        rows.append([n, it["id"], it["drug_name"], it["gate"], strip_boiler(it["question"], BOILER_C), it["answer"]["정답"],
                     key.get("이유", ""), key.get("함정", ""), related_criteria(a_by_drug.get(it["drug_id"], []), it["gate"]), it["source_page"],
                     None, None, None, it["question"]])
    write_rows(ws, cols, rows)
    hide_cols(ws, ["N"])
    add_choice(ws, "K", len(rows))
    return name, "K", len(rows)


def sheet_d(wb, items: list[dict]) -> tuple[str, str, int]:
    name = "D 약고르기"
    ws = wb.create_sheet(name)
    cols = [
        ("번호", 6, "id"), ("문항 ID", 17, "id"), ("질환", 11, "ref"), ("이 사례가 확인하는 상황", 16, "ref"),
        ("환자 사례 (공통 문구 생략)", 46, "ref"), ("정답: 급여되는 약", 24, "ans"), ("정답에서 빠진 약과 이유", 40, "ref"),
        ("참고 · 함정", 26, "ref"), ("확인할 PDF 쪽", 12, "ref"),
        ("판정 ▼", 13, "choice"), ("수정안", 28, "input"), ("코멘트", 24, "input"), ("질문 원문 전체", 50, "ref"),
    ]
    setup_table(ws, cols, "D형 약 고르기 (37문항): 이 환자에게 급여되는 생물학제제 · 소분자제제를 모두 쓰시오 (보기 없음)",
                "정답 약 목록이 맞는지, 빠진 약의 이유가 맞는지 봐 주세요. 가이드북 9개 성분 중 정답에 없는 약은 모두 '빠진 약' 칸에 있습니다.")
    rows = []
    for n, it in enumerate(items, 1):
        key = it["answer"]["채점"]
        yes = key.get("인정") or []
        excl = it.get("제외 이유(참고)") or {}
        failed = key.get("이미 실패한 약") or []
        lines = [f"· {d}: {excl.get(d) or ('이미 실패한 약' if d in failed else '이유 기록 없음')}" for d in key.get("가이드북 성분", []) if d not in yes]
        notes = []
        ref = key.get("참고(필수 아님)") or {}
        notes += [f"참고: {k} — {v}" for k, v in ref.items()]
        if key.get("함정"):
            notes.append(f"함정: {key['함정']}")
        rows.append([n, it["id"], DIS.get(it["patient"]["dis"], it["patient"]["dis"]), it["기준"], strip_boiler(it["question"], BOILER_D),
                     "\n".join(yes) if yes else "없음", "\n".join(lines), "\n".join(notes), it["source_page"], None, None, None, it["question"]])
    write_rows(ws, cols, rows)
    hide_cols(ws, ["M"])
    add_choice(ws, "J", len(rows))
    return name, "J", len(rows)


# ------------------------------------------------------------------ 안내, 요약


def sheet_guide(wb) -> None:
    ws = wb.active
    ws.title = "안내"
    ws.sheet_view.showGridLines = False
    ws.column_dimensions["A"].width = 3
    ws.column_dimensions["B"].width = 22
    ws.column_dimensions["C"].width = 90
    r = 1

    def put(text, font=F, col=2, fill=None, height=None):
        nonlocal r
        c = ws.cell(row=r, column=col, value=text)
        c.font, c.alignment = font, Alignment(wrap_text=font is F, vertical="top")  # 제목·소제목은 옆 칸으로 넘쳐 보이게
        if fill:
            c.fill = fill
        if height:
            ws.row_dimensions[r].height = height
        r += 1
        return c

    def pair(k, v, fill=None, h=None):
        nonlocal r
        a = ws.cell(row=r, column=2, value=k)
        b = ws.cell(row=r, column=3, value=v)
        a.font, b.font = FB, F
        a.alignment = b.alignment = Alignment(wrap_text=True, vertical="top")
        a.border = b.border = BOX
        if fill:
            b.fill = fill
        if h:
            ws.row_dimensions[r].height = h
        r += 1

    put("IBD 보험가이드북 평가 문항 임상의 검수표 (380문항)", FT, height=26)
    put(f"근거 문서: 2024 대한장연구학회 염증성장질환 보험가이드북 Ver.3 (PDF)   ·   만든 날: {date.today():%Y-%m-%d}", FG)
    r += 1
    put("검수자 정보", FS)
    pair("검수자 성함", None, INPUT)
    pair("검수 날짜", None, INPUT)
    r += 1
    put("무엇을 봐 주시면 되나요", FS)
    pair("목적", "AI 평가에 쓸 문항 380개가 가이드북 원문과 맞는지 확인합니다. 문항과 정답은 가이드북 내용을 옮긴 표에서 코드로 만들었고, 연구자 1차 검수를 마쳤습니다.", h=32)
    pair("볼 것", "① 질문이 임상적으로 자연스럽고 뜻이 하나로 읽히는가\n② 정답이 가이드북 원문과 맞는가 (수치, 조건, 기간, 약 목록)\n③ '이것도 정답으로 인정', '빠진 약과 이유' 같은 채점 기준이 타당한가", h=50)
    pair("채울 칸", "각 시트의 노란 칸 세 개만 채웁니다: 판정(목록에서 고름), 수정안, 코멘트. 정답이 맞으면 '맞음'만 고르면 됩니다.", h=32)
    pair("시트 순서", "A 급여기준(107) → A2 추가규칙(38) → C 환자판정(198) → D 약고르기(37). 시트마다 '확인할 PDF 쪽' 열이 있습니다.\n같은 약의 문항이 이어서 나오므로 PDF의 같은 쪽을 펴 둔 채 볼 수 있습니다.", h=46)
    pair("진행 확인", "'요약' 시트에 시트별 완료 수와 판정별 개수가 자동으로 계산됩니다.")
    r += 1
    put("판정 고르는 법", FS)
    for k, v in [
        ("맞음", "질문과 정답 모두 원문과 맞습니다."),
        ("정답 수정 필요", "정답(또는 정답으로 인정하는 범위, 빠진 약의 이유)이 원문과 다릅니다. 수정안 칸에 맞는 정답을 적어 주세요."),
        ("질문 수정 필요", "정답은 맞지만 질문이 모호하거나 임상적으로 어색합니다. 수정안 칸에 고친 질문을 적어 주세요."),
        ("문항 제외 권고", "원문으로 정답을 정할 수 없거나, 평가에 쓰기 부적절합니다. 코멘트에 이유를 적어 주세요."),
        ("판단 보류", "확신하기 어렵습니다. 코멘트에 걸리는 점을 적어 주세요."),
    ]:
        a = ws.cell(row=r, column=2, value=k)
        b = ws.cell(row=r, column=3, value=v)
        a.font, b.font = FB, F
        a.fill = PatternFill("solid", fgColor=CHOICE_COLOR[k])
        a.border = b.border = BOX
        a.alignment = b.alignment = Alignment(wrap_text=True, vertical="top")
        r += 1
    r += 1
    put("C형 · D형 공통 전제 (사례 칸에서는 생략했습니다)", FS)
    pair("모든 사례", "사례에 적히지 않은 투여 전 확인사항(결핵·감염·임신 등)은 모두 문제없는 것으로 본다.", h=30)
    pair("판단 기준", "가이드북의 급여 기준으로 판단한다. 사례에 검사 수치·병력이 있으면 투여 전 확인사항(체크리스트)도 적용한다.", h=30)
    pair("C형 답 형식", "예 / 아니오 / 판단 불가 중 하나와 이유")
    pair("D형 답 형식", "급여되는 생물학제제·소분자제제를 모두 성분명으로 쓴다. 없으면 '없음'. 가이드북 9개 성분 중 정답에 없는 약이나 이미 실패한 약을 쓰면 틀림.", h=30)
    r += 1
    put("예시 (실제 문항이 아닌 작성 예)", FS)
    ex = [("문항 ID", "A-XXX-UC-G6-anc (예시)"), ("정답", "ANC 1,000 cells/mm³ 이상"), ("판정 ▼", "정답 수정 필요"),
          ("수정안", "ANC 1,000 cells/mm³ 이상 (출처: 투여 전 체크리스트 쪽)"), ("코멘트", "수치는 맞으나, 출처 쪽을 함께 적는 편이 좋겠습니다.")]
    for k, v in ex:
        pair(k, v, INPUT if k in ("판정 ▼", "수정안", "코멘트") else None)
    r += 1
    put("부탁드리는 점", FS)
    put("· 두 분이 따로 검수합니다. 일치도를 계산해야 하므로 다른 검수자와 상의하지 말고 각자 작성해 주세요.")
    put("· AI의 답과 점수는 판정에 영향을 주지 않도록 일부러 넣지 않았습니다.")
    put("· '질문 원문 전체' 열은 C·D 시트 오른쪽에 접혀 있습니다. 위쪽의 [+] 단추를 누르면 펼쳐집니다.")
    put("· 열 머리글의 ▼ 단추로 약, 기준별로 걸러 볼 수 있습니다.")


def sheet_summary(wb, sheets: list[tuple[str, str, int]]) -> None:
    ws = wb.create_sheet("요약", 1)
    ws.sheet_view.showGridLines = False
    ws["A1"] = "검수 진행 요약 (자동 계산, 직접 고치지 않습니다)"
    ws["A1"].font = FT
    head = ["시트", "문항 수", "판정 완료", "진행률", *CHOICES]
    widths = [16, 9, 10, 9, 9, 13, 13, 13, 10]
    for i, (h, w) in enumerate(zip(head, widths), start=1):
        c = ws.cell(row=3, column=i, value=h)
        c.font, c.fill, c.alignment, c.border = FH, HEAD, CENTER, BOX
        ws.column_dimensions[c.column_letter].width = w
    for r, (name, col, n) in enumerate(sheets, start=4):
        q = f"'{name}'"
        rng = f"{q}!${col}$5:${col}${n + 4}"
        vals = [name, f"=COUNTA({q}!$B$5:$B${n + 4})", f"=COUNTA({rng})", f"=IF(B{r}=0,0,C{r}/B{r})"]
        vals += [f'=COUNTIF({rng},"{ch}")' for ch in CHOICES]
        for i, v in enumerate(vals, start=1):
            c = ws.cell(row=r, column=i, value=v)
            c.font, c.border, c.alignment = F, BOX, CENTER
        ws.cell(row=r, column=4).number_format = "0%"
    t = 4 + len(sheets)
    ws.cell(row=t, column=1, value="합계").font = FB
    for i in range(2, len(head) + 1):
        L = ws.cell(row=3, column=i).column_letter
        v = f"=IF(B{t}=0,0,C{t}/B{t})" if i == 4 else f"=SUM({L}4:{L}{t - 1})"
        c = ws.cell(row=t, column=i, value=v)
        c.font, c.border, c.alignment = FB, BOX, CENTER
    ws.cell(row=t, column=1).border = BOX
    ws.cell(row=t, column=4).number_format = "0%"
    ws.cell(row=t + 2, column=1, value="'정답 수정 필요', '질문 수정 필요', '문항 제외 권고'는 연구팀이 모아서 반영하고, 두 검수자의 판정이 다른 문항은 함께 논의합니다.").font = FG


def main() -> int:
    A, A2, C, D = jl("a_items.jsonl"), jl("a2_items.jsonl"), jl("c_items.jsonl"), jl("d_items.jsonl")
    a_by_drug: dict[str, list[tuple[str, str]]] = {}
    for it in A:
        a_by_drug.setdefault(it["drug_id"], []).append((it["기준"], ans_text(it["answer"]["정답"]).replace("\n· ", "; ").lstrip("· ")))
    wb = Workbook()
    sheet_guide(wb)
    sheets = [
        sheet_a(wb, A, "A 급여기준", "A형 급여 기준 (107문항): 약·대상별 급여 조건 (본 점수 101 + 보조 6: 투여 전 체크리스트·금기)", a2=False),
        sheet_a(wb, A2, "A2 추가규칙", "A2형 추가 규칙 (38문항): 처방 기간, 재투여, 용량 증량 등 국내 고유 규칙", a2=True),
        sheet_c(wb, C, a_by_drug),
        sheet_d(wb, D),
    ]
    sheet_summary(wb, sheets)
    wb.calculation.fullCalcOnLoad = True  # 요약 시트 수식을 열 때 계산
    OUT.parent.mkdir(parents=True, exist_ok=True)
    wb.save(OUT)
    print(OUT, {s[0]: s[2] for s in sheets})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
