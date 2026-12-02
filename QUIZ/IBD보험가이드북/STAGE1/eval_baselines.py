#!/usr/bin/env python3
"""기준선 3가지를 떠 있는 vLLM 서버(OpenAI 호환, 포트 8011)로 돌린다 (2026-12-02, 로컬 모델 8개 선별용).

  - llm-same : 기본 AI. 발췌 없음, RAG와 같은 지시문 틀 (eval_claude_batch.no_rag_prompt)
  - agent    : 단순 RAG. gpt-5.6-terra 에이전트가 찾은 PDF 발췌 5개 재사용 (eval_claude_batch.agent_prompt)
               폴더 이름이 예전부터 'agent'라 그대로 둔다. 새 에이전트(run_agent_tune.py)와 다르다.
  - csvrag   : CSV RAG. eval_out/csv_rag/retrieved_<유형>.jsonl의 CSV 행 상위 5 재사용 (agent_prompt)
지시문·발췌 형식은 이전 실험과 글자까지 같고, 설정은 models.SETTINGS를 따른다 (temperature 0, 추론 기본값, 출력 상한 16384).
생각하는 모델은 서버에 추론 파서가 있어야 한다 (local_server.served가 models.py에 따라 붙인다).

보통은 run_screen.py가 모델마다 서버를 띄우고 run_baselines()를 부른다. 따로 쓸 때:
  AGENT_LLM_MODEL=/data1/BMAI/seongmin/Qwen3-14B .venv_rag/bin/python eval_baselines.py --label scr_Qwen3-14B
결과: eval_out/{,a2_,c_,d_}<arm>_<label>/answers.jsonl (기존 답과 같은 모양). 이미 받은 답은 건너뛴다.
시간 기록: 문항마다 시작/끝 시각, 초, 입력·출력 토큰, 생각 글. 실행 요약은 eval_out/baselines/<label>_runs.jsonl.
채점: C·D형 score_cases.py (무료), A·A2형 regrade_v2_batch.py (유료, 승인 후).
"""
from __future__ import annotations

import argparse
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import eval_claude_batch as B
from common import strip_think
from models import SETTINGS

CSV_DIR = B.EV / "csv_rag"
ARMS = ["llm-same", "agent", "csvrag"]


def tasks(types, arms, label, limit: int | None = None) -> list[dict]:
    todo, skipped = [], []
    for typ in types:
        items = B.jl(B.OUT / B.TYPES[typ])[: limit or None]
        gpt = {r["id"]: r for r in B.jl(B.EV / B.run_name(typ, "agent", B.GPT_AGENT) / "answers.jsonl")}
        old_q = {r["id"]: r["question"] for r in B.jl(B.A_BACKUP)} if typ == "A" and B.A_BACKUP.exists() else {}
        csv = {r["id"]: r for r in B.jl(CSV_DIR / f"retrieved_{typ}.jsonl")}
        for arm in arms:
            path = B.EV / B.run_name(typ, arm, label) / "answers.jsonl"
            done = {r["id"] for r in B.jl(path)} if path.exists() else set()
            for item in items:
                if item["id"] in done:
                    continue
                sources = None
                if arm == "llm-same":
                    system, user = B.no_rag_prompt(item)
                elif arm == "agent":
                    row = gpt.get(item["id"])
                    sources = ((row or {}).get("응답") or {}).get("sources") or []
                    asked = (row or {}).get("질문") or old_q.get(item["id"])
                    if not row or asked != item["question"] or not sources:
                        skipped.append(f"{arm} {item['id']}")
                        continue
                    system, user = B.agent_prompt(item, sources)
                else:  # csvrag
                    got = csv.get(item["id"])
                    if not got or got["question"] != item["question"] or not got["sources"]:
                        skipped.append(f"{arm} {item['id']}")
                        continue
                    sources = got["sources"]
                    system, user = B.agent_prompt(item, sources)
                todo.append({"type": typ, "arm": arm, "item": item, "sources": sources, "system": system, "user": user, "path": path})
    if skipped:
        print(f"건너뜀(발췌 없음/질문 다름) {len(skipped)}: {skipped[:5]}", flush=True)
    return todo


