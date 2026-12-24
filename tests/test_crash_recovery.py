"""Real-subprocess SIGKILL crash recovery and concurrent lock tests."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from agentrt.engine import DurableEngine
from agentrt.store import RunLockedError, SQLiteStore
from helpers import cli_env, wait_until


def test_sigkill_crash_and_seamless_resume(tmp_path: Path) -> None:
    """Prove a real SIGKILL mid-workflow resumes seamlessly without re-running step_1."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db_path = tmp_path / "runtime.db"
    run_id = "run_sigkill_01"

    step1_log = workspace / "step1_runs.log"
    step2_started = workspace / "step2.started"
    block_flag = workspace / "block.flag"
    block_flag.write_text("hold", encoding="utf-8")

    # Step 1 script: increments side-effect log and returns JSON token
    step1_script = (
        "import json, pathlib; "
        "p = pathlib.Path('step1_runs.log'); "
        "p.open('a').write('ran\\n'); "
        "print(json.dumps({'token': 'durable-42'}))"
    )
    # Step 2 script: signals started, then blocks while block.flag exists
    step2_script = (
        "import json, pathlib, time; "
        "pathlib.Path('step2.started').write_text('yes'); "
        "\nwhile pathlib.Path('block.flag').exists():\n"
        "    time.sleep(0.05)\n"
        "print(json.dumps({'stage': 'step2_done'}))"
    )

    workflow = {
        "name": "sigkill-recovery-demo",
        "entry": "step_1",
        "sandbox": {
            "workspace_root": str(workspace),
            "allowed_commands": ["python3"],
            "allowed_env": ["PATH", "HOME"],
            "default_timeout_sec": 30.0,
        },
        "nodes": {
            "step_1": {
                "type": "tool",
                "tool": "exec",
                "args": {"cmd": ["python3", "-c", step1_script], "parse_json": True},
                "edges": [{"to": "step_2"}],
            },
            "step_2": {
                "type": "tool",
                "tool": "exec",
                "args": {"cmd": ["python3", "-c", step2_script], "parse_json": True},
                "edges": [{"to": "step_3_branch"}],
            },
            "step_3_branch": {
                "type": "router",
                "edges": [
                    {"to": "step_4_ok", "when": "steps.step_1.token == 'durable-42'"},
                    {"to": "step_4_wrong"},
                ],
            },
            "step_4_ok": {
                "type": "tool",
                "tool": "fs_write",
                "args": {
                    "path": "final.txt",
                    "content": "recovered:{{ steps.step_1.token }}:{{ steps.step_2.stage }}",
                },
            },
            "step_4_wrong": {
                "type": "tool",
                "tool": "fs_write",
                "args": {"path": "final.txt", "content": "WRONG_BRANCH"},
            },
        },
    }
    wf_path = tmp_path / "workflow.yaml"
    wf_path.write_text(yaml.safe_dump(workflow), encoding="utf-8")

    # 1. Launch real CLI process 1
    proc1 = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "agentrt.cli",
            "run",
            str(wf_path),
            "--db",
            str(db_path),
            "--run-id",
            run_id,
        ],
        env=cli_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    # Wait until step_2 is actively running (step_1 already committed to SQLite)
    wait_until(lambda: step2_started.exists())
    store = SQLiteStore(db_path)
    wait_until(
        lambda: any(
            a["node_id"] == "step_2" and a["status"] == "running"
            for a in store.list_attempts(run_id)
        )
    )

    # 2. Send uncatchable SIGKILL (kill -9)
    os.kill(proc1.pid, signal.SIGKILL)
    rc1 = proc1.wait(timeout=5.0)
    assert rc1 == -signal.SIGKILL

    # Verify crashed state persisted cleanly in SQLite WAL
    crashed_run = store.get_run(run_id)
    assert crashed_run is not None
    assert crashed_run["status"] == "running"
    assert crashed_run["current_node_id"] == "step_2"
    assert len(step1_log.read_text(encoding="utf-8").splitlines()) == 1

    # 3. Unblock step_2 and resume in a brand-new CLI process
    block_flag.unlink()
    proc2 = subprocess.run(
        [
            sys.executable,
            "-m",
            "agentrt.cli",
            "resume",
            run_id,
            "--db",
            str(db_path),
        ],
        env=cli_env(),
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    assert proc2.returncode == 0, f"resume failed: {proc2.stdout}\n{proc2.stderr}"

    # 4. Assert durability guarantees
    final_run = store.get_run(run_id)
    assert final_run is not None
    assert final_run["status"] == "succeeded"

    # step_1 MUST NOT have been re-run
    assert len(step1_log.read_text(encoding="utf-8").splitlines()) == 1

    # step_2 must show interrupted attempt #1 + succeeded attempt #2
    step2_attempts = store.list_attempts(run_id, node_id="step_2", kind="execute")
    assert [(a["attempt_no"], a["status"]) for a in step2_attempts] == [
        (1, "interrupted"),
        (2, "succeeded"),
    ]

    # step_4 read pre-crash context from step_1 and post-crash output from step_2
    assert (workspace / "final.txt").read_text(encoding="utf-8") == "recovered:durable-42:step2_done"


def test_live_owner_lock_prevents_concurrent_resume(tmp_path: Path) -> None:
    """Ensure a second process cannot resume a run while another live PID owns it."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db_path = tmp_path / "runtime.db"
    run_id = "run_locked_01"

    started = workspace / "started.flag"
    hold = workspace / "hold.flag"
    hold.write_text("1", encoding="utf-8")

    script = (
        "import pathlib, time; "
        "pathlib.Path('started.flag').write_text('1'); "
        "\nwhile pathlib.Path('hold.flag').exists():\n"
        "    time.sleep(0.05)\n"
    )
    wf = {
        "name": "lock-test",
        "entry": "wait_step",
        "sandbox": {"workspace_root": str(workspace), "allowed_commands": ["python3"]},
        "nodes": {
            "wait_step": {
                "type": "tool",
                "tool": "exec",
                "args": {"cmd": ["python3", "-c", script]},
            }
        },
    }
    wf_path = tmp_path / "lock.yaml"
    wf_path.write_text(yaml.safe_dump(wf), encoding="utf-8")

    proc = subprocess.Popen(
        [sys.executable, "-m", "agentrt.cli", "run", str(wf_path), "--db", str(db_path), "--run-id", run_id],
        env=cli_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        wait_until(lambda: started.exists())
        engine = DurableEngine(SQLiteStore(db_path))
        with pytest.raises(RunLockedError):
            engine.resume(run_id)
    finally:
        hold.unlink(missing_ok=True)
        proc.wait(timeout=5.0)
