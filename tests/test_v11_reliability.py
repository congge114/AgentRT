"""Reliability checks for the v1.1 runtime and local API."""

import json
import os
import signal
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from agentrt import sandbox
from agentrt.engine import DurableEngine
from agentrt.schema import WorkflowSpec
from agentrt.server import create_app, ui_state
from agentrt.store import SCHEMA_SQL, AttemptStart, RunLockedError, SQLiteStore


def workflow(tmp_path, node, **others):
    return WorkflowSpec.model_validate({
        "name": "reliable-demo", "entry": "main", "rollback_on_failure": False,
        "sandbox": {"workspace_root": str(tmp_path), "allowed_commands": ["python3"],
                    "allowed_env": ["PATH"], "default_timeout_sec": 15},
        "nodes": {"main": node, **others},
    })


def team():
    return {"type": "auto_team", "prompt": "review", "require_plan_approval": False,
            "team_workers": [{"harness": "llm_local"}], "max_subtasks": 2}


def test_double_resume_live_output_and_cancel(tmp_path, monkeypatch):
    app = create_app(tmp_path / "runs.db")
    engine = app.state.engine
    ready = threading.Event()
    messages = []
    log = engine.on_log

    def on_log(rid, node, chunk):
        log(rid, node, chunk)
        messages.append(chunk)
        if "ready" in "".join(messages):
            ready.set()

    engine.on_log = on_log
    signals = []
    killpg = os.killpg

    def record_signal(pid, sig):
        signals.append((pid, sig))
        killpg(pid, sig)

    monkeypatch.setattr(os, "killpg", record_signal)
    cmd = ["python3", "-c", "import time; print('ready sk-1234567890123456', flush=True); time.sleep(10)"]
    wf = workflow(tmp_path, {"type": "tool", "tool": "exec", "args": {"cmd": cmd}})
    with TestClient(app) as client, ThreadPoolExecutor(1) as pool:
        future = pool.submit(engine.start, wf, run_id="live")
        try:
            assert ready.wait(5)
            with pytest.raises(RunLockedError):
                DurableEngine(engine.store).resume("live")
            assert client.delete("/api/runs/live").status_code == 409
            event = client.get("/api/runs/live/events?once=true").text
            assert "live_logs" in event and "[REDACTED]" in event
            assert "sk-" not in "".join(messages)
        finally:
            engine.cancel("live")
        assert future.result(timeout=4).status == "cancelled"
        assert signals[0][1] == signal.SIGTERM
        with pytest.raises(ProcessLookupError):
            os.kill(signals[0][0], 0)
        assert engine.store.list_attempts("live")[0]["status"] == "interrupted"
        assert "live" not in engine.active_run_ids()
        assert "event: done" in client.get("/api/runs/live/events").text


def test_snapshot_is_durable_before_write(tmp_path, monkeypatch):
    store = SQLiteStore(tmp_path / "runs.db")
    target = tmp_path / "note"
    target.write_text("original")
    write = sandbox._atomic_write_text
    observed = []

    def check(path, content):
        attempt, = store.list_attempts("snap")
        assert attempt["status"] == "running"
        assert path.read_text() == "original"
        observed.append(attempt["rollback_meta"]["existed"])
        write(path, content)

    monkeypatch.setattr(sandbox, "_atomic_write_text", check)
    wf = workflow(tmp_path, {"type": "tool", "tool": "fs_write", "auto_rollback": True,
                             "args": {"path": "note", "content": "new"}})
    assert DurableEngine(store).start(wf, run_id="snap").status == "succeeded"
    assert observed == [True] and target.read_text() == "new"


def test_team_fork_clears_source_snapshots(tmp_path):
    store = SQLiteStore(tmp_path / "runs.db")
    wf = workflow(tmp_path, {"type": "tool", "tool": "fs_write", "args": {"path": "x", "content": "y"},
                             "edges": [{"to": "group"}]}, group=team())
    store.create_run("src", wf.model_dump(mode="json"))
    for node in ("main", "group::plan", "group::worker::sub_1", "group::synthesize", "group"):
        aid = store.start_attempt(AttemptStart("src", node, "execute", 1))
        store.complete_branch_attempt(aid, node, rollback_meta={"type": "fs_restore", "path": "x"})
    fork = store.fork_run("src", "group")
    assert fork["context"]["steps"] == {"main": "main"}
    copied, = store.list_attempts(fork["id"])
    assert copied["rollback_meta"] is None
    assert store.list_attempts("src")[0]["rollback_meta"]["path"] == "x"