def run_baselines(model: str, label: str, *, arms=ARMS, types=None, workers: int | None = None, max_tokens: int | None = None,
                  think: str | None = None, limit: int | None = None, base_url: str | None = None) -> dict:
    """떠 있는 서버에 기준선을 돌리고 조건별 요약을 돌려준다. model은 서버가 띄운 이름(로컬 경로)."""
    from openai import OpenAI

    types = types or SETTINGS["types"]
    workers = workers or SETTINGS["workers_baseline"]
    max_tokens = max_tokens or SETTINGS["max_tokens"]
    think = think or SETTINGS["think"]
    client = OpenAI(base_url=base_url or os.environ.get("AGENT_LLM_BASE_URL", "http://127.0.0.1:8011/v1"), api_key="local",
                    timeout=900, max_retries=0)
    todo = tasks(types, arms, label, limit)
    print(f"할 일 {len(todo)}개 ({', '.join(arms)} / {', '.join(types)})", flush=True)
    lock = threading.Lock()

    def run(t: dict) -> dict:
        started = datetime.now().isoformat(timespec="seconds")
        t0 = time.perf_counter()
        text, reasoning, n_in, n_out, finished, err = "", None, None, None, False, None
        try:
            r = client.chat.completions.create(
                model=model, messages=[{"role": "system", "content": t["system"]}, {"role": "user", "content": t["user"]}],
                temperature=SETTINGS["temperature"], max_tokens=max_tokens,
                extra_body={"chat_template_kwargs": {"enable_thinking": think == "on"}} if think != "default" else None)
            msg = r.choices[0].message
            text = msg.content or ""
            # 추론 파서가 있으면 생각 글은 content가 아니라 따로 온다
            reasoning = getattr(msg, "reasoning_content", None) or getattr(msg, "reasoning", None)
            n_in, n_out = r.usage.prompt_tokens, r.usage.completion_tokens
            finished = r.choices[0].finish_reason == "stop"
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
        sec = round(time.perf_counter() - t0, 2)
        it = t["item"]
        row = {"id": it["id"], "질문": it["question"], "reply": strip_think(text) or "(답 없음: 오류)", "생각 포함 원문": text, "생각": reasoning,
               "대상": model, "시각": started, "끝난 시각": datetime.now().isoformat(timespec="seconds"), "초": sec,
               "생각 모드": think, "temperature": SETTINGS["temperature"], "끝남": finished, "오류": err, "동시 요청": workers,
               "usage": {"input_tokens": n_in, "output_tokens": n_out}}
        if t["sources"] is not None:
            row["응답"] = {"answer": row["reply"], "sources": t["sources"],
                          "발췌 출처": "eval_out/csv_rag/retrieved_<유형>.jsonl (CSV 행 상위 5)" if t["arm"] == "csvrag" else f"{B.GPT_AGENT} 에이전트 검색 결과 재사용"}
        with lock:
            t["path"].parent.mkdir(parents=True, exist_ok=True)
            with t["path"].open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return {"arm": t["arm"], "type": t["type"], "sec": sec, "out": n_out or 0, "err": err, "finished": finished}

    stats: dict = {}
    wall0 = time.perf_counter()
    with ThreadPoolExecutor(workers) as ex:
        for n, fut in enumerate(as_completed([ex.submit(run, t) for t in todo]), 1):
            r = fut.result()
            s = stats.setdefault((r["arm"], r["type"]), {"n": 0, "sec": 0.0, "out": 0, "err": 0, "cut": 0})
            s["n"] += 1; s["sec"] += r["sec"]; s["out"] += r["out"]; s["err"] += r["err"] is not None; s["cut"] += not r["finished"]
            if n % 50 == 0 or n == len(todo):
                print(f"[{n}/{len(todo)}] {round(time.perf_counter() - wall0)}초", flush=True)
    wall = round(time.perf_counter() - wall0, 1)
    summary = {"label": label, "model": model, "시각": datetime.now().isoformat(timespec="seconds"), "전체 초": wall,
               "동시 요청": workers, "문항": len(todo), "생각 모드": think,
               "조건별": {f"{k[0]}/{k[1]}": {**v, "평균 초": round(v["sec"] / v["n"], 2)} for k, v in stats.items()}}
    out = B.EV / "baselines" / f"{label}_runs.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(summary, ensure_ascii=False) + "\n")
    for (arm, typ), v in sorted(stats.items()):
        print(f"{arm} {typ}: {v['n']}문항, 평균 {v['sec'] / v['n']:.1f}초, 출력 {v['out'] / v['n']:.0f}토큰, 오류 {v['err']}, 끝까지 못 감 {v['cut']}", flush=True)
    print(f"전체 {wall}초", flush=True)
    return summary


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--arms", nargs="+", default=ARMS, choices=ARMS)
    ap.add_argument("--types", nargs="+", default=SETTINGS["types"], choices=list(B.TYPES))
    ap.add_argument("--workers", type=int, default=SETTINGS["workers_baseline"])
    ap.add_argument("--max-tokens", type=int, default=SETTINGS["max_tokens"])
    ap.add_argument("--think", choices=["default", "on", "off"], default=SETTINGS["think"], help="default = 아무것도 보내지 않음 (모델 기본값)")
    ap.add_argument("--limit", type=int, help="유형마다 앞 N문항만 (시험용)")
    a = ap.parse_args()
    run_baselines(os.environ.get("AGENT_LLM_MODEL", "Qwen/Qwen3-14B"), a.label, arms=a.arms, types=a.types, workers=a.workers,
                  max_tokens=a.max_tokens, think=a.think, limit=a.limit)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
