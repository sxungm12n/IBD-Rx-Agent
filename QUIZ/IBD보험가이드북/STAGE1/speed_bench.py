#!/usr/bin/env python3
"""속도 측정: 정확도 실험과 똑같은 요청을 실시간 스트리밍으로 다시 보내 시간을 잰다 (2026-11-30, 설계 SPEED_PLAN.md).

- 문항마다 정확도 실험에서 실제로 거친 경로를 그대로 따른다:
  처음 답(0회차) → [검토 → 다시 답] … (teacher_loop 폴더의 meta.json·map.json·requests.jsonl에서 읽음).
  0회차 요청은 teacher_loop.student_messages / student_request로 만든다(에이전트와 같은 문장).
  기본 AI(llm-same)는 eval_claude_batch.no_rag_prompt.
- 요청은 기록된 원문을 그대로 보낸다(앞 단계에서 새로 만든 답을 넣지 않음). 그래서 입력은 정확도 실험과 글자까지 같고,
  출력 길이만 샘플링에 따라 달라진다.
- 호출은 기록된 제공자로 간다: local → 로컬 vLLM 서버(127.0.0.1), openai → Responses API, anthropic → Messages API.
  Qwen 답 + Opus 검토처럼 섞인 조건도 그대로 잰다. API 호출이 하나라도 있으면 --yes가 있어야 보낸다(과금, 실시간 단가).

사용 (STAGE1에서)
  .venv_rag/bin/python speed_bench.py sample                                   # 100문항 표본 + 워밍업 5문항 (무료)
  GPU=1 nohup .venv_rag/bin/python speed_bench.py serve > logs/speed_server.log 2>&1 &   # 로컬 vLLM 서버
  .venv_rag/bin/python speed_bench.py run --cond agent --student qwen --concurrency 1 --gpu 1
  .venv_rag/bin/python speed_bench.py run --cond loop --student qwen --arm self-g --concurrency 4 --gpu 1
  .venv_rag/bin/python speed_bench.py run --cond agent --student opus            # 예상 비용만 (API는 --yes 없으면 안 보냄)
  .venv_rag/bin/python speed_bench.py run --cond agent --student opus --yes
  .venv_rag/bin/python speed_bench.py summary
결과: eval_out/speed/<실행 이름>/ env.json · calls.jsonl · items.jsonl, 모음 eval_out/speed/summary.{json,md}
"""
from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common as C  # noqa: E402
import eval_claude_batch as B  # noqa: E402  (기본 AI 지시문)
import teacher_loop as T  # noqa: E402  (0회차 요청·루프 폴더·단가)

SPEED = T.EV / "speed"
SAMPLE = SPEED / "sample_100.json"
LOCAL_URL = "http://127.0.0.1:{port}/v1"
LOCAL_MODEL = "Qwen/Qwen3-14B"
# run_local_batch.py·_archive/scripts/eval_local_cuda.py와 같은 샘플링 (생각 켬 / 끔)
LOCAL_SAMPLING = {"on": {"temperature": 0.6, "top_p": 0.95, "top_k": 20}, "off": {"temperature": 0.7, "top_p": 0.8, "top_k": 20}}
LOCAL_MAX_TOKENS = 6000
CONDS = ["agent", "llm-same", "loop"]


# ---------------------------------------------------------------- 표본


def sample(a) -> int:
    if SAMPLE.exists() and not a.force:
        print(f"이미 있음: {SAMPLE.relative_to(HERE)} (다시 뽑으려면 --force. 이미 잰 결과와 짝이 안 맞게 됨)")
        return 1
    rng = random.Random(a.seed)
    by_type = {t: [r["id"] for r in C.read_jsonl(T.OUT / f)] for t, f in T.TYPES.items()}
    total = sum(map(len, by_type.values()))
    # 유형 비율대로 (가장 큰 나머지 방식으로 합을 n에 맞춤)
    raw = {t: a.n * len(v) / total for t, v in by_type.items()}
    k = {t: int(x) for t, x in raw.items()}
    for t in sorted(raw, key=lambda t: raw[t] - k[t], reverse=True)[: a.n - sum(k.values())]:
        k[t] += 1
    ids, warm = {}, []
    for t, v in by_type.items():
        pick = rng.sample(v, k[t] + 2)
        ids[t], warm = pick[: k[t]], warm + pick[k[t]:]
    rng.shuffle(warm)
    out = {"seed": a.seed, "n": a.n, "개수": k, "ids": ids, "warmup": warm[: a.warmup],
           "만든 시각": datetime.now().isoformat(timespec="seconds")}
    SPEED.mkdir(parents=True, exist_ok=True)
    SAMPLE.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{SAMPLE.relative_to(HERE)}: {k} · 워밍업 {len(out['warmup'])}문항")
    return 0


