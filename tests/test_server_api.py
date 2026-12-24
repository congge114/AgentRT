"""End-to-end API tests for the embedded Desktop Console FastAPI server."""

from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient

from agentrt.server import create_app


def _wait_status(client: TestClient, run_id: str, expected: set[str], timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/api/runs/{run_id}")
        assert res.status_code == 200
        body = res.json()
        if body["run"]["status"] in expected:
            return body
        time.sleep(0.05)
    raise AssertionError(f"Run {run_id} did not reach {expected} within {timeout}s")


def test_desktop_api_presets_hitl_and_sigkill_demo(tmp_path: Path) -> None:
    app = create_app(tmp_path / "desktop.db")
    client = TestClient(app)

    # 1. Health & UI index
    assert client.get("/api/health").json()["ok"] is True
    idx = client.get("/")
    assert idx.status_code == 200 and "AgentRT" in idx.text

    # 2. Presets: run HITL preset -> suspends -> approve -> succeeds
    presets = client.get("/api/presets").json()["presets"]
    hitl = next(p for p in presets if p["id"] == "hitl_gate")
    started = client.post("/api/runs", json={"workflow_yaml": hitl["yaml"]})
    assert started.status_code == 200
    hitl_run_id = started.json()["run_id"]

    paused = _wait_status(client, hitl_run_id, {"waiting_approval"})
    assert paused["approvals"][0]["status"] == "pending"

    approved = client.post(
        f"/api/runs/{hitl_run_id}/approve",
        json={"comment": "Approved in UI", "resume": True},
    )
    assert approved.status_code == 200
    done = _wait_status(client, hitl_run_id, {"succeeded"})
    assert done["metrics"]["total_duration_ms"] >= 0

    # 3. Live SIGKILL demo endpoint -> real SIGKILL -> resume -> succeeds without re-running step_1
    killed = client.post("/api/demo/sigkill")
    assert killed.status_code == 200, killed.text
    sigkill_run_id = killed.json()["run_id"]

    crashed = client.get(f"/api/runs/{sigkill_run_id}").json()
    assert crashed["run"]["status"] == "running"
    assert crashed["run"]["current_node_id"] == "step_2"

    resumed = client.post(f"/api/runs/{sigkill_run_id}/resume")
    assert resumed.status_code == 200
    recovered = _wait_status(client, sigkill_run_id, {"succeeded"})
    step2_statuses = [a["status"] for a in recovered["attempts"] if a["node_id"] == "step_2"]
    assert step2_statuses == ["interrupted", "succeeded"]

    # 4. SSE event stream delivers live snapshot
    sse = client.get(f"/api/runs/{sigkill_run_id}/events?once=true")
    assert sse.status_code == 200
    assert "event: snapshot" in sse.text and sigkill_run_id in sse.text

    # 5. Checkpoint fork from step_3_finish with overridden content
    forked = client.post(
        f"/api/runs/{sigkill_run_id}/fork",
        json={
            "from_node_id": "step_3_finish",
            "node_overrides": {
                "step_3_finish": {
                    "args": {"path": "forked.txt", "content": "FORKED:{{ steps.step_1.token }}"}
                }
            },
            "resume": True,
        },
    )
    assert forked.status_code == 200, forked.text
    fork_id = forked.json()["run_id"]
    fork_done = _wait_status(client, fork_id, {"succeeded"})
    assert fork_done["run"]["context"]["_forked_from"]["run_id"] == sigkill_run_id
    assert fork_done["run"]["context"]["steps"]["step_3_finish"]["path"] == "forked.txt"


def test_desktop_api_providers_and_ollama_scan(tmp_path: Path, monkeypatch) -> None:
    cfg_path = tmp_path / "providers.yaml"
    monkeypatch.setenv("AGENTRT_CONFIG", str(cfg_path))
    app = create_app(tmp_path / "desktop_prov.db")
    client = TestClient(app)

    saved = client.put(
        "/api/providers",
        json={
            "models": {
                "local": {"base_url": "http://127.0.0.1:11434/v1", "model": "qwen2.5:7b"},
                "cloud": {"base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini", "api_key_env": "OPENAI_API_KEY"},
            }
        },
    )
    assert saved.status_code == 200
    loaded = client.get("/api/providers").json()
    assert loaded["models"]["local"]["model"] == "qwen2.5:7b"
    assert loaded["models"]["cloud"]["api_key_env"] == "OPENAI_API_KEY"

    # Unreachable Ollama port returns clean empty list rather than 500
    scan = client.get("/api/providers/ollama?base_url=http://127.0.0.1:1")
    assert scan.status_code == 200
    assert scan.json()["models"] == []

    # Local harnesses discovery API
    harnesses_res = client.get("/api/harnesses")
    assert harnesses_res.status_code == 200
    h_body = harnesses_res.json()
    assert "harnesses" in h_body and "summary" in h_body
    assert any(item["id"] == "codex" for item in h_body["harnesses"])

    # Import & manage an existing local .md agent file
    monkeypatch.setenv("AGENTRT_AGENTS_CONFIG", str(tmp_path / "custom_agents.yaml"))
    md_agent = tmp_path / "sql-reviewer.md"
    md_agent.write_text(
        "---\nname: sql-reviewer\ndescription: Audits SQL migrations\nmodel: gpt-6.3-astra\n---\nCheck indexes.\n",
        encoding="utf-8",
    )
    inspected = client.post("/api/agents/inspect-file", json={"path": str(md_agent)})
    assert inspected.status_code == 200
    assert inspected.json()["name"] == "sql-reviewer"
    assert inspected.json()["model"] == "gpt-6.3-astra"

    created = client.post(
        "/api/agents/custom",
        json={"harness": "codex", "path": str(md_agent)},
    )
    assert created.status_code == 200
    custom_id = created.json()["agent"]["id"]

    h_after = client.get("/api/harnesses").json()
    codex_entry = next(h for h in h_after["harnesses"] if h["id"] == "codex")
    assert any(a["name"] == "sql-reviewer" and a["scope"] == "custom" for a in codex_entry["agents"])

    deleted = client.delete(f"/api/agents/custom/{custom_id}")
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
