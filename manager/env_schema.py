# -*- coding: utf-8 -*-
"""Schema, defaults and validation for the project ``.env`` file."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import secrets
from typing import Mapping

from manager.config import PROJECT_ROOT


@dataclass(frozen=True)
class EnvField:
    key: str
    label: str
    group: str
    description: str
    required: bool = False
    default: str = ""
    example: str = ""
    choices: tuple[str, ...] = ()
    editable_choices: bool = False
    secret: bool = False


@dataclass(frozen=True)
class EnvValidationResult:
    valid: bool
    errors: tuple[str, ...]
    missing_keys: tuple[str, ...]

    @property
    def summary(self) -> str:
        if self.valid:
            return ".env 設定完整"
        if self.missing_keys:
            return f"缺少必要設定：{', '.join(self.missing_keys)}"
        return self.errors[0] if self.errors else ".env 設定不完整"


ENV_FIELDS = (
    EnvField(
        "OCR_PROVIDER", "OCR 執行方式", "OCR",
        "local 在後端程序內推論；vllm 使用專案的 GLM-OCR 容器（較快，需 WSL2，見 docker/glm-ocr/README.md）；"
        "openai、ollama 連到外部服務。",
        required=True, default="local", example="local",
        choices=("local", "vllm", "openai", "ollama"),
    ),
    EnvField(
        "OCR_MODEL", "OCR 模型", "OCR",
        "本機 Hugging Face model ID，或外部服務提供的模型名稱。",
        required=True, default="zai-org/GLM-OCR", example="zai-org/GLM-OCR",
        choices=("zai-org/GLM-OCR",), editable_choices=True,
    ),
    EnvField(
        "OCR_DEVICE", "OCR 裝置", "OCR",
        "auto 會自動選擇；多 GPU 可輸入 cuda:1 等裝置。",
        required=True, default="auto", example="cuda:0",
        choices=("auto", "cpu", "cuda", "cuda:0"), editable_choices=True,
    ),
    EnvField(
        "GLMOCR_LAYOUT_DEVICE", "版面模型裝置", "OCR",
        "可留空沿用自動選擇，或指定 CPU/GPU。",
        example="cuda:0", choices=("", "cpu", "cuda", "cuda:0"),
        editable_choices=True,
    ),
    EnvField(
        "OCR_API_URL", "OCR API URL", "OCR",
        "使用 openai provider 時必填。",
        example="http://127.0.0.1:8080/v1/chat/completions",
    ),
    EnvField(
        "OCR_API_KEY", "OCR API Key", "OCR",
        "外部 OCR 服務需要驗證時填寫。",
        example="sk-your-ocr-service-key", secret=True,
    ),
    EnvField(
        "OCR_MAX_WORKERS", "OCR Worker 數", "OCR",
        "外部 OCR 的最大並行工作數，允許 1–128。",
        required=True, default="8", example="8",
        choices=("1", "2", "4", "8", "16"), editable_choices=True,
    ),
    EnvField(
        "OCR_VLLM_BASE_URL", "GLM-OCR 容器位址", "OCR",
        "vllm provider 使用；需與 docker/glm-ocr/compose.yaml 的埠一致。",
        default="http://127.0.0.1:8101", example="http://127.0.0.1:8101",
    ),
    EnvField(
        "OCR_VLLM_IDLE_SECONDS", "GLM-OCR 容器閒置關閉秒數", "OCR",
        "沒有 OCR 請求多久後關閉容器、釋放顯存。啟動一次約需 2–3 分鐘。允許 60–86400。",
        default="600", example="600",
        choices=("300", "600", "1800", "3600"), editable_choices=True,
    ),
    EnvField(
        "OCR_VLLM_MIN_FREE_VRAM_MB", "GLM-OCR 容器所需顯存 (MB)", "OCR",
        "啟動前檢查的可用顯存，不足時先卸載閒置模型，仍不足就不啟動。允許 1–1048576。",
        default="6700", example="6700",
        choices=("6700", "8000"), editable_choices=True,
    ),
    EnvField(
        "OCR_VLLM_START_TIMEOUT", "GLM-OCR 容器啟動逾時秒數", "OCR",
        "等待容器載入模型的上限，允許 60–7200 秒。",
        default="600", example="600",
        choices=("300", "600", "900"), editable_choices=True,
    ),
    EnvField(
        "OLLAMA_HOST", "Ollama 位址", "OCR",
        "使用 ollama provider 時使用的服務位址。",
        default="http://localhost:11434",
        example="http://localhost:11434",
    ),
    EnvField(
        "BGE_COMPAT_PORT", "BGE 相容 API 埠", "語意搜尋",
        "選填；設定後後端在這個埠另外提供與 VSCC AI FAQ「BGE_Api.py」相同、不需登入的 "
        "/rerank、/embed、/semantic_search、/health，可取代那個獨立的 BGE 服務（原本為 80）。"
        "開啟時 BGE 模型常駐，不會閒置卸載。留空則不開啟。允許 1–65535。",
        example="80", choices=("", "8001", "80"), editable_choices=True,
    ),
    EnvField(
        "BGE_COMPAT_HOST", "BGE 相容 API 監聽位址", "語意搜尋",
        "選填；預設 0.0.0.0（區網可連線）。只給本機使用時可設 127.0.0.1。",
        default="0.0.0.0", example="0.0.0.0", choices=("0.0.0.0", "127.0.0.1"), editable_choices=True,
    ),
    EnvField(
        "CLIP_COMPAT_PORT", "CLIP 相容 API 埠", "以圖搜頁",
        "選填；設定後後端在這個埠另外提供與 web-PaddleOCR「clip_service.py」相同、不需登入的 "
        "/match-page、/api/extract-feature、/health（原本為 8081），使用 CLIP ViT-B/32 模型，"
        "需先在模型管理下載。廢止頁面檢查改用本系統的 OCR。留空則不開啟。允許 1–65535。",
        example="8081", choices=("", "8081"), editable_choices=True,
    ),
    EnvField(
        "CLIP_COMPAT_HOST", "CLIP 相容 API 監聽位址", "以圖搜頁",
        "選填；預設 0.0.0.0（區網可連線）。只給本機使用時可設 127.0.0.1。",
        default="0.0.0.0", example="0.0.0.0", choices=("0.0.0.0", "127.0.0.1"), editable_choices=True,
    ),
    EnvField(
        "HF_TOKEN", "Hugging Face Token", "模型下載",
        "選填；Manager 下載需要授權（gated）的 Hugging Face 模型時使用。",
        example="hf_xxxxxxxxxxxxxxxxxxxx", secret=True,
    ),
    EnvField(
        "MOSS_WSL_DISTRO", "MOSS WSL 發行版", "ASR",
        "執行 MOSS 與 GLM-OCR 容器的 WSL 發行版名稱，安裝步驟見 docker/moss/README.md。",
        default="Ubuntu-26.04", example="Ubuntu-26.04",
        choices=("Ubuntu-26.04", "Ubuntu-24.04"), editable_choices=True,
    ),
    EnvField(
        "MOSS_BASE_URL", "MOSS 服務位址", "ASR",
        "容器對外的 vLLM 位址，需與 docker/moss/compose.yaml 的埠一致。",
        default="http://127.0.0.1:8100", example="http://127.0.0.1:8100",
    ),
    EnvField(
        "MOSS_MIN_FREE_VRAM_MB", "MOSS 所需顯存 (MB)", "ASR",
        "啟動前檢查的可用顯存，不足時先卸載閒置模型，仍不足就不啟動。允許 1–1048576。",
        default="10500", example="10500",
        choices=("8000", "10500", "12000"), editable_choices=True,
    ),
    EnvField(
        "MOSS_START_TIMEOUT", "MOSS 啟動逾時秒數", "ASR",
        "等待容器載入模型的上限，允許 60–7200 秒。",
        default="900", example="900",
        choices=("600", "900", "1800"), editable_choices=True,
    ),
    EnvField(
        "ASR_MAX_UPLOAD_MB", "ASR 上傳上限 (MB)", "ASR",
        "允許 1–102400 MB。",
        required=True, default="2048", example="2048",
        choices=("512", "1024", "2048", "4096"), editable_choices=True,
    ),
    EnvField(
        "ASR_TASK_TIMEOUT_SECONDS", "ASR 逾時秒數", "ASR",
        "長音訊工作逾時，允許 60–604800 秒。",
        required=True, default="14400", example="14400",
        choices=("3600", "7200", "14400", "28800"), editable_choices=True,
    ),
    EnvField(
        "SECRET_KEY", "系統簽章金鑰", "認證與郵件",
        "JWT 簽章使用；空白時編輯器會自動產生安全隨機值。",
        required=True, example="至少 32 字元的隨機字串", secret=True,
    ),
    EnvField(
        "SMTP_HOST", "SMTP 主機", "認證與郵件",
        "寄送登入驗證碼的 SMTP 伺服器（Gmail、企業或自建皆可）。",
        required=True, default="smtp.gmail.com", example="mail.example.com",
    ),
    EnvField(
        "SMTP_PORT", "SMTP Port", "認證與郵件",
        "SMTP 服務埠；加密方式請看 SMTP_SECURITY。允許 1–65535。",
        required=True, default="465", example="587",
        choices=("25", "465", "587", "2525"), editable_choices=True,
    ),
    EnvField(
        "SMTP_SECURITY", "SMTP 加密", "認證與郵件",
        "ssl=連線即 TLS（常見於 465）；starttls=先明文再升級（常見於 587）；"
        "none=明文；auto 依埠猜測（465→ssl、25→none、其餘→starttls）。"
        "自建若出現 WRONG_VERSION_NUMBER，請改 starttls 或 none。",
        required=True, default="auto", example="starttls",
        choices=("auto", "ssl", "starttls", "none"),
    ),
    EnvField(
        "SMTP_USER", "SMTP 帳號", "認證與郵件",
        "登入帳號；可為信箱或純使用者名稱。開放 relay／IP 驗證時可留空。",
        example="smtp-user",
    ),
    EnvField(
        "SMTP_PASSWORD", "SMTP 密碼", "認證與郵件",
        "登入密碼或應用程式密碼。不需驗證時可留空。",
        example="your-smtp-password", secret=True,
    ),
    EnvField(
        "SMTP_FROM_EMAIL", "寄件者信箱", "認證與郵件",
        "驗證信顯示的寄件者；可與 SMTP 帳號不同。",
        required=True, example="noreply@example.com",
    ),
)

ENV_FIELDS_BY_KEY = {field.key: field for field in ENV_FIELDS}
DEPRECATED_ENV_KEYS = (
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    # 舊 Qwen3-ASR 引擎的設定，改用 MOSS 後不再使用
    "ASR_MAX_NEW_TOKENS",
    "ASR_ATTN_IMPLEMENTATION",
)

_INTEGER_RANGES = {
    "OCR_MAX_WORKERS": (1, 128),
    "OCR_VLLM_IDLE_SECONDS": (60, 86400),
    "OCR_VLLM_MIN_FREE_VRAM_MB": (1, 1048576),
    "OCR_VLLM_START_TIMEOUT": (60, 7200),
    "MOSS_MIN_FREE_VRAM_MB": (1, 1048576),
    "MOSS_START_TIMEOUT": (60, 7200),
    "ASR_MAX_UPLOAD_MB": (1, 102400),
    "ASR_TASK_TIMEOUT_SECONDS": (60, 604800),
    "SMTP_PORT": (1, 65535),
    "BGE_COMPAT_PORT": (1, 65535),
    "CLIP_COMPAT_PORT": (1, 65535),
}
_PLACEHOLDER_VALUES = {
    "your_super_secret_jwt_key_here",
    "your-email@gmail.com",
    "your-google-app-password",
    "noreply@your-domain.com",
}


def _clean(value) -> str:
    return "" if value is None else str(value).strip()


def initial_env_values(existing: Mapping[str, object] | None = None) -> dict[str, str]:
    """Return form values, filling safe defaults without mutating ``.env``."""
    source = existing or {}
    values: dict[str, str] = {}
    for field in ENV_FIELDS:
        current = _clean(source.get(field.key))
        values[field.key] = current or field.default

    if not values["SECRET_KEY"]:
        values["SECRET_KEY"] = secrets.token_urlsafe(48)
    if not values["SMTP_FROM_EMAIL"] and "@" in values["SMTP_USER"]:
        values["SMTP_FROM_EMAIL"] = values["SMTP_USER"]
    return values


def validate_env_values(values: Mapping[str, object]) -> EnvValidationResult:
    """Validate explicit values. Defaults are intentionally not applied here."""
    cleaned = {key: _clean(value) for key, value in values.items()}
    errors: list[str] = []
    missing: list[str] = []

    for field in ENV_FIELDS:
        value = cleaned.get(field.key, "")
        if field.required and not value:
            missing.append(field.key)
            continue
        if value and field.choices and not field.editable_choices and value not in field.choices:
            errors.append(f"{field.key} 必須是：{', '.join(v or '(空白)' for v in field.choices)}")

    provider = cleaned.get("OCR_PROVIDER", "")
    if provider == "openai" and not cleaned.get("OCR_API_URL"):
        missing.append("OCR_API_URL")
    if provider == "ollama" and not cleaned.get("OLLAMA_HOST"):
        missing.append("OLLAMA_HOST")

    for key, (minimum, maximum) in _INTEGER_RANGES.items():
        value = cleaned.get(key, "")
        if not value:
            continue
        try:
            number = int(value)
        except ValueError:
            errors.append(f"{key} 必須是整數")
            continue
        if not minimum <= number <= maximum:
            errors.append(f"{key} 必須介於 {minimum}–{maximum}")

    secret_key = cleaned.get("SECRET_KEY", "")
    if secret_key and (
        len(secret_key) < 32 or secret_key.lower() in _PLACEHOLDER_VALUES
    ):
        errors.append("SECRET_KEY 必須是至少 32 字元且不可使用範例值")

    smtp_from = cleaned.get("SMTP_FROM_EMAIL", "")
    if smtp_from and (
        smtp_from.lower() in _PLACEHOLDER_VALUES
        or re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", smtp_from) is None
    ):
        errors.append("SMTP_FROM_EMAIL 必須是有效且非範例的電子郵件地址")
    if cleaned.get("SMTP_USER", "").lower() in _PLACEHOLDER_VALUES:
        errors.append("SMTP_USER 不可使用範例值")
    if cleaned.get("SMTP_PASSWORD", "").lower() in _PLACEHOLDER_VALUES:
        errors.append("SMTP_PASSWORD 不可使用範例值")

    missing = list(dict.fromkeys(missing))
    return EnvValidationResult(not missing and not errors, tuple(errors), tuple(missing))


def read_env_values(env_path: Path | None = None) -> dict[str, str]:
    path = env_path or (PROJECT_ROOT / ".env")
    if not path.is_file():
        return {}
    try:
        from dotenv import dotenv_values

        return {
            key: _clean(value)
            for key, value in dotenv_values(path).items()
            if key
        }
    except ImportError:
        # Keep startup validation functional even before Manager dependencies
        # are repaired. The editor itself still uses python-dotenv for writes.
        values: dict[str, str] = {}
        try:
            for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[7:].lstrip()
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                if key:
                    values[key] = value
        except (OSError, UnicodeError):
            return {}
        return values
    except (OSError, ValueError):
        return {}


def validate_env_file(env_path: Path | None = None) -> EnvValidationResult:
    path = env_path or (PROJECT_ROOT / ".env")
    if not path.is_file():
        return EnvValidationResult(False, ("找不到 .env 檔案",), tuple(
            field.key for field in ENV_FIELDS if field.required
        ))
    return validate_env_values(read_env_values(path))