# ---------------------------------------------------------------- 문항별 호출 경로


def loop_dir(student: str, arm: str, source: str) -> Path:
    root = T.EV / ("teacher_loop" if student == "gpt" else f"teacher_loop_{T.STUDENTS[student][2]}")
    return root / (arm + ("-csv" if source == "csv" else ""))


def as_call(req: dict, stage: str, rnd: int) -> dict:
    """기록된 요청(로컬·OpenAI 배치·Anthropic 배치 모양) → 보낼 호출."""
    if "messages" in req and "params" not in req:
        provider, model = "local", req["model"]
    elif "body" in req:
        provider, model = "openai", req["body"]["model"]
    else:
        provider, model = "anthropic", req["params"]["model"]
    return {"stage": stage, "round": rnd, "provider": provider, "model": model, "req": req}


def round0_call(st: dict, student: str) -> dict:
    """처음 답: 처음 발췌(sources0개)만 붙이고 검토 없이 = 에이전트 답과 같은 요청."""
    T.STUDENT = student
    base = {"type": st["type"], "question": st["question"], "sources": st["sources"][: st["sources0"]],
            "reviews": [], "added": [], "answers": [], "round": 0}
    return as_call(T.student_request("r0", base), "answer", 0)


def llm_same_call(item: dict, student: str) -> dict:
    system, user = B.no_rag_prompt(item)
    provider, model, _ = T.STUDENTS[student]
    if provider == "local":
        req = T.local_request("r0", "student", system, user, model)
    elif provider == "anthropic":
        req = {"params": {"model": model, "max_tokens": T.OPUS_MAX_TOKENS, "output_config": {"effort": T.OPUS_EFFORT},
                          "system": system, "messages": [{"role": "user", "content": user}]}}
    else:
        req = {"body": {"model": model, "input": [{"role": "system", "content": system}, {"role": "user", "content": user}]}}
    return as_call(req, "answer", 0)


def build_paths(a, ids: list[str]) -> tuple[dict, str]:
    """{문항 id: [호출, …]}, 출처 설명."""
    if a.cond == "llm-same":
        items = {r["id"]: r for f in T.TYPES.values() for r in C.read_jsonl(T.OUT / f)}
        return {i: [llm_same_call(items[i], a.student)] for i in ids if i in items}, "eval_claude_batch.no_rag_prompt"
    arm = a.arm or "reask"          # agent: 0회차만 쓰므로 어느 루프 폴더든 같음 (reask는 모든 answerer에 있음)
    d = loop_dir(a.student, arm, a.source)
    if not (d / "state.jsonl").exists():
        sys.exit(f"루프 폴더 없음: {d.relative_to(HERE)}")
    meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
    state = {s["id"]: s for s in C.read_jsonl(d / "state.jsonl")}
    paths = {i: [round0_call(state[i], a.student)] for i in ids if i in state}
    if a.cond == "loop":
        for b in meta["batches"]:
            bd = d / "batches" / b["name"]
            kind, rnd = b["name"].split("_")[1], int(b["name"].rsplit("_r", 1)[1])
            cid_of = {v: k for k, v in json.loads((bd / "map.json").read_text(encoding="utf-8")).items()}
            reqs = {r["custom_id"]: r for r in C.read_jsonl(bd / "requests.jsonl")}
            for i in paths:
                if i in cid_of:
                    paths[i].append(as_call(reqs[cid_of[i]], "review" if kind == "teacher" else "revise", rnd))
    return paths, str(d.relative_to(HERE))


