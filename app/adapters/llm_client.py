"""Provider-agnostic LLMClient protocol with Gemini native & OpenAI-compatible adapters."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, Field, model_validator

from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)


class StructuredAIResponse(BaseModel):
    """Strict structured JSON schema enforced for Ziva AI responses."""

    reply: str = Field(min_length=1, max_length=2000)
    grounded: bool
    cited_refs: list[str] = Field(default_factory=list)
    escalate: bool = False
    escalation_reason: str | None = None
    brief_bullets: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_brief_length(self) -> StructuredAIResponse:
        if self.escalate and len(self.brief_bullets) != 3:
            raise ValueError("Escalating responses must include exactly 3 brief_bullets.")
        return self


@dataclass(slots=True)
class LLMCallResult:
    response: StructuredAIResponse
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""
    raw_request_payload: dict[str, Any] = field(default_factory=dict)


class LLMError(RuntimeError):
    """Raised on LLM timeout, HTTP failure, or malformed JSON output."""


class LLMClient(Protocol):
    """Provider-agnostic interface for structured business-support generation."""

    async def generate_structured(
        self,
        *,
        system_instruction: str,
        history: list[dict[str, str]],
        user_prompt: str,
    ) -> LLMCallResult: ...


_GEMINI_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "reply": {"type": "STRING"},
        "grounded": {"type": "BOOLEAN"},
        "cited_refs": {"type": "ARRAY", "items": {"type": "STRING"}},
        "escalate": {"type": "BOOLEAN"},
        "escalation_reason": {"type": "STRING", "nullable": True},
        "brief_bullets": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["reply", "grounded", "cited_refs", "escalate", "brief_bullets"],
}


def build_gemini_payload(
    *,
    system_instruction: str,
    history: list[dict[str, str]],
    user_prompt: str,
    max_output_tokens: int,
    thinking_budget: int = 0,
    model: str = "",
) -> dict[str, Any]:
    """Build native Gemini REST request body with model-safe generationConfig."""
    contents: list[dict[str, Any]] = []
    for turn in history[-6:]:
        role = "model" if turn.get("role") == "assistant" else "user"
        text = str(turn.get("content", ""))[:600]
        contents.append({"role": role, "parts": [{"text": text}]})
    contents.append({"role": "user", "parts": [{"text": user_prompt}]})

    normalized_model = model.strip().lower().removeprefix("models/")
    gen_cfg: dict[str, Any] = {
        "maxOutputTokens": min(int(max_output_tokens), 400),
        "responseMimeType": "application/json",
        "responseSchema": _GEMINI_RESPONSE_SCHEMA,
    }
    if not normalized_model or normalized_model.startswith(("gemini-1", "gemini-2")):
        gen_cfg["temperature"] = 0.1
    if not normalized_model or normalized_model.startswith("gemini-2.5"):
        gen_cfg["thinkingConfig"] = {"thinkingBudget": int(thinking_budget)}

    return {
        "system_instruction": {"parts": [{"text": system_instruction}]},
        "contents": contents,
        "generationConfig": gen_cfg,
    }


class GeminiNativeClient:
    """Native Gemini REST client (x-goog-api-key header, zero reasoning tokens)."""

    def __init__(
        self,
        settings: Settings | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._external_client = http_client

    def _endpoint(self) -> str:
        if self._settings.llm_base_url.strip():
            base = self._settings.llm_base_url.strip().rstrip("/")
            if base.endswith(":generateContent"):
                return base
            return f"{base}/models/{self._settings.llm_model}:generateContent"
        return (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self._settings.llm_model}:generateContent"
        )

    async def generate_structured(
        self,
        *,
        system_instruction: str,
        history: list[dict[str, str]],
        user_prompt: str,
    ) -> LLMCallResult:
        api_key = self._settings.llm_api_key.strip()
        if not api_key:
            raise LLMError("LLM_API_KEY is not configured.")

        payload = build_gemini_payload(
            system_instruction=system_instruction,
            history=history,
            user_prompt=user_prompt,
            max_output_tokens=self._settings.llm_max_output_tokens,
            thinking_budget=self._settings.llm_thinking_budget,
            model=self._settings.llm_model,
        )
        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }
        timeout = httpx.Timeout(self._settings.llm_timeout_seconds)
        try:
            if self._external_client is not None:
                resp = await self._external_client.post(
                    self._endpoint(), headers=headers, json=payload, timeout=timeout
                )
            else:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    resp = await client.post(self._endpoint(), headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise LLMError(f"Gemini request failed: {type(exc).__name__}") from exc

        if resp.status_code < 200 or resp.status_code >= 300:
            raise LLMError(f"Gemini HTTP {resp.status_code}")

        try:
            data = resp.json()
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            parsed = StructuredAIResponse.model_validate(json.loads(text))
            usage = data.get("usageMetadata") or {}
            in_tok = int(usage.get("promptTokenCount") or 0)
            out_tok = int(usage.get("candidatesTokenCount") or 0)
        except Exception as exc:
            raise LLMError("Invalid structured JSON from Gemini.") from exc

        return LLMCallResult(
            response=parsed,
            input_tokens=in_tok,
            output_tokens=out_tok,
            model=self._settings.llm_model,
            raw_request_payload=payload,
        )


class OpenAICompatibleClient:
    """OpenAI-compatible Chat Completions client (Bearer auth, vLLM/Ollama-swappable)."""

    def __init__(
        self,
        settings: Settings | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._external_client = http_client

    def _endpoint(self) -> str:
        base = self._settings.llm_base_url.strip().rstrip("/")
        if not base:
            base = "https://api.openai.com/v1"
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    async def generate_structured(
        self,
        *,
        system_instruction: str,
        history: list[dict[str, str]],
        user_prompt: str,
    ) -> LLMCallResult:
        api_key = self._settings.llm_api_key.strip()
        if not api_key:
            raise LLMError("LLM_API_KEY is not configured.")

        messages: list[dict[str, str]] = [{"role": "system", "content": system_instruction}]
        for turn in history[-6:]:
            role = "assistant" if turn.get("role") == "assistant" else "user"
            messages.append({"role": role, "content": str(turn.get("content", ""))[:600]})
        messages.append({"role": "user", "content": user_prompt})

        payload: dict[str, Any] = {
            "model": self._settings.llm_model,
            "messages": messages,
            "temperature": 0.1,
            "max_tokens": min(int(self._settings.llm_max_output_tokens), 400),
            "response_format": {"type": "json_object"},
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        timeout = httpx.Timeout(self._settings.llm_timeout_seconds)
        try:
            if self._external_client is not None:
                resp = await self._external_client.post(
                    self._endpoint(), headers=headers, json=payload, timeout=timeout
                )
            else:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    resp = await client.post(self._endpoint(), headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise LLMError(f"OpenAI-compatible request failed: {type(exc).__name__}") from exc

        if resp.status_code < 200 or resp.status_code >= 300:
            raise LLMError(f"OpenAI-compatible HTTP {resp.status_code}")

        try:
            data = resp.json()
            text = data["choices"][0]["message"]["content"]
            parsed = StructuredAIResponse.model_validate(json.loads(text))
            usage = data.get("usage") or {}
            in_tok = int(usage.get("prompt_tokens") or 0)
            out_tok = int(usage.get("completion_tokens") or 0)
        except Exception as exc:
            raise LLMError("Invalid structured JSON from OpenAI-compatible provider.") from exc

        return LLMCallResult(
            response=parsed,
            input_tokens=in_tok,
            output_tokens=out_tok,
            model=self._settings.llm_model,
            raw_request_payload=payload,
        )


def create_llm_client(
    settings: Settings | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> LLMClient:
    cfg = settings or get_settings()
    if cfg.llm_provider == "openai_compatible":
        return OpenAICompatibleClient(cfg, http_client=http_client)
    return GeminiNativeClient(cfg, http_client=http_client)
