#!/usr/bin/env python3
"""모델만 바꿔 같은 프롬프트, 같은 설정으로 실험한다 (실행 입구 하나, 2026-12-02).

모델마다: 서버 띄우기 → 방법들 실행 → C/D 코드 채점(무료) → 에이전트 A/A2 답을 채점 입력으로 변환 → 서버 끄기.
설정은 models.SETTINGS 하나뿐이다 (모든 모델, 모든 유형 같음). 유료 채점(A/A2)은 여기서 하지 않는다.

  .venv_rag/bin/python run_screen.py --dry                                   # 무엇을 할지만 보기 (GPU 안 씀)
  .venv_rag/bin/python run_screen.py --models all --methods llm               # 기본 AI만, 8개 모델
  .venv_rag/bin/python run_screen.py --models Qwen3-14B --methods all --limit 2   # 시험: 유형마다 2문항

방법 (--methods)
  llm    : 기본 AI. 발췌 없이 물음 (폴더 이름 llm-same)
  rag    : 단순 RAG. gpt-5.6-terra 검색 발췌 5개 재사용 (폴더 이름 agent, 예전 이름 그대로)
  csvrag : CSV RAG. 저장해 둔 CSV 검색 상위 5행 재사용
  agent  : 새 단계형 에이전트 (backend/app/agent), 결과 eval_out/agent/<tag>_<모델>.jsonl
결과 요약: eval_out/screen/<tag>.jsonl (모델마다 한 줄: 서버 준비 초, 방법별 전체 초, C/D 정답률, 오류 수)
"""
from __future__ import annotations

import os

# 재랭커(torch)를 불러오기 전에 GPU를 고정한다: 실험은 A100 GPU 0 하나 (vLLM과 같은 GPU, 남는 메모리 사용)
os.environ.setdefault("CUDA_DEVICE_ORDER", "PCI_BUS_ID")
os.environ.setdefault("CUDA_VISIBLE_DEVICES", "0")
os.environ.setdefault("RAG_RERANK_DEVICE", "cuda")

import argparse  # noqa: E402
import json  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
from datetime import datetime  # noqa: E402
from pathlib import Path  # noqa: E402

from models import SETTINGS, pick  # noqa: E402

HERE = Path(__file__).resolve().parent
EV = HERE / "eval_out"
METHODS = {"llm": "llm-same", "rag": "agent", "csvrag": "csvrag", "agent": None}  # 기준선 폴더 이름 (agent는 따로)
TYPE_PREFIX = {"A": "", "A2": "a2_", "C": "c_", "D": "d_"}


def score_cd(run: str, typ: str) -> dict | None:
    """C/D형 기준선 답을 코드로 채점 (score_cases.py). 정답률과 문항 수를 돌려준다."""
    items = HERE / "output" / f"{typ.lower()}_items.jsonl"
    p = subprocess.run([sys.executable, str(HERE / "score_cases.py"), "--run", run, "--items", str(items)], cwd=HERE,
                       capture_output=True, text=True)
    summ = EV / run / "summary_code.json"
    if p.returncode != 0 or not summ.exists():
        print(f"  채점 실패 {run}: {p.stderr[-300:]}", flush=True)
        return None
    s = json.loads(summ.read_text(encoding="utf-8"))
    return {"문항": s.get("문항"), "정답률": s.get("정답률(완전 일치)", s.get("정답률"))}


def plan_text(models, methods, types, tag, limit) -> str:
    lines = [f"태그 {tag} / 모델 {len(models)}개 / 방법 {', '.join(methods)} / 유형 {', '.join(types)}" + (f" / 유형마다 {limit}문항" if limit else ""),
             f"설정: 추론 {SETTINGS['think']}(모델 기본값), temperature {SETTINGS['temperature']}, 출력 상한 {SETTINGS['max_tokens']}, "
             f"GPU {SETTINGS['gpu']}, 동시 요청 에이전트 {SETTINGS['workers_agent']} / 기준선 {SETTINGS['workers_baseline']}"]
    for m in models:
        lines.append(f"  {m.name:30} 추론 {m.reasoning:3}  파서 {m.reasoning_parser or '-':14} 폴더 {'있음' if m.path.exists() else '없음!'}")
    lines.append("결과 폴더 예: " + ", ".join(f"{TYPE_PREFIX[t]}{METHODS[x]}_{tag}_<모델>" for x in methods if METHODS[x] for t in types[:1])
                 + (f", agent/{tag}_<모델>.jsonl" if "agent" in methods else ""))
    return "\n".join(lines)