# ---------------------------------------------------------------- 스트리밍 호출 하나 재기


class Clients:
    def __init__(self, a):
        self.a = a
        self._lock = threading.Lock()
        self._c = {}

    def get(self, provider: str):
        with self._lock:
            if provider not in self._c:
                if provider == "local":
                    from openai import OpenAI
                    self._c[provider] = OpenAI(base_url=LOCAL_URL.format(port=self.a.port), api_key="local", timeout=900, max_retries=0)
                elif provider == "openai":
                    self._c[provider] = C.openai_client(timeout=900, max_retries=2)
                else:
                    self._c[provider] = C.anthropic_client(timeout=900, max_retries=2)
            return self._c[provider]


def measure(cl: Clients, call: dict, think: str) -> dict:
    """시각: 보낸 때부터 첫 출력 조각(생각 포함), 답 글자 시작, 끝까지. 토큰은 서버가 알려 준 값."""
    p, req = call["provider"], call["req"]
    rec = {"ttft": None, "answer_start": None, "e2e": None, "in_tok": None, "out_tok": None, "think_tok": None,
           "think_chars": 0, "answer_chars": 0, "finish": None, "error": None}
    text: list[str] = []
    t0 = time.perf_counter()
    stamp = lambda: round(time.perf_counter() - t0, 3)  # noqa: E731
    try:
        if p == "local":
            s = cl.get(p).chat.completions.create(
                model=cl.a.local_model or LOCAL_MODEL, messages=req["messages"], max_tokens=LOCAL_MAX_TOKENS, stream=True,
                stream_options={"include_usage": True}, seed=cl.a.seed, temperature=LOCAL_SAMPLING[think]["temperature"],
                top_p=LOCAL_SAMPLING[think]["top_p"],
                extra_body={"top_k": LOCAL_SAMPLING[think]["top_k"], "chat_template_kwargs": {"enable_thinking": think == "on"}})
            seen_close = think == "off"
            for ch in s:
                if ch.usage:
                    rec["in_tok"], rec["out_tok"] = ch.usage.prompt_tokens, ch.usage.completion_tokens
                if not ch.choices:
                    continue
                piece = ch.choices[0].delta.content or ""
                if piece:
                    rec["ttft"] = rec["ttft"] or stamp()
                    text.append(piece)
                    if not seen_close and "</think>" in "".join(text[-3:]):
                        seen_close = True
                    elif seen_close and rec["answer_start"] is None and piece.strip():
                        rec["answer_start"] = stamp()
                if ch.choices[0].finish_reason:
                    rec["finish"] = ch.choices[0].finish_reason
            full = "".join(text)
            answer = C.strip_think(full)
            rec["think_chars"], rec["answer_chars"] = len(full) - len(answer), len(answer)
        elif p == "openai":
            body = {k: v for k, v in req["body"].items()}
            s = cl.get(p).responses.create(**body, stream=True)
            for ev in s:
                if ev.type == "response.output_text.delta":
                    rec["ttft"] = rec["ttft"] or stamp()
                    rec["answer_start"] = rec["answer_start"] or rec["ttft"]
                    text.append(ev.delta)
                elif ev.type in ("response.completed", "response.incomplete"):
                    u = ev.response.usage
                    rec["in_tok"], rec["out_tok"] = u.input_tokens, u.output_tokens
                    rec["think_tok"] = getattr(u.output_tokens_details, "reasoning_tokens", None)
                    rec["finish"] = ev.response.status
            rec["answer_chars"] = len("".join(text))
        else:
            params = dict(req["params"])
            extra = {"output_config": params.pop("output_config")} if "output_config" in params else None
            s = cl.get(p).messages.create(**params, stream=True, extra_body=extra)
            for ev in s:
                if ev.type == "message_start":
                    rec["in_tok"] = ev.message.usage.input_tokens
                elif ev.type == "content_block_delta":
                    rec["ttft"] = rec["ttft"] or stamp()
                    if ev.delta.type == "text_delta":
                        rec["answer_start"] = rec["answer_start"] or stamp()
                        text.append(ev.delta.text)
                    elif ev.delta.type == "thinking_delta":
                        rec["think_chars"] += len(ev.delta.thinking)
                elif ev.type == "message_delta":
                    rec["out_tok"] = ev.usage.output_tokens
                    rec["finish"] = ev.delta.stop_reason
            rec["answer_chars"] = len("".join(text))
    except Exception as e:  # noqa: BLE001  (실패도 기록하고 계속)
        rec["error"] = f"{type(e).__name__}: {str(e)[:300]}"
    rec["e2e"] = stamp()
    if rec["out_tok"] and rec["ttft"] is not None and rec["e2e"] > rec["ttft"]:
        rec["out_tok_per_s"] = round(rec["out_tok"] / (rec["e2e"] - rec["ttft"]), 1)
    return rec


