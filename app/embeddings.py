"""Local embeddings (fastembed / ONNX, BAAI/bge-small-en-v1.5, 384-d). Free, offline after first model download."""
import threading

from .config import settings

_model = None
_lock = threading.Lock()


def _get():
    global _model
    with _lock:
        if _model is None:
            from fastembed import TextEmbedding
            _model = TextEmbedding(model_name=settings.embed_model)
    return _model


def warmup() -> None:
    _get()


def embed_passages(texts: list[str]) -> list[list[float]]:
    return [v.tolist() for v in _get().embed(texts)]


def embed_query(text: str) -> list[float]:
    return next(iter(_get().query_embed(text))).tolist()


def to_pgvector(v: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"
