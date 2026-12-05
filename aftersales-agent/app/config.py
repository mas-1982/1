"""系统配置：从环境变量或项目根目录的 .env 文件读取。

切换云端 / 本地模型只需要改 .env 里的 LLM_* 和 ASR_* 几行，代码不用动。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """极简 .env 解析：KEY=VALUE，# 开头为注释；已存在的环境变量优先。"""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


_load_dotenv(BASE_DIR / ".env")


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass
class Settings:
    # ---- 基础 ----
    app_name: str = os.environ.get("APP_NAME", "售后管理智能体")
    data_dir: Path = Path(os.environ.get("DATA_DIR", BASE_DIR / "data"))
    secret_key: str = os.environ.get("SECRET_KEY", "change-me-in-production")

    # ---- 大模型（OpenAI 兼容接口）----
    # LLM_PROVIDER=mock      离线规则模式，不调用任何模型，用于演示/测试
    # LLM_PROVIDER=openai    任何 OpenAI 兼容服务：通义千问 DashScope、DeepSeek、
    #                        本地 vLLM / Ollama / Xinference 等
    llm_provider: str = os.environ.get("LLM_PROVIDER", "mock")
    llm_base_url: str = os.environ.get("LLM_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
    llm_api_key: str = os.environ.get("LLM_API_KEY", "")
    llm_model: str = os.environ.get("LLM_MODEL", "qwen-plus")
    # 看截图用的多模态模型；留空则与 LLM_MODEL 相同
    llm_vision_model: str = os.environ.get("LLM_VISION_MODEL", "qwen-vl-max")
    llm_timeout: int = _int("LLM_TIMEOUT", 120)

    # ---- 录音转写 ----
    # ASR_PROVIDER=none            不转写，录音仅作为附件保存
    # ASR_PROVIDER=openai          OpenAI 兼容的 /audio/transcriptions 接口
    # ASR_PROVIDER=faster_whisper  本机运行 faster-whisper（需 pip 安装）
    asr_provider: str = os.environ.get("ASR_PROVIDER", "none")
    asr_base_url: str = os.environ.get("ASR_BASE_URL", "")
    asr_api_key: str = os.environ.get("ASR_API_KEY", "")
    asr_model: str = os.environ.get("ASR_MODEL", "whisper-1")
    asr_language: str = os.environ.get("ASR_LANGUAGE", "zh")

    # ---- 业务规则 ----
    # 共性预警：同一型号 + 同一部位，在 ALERT_WINDOW_DAYS 天内达到 ALERT_THRESHOLD 次
    alert_threshold: int = _int("ALERT_THRESHOLD", 3)
    alert_window_days: int = _int("ALERT_WINDOW_DAYS", 180)
    # 维修完成后多少天发起回访
    followup_after_days: int = _int("FOLLOWUP_AFTER_DAYS", 3)
    max_upload_mb: int = _int("MAX_UPLOAD_MB", 50)

    debug: bool = _bool("DEBUG", False)

    upload_dir: Path = field(init=False)
    db_path: Path = field(init=False)

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir)
        self.upload_dir = self.data_dir / "uploads"
        self.db_path = Path(os.environ.get("DB_PATH", self.data_dir / "aftersales.db"))
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.upload_dir.mkdir(parents=True, exist_ok=True)

    @property
    def vision_model(self) -> str:
        return self.llm_vision_model or self.llm_model

    @property
    def ai_online(self) -> bool:
        return self.llm_provider != "mock"


settings = Settings()
