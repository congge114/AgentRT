import io
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from agentrt import providers
from agentrt.cli import main
from agentrt.engine import DurableEngine
from agentrt.sandbox import ToolSandbox
from agentrt.schema import SandboxSpec, WorkflowSpec
from agentrt.store import AttemptStart, SQLiteStore


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTRT_CONFIG", str(tmp_path / "providers.yaml"))
    return DurableEngine(SQLiteStore(tmp_path / "runs.db"))


def test_fork_from_checkpoint_reuses_prior_steps_with_override(engine, tmp_path, monkeypatch):
    providers.save_provider_config({"models": {"local": {"base_url": "http://local", "model": "m"}}})
    workflow = WorkflowSpec(
        name="fork", entry="first", sandbox={"workspace_root": str(tmp_path)},
        nodes={
            "first": {"type": "tool", "tool": "fs_write", "edges": [{"to": "reply"}],
                      "args": {"path": "count", "content": "x", "append": True}},
            "reply": {"type": "agent", "prompt": "original", "edges": [{"to": "end"}]},
            "end": {"type": "router"},
        },
    )
    def answer(endpoint, prompt, **kwargs):
        return {"content": {"action": "final", "answer": prompt.splitlines()[0]}}

    monkeypatch.setattr("agentrt.engine.call_openai_compatible", answer)
    original = engine.start(workflow, run_id="src", initial_context={"keep": 1, "key": "old"})
    assert original.context["steps"]["reply"] == "original"
    store = engine.store
    assert store.get_run("src")["workflow_snapshot"]["models"]["local"]["model"] == "m"
    fork = engine.fork("src", "reply", node_overrides={"reply": {"prompt": "{{ context.key }}"}},
                       context_overrides={"key": "changed"}, auto_resume=False)
    assert (fork.status, fork.current_node_id) == ("pending", "reply")
    assert fork.context["keep"] == 1
    assert fork.context["_forked_from"] == {"run_id": "src", "from_node_id": "reply"}
    assert fork.context["steps"] == {"first": original.context["steps"]["first"]}
    assert [a["node_id"] for a in store.list_attempts(fork.run_id)] == ["first"]
    assert engine.resume(fork.run_id).context["steps"]["reply"] == "changed"
    assert store.get_run("src")["workflow_snapshot"]["nodes"]["reply"]["prompt"] == "original"
    assert (tmp_path / "count").read_text() == "x"
    with pytest.raises(ValueError):
        engine.fork("src", "reply", new_run_id="invalid", node_overrides={"reply": {"prompt": None}})
    assert store.get_run("invalid") is None
    with pytest.raises(ValueError):
        engine.fork("src", "unknown")
    cli = CliRunner().invoke(main, [
        "fork", "src", "--db", str(store.db_path), "--from-node", "reply",
        "--new-run-id", "cli", "--set-prompt", "cli prompt", "--no-resume",
    ])
    assert cli.exit_code == 0, cli.output
    assert engine.resume("cli").context["steps"]["reply"] == "cli prompt"


