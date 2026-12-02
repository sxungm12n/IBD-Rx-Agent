"""에이전트 결과(eval_out/agent/<name>.jsonl)의 A/A2 답을 채점 입력(eval_out/<run>/answers.jsonl)으로 옮긴다.

  .venv_rag/bin/python agent_to_answers.py --name scr_Qwen3-14B --run agt_Qwen3-14B
  → eval_out/agt_Qwen3-14B/answers.jsonl (A), eval_out/a2_agt_Qwen3-14B/answers.jsonl (A2)
그다음 regrade_v2_batch.py build --job agt_Qwen3-14B:output/a_items.jsonl --job a2_agt_Qwen3-14B:output/a2_items.jsonl
오류로 답이 없는 문항은 '(답 없음: 오류)'로 넣어 오답으로 채점되게 한다 (빠뜨리면 정확도가 부풀려진다).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
EV = HERE / "eval_out"


def convert(name: str, run: str, model: str = "") -> dict:
    """eval_out/agent/<name>.jsonl의 A/A2 답을 eval_out/<run>/, eval_out/a2_<run>/ answers.jsonl로 쓴다. 유형별 개수를 돌려준다."""
    rows = [json.loads(l) for l in open(EV / "agent" / f"{name}.jsonl", encoding="utf-8")]
    counts = {}
    for t, folder in (("A", run), ("A2", f"a2_{run}")):
        out = []
        for r in rows:
            if r["type"] != t:
                continue
            reply = (r["result"] or {}).get("answer") or "(답 없음: 오류)"
            out.append({"id": r["id"], "질문": r.get("question"), "reply": reply, "대상": model or r.get("model") or name,
                        "초": r["seconds"], "생각 모드": r.get("think", "off"), "끝남": r["error"] is None, "오류": r["error"],
                        "방식": "agent (run_agent_tune.py)"})
        if not out:
            continue
        d = EV / folder
        d.mkdir(parents=True, exist_ok=True)
        (d / "answers.jsonl").write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in out), encoding="utf-8")
        counts[folder] = {"문항": len(out), "오류": sum(not x["끝남"] for x in out)}
        print(f"{folder}: {len(out)}문항 (오류 {counts[folder]['오류']})")
    return counts


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True, help="eval_out/agent/<name>.jsonl")
    ap.add_argument("--run", required=True, help="채점 run 이름 (A2는 앞에 a2_가 붙는다)")
    ap.add_argument("--model", default="", help="대상 모델 이름 (기록용)")
    a = ap.parse_args()
    convert(a.name, a.run, a.model)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
