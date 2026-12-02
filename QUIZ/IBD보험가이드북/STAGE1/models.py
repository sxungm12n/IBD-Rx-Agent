"""로컬 모델 목록과 모든 실험에 공통인 설정 (한 곳에만 둔다, 2026-12-02).

모델을 바꾸거나 더할 때는 MODELS에 한 줄만 고친다. 프롬프트, 문항, 채점, 샘플링은 모델과 무관하게 같다.
목록과 revision은 RESEARCH_PLAN.md '모델 목록 (2026-12-01 다시 고정)'과 같아야 한다.

    from models import MODELS, SETTINGS, pick
    for m in pick(["all"]): print(m.name, m.path, m.reasoning_parser)
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

MODEL_ROOT = Path("/data1/BMAI/seongmin")  # 모델마다 MODEL_ROOT/<name> 에 받아 둠


@dataclass(frozen=True)
class LocalModel:
    name: str                    # 폴더 이름이자 결과 파일 이름에 쓰는 이름
    hf_id: str
    revision: str                # Hugging Face 커밋 (고정)
    params: str                  # 기록용
    reasoning: str               # 추론 기본값 (기록용): 켬 / 끔 / 중간 / 없음
    reasoning_parser: str | None = None  # 생각하는 모델만. 없으면 JSON 스키마가 첫 토큰부터 걸려 생각을 못 한다
    gpu_util: float = 0.9        # vLLM --gpu-memory-utilization (32B bf16은 0.9가 필요)

    @property
    def path(self) -> Path:
        return MODEL_ROOT / self.name


MODELS: dict[str, LocalModel] = {m.name: m for m in [
    LocalModel("Qwen3-14B", "Qwen/Qwen3-14B", "40c069824f4251a91eefaf281ebe4c544efd3e18", "14.8B", "켬", "qwen3"),
    LocalModel("gpt-oss-20b", "openai/gpt-oss-20b", "6cee5e81ee83917806bbde320786a8fb61efebee", "20.9B (활성 약 3.6B)", "중간", "openai_gptoss"),
    LocalModel("Llama-3.1-8B-Instruct", "meta-llama/Llama-3.1-8B-Instruct", "0e9e39f249a16976918f6564b8830bc894c89659", "8B", "없음"),
    LocalModel("Qwen3-30B-A3B-Instruct-2507", "Qwen/Qwen3-30B-A3B-Instruct-2507", "0d7cf23991f47feeb3a57ecb4c9cee8ea4a17bfe", "30.5B (활성 3.3B)", "없음"),
    LocalModel("Qwen3-32B", "Qwen/Qwen3-32B", "9216db5781bf21249d130ec9da846c4624c16137", "32.8B", "켬", "qwen3"),
    LocalModel("gemma-3-27b-it", "google/gemma-3-27b-it", "005ad3404e59d6023443cb575daa05336842228a", "27B", "없음"),
    LocalModel("medgemma-27b-text-it", "google/medgemma-27b-text-it", "5b667cf2ddcf064085bc90952edb35a0edbfb79c", "27B", "없음"),
    LocalModel("EXAONE-4.0-32B", "LGAI-EXAONE/EXAONE-4.0-32B", "a1d54d1c148c30881ed27e035b650da489b51b92", "32B", "끔"),
]}

# 모든 모델, 모든 유형(A, A2, C, D)에 같게 쓰는 설정 (RESEARCH_PLAN.md 12-02 결정: 설정 하나, 보조 조건 없음)
SETTINGS = {
    "think": "default",     # 요청에 생각 켬/끔을 보내지 않는다 = 모델 기본값
    "temperature": 0,
    "max_tokens": 16384,
    "types": ["A", "A2", "C", "D"],   # 튜닝용 380문항 (평가용 c_ext/d_ext는 마지막에 한 번만, 여기서 안 씀)
    "gpu": 0,               # A100 80GB (GPU 1은 다른 사용자)
    "port": 8011,
    "workers_agent": 8,     # 에이전트 동시 문항 수 (재랭커를 같이 써서 더 늘리면 줄서기만 길어짐)
    "workers_baseline": 16, # 기본 AI, RAG, CSV RAG 동시 요청 수
}


def pick(names: list[str]) -> list[LocalModel]:
    """['all'] 이면 전부(위 순서), 아니면 이름으로 고른다."""
    if not names or names == ["all"]:
        return list(MODELS.values())
    bad = [n for n in names if n not in MODELS]
    if bad:
        raise SystemExit(f"모르는 모델: {bad}. 고를 수 있는 것: {list(MODELS)}")
    return [MODELS[n] for n in names]