def test_agent_loop_durable_resume_hitl_and_rollback(engine, tmp_path, monkeypatch):
    workflow = WorkflowSpec(
        name="agent", entry="work", sandbox={"workspace_root": str(tmp_path)},
        models={"local": {"base_url": "http://local", "model": "m"}},
        nodes={"work": {
            "type": "agent", "prompt": "Edit files", "max_turns": 3,
            "allowed_tools": ["fs_write", "fs_delete"], "output_schema": {"type": "integer"},
        }},
    )
    store = engine.store
    path = tmp_path / "file"
    path.write_text("before")
    write = {"action": "tool", "tool": "fs_write", "args": {"path": "file", "content": "after"}}
    delete = {"action": "tool", "tool": "fs_delete", "args": {"path": "file"}}
    final = {"action": "final", "answer": 42}
    model = Mock(side_effect=[{"content": a} for a in (write, delete, final)])
    monkeypatch.setattr("agentrt.engine.call_openai_compatible", model)
    waiting = engine.start(workflow, run_id="ok")
    assert waiting.status == "waiting_approval" and path.read_text() == "after"
    assert waiting.pending_approval["node_id"] == "work::turn_2"
    assert "fs_delete" in waiting.pending_approval["action_summary"]
    assert engine.resume("ok").status == "waiting_approval"
    assert len(store.list_approvals("ok")) == 1
    assert store.fork_run("ok", "work")["context"]["steps"] == {}
    store.decide_pending_approval("ok", "approved")
    with monkeypatch.context() as patch:
        patch.setattr(store, "complete_attempt_and_advance", Mock(side_effect=KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            engine.resume("ok")
    assert not path.exists()
    result = DurableEngine(store).resume("ok")
    assert result.status == "succeeded" and result.context["steps"] == {"work": 42}
    assert model.call_count == 3 and model.call_args.kwargs["expect_json"]
    assert "observation" in model.call_args.args[1]
    assert [a["node_id"] for a in store.get_succeeded_execute_attempts("ok")] == [
        "work::turn_1", "work::turn_2", "work::turn_3", "work",
    ]
    assert store.list_attempts("ok", "work")[0]["status"] == "interrupted"

    path.write_text("before")
    for decision in ("rejected", "approved"):
        model.side_effect = [{"content": a} for a in (write, delete, {"action": "final", "answer": "bad"})]
        run = engine.start(workflow)
        store.decide_pending_approval(run.run_id, decision)
        failed = engine.resume(run.run_id)
        assert failed.status == "rolled_back" and path.read_text() == "before"
        assert ("rejected" if decision == "rejected" else "schema") in failed.error
        assert store.list_attempts(run.run_id, "work::turn_1", "compensate")[0]["status"] == "succeeded"

    workflow.nodes["work"].max_turns = 1
    model.side_effect = [{"content": write}, {"content": {"action": "tool", "tool": "exec"}}]
    assert "exceeded max_turns=1" in engine.start(workflow).error
    assert path.read_text() == "before"
    assert "not allowed" in engine.start(workflow).error
    with pytest.raises(ValueError, match="invalid branch"):
        WorkflowSpec(name="nested", entry="p", nodes={
            "p": {"type": "parallel", "branches": ["work"]}, "work": workflow.nodes["work"],
        })


def test_sandbox_truncation_and_secret_redaction(engine, tmp_path, monkeypatch):
    spec = SandboxSpec(workspace_root=str(tmp_path), allowed_commands=["echo"], max_output_bytes=256)
    sandbox = ToolSandbox(spec, tmp_path / "snapshots")
    raw = "界" * 100
    result = sandbox.execute("exec", {"cmd": ["echo", raw]}).output
    assert result["truncated"] and len(result["stdout"].encode()) <= 256
    assert result["stdout"].endswith("\n...[truncated]") and "�" not in result["stdout"]
    assert Path(result["full_log_path"]).read_text() == raw + "\n"
    assert sandbox.execute("exec", {"cmd": ["echo", json.dumps(raw)], "parse_json": True}).output == raw

    spec.os_isolation, spec.allow_network = "macos_seatbelt", False
    process = Mock(returncode=0)
    process.communicate.return_value = ("ok", "e" * 300)
    popen = Mock(return_value=process)
    with monkeypatch.context() as patch:
        patch.setattr("agentrt.sandbox.sys.platform", "darwin")
        patch.setattr("agentrt.sandbox.shutil.which", lambda name: "/usr/bin/sandbox-exec")
        patch.setattr(subprocess, "Popen", popen)
        output = sandbox.execute("exec", {"cmd": ["echo", "ok"]}).output
    cmd = popen.call_args.args[0]
    assert cmd[:2] == ["sandbox-exec", "-p"] and cmd[3:] == ["echo", "ok"]
    assert "(deny network*)" in cmd[2] and str(tmp_path.resolve()) in cmd[2]
    assert output["stderr"].endswith("...[truncated]") and output["stdout"] == "ok"

    store = engine.store
    store.create_run("secret", {"name": "secret", "entry": "step"})
    tokens = ["sk-" + "x" * 12, "ghp_" + "a" * 20, "Bearer " + "b" * 12, "AKIA" + "A" * 16]
    data = {"nested": [tokens]}
    first = store.start_attempt(AttemptStart("secret", "step", "execute", 1, data))
    store.fail_attempt(first, " ".join(tokens))
    second = store.start_attempt(AttemptStart("secret", "step", "execute", 2))
    store.complete_branch_attempt(second, data, rollback_meta={"path": tokens[0]})
    failed, done = store.list_attempts("secret")
    assert failed["input"] == done["output"] == {"nested": [["[REDACTED]"] * 4]}
    assert failed["error"] == " ".join(["[REDACTED]"] * 4)
    assert done["rollback_meta"]["path"] == tokens[0]


def test_providers_config_merge_and_ollama_discovery(engine, tmp_path, monkeypatch):
    assert providers.default_config_path() == tmp_path / "providers.yaml"
    assert providers.load_provider_config()["models"] == {}
    local = {"base_url": "http://local", "model": "default"}
    cloud = {"base_url": "https://cloud", "model": "other", "api_key_env": "CLOUD_KEY"}
    config = {"models": {"local": local, "cloud": cloud}}
    path = providers.save_provider_config(config)
    assert providers.load_provider_config(path) == config
    workflow = WorkflowSpec(name="models", entry="n", nodes={"n": {"type": "router"}},
                            models={"local": dict(local, model="custom")})
    merged = providers.merge_default_models(workflow)
    assert merged.models["local"].model == "custom"
    assert merged.models["cloud"].api_key_env == "CLOUD_KEY" and "cloud" not in workflow.models
    request = Mock(side_effect=[io.BytesIO(b'{"models":[{"name":"z"},{"name":"a"}]}'),
                                io.BytesIO(b"invalid"), TimeoutError()])
    monkeypatch.setattr(providers, "urlopen", request)
    assert providers.discover_ollama_models("http://local/", 0.25) == ["a", "z"]
    request.assert_called_once_with("http://local/api/tags", timeout=0.25)
    assert providers.discover_ollama_models() == []
    assert providers.discover_ollama_models() == []