def price(model: str, n_in, n_out) -> float | None:
    if model not in T.PRICE or n_in is None or n_out is None:
        return None
    pi, po = T.PRICE[model]
    return (n_in * pi + n_out * po) / 1e6


# ---------------------------------------------------------------- 실행


def env_info(a, server: dict | None) -> dict:
    env = {"측정 시각": datetime.now().isoformat(timespec="seconds"), "동시 요청": a.concurrency, "생각 모드(로컬)": a.think,
           "seed": a.seed, "host": os.uname().nodename}
    if a.gpu is not None:
        q = "index,name,driver_version,memory.used,memory.total,utilization.gpu"
        try:
            out = subprocess.run(["nvidia-smi", f"--id={a.gpu}", f"--query-gpu={q}", "--format=csv,noheader"],
                                 capture_output=True, text=True, timeout=20).stdout.strip()
            env["GPU"] = dict(zip(q.split(","), [x.strip() for x in out.split(",")]))
        except (OSError, subprocess.TimeoutExpired):
            env["GPU"] = "nvidia-smi 실패"
    if server:
        env["로컬 서버"] = server
    return env


def local_server(a) -> dict:
    import urllib.request
    base = LOCAL_URL.format(port=a.port).rsplit("/v1", 1)[0]
    try:
        models = json.load(urllib.request.urlopen(base + "/v1/models", timeout=5))
        ver = json.load(urllib.request.urlopen(base + "/version", timeout=5))
    except OSError as e:
        sys.exit(f"로컬 vLLM 서버에 연결 안 됨 ({base}): {e}\n먼저: GPU=<번호> nohup .venv_rag/bin/python speed_bench.py serve > logs/speed_server.log 2>&1 &")
    m = models["data"][0]
    return {"url": base, "model": m["id"], "max_model_len": m.get("max_model_len"), "vllm": ver.get("version")}


def estimate(paths: dict) -> None:
    """API 호출 예상: 입력은 글자 수 × 토큰/자, 출력은 teacher_loop의 가정 범위 (실시간 단가 = 배치의 2배)."""
    tot, n = [0.0, 0.0], {}
    for calls in paths.values():
        for c in calls:
            if c["provider"] == "local":
                continue
            n[c["provider"]] = n.get(c["provider"], 0) + 1
            n_in = len(json.dumps(c["req"], ensure_ascii=False)) * T.TOKENS_PER_CHAR[c["provider"]]
            lo, hi = T.OUTPUT_PER_REQ["teacher" if c["stage"] == "review" else "student"]
            for j, o in enumerate((lo, hi)):
                tot[j] += price(c["model"], n_in, o) or 0
    if n:
        print(f"API 호출 {n} · 예상 비용(실시간 단가) ${tot[0]:.2f} ~ ${tot[1]:.2f}")


