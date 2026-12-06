"""Local LLM via Ollama with JSON-schema constrained decoding (free, runs offline, data never leaves the box)."""
import json
import logging

import httpx
from pydantic import BaseModel, ValidationError

from .config import settings

log = logging.getLogger("docintel.llm")


class LLMError(RuntimeError):
    pass


async def chat_json(system: str, user: str, schema: dict) -> dict:
    payload = {
        "model": settings.llm_model, "stream": False, "format": schema,
        "options": {"temperature": 0, "num_ctx": settings.llm_num_ctx},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    try:
        async with httpx.AsyncClient(timeout=settings.llm_timeout) as client:
            r = await client.post(f"{settings.ollama_url}/api/chat", json=payload)
            r.raise_for_status()
        return json.loads(r.json()["message"]["content"])
    except httpx.HTTPError as e:
        raise LLMError(f"LLM backend error ({settings.ollama_url}, model {settings.llm_model}): {e}") from e
    except (KeyError, json.JSONDecodeError) as e:
        raise LLMError(f"LLM returned unparseable output: {e}") from e


async def chat_model(model_cls: type[BaseModel], system: str, user: str, retries: int = 1) -> BaseModel:
    """Schema-constrained call, validated with Pydantic; on failure the validation error is fed back once."""
    prompt, last = user, None
    for _ in range(retries + 1):
        raw = await chat_json(system, prompt, model_cls.model_json_schema())
        try:
            return model_cls.model_validate(raw)
        except ValidationError as e:
            last = e
            log.warning("LLM output failed validation: %s", e.errors()[:3])
            prompt = f"{user}\n\nYour previous answer was invalid: {str(e)[:600]}\nReturn corrected JSON only."
    raise LLMError(f"LLM output failed schema validation: {last}")
