"""모델 하나로 vLLM 서버를 띄우고, 준비되면 쓰고, 끝나면 끄고 GPU가 빌 때까지 기다린다.

    from models import MODELS
    from local_server import served
    with served(MODELS["Qwen3-14B"], log=Path("logs/x_server.log")) as ready_sec:
        ...  # http://127.0.0.1:8011/v1 로 요청

서버는 speed_bench.py serve로 띄운다 (A100인지 확인, bf16, 접두사 캐시 끔, 127.0.0.1에만 엶).
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from models import SETTINGS, LocalModel

HERE = Path(__file__).resolve().parent


def base_url(port: int | None = None) -> str:
    return f"http://127.0.0.1:{port or SETTINGS['port']}/v1"


def _up(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"{base_url(port)}/models", timeout=3):
            return True
    except Exception:  # noqa: BLE001
        return False


def gpu_used_mib(gpu: int) -> int:
    out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits", "-i", str(gpu)],
                         capture_output=True, text=True).stdout.strip()
    return int(out or 0)


def wait_gpu_free(gpu: int, limit_mib: int = 1000, timeout: int = 180) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if gpu_used_mib(gpu) < limit_mib:
            return True
        time.sleep(2)
    return False


def server_cmd(model: LocalModel, port: int, gpu: int) -> list[str]:
    cmd = [str(HERE / ".venv_rag" / "bin" / "python"), str(HERE / "speed_bench.py"), "serve", "--port", str(port), "--gpu", str(gpu),
           "--local-model", str(model.path), "--gpu-util", str(model.gpu_util)]
    if model.reasoning_parser:
        cmd += ["--reasoning-parser", model.reasoning_parser]
    return cmd


@contextmanager
def served(model: LocalModel, log: Path, *, port: int | None = None, gpu: int | None = None, ready_timeout: int = 900):
    """서버를 띄우고 준비까지 걸린 초를 넘긴다. 블록을 나가면(오류여도) 서버를 끄고 GPU가 빌 때까지 기다린다."""
    port = port or SETTINGS["port"]
    gpu = SETTINGS["gpu"] if gpu is None else gpu
    if _up(port):
        raise RuntimeError(f"포트 {port}에 이미 서버가 떠 있습니다. 먼저 끄세요.")
    if not model.path.exists():
        raise RuntimeError(f"모델 폴더가 없습니다: {model.path}")
    if gpu_used_mib(gpu) >= 1000:
        raise RuntimeError(f"GPU {gpu}가 비어 있지 않습니다 ({gpu_used_mib(gpu)} MiB 사용 중).")
    log.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    with open(log, "w", encoding="utf-8") as fh:
        proc = subprocess.Popen(server_cmd(model, port, gpu), cwd=HERE, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                env=os.environ | {"GPU": str(gpu)}, start_new_session=True)  # 새 프로세스 그룹 → 그룹째 끈다
    try:
        while not _up(port):
            if proc.poll() is not None:
                raise RuntimeError(f"서버가 뜨지 못하고 끝났습니다. 로그: {log}")
            if time.perf_counter() - t0 > ready_timeout:
                raise RuntimeError(f"{ready_timeout}초 안에 서버가 준비되지 않았습니다. 로그: {log}")
            time.sleep(5)
        yield round(time.perf_counter() - t0, 1)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        if not wait_gpu_free(gpu):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            wait_gpu_free(gpu, timeout=60)
        print(f"서버 끔 ({model.name}), GPU {gpu} {gpu_used_mib(gpu)} MiB", file=sys.stderr, flush=True)