def run(a) -> int:
    if not SAMPLE.exists():
        sys.exit("표본이 없습니다. 먼저: speed_bench.py sample")
    if a.cond == "loop" and not a.arm:
        sys.exit("--cond loop은 --arm이 필요합니다 (예: opus-g, self-g, gpt-g, reask, route)")
    smp = json.loads(SAMPLE.read_text(encoding="utf-8"))
    ids = [i for t in T.TYPES for i in smp["ids"][t]][: a.limit or None]
    paths, src = build_paths(a, smp["warmup"] + ids)
    has_local = any(c["provider"] == "local" for v in paths.values() for c in v)
    # 워밍업 기본: 로컬이 섞이면 표본의 5문항, API만이면 0 (과금이고 서버를 데울 필요 없음)
    warm = smp["warmup"][: a.warmup if a.warmup is not None else (len(smp["warmup"]) if has_local else 0)]
    paths = {k: v for k, v in paths.items() if k in ids or k in warm}
    calls = sum(len(v) for k, v in paths.items() if k in ids)
    providers = sorted({c["provider"] for v in paths.values() for c in v})
    name = a.name or "_".join([a.cond, a.student] + ([a.arm] if a.arm and a.cond == "loop" else []) +
                              (["csv"] if a.source == "csv" else []) + (["think-off"] if a.think == "off" else []) +
                              [f"c{a.concurrency}"] + ([f"gpu{a.gpu}"] if a.gpu is not None else []) +
                              [datetime.now().strftime("%Y%m%d_%H%M")])
    print(f"[{name}] 출처 {src} · 문항 {len([i for i in ids if i in paths])} (+워밍업 {len([i for i in warm if i in paths])}) · "
          f"호출 {calls} · 제공자 {providers}")
    missing = [i for i in ids if i not in paths]
    if missing:
        print(f"  경로 없는 문항 {len(missing)}: {missing[:5]}")
    api = [p for p in providers if p != "local"]
    if api:
        estimate(paths)
        if not a.yes:
            print("API 호출이 있어 --yes 없이는 보내지 않습니다 (과금).")
            return 0
    if a.dry:
        return 0
    server = local_server(a) if "local" in providers else None

    od = SPEED / name
    od.mkdir(parents=True, exist_ok=True)
    env = env_info(a, server) | {"조건": a.cond, "answerer": a.student, "arm": a.arm, "source": a.source, "출처": src,
                                 "표본": SAMPLE.name, "문항": len(ids), "워밍업": len(warm), "제공자": providers}
    (od / "env.json").write_text(json.dumps(env, ensure_ascii=False, indent=1), encoding="utf-8")
    cl, lock = Clients(a), threading.Lock()
    type_of = {i: t for t, v in smp["ids"].items() for i in v}

    def one(i: str, warmup: bool) -> dict:
        t_start, rows = time.time(), []
        for c in paths[i]:
            r = {"id": i, "warmup": warmup, "stage": c["stage"], "round": c["round"], "provider": c["provider"],
                 "model": server["model"] if c["provider"] == "local" else c["model"],
                 "보낸 시각": datetime.now().isoformat(timespec="milliseconds")} | measure(cl, c, a.think)
            r["cost_usd"] = None if c["provider"] == "local" else price(c["model"], r["in_tok"], r["out_tok"])
            rows.append(r)
            with lock, (od / "calls.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
            if r["error"]:
                break
        stages: dict = {}
        for r in rows:
            stages[r["stage"]] = round(stages.get(r["stage"], 0) + r["e2e"], 3)
        costs = [r["cost_usd"] for r in rows if r["cost_usd"] is not None]
        item = {"id": i, "type": type_of.get(i), "warmup": warmup,
                "total_s": round(time.time() - t_start, 3), "stage_s": stages, "calls": len(rows),
                "first_ttft": rows[0]["ttft"] if rows else None,
                "in_tok": sum(r["in_tok"] or 0 for r in rows), "out_tok": sum(r["out_tok"] or 0 for r in rows),
                "api_cost_usd": round(sum(costs), 5) if costs else None, "error": next((r["error"] for r in rows if r["error"]), None)}
        with lock, (od / "items.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
        return item

    for i in warm:              # 워밍업은 하나씩 (결과에서 뺌)
        if i in paths:
            one(i, True)
    todo = [i for i in ids if i in paths]
    t0, done = time.time(), 0
    with ThreadPoolExecutor(max_workers=a.concurrency) as ex:
        for it in ex.map(lambda i: one(i, False), todo):
            done += 1
            print(f"  {done}/{len(todo)} {it['id']:28} {it['total_s']:7.1f}초 호출 {it['calls']}"
                  + (f"  오류 {it['error'][:60]}" if it["error"] else ""), flush=True)
    wall = time.time() - t0
    env |= {"측정 벽시계(초)": round(wall, 1), "분당 문항": round(len(todo) / wall * 60, 2)}
    (od / "env.json").write_text(json.dumps(env, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"끝: {od.relative_to(HERE)} · {wall / 60:.1f}분 · 분당 {env['분당 문항']}문항")
    return 0


# ---------------------------------------------------------------- 모아 보기


def q(xs: list, p: float):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    return round(statistics.median(xs), 2) if p == 0.5 else round(xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))], 2)


