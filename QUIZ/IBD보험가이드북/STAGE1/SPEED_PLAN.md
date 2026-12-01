# 속도 측정 계획 (`speed_bench.py`, 2026-11-30 설계·구현)

## 목적

논문에서 "로컬 LLM이 API 모델에 비해 **얼마나 정확하고, 얼마나 빠르고, 얼마나 싼가**"를 같이 보여 주기 위한 측정.
지금 가진 Qwen 시간(`results_local.jsonl`의 `초`, 중앙값 1.8초)은 요청 수십 개를 묶어 처리한 평균이라 **한 문항이 걸리는 시간이 아니다**. 새로 잰다.

## 원칙: 정확도 실험과 똑같은 입력을 다시 보낸다

- 새 지시문 코드를 만들지 않는다. 정확도를 잰 실행이 이미 보낸 요청을 그대로 다시 보낸다.
  - **처음 답(0회차)**: `eval_claude_batch.agent_prompt(item, sources)` (에이전트), `no_rag_prompt(item)` (기본 AI). `eval_local_mlx.plan()`이 문항·발췌를 고르는 규칙을 그대로 쓴다.
  - **검토·다시 답하기**: `eval_out/teacher_loop*/<조건>/batches/<회차>/requests.jsonl`에 요청 원문(`messages`)이 남아 있다. 이것을 읽어 다시 보낸다.
- 문항마다 **정확도 실험에서 실제로 거친 경로**를 따른다. 예를 들어 1회차에 '통과'한 문항은 검토 1번에서 끝나고, '더 찾아'를 받은 문항은 다시 답하기와 2회차 검토까지 간다. 경로는 `state.jsonl`에서 읽는다.
- 그래서 측정한 시간은 정확도 표의 같은 조건과 바로 짝지을 수 있다.

## 무엇을 재나

| 구분 | 지표 | 재는 방법 |
|---|---|---|
| 호출 하나 | 첫 토큰까지 시간(TTFT), 전체 시간(E2E), 입력·출력 토큰, 생각 토큰, 초당 출력 토큰 | 스트리밍으로 받으며 시각 기록 |
| 문항 하나 | 끝날 때까지 총시간, 단계별 시간(검색 / 처음 답 / 검토 / 다시 답), LLM 호출 횟수, 총 토큰 | 경로의 호출을 **순서대로** 보내 합산 |
| 여러 명 | 동시 요청 1·4·16일 때 분당 처리 문항 수, 문항당 시간의 중앙값·p90 | 동시에 N개 문항을 흘려보냄 |
| 비용 | API: 실제 사용 토큰 × 단가(실시간, 배치 할인 없음) · 로컬: GPU 시간 × 시간당 단가 | `teacher_loop.PRICE` 재사용 |

보고는 평균이 아니라 **중앙값과 p90**으로 한다.

## 대상 조건

| 조건 | 로컬 (Qwen3-14B bf16) | API (Opus · gpt) |
|---|---|---|
| 기본 AI (llm-same) | O | O |
| 에이전트 (agent) | O | O |
| 다시 묻기 (loop-reask), 규칙으로 쪽 추가 (loop-route) | O | O (Opus) |
| 자기 검토 loop (self-g) | O | – |
| Qwen 답 + API 검토 (opus-g · gpt-g) | 혼합: 답은 로컬, 검토는 API | |

앞으로 추가할 완전 로컬 조건(Qwen + CSV-RAG, 더 큰 로컬 모델, 로컬 reviewer)도 같은 스크립트로 잰다.

## 문항 표본

- 380문항 중 **100문항**을 유형 비율대로 뽑는다: A 28 · A2 10 · C 52 · D 10. 시드는 고정한다.
- 뽑은 문항 목록은 `eval_out/speed/sample_100.json`에 저장하고 모든 측정에서 같이 쓴다.
- 맨 앞의 **5문항은 워밍업**으로 보내고 결과에서 뺀다.

## 실행 방식

