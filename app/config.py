"""Settings from environment variables (no extra dependency)."""
import os
from dataclasses import dataclass
from pathlib import Path


def _env(name: str, default: str) -> str:
    return os.getenv(name, default)


@dataclass(frozen=True)
class Settings:
    env: str = _env("APP_ENV", "dev")
    database_url: str = _env("DATABASE_URL", "postgresql://app_user:app_user_pw@localhost:5432/docintel")
    jwt_secret: str = _env("JWT_SECRET", "dev-only-secret-change-me-dev-only-secret")
    jwt_algorithm: str = _env("JWT_ALGORITHM", "HS256")
    data_dir: Path = Path(_env("DATA_DIR", "./data"))
    max_upload_mb: int = int(_env("MAX_UPLOAD_MB", "25"))
    max_pages: int = int(_env("MAX_PAGES", "200"))

    # Local, free, open-source model runtime (Ollama). Any model that supports JSON-schema output works.
    ollama_url: str = _env("OLLAMA_URL", "http://localhost:11434")
    llm_model: str = _env("LLM_MODEL", "qwen2.5:7b-instruct")
    llm_num_ctx: int = int(_env("LLM_NUM_CTX", "8192"))
    llm_timeout: float = float(_env("LLM_TIMEOUT", "600"))

    embed_model: str = _env("EMBED_MODEL", "BAAI/bge-small-en-v1.5")  # 384-d, matches db schema

    # OCR
    ocr_lang: str = _env("OCR_LANG", "eng")
    ocr_dpi: int = int(_env("OCR_DPI", "300"))
    ocr_min_native_chars: int = int(_env("OCR_MIN_NATIVE_CHARS", "40"))

    # Confidence policy
    review_threshold: float = float(_env("REVIEW_THRESHOLD", "0.75"))   # below -> human review
    citation_min_score: float = float(_env("CITATION_MIN_SCORE", "85"))  # fuzzy quote match 0..100
    min_retrieval_sim: float = float(_env("MIN_RETRIEVAL_SIM", "0.35"))  # below -> abstain
    extract_max_chars: int = int(_env("EXTRACT_MAX_CHARS", "20000"))


settings = Settings()
