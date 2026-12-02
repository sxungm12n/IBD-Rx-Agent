"""명령줄 실행.

    cd backend
    AGENT_LLM_BASE_URL=http://127.0.0.1:8011/v1 python -m app.agent "Upadacitinib 궤양성 대장염 환자 ANC 900이면 급여되나?"
    python -m app.agent --json --thinking off "..."
"""

from __future__ import annotations

import argparse
import json
import os
import sys


def main() -> int:
    ap = argparse.ArgumentParser(description="가이드북 에이전트 (고정 단계)")
    ap.add_argument("question", nargs="+")
    ap.add_argument("--json", action="store_true", help="판단 과정 전체를 JSON으로 출력")
    ap.add_argument("--thinking", choices=["on", "off"], help="Qwen3 생각 모드 (기본: 서버 설정)")
    ap.add_argument("-k", type=int, default=None, help="첫 검색에서 받을 쪽 수 (기본 8)")
    a = ap.parse_args()
    if a.thinking:
        os.environ["AGENT_THINKING"] = a.thinking

    from app.agent.pipeline import build_agent, to_dict

    agent = build_agent(k=a.k) if a.k else build_agent()
    res = agent.run(" ".join(a.question))
    if a.json:
        out = to_dict(res)
        out["llm_calls"] = [vars(c) for c in getattr(agent.llm, "calls", [])]
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        print(res.answer)
        print(f"\n({res.seconds}초, LLM 호출 {len(getattr(agent.llm, 'calls', []))}번)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
