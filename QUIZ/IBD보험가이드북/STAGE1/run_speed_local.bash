#!/usr/bin/env bash
# 로컬 Qwen 속도 측정을 한 GPU에서 차례로 돌린다 (2026-11-30, SPEED_PLAN.md). 요금 없음.
# 서버를 띄우고 → 준비되면 측정들을 순서대로 → 끝나면(멈춰도) 서버를 프로세스 그룹째 끈다.
# 사용: GPU=1 nohup ./run_speed_local.bash > logs/speed_local_gpu1.log 2>&1 &
#       RUNS="agent-c1 agent-off-c1" GPU=0 ./run_speed_local.bash      # 일부만
# GPU는 A100(0·1)만 쓴다 (2026-11-30 결정). speed_bench.py serve가 A100이 아니면 멈춘다.
set -u
cd "$(dirname "$0")"
mkdir -p logs
PY=.venv_rag/bin/python
GPU=${GPU:-1}
PORT=${PORT:-8011}
read -ra RUNS <<< "${RUNS:-agent-c1 agent-off-c1 llm-same-c1 reask-c1 route-c1 self-g-c1 agent-c4 agent-c16 self-g-c4}"
say() { echo "[$(date '+%F %T')] $*"; }

used=$(nvidia-smi --id="$GPU" --query-gpu=memory.used --format=csv,noheader,nounits)
[ "$used" -lt 2000 ] || { say "GPU $GPU에 이미 ${used}MiB가 쓰이고 있어 멈춤 (다른 작업과 겹치면 숫자가 흔들림)"; exit 1; }

GPU=$GPU setsid $PY speed_bench.py serve --port "$PORT" --gpu "$GPU" >> "logs/speed_server_gpu$GPU.log" 2>&1 < /dev/null &
SERVER=$!
stop_server() {
  kill -TERM -- "-$SERVER" 2>/dev/null || return 0
  for _ in $(seq 30); do kill -0 -- "-$SERVER" 2>/dev/null || { say "서버 끔"; return 0; }; sleep 1; done
  kill -KILL -- "-$SERVER" 2>/dev/null; say "서버가 30초 안에 안 꺼져 강제 종료"
}
trap stop_server EXIT
say "서버 시작 (GPU $GPU, 그룹 $SERVER)"
for _ in $(seq 900); do
  curl -sf "http://127.0.0.1:$PORT/v1/models" > /dev/null && break
  kill -0 "$SERVER" 2>/dev/null || { say "서버가 멈춤 (logs/speed_server_gpu$GPU.log)"; exit 1; }
  sleep 2
done
say "서버 준비됨"

R() { say "시작: $1"; $PY speed_bench.py run --port "$PORT" --gpu "$GPU" "${@:2}" 2>&1 | grep -vE "Warning|W11|Loading|NOTE"; say "끝: $1"; }
for r in "${RUNS[@]}"; do
  case "$r" in
    agent-c1)     R "$r" --cond agent --student qwen ;;
    agent-off-c1) R "$r" --cond agent --student qwen --think off ;;
    llm-same-c1)  R "$r" --cond llm-same --student qwen ;;
    reask-c1)     R "$r" --cond loop --student qwen --arm reask ;;
    route-c1)     R "$r" --cond loop --student qwen --arm route ;;
    self-g-c1)    R "$r" --cond loop --student qwen --arm self-g ;;
    agent-c4)     R "$r" --cond agent --student qwen --concurrency 4 ;;
    agent-c16)    R "$r" --cond agent --student qwen --concurrency 16 ;;
    self-g-c4)    R "$r" --cond loop --student qwen --arm self-g --concurrency 4 ;;
    *) say "모르는 실행: $r" ;;
  esac
done
$PY speed_bench.py summary 2>&1 | grep -vE "Warning|W11|Loading|NOTE"
say "모두 끝"