def run_model(m, methods, types, tag, limit) -> dict:
    from agent_to_answers import convert
    from eval_baselines import run_baselines
    from local_server import served
    from run_agent_tune import run_agent

    label = f"{tag}_{m.name}"
    rec = {"태그": tag, "모델": m.name, "hf": m.hf_id, "revision": m.revision, "추론": m.reasoning, "파서": m.reasoning_parser,
           "설정": SETTINGS, "유형": types, "제한": limit, "시작": datetime.now().isoformat(timespec="seconds"), "방법": {}}
    with served(m, HERE / "logs" / f"screen_{label}_server.log") as ready:
        rec["서버 준비 초"] = ready
        print(f"== {m.name}: 서버 준비 {ready}초", flush=True)
        arms = [METHODS[x] for x in methods if METHODS[x]]
        if arms:
            t0 = time.perf_counter()
            s = run_baselines(str(m.path), label, arms=arms, types=types, limit=limit)
            rec["기준선 전체 초"] = round(time.perf_counter() - t0, 1)
            rec["기준선 조건별"] = s["조건별"]
        if "agent" in methods:
            t0 = time.perf_counter()
            s = run_agent(str(m.path), label, types=types, limit=limit)
            rec["방법"]["agent"] = {"전체 초": round(time.perf_counter() - t0, 1), "유형별": s["유형별"]}
            if any(t in types for t in ("A", "A2")):
                rec["방법"]["agent"]["A/A2 변환"] = convert(label, f"agt_{label}", m.name)
    # 서버를 끈 뒤 채점 (GPU 필요 없음)
    for x in methods:
        if not METHODS[x]:
            continue
        r = rec["방법"].setdefault(x, {})
        for t in ("C", "D"):
            if t in types:
                r[t] = score_cd(f"{TYPE_PREFIX[t]}{METHODS[x]}_{label}", t)
    rec["끝"] = datetime.now().isoformat(timespec="seconds")
    return rec


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--models", nargs="+", default=["all"], help="all 또는 models.py의 이름")
    ap.add_argument("--methods", nargs="+", default=["all"], help="all 또는 llm rag csvrag agent")
    ap.add_argument("--types", nargs="+", default=SETTINGS["types"], choices=list(TYPE_PREFIX))
    ap.add_argument("--tag", default="scr", help="결과 이름 앞에 붙는 태그")
    ap.add_argument("--limit", type=int, help="유형마다 앞 N문항만 (시험용, 태그 뒤에 _limN이 붙는다)")
    ap.add_argument("--dry", action="store_true", help="계획만 보이고 끝 (GPU 안 씀)")
    a = ap.parse_args()
    methods = list(METHODS) if a.methods == ["all"] else a.methods
    bad = [x for x in methods if x not in METHODS]
    if bad:
        raise SystemExit(f"모르는 방법: {bad}. 고를 수 있는 것: {list(METHODS)}")
    models = pick(a.models)
    tag = a.tag + (f"_lim{a.limit}" if a.limit else "")
    print(plan_text(models, methods, a.types, tag, a.limit), flush=True)
    if a.dry:
        return 0
    out = EV / "screen" / f"{tag}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    for m in models:
        try:
            rec = run_model(m, methods, a.types, tag, a.limit)
        except Exception as e:  # noqa: BLE001  한 모델이 실패해도 다음 모델로
            rec = {"태그": tag, "모델": m.name, "오류": f"{type(e).__name__}: {e}", "끝": datetime.now().isoformat(timespec="seconds")}
            print(f"!! {m.name} 실패: {rec['오류']}", flush=True)
        with out.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"요약: {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
