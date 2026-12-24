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
