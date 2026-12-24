"""Global model defaults and local Ollama discovery."""

from __future__ import annotations

import json
import os
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import urlopen

import yaml

from .schema import ModelEndpointSpec, WorkflowSpec


def default_config_path() -> Path:
    return Path(os.environ.get("AGENTRT_CONFIG") or "~/.agentrt/providers.yaml").expanduser()


def validate_base_url(url: str) -> None:
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or any(c.isspace() for c in url):
        raise ValueError("Expected an HTTP or HTTPS endpoint")
    # Accessing port also checks its range and format.
    _ = parsed.port


def load_provider_config(path: str | Path | None = None) -> dict[str, Any]:
    target = Path(path).expanduser() if path else default_config_path()
    if not target.exists():
        return {"models": {}}
    try:
        data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict) or not isinstance(data.setdefault("models", {}), dict):
            return {"models": {}}
        json.dumps(data["models"], allow_nan=False)
    except (OSError, ValueError, TypeError, RecursionError, yaml.YAMLError):
        return {"models": {}}
    for tier in ("local", "cloud"):
        if tier in data["models"]:
            try:
                spec = ModelEndpointSpec.model_validate(data["models"][tier])
                validate_base_url(spec.base_url)
            except ValueError:
                del data["models"][tier]
    return data


def save_provider_config(data: dict[str, Any], path: str | Path | None = None) -> Path:
    target = Path(path).expanduser() if path else default_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return target


def discover_ollama_models(
    base_url: str = "http://127.0.0.1:11434", timeout_sec: float = 1.5
) -> list[str]:
    try:
        validate_base_url(base_url)
        with urlopen(f"{base_url.rstrip('/')}/api/tags", timeout=timeout_sec) as response:
            data = json.load(response)
    except (OSError, HTTPException, ValueError, RecursionError):
        return []
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        return []
    return sorted(
        item["name"] for item in data["models"]
        if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]
    )


def merge_default_models(
    workflow: WorkflowSpec, config_path: Path | None = None
) -> WorkflowSpec:
    defaults = load_provider_config(config_path)["models"]
    models = workflow.models.copy()
    for tier in ("local", "cloud"):
        if tier not in models and defaults.get(tier):
            models[tier] = ModelEndpointSpec.model_validate(defaults[tier])
    return workflow.model_copy(update={"models": models})
