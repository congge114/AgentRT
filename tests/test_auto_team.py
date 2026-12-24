import json
import os
import sqlite3
import sys

import pytest

from agentrt.engine import DurableEngine
from agentrt.schema import WorkflowSpec
from agentrt.store import AttemptStart, SQLiteStore


PLAN = {
    "strategy": "Investigate both parts",
    "subtasks": [
        {"id": "sub_1", "title": "First", "harness": "codex", "prompt": "Investigate alpha"},
        {"id": "sub_2", "title": "Second", "harness": "antigravity", "prompt": "Investigate beta"},
    ],
}

FAKE_CLI = r'''
import json
import sys
import time
from pathlib import Path

root = Path(__file__).resolve().parents[2]
binary = Path(__file__).name
args = " ".join(sys.argv[1:])

def record(phase):
    with (root / "calls").open("a") as log:
        log.write(f"{binary} {phase}\n")

if "Synthesize a final answer" in args:
    record("synthesize")
    assert "alpha result" in args and "beta result" in args
    print("alpha result + beta result")
elif "independent subtasks" in args:
    record("plan")
    plan = json.loads((root / "plan.json").read_text())
    for task in plan["subtasks"]:
        task["id"] = "../duplicate"
    print("Planner output:\n```json\n" + json.dumps(plan) + "\n```\nDone.")
elif "Investigate alpha" in args or "Investigate beta" in args:
    name, other = ("alpha", "beta") if "Investigate alpha" in args else ("beta", "alpha")
    record(name)
    (root / name).touch()
    if (root / "check_parallel").exists():
        deadline = time.monotonic() + 5
        while not (root / other).exists():
            if time.monotonic() > deadline:
                sys.exit("Other worker did not start concurrently")
            time.sleep(0.02)
    print(name + " result")
else:
    print("fake CLI")
'''


@pytest.fixture
def team(tmp_path, monkeypatch):
    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    for binary in ("codex", "agy"):
        executable = bin_dir / binary
        executable.write_text(f"#!{sys.executable}\n" + FAKE_CLI)
        executable.chmod(0o755)
    (tmp_path / "plan.json").write_text(json.dumps(PLAN))
    workflow = WorkflowSpec(
        name="team", entry="team", rollback_on_failure=False,
        sandbox={"workspace_root": str(tmp_path)},
        nodes={"team": {
            "type": "auto_team", "prompt": "Investigate the issue", "planner_harness": "codex",
            "team_workers": [{"harness": "codex"}, {"harness": "antigravity"}],
            "max_concurrency": 2,
        }},
    )
    store = SQLiteStore(tmp_path / "runs.sqlite")
    return DurableEngine(store), workflow


def test_auto_team_plans_runs_workers_in_parallel_and_synthesizes(team, tmp_path):
    engine, workflow = team
    workflow.nodes["team"].team_workers = []
    (tmp_path / "check_parallel").touch()
    result = engine.start(workflow)
    assert result.status == "succeeded", result.error
    assert engine.store.get_run(result.run_id)["status"] == "succeeded"
    output = result.context["steps"]["team"]
    assert output["strategy"] == PLAN["strategy"]
    assert [s["id"] for s in output["subtasks"]] == ["sub_1", "sub_2"]
    assert output["worker_outputs"] == {"sub_1": "alpha result", "sub_2": "beta result"}
    assert output["final_summary"] == "alpha result + beta result"
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls[0] == "codex plan"
    assert sorted(calls[1:-1]) == ["agy beta", "codex alpha"]
    assert calls[-1] == "codex synthesize"


def test_auto_team_crash_resume_skips_completed_plan_and_worker(team, tmp_path):
    engine, workflow = team
    store = engine.store
    store.create_run("crash", workflow.model_dump(mode="json"), initial_context={"steps": {}})
    store.set_run_status("crash", "running")
    for phase, output in (("plan", PLAN), ("worker::sub_1", "alpha result"), ("worker::sub_2", None)):
        attempt = store.start_attempt(AttemptStart("crash", f"team::{phase}", "execute", 1, {}))
        if output is not None:
            store.complete_branch_attempt(attempt, output)

    result = engine.resume("crash")
    assert result.status == "succeeded", result.error
    attempts = store.list_attempts("crash", "team::worker::sub_2", "execute")
    assert [a["status"] for a in attempts] == ["interrupted", "succeeded"]
    assert (tmp_path / "calls").read_text().splitlines() == ["agy beta", "codex synthesize"]
    assert result.context["steps"]["team"]["final_summary"] == "alpha result + beta result"


def test_auto_team_plan_approval_gate_suspends_then_resumes(team, tmp_path):
    engine, workflow = team
    workflow.nodes["team"].require_plan_approval = True
    result = engine.start(workflow)
    assert result.status == "waiting_approval", result.error
    approval = result.pending_approval
    assert approval["node_id"] == "team::plan"
    assert "codex" in approval["action_summary"] and "antigravity" in approval["action_summary"]
    assert (tmp_path / "calls").read_text().splitlines() == ["codex plan"]
    # Persist the operator's decision before resuming the suspended engine.
    with sqlite3.connect(engine.store.db_path) as db:
        db.execute("UPDATE approvals SET status = 'approved' WHERE id = ?", (approval["id"],))
    engine.store.set_run_status(result.run_id, "running")
    assert engine.store.get_latest_approval(result.run_id, "team::plan")["status"] == "approved"
    resumed = engine.resume(result.run_id)
    assert resumed.status == "succeeded", resumed.error
    assert (tmp_path / "calls").read_text().splitlines().count("codex plan") == 1
    assert resumed.context["steps"]["team"]["final_summary"] == "alpha result + beta result"