def test_retry_only_failed_workers(tmp_path, monkeypatch):
    store = SQLiteStore(tmp_path / "runs.db")
    engine = DurableEngine(store)
    calls = []

    def member(spec, prompt, *args, **kwargs):
        if prompt.startswith("Plan "):
            calls.append("plan")
            output = {"strategy": "split", "subtasks": [{"prompt": "a"}, {"prompt": "b"}]}
        elif prompt.startswith("Synthesize"):
            calls.append("synthesize")
            output = "done"
        else:
            calls.append(prompt)
            if prompt == "b" and calls.count("b") == 1:
                raise RuntimeError("worker down")
            output = prompt
        return output, "local", "fake", None

    monkeypatch.setattr(engine, "_invoke_team_member", member)
    assert engine.start(workflow(tmp_path, team()), run_id="retry").status == "failed"
    result = engine.retry_failed_workers("retry")
    assert result.status == "succeeded" and result.error is None
    assert sorted(calls) == ["a", "b", "b", "plan", "synthesize"]
    assert result.context["steps"]["main"]["worker_outputs"] == {"sub_1": "a", "sub_2": "b"}


def test_revision_timing_search_and_delete(tmp_path, monkeypatch):
    app = create_app(tmp_path / "runs.db")
    store = app.state.engine.store
    wf = workflow(tmp_path, team()).model_dump(mode="json")
    store.create_run("one", wf)
    store.create_run("two", wf)
    store.request_approval("two", "main", "approve")
    monkeypatch.setattr("agentrt.store._utc_now", lambda: "2026-01-01T00:00:00+00:00")
    ids = [store.start_attempt(AttemptStart("one", key, "execute", 1, model_tier=key))
           for key in ("local", "cloud")]
    before = store.get_run("one")["rev"]
    for aid in ids:
        store.complete_branch_attempt(aid, {}, duration_ms=150, usage={"total_tokens": 3})
        assert store.get_run("one")["rev"] > before
        before = store.get_run("one")["rev"]
    summary = store.get_run_summary("one")
    assert summary["timing"] == {"wall_duration_ms": 150, "cumulative_duration_ms": 300}
    with TestClient(app) as client:
        event = client.get("/api/runs/one/events?once=true").text
        assert json.loads(event.splitlines()[1][6:])["run"]["rev"] == before
        page = client.get("/api/runs?q=RELIABLE&status=pending").json()
        assert page["total"] == 1 and page["runs"][0]["metrics"] == summary["metrics"]
        assert client.get("/api/runs?q=two").json()["runs"][0]["pending_approvals"] == 1
        assert client.get("/api/runs?offset=2").json() == {"runs": [], "total": 2}
        assert client.delete("/api/runs/one").status_code == 200
        assert client.delete("/api/runs/one").status_code == 404
        assert store.list_attempts("one") == []


def test_presets_and_ui_prefs(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTRT_TEAM_PRESETS", str(tmp_path / "teams.yaml"))
    monkeypatch.setenv("AGENTRT_UI_STATE", str(tmp_path / "state.json"))
    ui_state(width=1000, height=720)
    with TestClient(create_app(tmp_path / "runs.db")) as client:
        path = "/api/team-presets"
        preset = client.post(path, json={"name": "Alpha", **team()}).json()["preset"]
        preset["name"] = "Beta"
        client.post(path, json=preset).raise_for_status()
        assert client.get(path).json()["presets"] == [preset]
        client.delete(f"{path}/{preset['id']}").raise_for_status()
        assert client.get(path).json()["presets"] == []
        prefs = {"last_workspace": str(tmp_path)}
        client.put("/api/ui-prefs", json=prefs).raise_for_status()
        assert client.get("/api/ui-prefs").json() == prefs
        assert ui_state()["width"] == 1000


def test_migration_preserves_children(tmp_path):
    path = tmp_path / "legacy.db"
    legacy = SCHEMA_SQL.replace(", 'cancelled'", "").replace(",\n    rev                     INTEGER NOT NULL DEFAULT 0", "")
    with sqlite3.connect(path) as conn:
        conn.executescript(legacy)
        conn.execute("INSERT INTO runs VALUES ('old','old','{}','waiting_approval','n','{}',NULL,NULL,'t','t')")
        conn.execute("INSERT INTO step_attempts(run_id,node_id,kind,attempt_no,status,started_at) "
                     "VALUES ('old','n','execute',1,'running','t')")
        conn.execute("INSERT INTO approvals(run_id,node_id,action_summary,status,created_at) "
                     "VALUES ('old','n','go','pending','t')")
    store = SQLiteStore(path)
    assert DurableEngine(store).cancel("old")["status"] == "cancelled"
    assert store.get_run("old")["rev"] > 0
    assert store.list_attempts("old")[0]["status"] == "interrupted"
    assert len(store.list_approvals("old")) == 1
    assert store.delete_run("old") and not store.list_approvals("old")
