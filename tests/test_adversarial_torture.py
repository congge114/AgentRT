"""Regression tests using isolated SQLite databases, local pipes and stubbed integrations."""

import sqlite3
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from agentrt import sandbox, server
from agentrt.cli import main
from agentrt.engine import DurableEngine
from agentrt.harnesses import build_harness_command
from agentrt.providers import discover_ollama_models, validate_base_url
from agentrt.sandbox import OutputValidationError, SandboxViolationError, ToolSandbox
from agentrt.schema import SandboxSpec, WorkflowSpec
from agentrt.store import RunLockedError, SQLiteStore


@pytest.fixture(autouse=True)
def configs(tmp_path, monkeypatch):
    paths = {}
    for key, name in (
        ("CONFIG", "providers.yaml"), ("AGENTS_CONFIG", "custom_agents.yaml"),
        ("TEAM_PRESETS", "team_presets.yaml"), ("UI_STATE", "ui_state.json"),
    ):
        paths[key] = tmp_path / name
        monkeypatch.setenv("AGENTRT_" + key, str(paths[key]))
    return paths


def workflow(root, nodes=None):
    nodes = nodes or {"write": write("output")}
    return WorkflowSpec.model_validate({
        "name": "regression", "entry": next(iter(nodes)), "nodes": nodes,
        "sandbox": {"workspace_root": str(root)}, "rollback_on_failure": False,
    })


def write(name):
    return {"type": "tool", "tool": "fs_write", "args": {"path": name, "content": "new"}}


def test_notification_and_picker_arguments(tmp_path, monkeypatch):
    app = server.create_app(tmp_path / "db")
    popen = Mock()
    run = Mock(side_effect=subprocess.TimeoutExpired("osascript", 120))
    monkeypatch.setattr(server.sys, "platform", "darwin")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(server.subprocess, "Popen", popen)
    monkeypatch.setattr(server.subprocess, "run", run)
    payload = '" & do shell script "id" & "'
    server._notify_macos_hitl("test", payload)
    args = popen.call_args.args[0]
    assert args[-3:] == ["--", "test: " + payload, "AgentRT 需要人工审批"]
    assert payload not in " ".join(args[:-3])
    assert "on run argv" in args
    for route in app.routes:
        if route.path.startswith("/api/system/pick-"):
            assert route.endpoint() == {"cancelled": True}
    assert [call.kwargs["timeout"] for call in run.call_args_list] == [120, 120]


@pytest.mark.parametrize("bad", [b"models: [", b"\xff", b"42", b'{"last_workspace": []}', b"&a [*a]"])
def test_corrupt_files(configs, tmp_path, bad):
    for path in configs.values():
        path.write_bytes(bad)
    with TestClient(server.create_app(tmp_path / "db")) as client:
        assert client.get("/api/providers").json()["models"] == {}
        assert client.get("/api/agents/custom").json()["agents"] == []
        assert client.get("/api/team-presets").status_code in (200, 400)
        assert client.get("/api/ui-prefs").json()["last_workspace"] == ""


def test_invalid_provider_isolated(configs, tmp_path, monkeypatch):
    configs["CONFIG"].write_text("models:\n  local: [invalid]\n  cloud: 2\n", encoding="utf-8")
    monkeypatch.setattr("agentrt.providers.urlopen", Mock(side_effect=AssertionError))
    with TestClient(server.create_app(tmp_path / "db")) as client:
        assert client.get("/api/providers").json()["models"] == {}
        for url in ("file:///tmp/local", "ftp://example.invalid", "http://", "https://host:bad"):
            with pytest.raises(ValueError):
                validate_base_url(url)
            assert discover_ollama_models(url) == []
            body = {"models": {"local": {"base_url": url, "model": "demo"}}}
            assert client.put("/api/providers", json=body).status_code == 400


@pytest.mark.parametrize("name", ["codex", "claude", "gemini", "antigravity", "cursor", "opencode", "aider", "goose"])
def test_option_like_prompts(name):
    normal = build_harness_command(name, "binary", "normal")
    for prompt in ("--flag", "-p"):
        args = build_harness_command(name, "binary", prompt)
        assert args[normal.index("normal")].lstrip() == prompt
        assert not args[normal.index("normal")].startswith("-")
        assert [a for a in args if a.startswith("-")] == [a for a in normal if a.startswith("-")]


