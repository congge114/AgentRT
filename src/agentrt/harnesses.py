"""Discover local harness metadata and construct shell-free command lines."""

from __future__ import annotations

import json
import re
import shutil
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .sandbox import harness_search_path, redact_secrets


@dataclass(frozen=True)
class _Harness:
    bins: tuple[str, ...]
    agents: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    config: str | None = None
    plugins: tuple[str, ...] = ()


_CATALOG = {
    "codex": _Harness(
        ("codex",), (".codex/agents",), (".codex/skills",),
        ".codex/config.toml", (".codex/plugins",),
    ),
    "antigravity": _Harness(
        ("agy",),
        (".gemini/config/agents", ".gemini/config/plugins/*/agents"),
        (".gemini/config/skills", ".gemini/config/plugins/*/skills"),
    ),
    "claude": _Harness(
        ("claude",), (".claude/agents", "./.claude/agents"),
        (".claude/skills", "./.claude/skills"),
    ),
    "gemini": _Harness(("gemini",), (".gemini/agents",), (".gemini/skills",)),
    "opencode": _Harness(
        ("opencode",), (".config/opencode/agent", "./.opencode/agent"),
        (".config/opencode/skills",),
    ),
    "aider": _Harness(("aider",)),
    "cursor": _Harness(("cursor-agent", "cursor")),
    "goose": _Harness(("goose",)),
}


def _binary(names: tuple[str, ...], search_path: str) -> str | None:
    for name in names:
        if path := shutil.which(name, path=search_path):
            return str(Path(path).absolute())
    return None


def _default_model(config: Path) -> str | None:
    if config.is_symlink() or not config.is_file():
        return None
    try:
        with config.open("rb") as stream:
            model = tomllib.load(stream).get("model")
        return model if isinstance(model, str) else None
    except (OSError, ValueError):
        return None


def _available_models(harness_id: str, home: Path, default_model: str | None) -> list[str]:
    found: list[str] = []
    if harness_id == "codex":
        cache = home / ".codex" / "models_cache.json"
        if not cache.is_symlink() and cache.is_file():
            try:
                data = json.loads(cache.read_text(encoding="utf-8", errors="replace"))
                for item in data.get("models", []):
                    if (
                        isinstance(item, dict)
                        and item.get("visibility", "list") != "hide"
                        and isinstance(item.get("slug"), str)
                        and item["slug"].strip()
                    ):
                        found.append(item["slug"].strip())
            except (OSError, ValueError):
                pass
    if default_model and default_model not in found:
        found.insert(0, default_model)
    return list(dict.fromkeys(redact_secrets(found)))


def _markdown(path: Path) -> tuple[dict[str, Any], str]:
    if path.is_symlink() or not path.is_file():
        return {}, ""
    with path.open(encoding="utf-8", errors="replace") as stream:
        text = stream.read(65536)
    match = re.match(r"\A---[ \t]*\n(.*?)^---[ \t]*(?:\n|$)", text, re.M | re.S)
    if not match:
        return {}, text.strip()
    try:
        data = yaml.safe_load(match[1])
    except (yaml.YAMLError, ValueError, RecursionError):
        data = {}
    return data if isinstance(data, dict) else {}, text[match.end():].strip()


def load_agent_body(path: Path) -> str:
    return _markdown(path)[1][:8000]


def _scan(dirs: list[Path], *, skill: bool) -> list[dict[str, Any]]:
    records = []
    nested = "SKILL.md" if skill else "agent.md"
    for directory in dirs:
        files = sorted([*directory.glob("*.md"), *directory.glob(f"*/{nested}")])
        for path in files:
            if path.is_symlink() or not path.is_file():
                continue
            try:
                metadata, body = _markdown(path)
            except OSError:
                continue
            stem = path.stem if path.parent == directory else path.parent.name
            first_line = next((s.strip() for s in body.splitlines()
                               if s.strip() and not s.lstrip().startswith("#")), "")
            item = {"path": str(path), "name": stem, "description": first_line}
            fields = ("name", "description") if skill else ("name", "description", "model")
            for field in fields:
                value = metadata.get(field)
                if isinstance(value, str) and value.strip():
                    item[field] = value.strip()
            tools = metadata.get("tools")
            if not skill and (isinstance(tools, str) or
                              isinstance(tools, list) and all(isinstance(t, str) for t in tools)):
                item["tools"] = tools
            records.append(redact_secrets(item))
    return records


