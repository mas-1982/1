"""录音转写。

- none：不转写，录音只作为附件保存，由工程师手工补充文字
- openai：OpenAI 兼容的 /audio/transcriptions 接口（云端或本地 whisper 服务）
- faster_whisper：在本机直接运行 faster-whisper（适合本地部署，需
  `pip install faster-whisper`，首次运行会下载模型）
"""
from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path

import httpx

from .config import settings

log = logging.getLogger("aftersales.asr")

AUDIO_EXT = {".mp3", ".wav", ".m4a", ".amr", ".aac", ".ogg", ".flac", ".silk", ".wma", ".mp4"}


class ASRError(RuntimeError):
    pass


def enabled() -> bool:
    return settings.asr_provider in {"openai", "faster_whisper"}


def transcribe(path: Path) -> str:
    provider = settings.asr_provider
    if provider == "openai":
        return _openai(path)
    if provider == "faster_whisper":
        return _faster_whisper(path)
    raise ASRError("未启用录音转写（ASR_PROVIDER=none）")


def _openai(path: Path) -> str:
    url = (settings.asr_base_url or settings.llm_base_url).rstrip("/") + "/audio/transcriptions"
    headers = {}
    key = settings.asr_api_key or settings.llm_api_key
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        with httpx.Client(timeout=600) as client, path.open("rb") as fh:
            resp = client.post(url, headers=headers,
                               data={"model": settings.asr_model, "language": settings.asr_language},
                               files={"file": (path.name, fh)})
    except httpx.HTTPError as exc:
        raise ASRError(f"无法连接转写服务：{exc}") from exc
    if resp.status_code != 200:
        raise ASRError(f"转写服务返回 {resp.status_code}：{resp.text[:300]}")
    return resp.json().get("text", "").strip()


@lru_cache(maxsize=1)
def _whisper_model():
    try:
        from faster_whisper import WhisperModel  # type: ignore
    except ImportError as exc:
        raise ASRError("未安装 faster-whisper：pip install faster-whisper") from exc
    return WhisperModel(settings.asr_model or "small", device="auto", compute_type="int8")


def _faster_whisper(path: Path) -> str:
    model = _whisper_model()
    segments, _ = model.transcribe(str(path), language=settings.asr_language, vad_filter=True)
    return "".join(seg.text for seg in segments).strip()