def test_failed_background_start_and_log_eviction(tmp_path, monkeypatch, caplog):
    app = server.create_app(tmp_path / "db")
    engine = app.state.engine
    monkeypatch.setattr(server, "_spawn_background", lambda target: target())
    monkeypatch.setattr(engine, "resume", Mock(side_effect=RuntimeError("launch error")))
    with TestClient(app) as client:
        body = {"workflow_yaml": workflow(tmp_path).model_dump_json(), "run_id": "old"}
        assert client.post("/api/runs", json=body).status_code == 200
        assert "launch error" in caplog.text
        assert engine.store.get_run("old")["status"] == "failed"
        engine.on_log("old", "write", "first")
        engine.store.create_run("last", workflow(tmp_path).model_dump(mode="json"))
        for i in range(49):
            engine.on_log(str(i), "write", "x")
        assert client.get("/api/runs/old").json()["live_logs"]
        engine.on_log("last", "write", "x" * 50000)
        assert not client.get("/api/runs/old").json()["live_logs"]
        logs = client.get("/api/runs/last").json()["live_logs"]
        assert len(logs[-1]["text"].encode()) == 24 * 1024


def test_stream_and_json_limits(tmp_path, monkeypatch):
    spec = SandboxSpec(workspace_root=str(tmp_path), allowed_commands=["python3"],
                       allowed_env=["PATH"], max_output_bytes=4096)
    box = ToolSandbox(spec, tmp_path / "snapshots")
    chunks = []

    def execute(program, parse=False):
        return box.execute("exec", {"cmd": ["python3", "-c", program], "parse_json": parse},
                           on_output=chunks.append).output

    result = execute(
        "import os,time\n"
        "os.write(1,b'sk-abcdefghijklm'); time.sleep(.1)\n"
        "os.write(1,b'no_pqrstuvwxyz.end\\xff\\n' + b'x'*1000000)\n"
        "os.write(2,b'\\nwarning\\n')"
    )
    assert result["truncated"] and len(result["stdout"].encode()) <= 4096
    for output in (result["stdout"], "".join(chunks), Path(result["full_log_path"]).read_text(encoding="utf-8")):
        assert "[REDACTED]" in output and ".end\ufffd" in output
        assert "abcdefgh" not in output and "pqrst" not in output
    assert len(execute("import json;print(json.dumps('x'*100000))", True)) == 100000
    for code in ("print('['*3000 + ']'*3000)", "print('{')", "import os;os.write(1,b'\\xff')"):
        with pytest.raises(OutputValidationError):
            execute(code, True)
    monkeypatch.setattr(sandbox, "_JSON_LIMIT", 8192)
    with pytest.raises(OutputValidationError, match="size limit"):
        execute("print('0'*9000)", True)


def test_workspace_and_environment(tmp_path, monkeypatch):
    root = tmp_path / "work"
    box = ToolSandbox(SandboxSpec(workspace_root=str(root), allowed_commands=["python3"],
                                  allowed_env=["PATH"]), tmp_path / "snapshots")
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(SandboxViolationError):
        box.execute("fs_write", {"path": "link/out", "content": "no"})
    with pytest.raises(SandboxViolationError):
        box.execute("exec", {"cmd": ["./python3"]})
    monkeypatch.setenv("PRIVATE_TEST_VALUE", "hidden")
    result = box.execute("exec", {"cmd": ["python3", "-c", "import os;print(os.getenv('PRIVATE_TEST_VALUE'))"],
                                  "env": {"PRIVATE_TEST_VALUE": "override", "PATH": str(root)}})
    assert result.output["stdout"].strip() == "None"