### 로컬
- 실제 서비스처럼 `vllm serve`(OpenAI 호환 서버)를 띄우고 스트리밍으로 받는다.
- 서버는 `127.0.0.1`에서만 열어서, 데이터가 밖으로 나가지 않게 한다.
- 모델·정밀도·샘플링은 `run_local_batch.py`와 같게 한다. 생각 모드 켬, temp 0.6 · top_p 0.95 · top_k 20, max_tokens 6000.
- **GPU는 A100 80GB(GPU 0·1)만 쓴다** (2026-11-30 결정. 정확도·속도 실험 모두). 하드웨어를 하나로 고정해 결과를 비교하기 쉽게 하고, H100은 다른 사용자와 겹친다. `serve`는 A100이 아니면 멈춘다.
- 한 번에 GPU 하나에서, 다른 작업이 없을 때 잰다. 한 장에 안 들어가는 큰 모델은 A100 2장(GPU 0·1)에 나눠 올린다.
- 생각 모드 끔도 한 번 재서, 정확도와 속도가 어떻게 맞바뀌는지 본다.

### API
- 배치가 아니라 **실시간 스트리밍 호출**로 잰다. 배치는 "24시간 안에 처리"라는 약속만 있어서 속도를 비교할 수 없다.
- 동시 요청 1로만 잰다.
- 시간대에 따라 달라지므로 **오전·오후 두 번** 잰다.
- **과금된다.** 실행 전에 `--dry`로 예상 비용을 보여 주고, `--yes`가 있어야 보낸다(다른 스크립트와 같은 규칙).

## 기록 형식 (`eval_out/speed/<실행 이름>/`)

```
env.json        GPU 이름·개수(nvidia-smi), 드라이버, vLLM·torch 버전, 모델, 정밀도, 동시 요청 수, 측정 시각
calls.jsonl     호출 하나당 한 줄: 문항 id, 조건, 단계(retrieve/answer/review/revise), 회차, 백엔드, 모델,
                보낸 시각, TTFT, E2E, 입력·출력·생각 토큰, 끝난 이유, 오류
items.jsonl     문항 하나당 한 줄: 총시간, 단계별 시간, 호출 수, 총 토큰, 비용
summary.json    조건별 중앙값·p90, 처리량, 문항당 비용
```

## 사용법 (STAGE1에서)

```
.venv_rag/bin/python speed_bench.py sample                     # 표본 (이미 만듦: eval_out/speed/sample_100.json, A 28·A2 10·C 52·D 10, 워밍업 5)
GPU=1 setsid nohup .venv_rag/bin/python speed_bench.py serve > logs/speed_server.log 2>&1 &   # 로컬 vLLM 서버 (127.0.0.1:8011, 접두사 캐시 끔)
.venv_rag/bin/python speed_bench.py run --cond agent    --student qwen --concurrency 1 --gpu 1
.venv_rag/bin/python speed_bench.py run --cond llm-same --student qwen --concurrency 1 --gpu 1
.venv_rag/bin/python speed_bench.py run --cond loop     --student qwen --arm self-g --concurrency 4 --gpu 1
.venv_rag/bin/python speed_bench.py run --cond agent    --student qwen --think off --gpu 1
.venv_rag/bin/python speed_bench.py run --cond agent    --student opus            # API: 예상 비용만 (--yes 없으면 안 보냄)
.venv_rag/bin/python speed_bench.py run --cond agent    --student opus --yes      # 과금 (승인 후)
.venv_rag/bin/python speed_bench.py summary                    # eval_out/speed/summary.{md,json}
```

- 조건: `agent`(처음 답만), `llm-same`(발췌 없음), `loop`(`--arm`: opus-g·gpt-g·self-g·qwen-g·reask·route, `--source csv`면 CSV 루프).
- 호출은 기록된 제공자로 간다. 예를 들어 `loop --student qwen --arm opus-g`는 Qwen 답은 로컬, 검토는 Opus(과금)로 간다.
- 서버를 끌 때는 프로세스 그룹째 끈다(`kill -TERM -- -<pid>`). 그래야 vLLM 엔진이 GPU에 남지 않는다.
- 0회차 요청이 원래 에이전트 요청과 글자까지 같은지 확인함: 100문항 모두 같음 (2026-11-30).