def summary(a) -> int:
    rows = []
    for d in sorted(SPEED.glob("*/env.json")):
        env = json.loads(d.read_text(encoding="utf-8"))
        items = [r for r in C.read_jsonl(d.parent / "items.jsonl", missing_ok=True) if not r["warmup"]]
        calls = [r for r in C.read_jsonl(d.parent / "calls.jsonl", missing_ok=True) if not r["warmup"]]
        if not items:
            continue
        ok = [r for r in items if not r["error"]]
        tot = [r["total_s"] for r in ok]
        stage = {s: q([r["stage_s"].get(s) for r in ok if s in r["stage_s"]], 0.5) for s in ("answer", "review", "revise")}
        costs = [r["api_cost_usd"] for r in ok if r["api_cost_usd"] is not None]
        gpu = env.get("GPU", {}) if isinstance(env.get("GPU"), dict) else {}
        rows.append({"실행": d.parent.name, "조건": env["조건"], "answerer": env["answerer"], "arm": env.get("arm"),
                     "제공자": "+".join(env["제공자"]), "GPU": gpu.get("name"), "동시": env["동시 요청"],
                     "생각": env.get("생각 모드(로컬)"), "문항": len(items), "오류": len(items) - len(ok),
                     "문항당 초 중앙값": q(tot, 0.5), "p90": q(tot, 0.9),
                     "첫 토큰 초 중앙값": q([r["ttft"] for r in calls if r["stage"] == "answer" and r["round"] == 0], 0.5),
                     "답 시작 초 중앙값": q([r["answer_start"] for r in calls if r["stage"] == "answer" and r["round"] == 0], 0.5),
                     "단계 중앙값": stage, "호출 수 평균": round(statistics.mean(r["calls"] for r in ok), 2) if ok else None,
                     "출력 토큰 중앙값": q([r["out_tok"] for r in ok], 0.5),
                     "초당 출력 토큰 중앙값": q([r.get("out_tok_per_s") for r in calls], 0.5),
                     "분당 문항": env.get("분당 문항"), "문항당 API 비용": round(statistics.mean(costs), 4) if costs else None})
    (SPEED / "summary.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    head = ["실행", "제공자", "GPU", "동시", "문항", "오류", "문항당 초 중앙값", "p90", "첫 토큰 초 중앙값", "답 시작 초 중앙값", "호출 수 평균",
            "초당 출력 토큰 중앙값", "분당 문항", "문항당 API 비용"]
    md = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    md += ["| " + " | ".join("" if r[h] is None else str(r[h]) for h in head) + " |" for r in rows]
    (SPEED / "summary.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))
    return 0


# ---------------------------------------------------------------- 로컬 서버


def serve(a) -> int:
    """run_local_batch.py와 같은 모델·정밀도로 OpenAI 호환 서버를 127.0.0.1에만 연다(밖에서 접속 불가).
    접두사 캐시는 기본으로 끈다: 같은 요청을 여러 번 재므로, 켜면 뒤 실행일수록 첫 토큰이 빨라져 비교가 흐려진다."""
    gpu = os.environ.get("GPU", str(a.gpu if a.gpu is not None else 1))
    # 실험은 A100에서만 (2026-11-30 결정): 하드웨어를 고정해 결과를 비교한다
    names = subprocess.run(["nvidia-smi", "--query-gpu=index,name", "--format=csv,noheader"], capture_output=True, text=True).stdout
    picked = {i.strip(): n.strip() for i, n in (l.split(",", 1) for l in names.splitlines() if "," in l)}
    bad = [g for g in gpu.split(",") if "A100" not in picked.get(g.strip(), "")]
    if bad and not a.any_gpu:
        sys.exit(f"GPU {bad}는 A100이 아닙니다 ({[picked.get(g.strip()) for g in bad]}). 실험은 A100(0·1)에서만 합니다. 꼭 필요하면 --any-gpu")
    env = os.environ | {"CUDA_DEVICE_ORDER": "PCI_BUS_ID", "CUDA_VISIBLE_DEVICES": gpu, "VLLM_USE_FLASHINFER_SAMPLER": "0"}
    cmd = [str(HERE / ".venv_cuda" / "bin" / "vllm"), "serve", a.local_model or LOCAL_MODEL, "--host", "127.0.0.1",
           "--port", str(a.port), "--dtype", "bfloat16", "--max-model-len", str(a.max_model_len),
           "--gpu-memory-utilization", str(a.gpu_util), "--seed", str(a.seed)]
    cmd += ["--enable-prefix-caching"] if a.prefix_cache else ["--no-enable-prefix-caching"]
    # 생각(추론)하는 모델은 파서가 있어야 생각을 마친 뒤 JSON 스키마가 적용된다 (없으면 첫 토큰부터 JSON이라 생각을 못 함)
    cmd += ["--reasoning-parser", a.reasoning_parser] if a.reasoning_parser else []
    print(f"GPU {gpu}: {' '.join(cmd)}", flush=True)
    os.execve(cmd[0], cmd, env)   # 이 프로세스가 곧 서버 (끄면 그대로 끝남)


def main() -> int:
    p = argparse.ArgumentParser(description="속도 측정 (SPEED_PLAN.md)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sample", help="문항 표본 (무료)")
    s.add_argument("--n", type=int, default=100)
    s.add_argument("--warmup", type=int, default=5)
    s.add_argument("--seed", type=int, default=20261130)
    s.add_argument("--force", action="store_true")
    for name in ("run", "serve"):
        x = sub.add_parser(name)
        x.add_argument("--port", type=int, default=8011)
        x.add_argument("--seed", type=int, default=0)
        x.add_argument("--gpu", type=int, help="기록용 GPU 번호 (serve는 이 GPU에 띄움, 환경 변수 GPU가 우선)")
        x.add_argument("--local-model", help=f"로컬 모델 (기본 {LOCAL_MODEL})")
        if name == "run":
            x.add_argument("--cond", required=True, choices=CONDS, help="agent: 처음 답만 · llm-same: 발췌 없음 · loop: 검토·다시 답 포함")
            x.add_argument("--student", required=True, choices=list(T.STUDENTS), help="answerer")
            x.add_argument("--arm", help="loop 조건 폴더 이름 (opus-g, gpt-g, self-g, qwen-g, reask, route)")
            x.add_argument("--source", choices=["pdf", "csv"], default="pdf")
            x.add_argument("--concurrency", type=int, default=1)
            x.add_argument("--think", choices=["on", "off"], default="on", help="로컬 Qwen 생각 모드")
            x.add_argument("--limit", type=int, help="앞에서 N문항만 (시험용)")
            x.add_argument("--warmup", type=int, help="워밍업 문항 수 (기본: 로컬이 섞이면 5, API만이면 0)")
            x.add_argument("--name", help="결과 폴더 이름 (기본: 조건·모델·동시·GPU·시각)")
            x.add_argument("--dry", action="store_true", help="경로·예상 비용만")
            x.add_argument("--yes", action="store_true", help="API 호출 보내기 (과금)")
        else:
            x.add_argument("--max-model-len", type=int, default=24576)
            x.add_argument("--reasoning-parser", help="vLLM 추론 파서 (Qwen3: qwen3, gpt-oss: openai_gptoss). 생각 모드가 없거나 기본이 끔이면 비움")
            x.add_argument("--gpu-util", type=float, default=0.6)
            x.add_argument("--prefix-cache", action="store_true", help="접두사 캐시 켜기 (기본 끔)")
            x.add_argument("--any-gpu", action="store_true", help="A100이 아닌 GPU도 허용 (기본: A100만)")
    sub.add_parser("summary", help="eval_out/speed/*를 표로")
    a = p.parse_args()
    return {"sample": sample, "run": run, "summary": summary, "serve": serve}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