def test_missing_snapshot_and_cancelled_cli(tmp_path):
    db = tmp_path / "db"
    store = SQLiteStore(db)
    engine = DurableEngine(store)
    (tmp_path / "data").write_text("old", encoding="utf-8")
    wf = workflow(tmp_path, {
        "save": {**write("data"), "edges": [{"to": "gate"}]},
        "gate": {**write("done"), "requires_approval": True, "approval_summary": "Proceed?"},
    }).model_copy(update={"rollback_on_failure": True})
    assert engine.start(wf, run_id="rollback").status == "waiting_approval"
    Path(store.list_attempts("rollback")[0]["rollback_meta"]["backup_path"]).unlink()
    store.decide_pending_approval("rollback", "rejected")
    result = engine.resume("rollback")
    assert result.status == "failed" and "snapshot missing" in result.error
    assert store.get_run("rollback")["owner_pid"] is None
    engine.start(wf, run_id="stop")
    assert engine.cancel("stop")["status"] == "cancelled"
    assert store.get_pending_approval("stop") is None
    runner = CliRunner()
    for command in ("run", "resume", "fork", "approve", "reject", "status", "list", "harnesses", "ui"):
        assert runner.invoke(main, [command, "--help"]).exit_code == 0
    result = runner.invoke(main, ["resume", "stop", "--db", str(db)])
    assert result.exit_code == 1 and "status: cancelled" in result.output


def test_fork_parallel_and_unreached(tmp_path):
    engine = DurableEngine(SQLiteStore(tmp_path / "db"))
    wf = workflow(tmp_path, {
        "fan": {"type": "parallel", "branches": ["a", "b"], "edges": [{"to": "finish"}]},
        "a": write("a"), "b": write("b"), "finish": write("done"),
    })
    engine.store.create_run("base", wf.model_dump(mode="json"))
    with pytest.raises(ValueError):
        engine.fork("base", "finish", auto_resume=False)
    assert engine.resume("base").status == "succeeded"
    fork = engine.fork("base", "fan", auto_resume=False)
    assert not fork.context["steps"] and not engine.store.list_attempts(fork.run_id)
    assert engine.resume(fork.run_id).status == "succeeded"
    branch = engine.fork("base", "a")
    assert set(branch.context["steps"]) == {"fan", "a", "b", "finish"}


def test_wal_worker_retry_cancel_fork_delete(tmp_path, monkeypatch):
    db = tmp_path / "db"
    store = SQLiteStore(db)
    engine = DurableEngine(store)
    entered = threading.Event()
    calls = []

    def invoke(spec, prompt, node, wf, box, **hooks):
        if prompt.startswith("Plan "):
            output = {"subtasks": [{"prompt": "first"}, {"prompt": "second"}]}
        else:
            calls.append(prompt)
            if prompt == "second" and calls.count(prompt) == 1:
                raise RuntimeError("retry me")
            if prompt == "second" and calls.count(prompt) == 2:
                entered.set()
                assert hooks["cancel_event"].wait(10)
            output = "ok"
        return output, "local", "stub", None

    monkeypatch.setattr(engine, "_invoke_team_member", invoke)
    wf = workflow(tmp_path, {"team": {
        "type": "auto_team", "prompt": "run", "max_subtasks": 2, "max_concurrency": 2,
        "planner_harness": "llm_local", "team_workers": [{"harness": "llm_local"}],
        "require_plan_approval": False,
    }})
    assert engine.start(wf, run_id="shared").status == "failed"
    other = DurableEngine(SQLiteStore(tmp_path / "other"))
    other.store.create_run("shared", wf.model_dump(mode="json"))
    with ThreadPoolExecutor(max_workers=10) as pool:
        worker = pool.submit(engine.retry_failed_workers, "shared")
        assert entered.wait(5)
        assert other.cancel("shared")["status"] == "cancelled"
        assert store.get_run("shared")["error"] is None
        futures = []
        for i in range(8):
            futures.extend(pool.submit(fn, "shared") for fn in
                           (engine.resume, engine.retry_failed_workers, store.delete_run))
            futures.append(pool.submit(store.fork_run, "shared", "team", new_run_id=f"fork{i}"))
        for future in futures:
            try:
                fork = future.result(timeout=5)
            except RunLockedError:
                continue
            assert fork["id"].startswith("fork") and not store.list_attempts(fork["id"])
        assert engine.cancel("shared")["status"] == "cancelling"
        assert worker.result(timeout=5).status == "cancelled"
    assert engine.retry_failed_workers("shared").status == "succeeded"
    assert calls.count("first") == 1 and calls.count("second") == 3
    assert store.get_run("shared")["error"] is None
    assert "shared" not in engine.active_run_ids()
    assert store.delete_run("shared")
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert not conn.execute("SELECT id FROM runs WHERE owner_pid IS NOT NULL").fetchall()
        assert not conn.execute("SELECT id FROM step_attempts WHERE status = 'running'").fetchall()