def _discover(harness_id: str, home: Path, project: Path, search_path: str) -> dict[str, Any]:
    spec = _CATALOG[harness_id]
    binary = _binary(spec.bins, search_path)
    config = home / spec.config if spec.config else None

    def directories(patterns: tuple[str, ...]) -> list[Path]:
        paths = []
        for pattern in patterns:
            root = project if pattern.startswith("./") else home
            paths.extend(p for p in sorted(root.glob(pattern)) if p.is_dir())
        return list(dict.fromkeys(paths))

    agents, skills = directories(spec.agents), directories(spec.skills)
    default_model = redact_secrets(_default_model(config)) if config else None
    return {
        "id": harness_id, "installed": binary is not None, "binary_path": binary,
        "config_path": str(config) if config else None,
        "default_model": default_model,
        "available_models": _available_models(harness_id, home, default_model),
        "agent_dirs": list(map(str, agents)), "skill_dirs": list(map(str, skills)),
        "plugin_dirs": list(map(str, directories(spec.plugins))),
        "agents": _scan(agents, skill=False), "skills": _scan(skills, skill=True),
    }


def discover_harnesses(
    *, home_dir: Path | None = None, project_dir: Path | None = None, path_env: str | None = None,
) -> dict[str, Any]:
    home, project = home_dir or Path.home(), project_dir or Path.cwd()
    search_path = harness_search_path(home, path_env)
    rows = [_discover(key, home, project, search_path) for key in _CATALOG]
    return {"harnesses": rows, "summary": {
        "installed_harnesses": sum(row["installed"] for row in rows),
        "total_agents": sum(len(row["agents"]) for row in rows),
        "total_skills": sum(len(row["skills"]) for row in rows),
    }}


def resolve_harness_agent(
    harness_id: str, agent_name: str | None = None, *, home_dir: Path | None = None,
    project_dir: Path | None = None, path_env: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    if harness_id not in _CATALOG:
        raise ValueError(f"Unknown harness '{harness_id}'")
    home = home_dir or Path.home()
    info = _discover(harness_id, home, project_dir or Path.cwd(), harness_search_path(home, path_env))
    if not info["installed"]:
        raise ValueError(f"Harness '{harness_id}' is not installed")
    if agent_name is None:
        return info, None
    for agent in info["agents"]:
        if agent["name"] == agent_name:
            return info, agent
    raise ValueError(f"Agent '{agent_name}' not found for harness '{harness_id}'")


def build_harness_command(
    harness_id: str, binary_path: str, prompt: str, *, model: str | None = None,
    agent_name: str | None = None, agent_body: str | None = None, extra_args: list[str] | None = None,
) -> list[str]:
    extra = extra_args or []
    if agent_body and harness_id != "claude":
        prompt = f"[Agent: {agent_name}]\n{agent_body[:8000]}\n\nTask:\n{prompt}"
    model_args = ["-m", model] if model else []
    if harness_id == "codex":
        return [binary_path, "exec", "--ephemeral", "-s", "workspace-write", *model_args, *extra, prompt]
    if harness_id == "claude":
        model_args = ["--model", model] if model else []
        agent_args = ["--agent", agent_name] if agent_name else []
        return [binary_path, "-p", *model_args, *agent_args, *extra, prompt]
    if harness_id == "gemini":
        return [binary_path, "-p", prompt, *model_args, *extra]
    if harness_id in ("antigravity", "cursor"):
        return [binary_path, *extra, prompt]
    if harness_id == "opencode":
        return [binary_path, "run", *model_args, *extra, prompt]
    if harness_id == "aider":
        return [binary_path, "--message", prompt, "--yes", *extra]
    if harness_id == "goose":
        return [binary_path, "run", "--text", prompt, *extra]
    raise ValueError(f"Unknown harness '{harness_id}'")
