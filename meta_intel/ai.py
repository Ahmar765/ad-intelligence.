"""Optional local-AI layer built on LangChain.

The pipeline never requires an LLM. This module adds structured extraction for
inconsistent provider records when a local Ollama or OpenAI-compatible endpoint
is configured, and always exposes a deterministic fallback so the application
works with no model installed.
"""
from __future__ import annotations

import json
import os
from typing import Any, Optional

import requests

DEFAULT_EXTRACTION_PROMPT = (
    "You normalize advertisement records from public ad libraries. "
    "Return only JSON matching the schema. Never invent an advertiser, URL, ad ID "
    "or text that is not present in the input. Empty strings are acceptable."
)


def _base_url() -> str:
    return (os.environ.get("INTEL_LLM_BASE_URL") or os.environ.get("OLLAMA_HOST") or "").strip().rstrip("/")


def _model() -> str:
    return (os.environ.get("INTEL_LLM_MODEL") or "llama3.2").strip()


def _provider() -> str:
    if "ollama" in _base_url().lower() or os.environ.get("OLLAMA_HOST"):
        return "ollama"
    return "openai-compatible"


def status() -> dict:
    base = _base_url()
    configured = bool(base) and os.environ.get("INTEL_DISABLE_AI", "") not in ("1", "true", "yes")
    return {
        "configured": configured,
        "provider": _provider() if configured else "",
        "base_url": base if configured else "",
        "model": _model() if configured else "",
        "extraction_enabled": configured and os.environ.get("INTEL_AI_EXTRACTION", "0") in ("1", "true", "yes"),
        "fallback": "Deterministic normalization (no model required)",
        "note": ("Set INTEL_LLM_BASE_URL (OpenAI-compatible) or OLLAMA_HOST plus INTEL_LLM_MODEL. "
                 "Models never decide verification status."),
    }


def _build_model():
    """A LangChain chat model that talks to a local endpoint over HTTP."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult

    class LocalChatModel(BaseChatModel):
        model_name: str = ""
        base_url: str = ""
        api_key: str = ""
        provider: str = "openai-compatible"
        temperature: float = 0.0

        @property
        def _llm_type(self) -> str:
            return "ad-intelligence-local"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # type: ignore[override]
            payload_messages = [
                {"role": {"human": "user", "ai": "assistant", "system": "system"}.get(
                    getattr(message, "type", "human"), "user"), "content": message.content}
                for message in messages
            ]
            headers = {"Content-Type": "application/json"}
            if self.provider == "ollama":
                url = f"{self.base_url}/api/chat"
                body = {"model": self.model_name, "messages": payload_messages,
                        "stream": False, "options": {"temperature": self.temperature}}
            else:
                url = f"{self.base_url}/v1/chat/completions"
                body = {"model": self.model_name, "messages": payload_messages,
                        "temperature": self.temperature, "stream": False}
                if self.api_key:
                    headers["Authorization"] = f"Bearer {self.api_key}"
            response = requests.post(url, json=body, headers=headers, timeout=60)
            response.raise_for_status()
            data = response.json()
            if self.provider == "ollama":
                content = str((data.get("message") or {}).get("content") or "")
            else:
                content = str((data.get("choices") or [{}])[0].get("message", {}).get("content") or "")
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=content))])

        @property
        def _identifying_params(self) -> dict:
            return {"model_name": self.model_name, "base_url": self.base_url}

    return LocalChatModel(model_name=_model(), base_url=_base_url(),
                          api_key=os.environ.get("INTEL_LLM_API_KEY", ""), provider=_provider())


def _schema():
    from pydantic import BaseModel, Field

    class ExtractedAd(BaseModel):
        advertiser: str = Field(default="", max_length=200)
        ad_text: str = Field(default="", max_length=4000)
        headline: str = Field(default="", max_length=300)
        cta: str = Field(default="", max_length=80)
        landing_url: str = Field(default="", max_length=1000)
        country: str = Field(default="", max_length=3)

    return ExtractedAd


def heuristic_extract(raw: dict) -> dict:
    """Deterministic extraction used whenever no model is configured."""
    def pick(*keys: str) -> str:
        for key in keys:
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    text = pick("ad_text", "text", "body", "caption", "description")
    headline = pick("headline", "title", "ad_title")
    if not headline and text:
        first = text.split("\n", 1)[0].strip()
        if len(first) <= 120:
            headline = first
            text = text[len(first):].strip()
    return {
        "advertiser": pick("advertiser", "advertiser_name", "page_name", "brand", "brand_name"),
        "ad_text": text[:4000],
        "headline": headline[:300],
        "cta": pick("cta", "cta_text", "call_to_action"),
        "landing_url": pick("landing_url", "landing_page_url", "link", "ad_url"),
        "country": pick("country", "country_code")[:3].upper(),
    }


def extract_fields(raw: dict, use_model: Optional[bool] = None) -> dict:
    """Structured extraction with schema validation and a deterministic fallback."""
    fallback = heuristic_extract(raw)
    state = status()
    if use_model is False or not state["configured"] or not state["extraction_enabled"]:
        return {"fields": fallback, "method": "heuristic", "model": "", "error": ""}
    try:
        from langchain_core.output_parsers import JsonOutputParser
        from langchain_core.prompts import ChatPromptTemplate

        model = _build_model()
        schema = _schema()
        parser = JsonOutputParser(pydantic_object=schema)
        prompt = ChatPromptTemplate.from_messages([
            ("system", DEFAULT_EXTRACTION_PROMPT),
            ("human", "Record:\n{record}\n\n{format_instructions}"),
        ])
        chain = prompt | model | parser
        data = chain.invoke({
            "record": json.dumps({key: value for key, value in raw.items()
                                  if isinstance(value, (str, int, float))})[:6000],
            "format_instructions": parser.get_format_instructions(),
        })
        validated = schema.model_validate(data).model_dump()
        merged = {key: (validated.get(key) or fallback.get(key) or "") for key in fallback}
        return {"fields": merged, "method": "langchain_local", "model": state["model"], "error": ""}
    except Exception as exc:  # noqa: BLE001 - the pipeline must keep working
        return {"fields": fallback, "method": "heuristic",
                "model": state["model"], "error": f"{type(exc).__name__}: {exc}"[:300]}
