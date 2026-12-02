"""새 에이전트(backend/app/agent)를 튜닝용 문항에 돌리고 코드로 채점한다. 평가용(확장) 문항은 돌리지 않는다.

    GPU=0 .venv_rag/bin/python speed_bench.py serve --port 8011 --gpu 0 --prefix-cache   # 따로 띄워 둔다
    CUDA_DEVICE_ORDER=PCI_BUS_ID CUDA_VISIBLE_DEVICES=0 RAG_RERANK_DEVICE=cuda \
        .venv_rag/bin/python run_agent_tune.py --name base --types C D --workers 8

- C형: 가능/불가/판단 불가 → 예/아니오/판단 불가로 바꿔 정답 판정과 비교
- D형: '가능' 약 집합이 정답 '인정' 집합과 같으면 정답
- 판단 단계의 LLM 원래 출력(raw)도 저장한다 (조건 상태를 코드가 바꾸기 전 값)
결과: eval_out/agent/<name>.jsonl, 요약은 화면에 찍는다.

--rescore <name>: LLM을 다시 부르지 않고, 저장된 원래 출력을 지금 코드(judge.build_judgment)로 다시 모아 채점한다.
  코드 쪽 수정의 효과만 볼 때 쓴다. 근거는 받은 쪽 번호로 다시 만들므로 실제 실행과 조금 다를 수 있다.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "backend"))

from app.agent.docs import Guide, load_passages  # noqa: E402
from app.agent.llm import OpenAICompatLLM  # noqa: E402
from app.agent.pipeline import Agent, to_dict  # noqa: E402
from app.agent.retrieve import Retriever  # noqa: E402

FILES = {"A": "a_items.jsonl", "A2": "a2_items.jsonl", "C": "c_items.jsonl", "D": "d_items.jsonl"}  # 튜닝용 380문항만
VERDICT = {"가능": "예", "불가": "아니오", "판단 불가": "판단 불가"}


class Recording:
    """LLM 호출의 원래 JSON 출력을 남긴다."""

    def __init__(self, llm: OpenAICompatLLM) -> None:
        self.llm, self.raw = llm, []

    def json(self, system, user, schema, name):
        out = self.llm.json(system, user, schema, name)
        self.raw.append({"name": name, "out": out})
        return out


class LockedScorer:
    """재랭커를 한 번에 하나씩 쓴다. 스레드(문항)마다 기다린 시간과 계산 시간을 남긴다."""

    def __init__(self, scorer) -> None:
        self.scorer, self.lock, self.local = scorer, threading.Lock(), threading.local()

    def reset(self) -> None:
        self.local.times = []

    def times(self) -> list:
        return getattr(self.local, "times", [])

    def scored(self, question, passages):
        t0 = time.perf_counter()
        with self.lock:
            t1 = time.perf_counter()
            out = self.scorer.scored(question, passages)
        self.times().append({"wait": round(t1 - t0, 3), "compute": round(time.perf_counter() - t1, 3), "n": len(passages)})
        return out


def grade(item: dict, res: dict) -> tuple[object, bool]:
    if item["type"] == "C":
        pred = VERDICT.get(res["results"][0]["판정"], res["results"][0]["판정"]) if res["results"] else "판단 불가"
        return pred, pred == item["answer"]["채점"]["판정"]
    if item["type"] == "D":
        pred = sorted(d for r in res["results"] if r["판정"] == "가능" for d in r["약"])
        return pred, set(pred) == set(item["answer"]["채점"]["인정"])
    return None, None


def rescore(name: str) -> int:
    from app.agent.judge import UNDECIDED, YES, build_judgment
    from app.agent.retrieve import Evidence

    guide = Guide(load_passages())
    rows = [json.loads(l) for l in open(HERE / "eval_out" / "agent" / f"{name}.jsonl", encoding="utf-8")]
    items = {}
    for f in FILES.values():
        items.update({x["id"]: x for x in (json.loads(l) for l in open(HERE / "output" / f, encoding="utf-8"))})
    changed = []
    for row in rows:
        res = row["result"]
        if not res:
            continue
        judges = [x["out"] for x in row["raw"] if x["name"] == "judge"]
        k = 0
        for r in res["results"]:
            k += 2 if r["다시 찾음"] else 1
            raw = judges[k - 1]
            ev = Evidence()
            ev.add([d for d in guide.docs if d.page in r["받은 쪽"]])
            j = build_judgment(raw, patient=res["frame"]["환자"], evidence=ev, drugs=r["약"])
            v = j.verdict
            missing = [c for drug in r["약"] for dis in res["frame"]["질환"] or [None] for c in guide.checklists_for(drug, dis) if c.page not in ev.pages]
            if v == YES and missing:
                v = UNDECIDED
            r["판정"] = v
        pred, ok = grade(items[row["id"]], res)
        if ok != row["correct"]:
            changed.append((row["id"], row["pred"], pred, ok))
        row["pred"], row["correct"] = pred, ok
    for t in ("A", "A2", "C", "D"):
        rs = [r for r in rows if r["type"] == t]
        if rs:
            print(f"{t}: {sum(r['correct'] for r in rs)}/{len(rs)} = {sum(r['correct'] for r in rs) / len(rs):.3f}")
    print(f"저장된 채점과 달라진 문항 {len(changed)}개 (맞음으로 {sum(c[3] for c in changed)}, 틀림으로 {sum(not c[3] for c in changed)})")
    for c in changed:
        print("  ", "O" if c[3] else "X", c[0], c[1], "→", c[2])
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name")
    ap.add_argument("--rescore", metavar="NAME")
    ap.add_argument("--types", nargs="+", default=["C", "D"], choices=list(FILES))
    ap.add_argument("--workers", type=int, default=8)
    # default = 아무것도 보내지 않고 모델 기본값을 따른다 (2026-12-02 결정: 추론은 모두 모델 기본값)
    ap.add_argument("--think", choices=["default", "on", "off"], default="default")
    ap.add_argument("--ids", nargs="*", help="이 문항만")
    a = ap.parse_args()
    if a.rescore:
        return rescore(a.rescore)

    items = []
    for t in a.types:
        items += [json.loads(l) for l in open(HERE / "output" / FILES[t], encoding="utf-8")]
    if a.ids:
        items = [x for x in items if x["id"] in set(a.ids)]
    out_path = HERE / "eval_out" / "agent" / f"{a.name}.jsonl"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    done = set()
    if out_path.exists():
        done = {json.loads(l)["id"] for l in open(out_path, encoding="utf-8")}
    todo = [x for x in items if x["id"] not in done]
    print(f"{len(items)}문항, 남은 것 {len(todo)}", flush=True)

    from app.rag.rerank import Reranker

    guide = Guide(load_passages())
    scorer = LockedScorer(Reranker())
    write = threading.Lock()

    def run(item: dict) -> dict:
        llm = Recording(OpenAICompatLLM(thinking={"on": True, "off": False}.get(a.think), timeout=900))
        agent = Agent(guide, Retriever(guide, scorer), llm)
        scorer.reset()
        started = time.strftime("%Y-%m-%dT%H:%M:%S")
        t0 = time.perf_counter()
        try:
            res, err = to_dict(agent.run(item["question"])), None
        except Exception as e:  # noqa: BLE001
            res, err = None, f"{type(e).__name__}: {e}"
        pred, ok = grade(item, res) if res else (None, False)
        row = {"id": item["id"], "type": item["type"], "question": item["question"], "gold": item["answer"], "pred": pred, "correct": ok,
               "seconds": round(time.perf_counter() - t0, 2), "error": err, "raw": llm.raw,
               "out_tokens": [c.out_tokens for c in llm.llm.calls], "result": res,
               # 시간 기록: 문항 시작/끝 시각, LLM 호출마다(단계, 초, 입력·출력 토큰), 재랭커 호출마다(기다림, 계산)
               "think": a.think, "started": started, "ended": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "calls": [vars(c) for c in llm.llm.calls], "llm_seconds": round(sum(c.seconds for c in llm.llm.calls), 2),
               "rerank": scorer.times(), "rerank_seconds": round(sum(x["compute"] for x in scorer.times()), 2),
               "rerank_wait": round(sum(x["wait"] for x in scorer.times()), 2)}
        with write, open(out_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return row

    n = 0
    with ThreadPoolExecutor(a.workers) as ex:
        for fut in as_completed([ex.submit(run, x) for x in todo]):
            r = fut.result()
            n += 1
            print(f"[{n}/{len(todo)}] {r['id']} {'O' if r['correct'] else 'X'} {r['seconds']}s {r['error'] or ''}", flush=True)

    rows = [json.loads(l) for l in open(out_path, encoding="utf-8")]
    for t in a.types:
        rs = [r for r in rows if r["type"] == t]
        if t in ("A", "A2"):  # 서술형은 여기서 채점하지 않는다 (agent_to_answers.py → regrade_v2_batch.py)
            print(f"{t}: 답 {sum(r['result'] is not None for r in rs)}/{len(rs)}, 오류 {sum(r['error'] is not None for r in rs)}")
        elif rs:
            print(f"{t}: {sum(r['correct'] for r in rs)}/{len(rs)} = {sum(r['correct'] for r in rs) / len(rs):.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