### 예상 API 비용 (100문항, 실시간 단가, `--dry` 값)

| 실행 | 호출 | 예상 |
|---|---|---|
| `agent --student opus` | Opus 100 | $2.3~5.7 |
| `agent --student gpt --source csv` | gpt 100 | $2.0~4.2 |
| `loop --student opus --arm route` | Opus 200 | $5.7~12.8 |
| `loop --student qwen --arm opus-g` | Opus 144 + 로컬 | $5.0~7.8 |
| `loop --student gpt --arm opus-g --source csv` | gpt 118 + Opus 114 | $9.7~14.4 |

재사용하는 코드:
- `common.py`: jsonl 읽기, 생각 부분 떼기, API 클라이언트
- `eval_claude_batch.agent_prompt`·`no_rag_prompt`, `eval_local_mlx.plan`: 처음 답 요청
- `teacher_loop` 배치 폴더(`requests.jsonl`·`state.jsonl`): 검토·다시 답 요청과 문항별 경로
- `teacher_loop.PRICE`: 비용

새로 만드는 것은 **스트리밍 호출 하나를 재는 함수**(OpenAI 호환·Anthropic 두 가지)와 **경로를 순서대로 보내는 실행기**뿐이다.
로컬 vLLM 서버도 OpenAI 호환이라, 로컬과 gpt는 같은 함수로 잰다.

## 결과로 만들 그림·표

1. 가로축 문항당 시간(중앙값), 세로축 정확도인 조건별 점 그림. 점 크기는 문항당 비용이다.
2. 조건별 단계 시간 막대: 검색 / 처음 답 / 검토 / 다시 답.
3. 동시 요청 수(1·4·16)에 따른 처리량과 문항당 시간 곡선. 로컬만 그린다 (A100 1장).
4. GPU와 상관없는 표: 조건별 호출 수, 토큰 수.

## 먼저 알아 둘 것: 지금 검색은 완전 로컬이 아니다

- 백엔드 검색(`backend/app/rag/config.py`)은 질문을 **OpenAI `text-embedding-3-large`로 임베딩**한다.
- `teacher_loop.search()`와 `csv_rag_retrieve.py`도 같은 방식이다. 질문 글자가 밖으로 나가는 셈이다.
- 다만 지금 에이전트 조건의 답은 gpt 에이전트가 미리 가져온 5쪽을 그대로 쓰므로, **답을 만드는 단계**에서는 새 검색을 하지 않는다.
- "데이터가 밖으로 나가지 않는" 파이프라인이라고 쓰려면, 임베딩을 로컬 모델(예: bge-m3)로 바꾸고 코퍼스를 다시 임베딩해야 한다. 재랭커(bge-reranker-v2-m3)는 이미 로컬이다.
- 이 교체는 정확도에도 영향을 줄 수 있으므로, 속도 측정과 별도로 정확도를 다시 재야 한다.

## 비용과 시간 (대략)

- 로컬 측정은 요금이 없다. 조건마다 100문항 × 동시 요청 3가지에, GPU 1장으로 1~2시간 정도 걸린다.
- API 측정은 실시간 단가(배치의 2배)로, 100문항 기준 조건 하나에 몇 달러 수준으로 예상한다.
  - 정확한 금액은 구현 뒤 `--dry`로 확인한다.
  - 연구자 승인 전에는 보내지 않는다.

## 구현 순서

1. `sample` + 로컬 `agent` 1개 조건을 동시 요청 1로 재기 (무료). 숫자가 그럴듯한지 확인한다.
2. 로컬 나머지 조건, 동시 요청 4·16, 생각 모드 끔
3. API `--dry` → 승인 → 실측
4. `summary` 그림과 표
