#!/usr/bin/env python3
"""eval_out/ 결과 폴더 목록을 eval_out/INDEX.md로 만든다 (읽기만 함, API 없음).

폴더 이름 규칙: <유형 접두사><방법>_<대상>. 유형 접두사는 A형 없음, a2_, c_, d_.
대상(모델)별로 방법 x 유형 표를 만들고, 칸에는 답 수와 채점 결과(C/D 코드 채점, A/A2 v2.1 채점)를 적는다.
새 결과가 생기면 다시 돌린다:  python3 make_eval_index.py
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
EV = HERE / "eval_out"
NAME = re.compile(r"^(a2_|c_|d_)?([a-z0-9][a-z0-9-]*)_(.+)$")
TYPE = {"a2_": "A2", "c_": "C", "d_": "D", None: "A"}


def lines(p: Path) -> int:
    with p.open(encoding="utf-8") as fh:
        return sum(1 for l in fh if l.strip())


def cell(d: Path) -> str:
    n = lines(d / "answers.jsonl")
    s = d / "summary_code.json"
    if s.exists():
        j = json.loads(s.read_text(encoding="utf-8"))
        acc = j.get("정답률(완전 일치)", j.get("정답률"))
        return f"{n} / {acc:.2f}" if isinstance(acc, (int, float)) else f"{n}"
    graded = sorted(x for x in d.glob("graded_v2*.jsonl") if "_r" not in x.stem)
    if graded:
        rows = [json.loads(l) for l in graded[-1].open(encoding="utf-8") if l.strip()]
        if rows and "최종" in rows[0]:
            ok = sum({"맞음": 1, "부분": 0.5}.get(r["최종"], 0) for r in rows)
            return f"{n} / {ok / len(rows):.2f}"
    return f"{n} / 채점 전"


def main() -> int:
    table: dict = defaultdict(lambda: defaultdict(dict))
    other = []
    for d in sorted(p for p in EV.iterdir() if p.is_dir()):
        m = NAME.match(d.name)
        if not m or not (d / "answers.jsonl").exists():
            other.append(d.name)
            continue
        prefix, method, target = m.groups()
        if method == "options":  # options_<방법>_<대상> (D형 보기 실험)
            sub, _, target = target.partition("_")
            method = f"options-{sub}"
        table[target][method][TYPE[prefix]] = cell(d)
    out = [f"# eval_out 결과 목록", "",
           f"`make_eval_index.py`가 {datetime.now():%Y-%m-%d %H:%M}에 만들었다. 칸 = 답 수 / 정답률 "
           "(C, D는 코드 채점 완전 일치, A, A2는 v2.1 채점 맞음 1, 부분 0.5). 채점 전이면 '채점 전'.", "",
           "폴더 이름은 `<유형 접두사><방법>_<대상>`이다. 방법: `llm` 기본 AI(원래 지시문), `llm-same` 기본 AI(RAG와 같은 틀), "
           "`agent` 단순 RAG(5쪽), `csvrag` CSV RAG, `loop-*` 선생–학생 루프, `agt` 단계형 에이전트 A/A2 변환본.", ""]
    for target in sorted(table):
        out += [f"## {target}", "", "| 방법 | A | A2 | C | D |", "| --- | --- | --- | --- | --- |"]
        for method in sorted(table[target]):
            r = table[target][method]
            out.append(f"| {method} | " + " | ".join(r.get(t, "") for t in ("A", "A2", "C", "D")) + " |")
        out.append("")
    out += ["## 그 밖의 폴더", "", ", ".join(f"`{x}`" for x in other), "",
            "- `agent/`: 단계형 에이전트 문항별 결과 (`run_agent_tune.py`), `screen/`: `run_screen.py` 모델별 요약, "
            "`baselines/`: `eval_baselines.py` 실행 요약, `openai_batch/`, `claude_batch/`: 배치 요청과 비용 기록", ""]
    (EV / "INDEX.md").write_text("\n".join(out), encoding="utf-8")
    print(f"eval_out/INDEX.md: 대상 {len(table)}개, 결과 폴더 {sum(len(v) for t in table.values() for v in t.values())}개, 그 밖 {len(other)}개")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
