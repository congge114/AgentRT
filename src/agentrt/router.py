"""Rule-based model router and unified OpenAI-compatible HTTP client."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx

from .schema import (
    ModelEndpointSpec,
    NodeSpec,
    OutputValidationError,
    WorkflowSpec,
    validate_output_schema,
)

_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)


@dataclass(frozen=True)
class RouteDecision:
    tier: str
    endpoint: ModelEndpointSpec
    reason: str


def _make_decision(
    models: dict[str, ModelEndpointSpec], tier: str, reason: str
) -> RouteDecision:
    return RouteDecision(tier=tier, endpoint=models[tier], reason=reason)


def select_route(
    node: NodeSpec,
    prompt: str,
    workflow: WorkflowSpec,
    *,
    failed_tier: str | None = None,
) -> RouteDecision:
    """Pure rule-based router: local vs cloud with retry escalation."""
    models = workflow.models
    if not models:
        raise ValueError("Workflow defines no model endpoints under 'models'")

    # 1. Retry escalation: previous local failure -> escalate to cloud when available
    if failed_tier == "local" and node.escalate_to_cloud_on_retry and "cloud" in models:
        return _make_decision(models, "cloud", "retry_escalation")

    # 2. Explicit tier on node
    if node.tier in ("local", "cloud"):
        if node.tier not in models:
            raise ValueError(f"Requested model tier '{node.tier}' not configured in workflow.models")
        return _make_decision(models, node.tier, "explicit_tier")

    # 3. Auto complexity rules
    needs_cloud = (
        node.complexity == "high"
        or len(prompt) > workflow.routing.local_max_chars
        or (workflow.routing.cloud_for_structured and node.output_schema is not None)
    )
    if needs_cloud and "cloud" in models:
        return _make_decision(models, "cloud", "complexity_rule")

    if "local" in models:
        return _make_decision(models, "local", "default_local")

    # Fallback if only cloud is configured
    first_tier = next(iter(models))
    return _make_decision(models, first_tier, "fallback_only_tier")


def _extract_json(text: str) -> Any:
    cleaned = text.strip()
    match = _FENCE_RE.match(cleaned)
    if match:
        cleaned = match.group(1).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise OutputValidationError(f"Model response is not valid JSON: {exc}") from exc


def call_openai_compatible(
    endpoint: ModelEndpointSpec,
    prompt: str,
    *,
    system: str | None = None,
    expect_json: bool = False,
    output_schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Call an OpenAI-compatible /chat/completions endpoint (Ollama, vLLM, cloud APIs)."""
    url = f"{endpoint.base_url.rstrip('/')}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if endpoint.api_key_env:
        api_key = os.environ.get(endpoint.api_key_env)
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

    messages: list[dict[str, str]] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    payload: dict[str, Any] = {
        "model": endpoint.model,
        "messages": messages,
    }
    if expect_json or output_schema is not None:
        payload["response_format"] = {"type": "json_object"}

    with httpx.Client(timeout=endpoint.timeout_sec) as client:
        resp = client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        body = resp.json()

    try:
        raw_content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise OutputValidationError(f"Malformed chat completion payload: {body}") from exc

    if expect_json or output_schema is not None:
        parsed = _extract_json(raw_content)
        validate_output_schema(parsed, output_schema)
        return {
            "content": parsed,
            "raw_text": raw_content,
            "model": body.get("model", endpoint.model),
            "usage": body.get("usage", {}),
        }

    return {
        "content": raw_content,
        "raw_text": raw_content,
        "model": body.get("model", endpoint.model),
        "usage": body.get("usage", {}),
    }
