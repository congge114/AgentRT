import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from agentrt.cli import main
from agentrt.engine import DurableEngine
from agentrt.harnesses import build_harness_command, discover_harnesses, resolve_harness_agent
from agentrt.schema import WorkflowSpec
from agentrt.store import SQLiteStore


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _fake_binary(home: Path, name: str) -> None:
    binary = _write(home / ".local/bin" / name, f"#!{sys.executable}\n" + """
import json, os, sys
assert 'EXAMPLE_TOKEN' not in os.environ
print(json.dumps({'args': sys.argv[1:], 'secret': 'sk-abcdefghijklmnop'}))
""")
    binary.chmod(0o755)


def test_discover_harnesses_scans_agents_skills_and_skips_secrets(tmp_path, monkeypatch):
    home, project = tmp_path / "home", tmp_path / "project"
    _fake_binary(home, "codex")
    _write(home / ".codex/config.toml", 'model = "demo"\n[provider]\nmodel = "ignored"')
    auth = _write(home / ".codex/auth.json", '{"token":"private-value"}')
    _write(home / ".codex/agents/review.md",
           "---\nname: reviewer\ndescription: Check changes\nmodel: test\ntools: [read]\n---\nBody")
    (home / ".codex/agents/secret.md").symlink_to(auth)
    _write(home / ".codex/skills/format/SKILL.md", "# Formatting\nFormat code")
    _write(home / ".gemini/config/plugins/sample/agents/helper/agent.md", "# Title\nHelp out")
    _write(home / ".gemini/config/plugins/sample/skills/search.md", "---\nname: find\n---\nSearch")
    _write(project / ".claude/agents/local.md", "Project agent")

    original_open = Path.open

    def guarded_open(path, *args, **kwargs):
        assert path.resolve() != auth
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    opts = dict(home_dir=home, project_dir=project, path_env="")
    report = discover_harnesses(**opts)
    rows = {row["id"]: row for row in report["harnesses"]}
    assert len(rows) == 8
    assert report["summary"]["total_agents"] == 3
    assert report["summary"]["total_skills"] == 2
    assert "private-value" not in json.dumps(report)
    assert rows["codex"]["default_model"] == "demo"
    assert rows["codex"]["skills"][0]["description"] == "Format code"
    assert rows["antigravity"]["agents"][0]["name"] == "helper"
    assert rows["antigravity"]["skills"][0]["name"] == "find"
    assert rows["claude"]["agents"][0]["name"] == "local"
    info, agent = resolve_harness_agent("codex", "reviewer", **opts)
    assert info["binary_path"] == str(home / ".local/bin/codex")
    assert agent["tools"] == ["read"] and agent["model"] == "test"
    with pytest.raises(ValueError):
        resolve_harness_agent("codex", "missing", **opts)
    with pytest.raises(ValueError):
        resolve_harness_agent("unknown", **opts)


def test_harness_node_and_parallel_multi_harness_execution(tmp_path, monkeypatch):
    home, project = tmp_path / "home", tmp_path / "project"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(home / ".local/bin"))
    monkeypatch.setenv("EXAMPLE_TOKEN", "private-value")
    for name in ("codex", "claude"):
        _fake_binary(home, name)
    _write(home / ".codex/agents/review.md", "---\nname: review\n---\n" + "x" * 9000)
    _write(project / ".claude/agents/local.md", "Native instructions")
    workflow = WorkflowSpec.model_validate({
        "name": "harness-test", "entry": "start",
        "sandbox": {"workspace_root": str(project), "allowed_env": ["HOME", "EXAMPLE_TOKEN"]},
        "nodes": {
            "start": {"type": "harness", "harness": "codex", "prompt": "Hello {{ context['who'] }}",
                      "model": "demo", "output_schema": {"type": "object", "required": ["args"]},
                      "edges": [{"to": "both"}]},
            "both": {"type": "parallel", "branches": ["a", "b"]},
            "a": {"type": "harness", "harness": "codex", "agent": "review",
                  "prompt": "Check", "expect_json": True},
            "b": {"type": "harness", "harness": "claude", "agent": "local",
                  "harness_args": ["--verbose"], "prompt": "Review", "expect_json": True},
        },
    })
    store = SQLiteStore(str(tmp_path / "runs.sqlite"))
    result = DurableEngine(store).start(workflow, initial_context={"who": "world"})
    assert result.status == "succeeded", result.error
    steps = result.context["steps"]
    assert steps["start"]["args"] == ["exec", "--ephemeral", "-s", "workspace-write",
                                       "-m", "demo", "Hello world"]
    assert steps["both"]["a"]["args"][-1] == "[Agent: review]\n" + "x" * 8000 + "\n\nTask:\nCheck"
    assert steps["both"]["b"]["args"] == ["-p", "--agent", "local", "--verbose", "Review"]
    attempts = store.list_attempts(result.run_id, node_id="a", kind="execute")
    assert len(attempts) == 1 and attempts[0]["model_tier"] == "harness:codex"
    assert attempts[0]["output"]["secret"] == "[REDACTED]"
    assert build_harness_command("gemini", "gemini", "task", model="m") == [
        "gemini", "-p", "task", "-m", "m"
    ]


def test_cli_harnesses_command_outputs_json(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / ".local/bin"))
    _fake_binary(tmp_path, "agy")
    _write(tmp_path / "project/.opencode/agent/dev.md", "Develop")
    result = CliRunner().invoke(main, ["harnesses", "--project-dir", str(tmp_path / "project"),
                                       "--json-output"])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    rows = {row["id"]: row for row in report["harnesses"]}
    assert rows["antigravity"]["installed"]
    assert rows["opencode"]["agents"][0]["name"] == "dev"
    assert report["summary"]["total_agents"] == 1
