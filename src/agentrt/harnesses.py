"""Discover local harness metadata and construct shell-free command lines."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import tomllib
import uuid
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


_AGY_CACHE_TTL_SEC = 3600


def _agy_models_cache_path() -> Path:
    return Path(os.environ.get("AGENTRT_AGY_MODELS_CACHE") or "~/.agentrt/agy_models_cache.json").expanduser()


def parse_agy_models_output(text: str) -> list[dict[str, str]]:
    """Parse tab-separated `<slug>\\t<Display Name>` lines from `agy models`."""
    options: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in text.splitlines():
        if "\t" not in line:
            continue
        slug, label = line.split("\t", 1)
        slug, label = slug.strip(), label.strip()
        if slug and label and slug not in seen:
            seen.add(slug)
            options.append({"id": slug, "label": f"{label} ({slug})"})
    return options


def fetch_agy_models(
    binary_path: str | None = None,
    *,
    cache_path: Path | None = None,
    force_refresh: bool = False,
    timeout_sec: float = 12.0,
) -> list[dict[str, str]]:
    """Return cached or freshly fetched `agy models` options."""
    target_cache = cache_path or _agy_models_cache_path()
    if not force_refresh and target_cache.is_file():
        try:
            cached = json.loads(target_cache.read_text(encoding="utf-8"))
            if (
                isinstance(cached, dict)
                and isinstance(cached.get("models"), list)
                and cached["models"]
                and (time.time() - float(cached.get("fetched_at", 0))) < _AGY_CACHE_TTL_SEC
            ):
                return cached["models"]
        except (OSError, ValueError):
            pass

    exe = binary_path or shutil.which("agy", path=harness_search_path(Path.home(), None))
    if not exe or (os.environ.get("PYTEST_CURRENT_TEST") and not force_refresh):
        return []
    try:
        proc = subprocess.run(
            [exe, "models"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    options = parse_agy_models_output(proc.stdout)
    if options:
        try:
            target_cache.parent.mkdir(parents=True, exist_ok=True)
            target_cache.write_text(
                json.dumps({"fetched_at": time.time(), "models": options}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass
    return options


def _available_model_options(
    harness_id: str, home: Path, default_model: str | None
) -> list[dict[str, str]]:
    options: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(slug: str, label: str | None = None) -> None:
        s = slug.strip()
        if not s or s in seen:
            return
        seen.add(s)
        display = label.strip() if label and label.strip() else s
        text = f"{display} ({s})" if display != s and f"({s})" not in display else display
        options.append({"id": s, "label": text})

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
                    ):
                        _add(item["slug"], item.get("display_name") if isinstance(item.get("display_name"), str) else None)
            except (OSError, ValueError):
                pass
    elif harness_id == "antigravity" and not os.environ.get("PYTEST_CURRENT_TEST"):
        cache = _agy_models_cache_path()
        if not cache.is_symlink() and cache.is_file():
            try:
                data = json.loads(cache.read_text(encoding="utf-8", errors="replace"))
                for item in data.get("models", []):
                    if isinstance(item, dict) and isinstance(item.get("id"), str):
                        _add(item["id"], item.get("label") if isinstance(item.get("label"), str) else None)
            except (OSError, ValueError):
                pass

    if default_model and default_model not in seen:
        options.insert(0, {"id": default_model, "label": default_model})
    return redact_secrets(options)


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


def default_custom_agents_path() -> Path:
    return Path(os.environ.get("AGENTRT_AGENTS_CONFIG") or "~/.agentrt/custom_agents.yaml").expanduser()


def load_custom_agents(path: str | Path | None = None) -> list[dict[str, Any]]:
    target = Path(path).expanduser() if path else default_custom_agents_path()
    if not target.exists():
        return []
    try:
        raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
        json.dumps(raw, allow_nan=False)
    except (OSError, ValueError, TypeError, RecursionError, yaml.YAMLError):
        return []
    items = raw.get("agents", []) if isinstance(raw, dict) else []
    if not isinstance(items, list):
        return []
    result: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, dict) and all(isinstance(item.get(k), str) and item[k] for k in ("name", "harness")):
            result.append(redact_secrets(dict(item)))
    return result


def save_custom_agents(agents: list[dict[str, Any]], path: str | Path | None = None) -> Path:
    target = Path(path).expanduser() if path else default_custom_agents_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        yaml.safe_dump({"agents": redact_secrets(agents)}, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return target


def inspect_agent_file(file_path: str | Path) -> dict[str, Any]:
    """Read safe metadata (name, description, model) from an existing agent markdown file."""
    target = Path(file_path).expanduser().resolve()
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"Agent file not found: {target}")
    meta, body = _markdown(target)
    stem = target.parent.name if target.name.lower() in ("agent.md", "skill.md") else target.stem
    first_line = next(
        (s.strip() for s in body.splitlines() if s.strip() and not s.lstrip().startswith("#")),
        "",
    )
    name = meta.get("name") if isinstance(meta.get("name"), str) and meta["name"].strip() else stem
    desc = (
        meta.get("description")
        if isinstance(meta.get("description"), str) and meta["description"].strip()
        else first_line
    )
    model = meta.get("model") if isinstance(meta.get("model"), str) and meta["model"].strip() else None
    return redact_secrets(
        {
            "path": str(target),
            "name": name.strip(),
            "description": desc.strip(),
            "model": model.strip() if model else None,
            "prompt_body": body[:8000],
        }
    )


def add_custom_agent(
    entry: dict[str, Any], path: str | Path | None = None
) -> dict[str, Any]:
    """Register an existing local agent file or custom agent profile."""
    harness_id = str(entry.get("harness", "")).strip()
    valid_harnesses = set(_CATALOG) | {"llm_local", "llm_cloud"}
    if harness_id not in valid_harnesses:
        raise ValueError(f"Unsupported harness '{harness_id}'")

    file_meta: dict[str, Any] = {}
    raw_file = str(entry.get("path") or "").strip()
    if raw_file:
        file_meta = inspect_agent_file(raw_file)

    name = str(entry.get("name") or file_meta.get("name") or "").strip()
    if not name:
        raise ValueError("Agent name is required")

    description = str(entry.get("description") or file_meta.get("description") or "").strip()
    model = str(entry.get("model") or file_meta.get("model") or "").strip() or None
    prompt_body = str(entry.get("prompt_body") or "").strip() or None

    agents = load_custom_agents(path)
    agent_id = str(entry.get("id") or f"custom_{uuid.uuid4().hex[:8]}").strip()
    record: dict[str, Any] = {
        "id": agent_id,
        "name": name,
        "harness": harness_id,
        "description": description,
        "scope": "custom",
    }
    if model:
        record["model"] = model
    if file_meta.get("path"):
        record["path"] = file_meta["path"]
    if prompt_body:
        record["prompt_body"] = prompt_body[:8000]

    # Replace existing entry with same id or same (harness, name)
    agents = [
        a
        for a in agents
        if a.get("id") != agent_id and not (a.get("harness") == harness_id and a.get("name") == name)
    ]
    agents.append(record)
    save_custom_agents(agents, path)
    return record


def delete_custom_agent(agent_id: str, path: str | Path | None = None) -> bool:
    agents = load_custom_agents(path)
    filtered = [a for a in agents if a.get("id") != agent_id]
    if len(filtered) == len(agents):
        return False
    save_custom_agents(filtered, path)
    return True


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


def _scan_codex_system_agents(home: Path) -> list[dict[str, Any]]:
    """Discover Codex built-in system agents under ~/.codex/skills/.system/."""
    sys_dir = home / ".codex" / "skills" / ".system"
    if not sys_dir.is_dir():
        return []
    records: list[dict[str, Any]] = []
    for skill_md in sorted(sys_dir.glob("*/SKILL.md")):
        if skill_md.is_symlink() or not skill_md.is_file():
            continue
        folder = skill_md.parent
        meta, body = _markdown(skill_md)
        name = meta.get("name") if isinstance(meta.get("name"), str) and meta["name"].strip() else folder.name
        first_line = next(
            (s.strip() for s in body.splitlines() if s.strip() and not s.lstrip().startswith("#")),
            "",
        )
        desc = (
            meta.get("description")
            if isinstance(meta.get("description"), str) and meta["description"].strip()
            else first_line
        )
        openai_yaml = folder / "agents" / "openai.yaml"
        if not openai_yaml.is_symlink() and openai_yaml.is_file():
            try:
                ydata = yaml.safe_load(openai_yaml.read_text(encoding="utf-8", errors="replace")) or {}
                iface = ydata.get("interface", {}) if isinstance(ydata, dict) else {}
                if isinstance(iface, dict) and isinstance(iface.get("short_description"), str):
                    desc = iface["short_description"].strip()
            except (OSError, yaml.YAMLError):
                pass
        records.append(
            redact_secrets(
                {
                    "path": str(skill_md),
                    "name": name.strip(),
                    "description": desc.strip(),
                    "scope": "system",
                }
            )
        )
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
    discovered_agents = _scan(agents, skill=False)
    if harness_id == "codex":
        for sys_agent in _scan_codex_system_agents(home):
            if not any(a["name"] == sys_agent["name"] for a in discovered_agents):
                discovered_agents.append(sys_agent)
    for custom in load_custom_agents():
        if custom.get("harness") == harness_id:
            if not any(a["name"] == custom["name"] for a in discovered_agents):
                discovered_agents.append(custom)
    model_options = _available_model_options(harness_id, home, default_model)
    return {
        "id": harness_id, "installed": binary is not None, "binary_path": binary,
        "config_path": str(config) if config else None,
        "default_model": default_model,
        "available_models": [m["id"] for m in model_options],
        "model_options": model_options,
        "agent_dirs": list(map(str, agents)), "skill_dirs": list(map(str, skills)),
        "plugin_dirs": list(map(str, directories(spec.plugins))),
        "agents": discovered_agents, "skills": _scan(skills, skill=True),
    }


def discover_harnesses(
    *, home_dir: Path | None = None, project_dir: Path | None = None, path_env: str | None = None,
) -> dict[str, Any]:
    home, project = home_dir or Path.home(), project_dir or Path.cwd()
    search_path = harness_search_path(home, path_env)
    rows = [_discover(key, home, project, search_path) for key in _CATALOG]
    custom_agents = load_custom_agents()
    extra_llm_agents = [a for a in custom_agents if a.get("harness") in ("llm_local", "llm_cloud")]
    return {
        "harnesses": rows,
        "custom_agents": custom_agents,
        "summary": {
            "installed_harnesses": sum(row["installed"] for row in rows),
            "total_agents": sum(len(row["agents"]) for row in rows) + len(extra_llm_agents),
            "total_skills": sum(len(row["skills"]) for row in rows),
        },
    }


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
    for skill in info["skills"]:
        if skill["name"] == agent_name:
            return info, {**skill, "scope": "skill"}
    raise ValueError(f"Agent '{agent_name}' not found for harness '{harness_id}'")


def build_harness_command(
    harness_id: str, binary_path: str, prompt: str, *, model: str | None = None,
    agent_name: str | None = None, agent_body: str | None = None, extra_args: list[str] | None = None,
) -> list[str]:
    extra = extra_args or []
    use_native_agy_agent = harness_id == "antigravity" and bool(agent_name) and not agent_body
    if agent_body and harness_id != "claude":
        prompt = f"[Agent: {agent_name}]\n{agent_body[:8000]}\n\nTask:\n{prompt}"
    # Some harnesses take -p values, others positional text. Keep both unambiguous.
    if prompt.startswith("-"):
        prompt = " " + prompt
    if (model and model.startswith("-")) or (agent_name and agent_name.startswith("-")):
        raise ValueError("Model and agent names cannot start with '-'")
    model_args = ["-m", model] if model else []
    if harness_id == "codex":
        return [binary_path, "exec", "--ephemeral", "-s", "workspace-write", *model_args, *extra, prompt]
    if harness_id == "claude":
        model_args = ["--model", model] if model else []
        agent_args = ["--agent", agent_name] if agent_name else []
        return [binary_path, "-p", *model_args, *agent_args, *extra, prompt]
    if harness_id == "gemini":
        return [binary_path, "-p", prompt, *model_args, *extra]
    if harness_id == "antigravity":
        agy_model = ["--model", model] if model else []
        agy_agent = ["--agent", agent_name] if use_native_agy_agent and agent_name else []
        return [binary_path, "-p", prompt, *agy_model, *agy_agent, *extra]
    if harness_id == "cursor":
        return [binary_path, *extra, prompt]
    if harness_id == "opencode":
        return [binary_path, "run", *model_args, *extra, prompt]
    if harness_id == "aider":
        return [binary_path, "--message", prompt, "--yes", *extra]
    if harness_id == "goose":
        return [binary_path, "run", "--text", prompt, *extra]
    raise ValueError(f"Unknown harness '{harness_id}'")
