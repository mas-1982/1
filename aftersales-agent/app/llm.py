"""大模型调用层：统一走 OpenAI 兼容的 /chat/completions 接口。

云端（通义千问 DashScope、DeepSeek 等）和本地（vLLM、Ollama、Xinference）
都提供这个接口，所以从云端切到本地只需要改 .env 里的地址和模型名。
"""
from __future__ import annotations

import base64
import json
import logging
import mimetypes
import re
from pathlib import Path
from typing import Any

import httpx

from .config import settings

log = logging.getLogger("aftersales.llm")


class LLMError(RuntimeError):
    pass


def _image_part(path: Path) -> dict:
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    data = base64.b64encode(path.read_bytes()).decode()
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}


def chat(system: str, user: str, images: list[Path] | None = None,
         temperature: float = 0.1, max_tokens: int = 1500) -> str:
    """调用模型返回文本。有图片时自动使用多模态模型。"""
    if not settings.ai_online:
        raise LLMError("当前为离线模式（LLM_PROVIDER=mock）")

    if images:
        content: Any = [{"type": "text", "text": user}] + [_image_part(p) for p in images]
        model = settings.vision_model
    else:
        content = user
        model = settings.llm_model

    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    headers = {"Content-Type": "application/json"}
    if settings.llm_api_key:
        headers["Authorization"] = f"Bearer {settings.llm_api_key}"
    url = settings.llm_base_url.rstrip("/") + "/chat/completions"
    try:
        with httpx.Client(timeout=settings.llm_timeout) as client:
            resp = client.post(url, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        raise LLMError(f"无法连接模型服务：{exc}") from exc
    if resp.status_code != 200:
        raise LLMError(f"模型服务返回 {resp.status_code}：{resp.text[:300]}")
    try:
        return resp.json()["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, ValueError) as exc:
        raise LLMError(f"模型返回格式无法解析：{resp.text[:300]}") from exc


_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def parse_json(text: str) -> dict:
    """从模型输出中取出 JSON 对象，容忍代码块包裹和前后多余文字。"""
    m = _FENCE.search(text)
    if m:
        text = m.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise LLMError("模型输出中没有 JSON")
    try:
        return json.loads(text[start:end + 1])
    except ValueError as exc:
        raise LLMError(f"JSON 解析失败：{exc}") from exc


def chat_json(system: str, user: str, images: list[Path] | None = None, **kw) -> tuple[dict, str]:
    """要求模型输出 JSON；解析失败重试一次。返回 (解析结果, 原始文本)。"""
    raw = chat(system, user, images, **kw)
    try:
        return parse_json(raw), raw
    except LLMError:
        log.warning("JSON 解析失败，重试一次")
        raw = chat(system, user + "\n\n注意：只输出一个合法的 JSON 对象，不要输出其他任何文字。", images, **kw)
        return parse_json(raw), raw


def health() -> dict:
    """检查模型服务是否可用（设置页使用）。"""
    if not settings.ai_online:
        return {"ok": True, "mode": "离线规则模式", "detail": "未调用模型"}
    try:
        out = chat("你是测试助手。", "只回复：OK", max_tokens=5)
        return {"ok": True, "mode": "在线", "detail": f"{settings.llm_model} 响应：{out.strip()[:20]}"}
    except LLMError as exc:
        return {"ok": False, "mode": "在线", "detail": str(exc)}
