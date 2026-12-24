"""Tests for Human-in-the-loop suspend/approve/reject and crash-safe Saga rollback."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import yaml

from agentrt.engine import DurableEngine
from agentrt.schema import WorkflowSpec
from agentrt.store import SQLiteStore
from helpers import cli_env, wait_until


def test_hitl_suspend_exit_then_approve_and_resume(tmp_path: Path) -> None:
    """High-risk node suspends and exits (code 2); CLI approve --resume completes run."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    db_path = tmp_path / "hitl.db"
    run_id = "run_hitl_01"

    wf = {
        "name": "hitl-demo",
        "entry": "prep",
        "sandbox": {"workspace_root": str(workspace)},
        "nodes": {
            "prep": {
                "type": "tool",
                "tool": "fs_write",
                "args": {"path": "draft.txt", "content": "ready-to-deploy"},
                "edges": [{"to": "dangerous_deploy"}],
            },
            "dangerous_deploy": {
                "type": "tool",
                "tool": "fs_write",
                "requires_approval": True,
                "approval_summary": "Write production marker after {{ steps.prep.path }}",
                "args": {"path": "prod.flag", "content": "DEPLOYED"},
            },
        },
    }
    wf_path = tmp_path / "hitl.yaml"
    wf_path.write_text(yaml.safe_dump(wf), encoding="utf-8")

    # 1. Run hits high-risk node -> suspends cleanly with exit code 2
    p1 = subprocess.run(
        [sys.executable, "-m", "agentrt.cli", "run", str(wf_path), "--db", str(db_path), "--run-id", run_id],
        env=cli_env(),
        capture_output=True,
        text=True,
        timeout=10.0,
    )
    assert p1.returncode == 2
    assert "waiting_approval" in p1.stdout
    assert (workspace / "draft.txt").exists()
    assert not (workspace / "prod.flag").exists()

    # 2. Approve & resume from a fresh CLI invocation
    p2 = subprocess.run(
        [
            sys.executable,
            "-m",
            "agentrt.cli",
            "approve",
            run_id,
            "--db",
            str(db_path),
            "--comment",
            "LGTM",
            "--resume",
        ],
        env=cli_env(),
        capture_output=True,
        text=True,
        timeout=10.0,
    )
    assert p2.returncode == 0, p2.stderr
    assert (workspace / "prod.flag").read_text(encoding="utf-8") == "DEPLOYED"

    store = SQLiteStore(db_path)
    run_row = store.get_run(run_id)
    assert run_row is not None and run_row["status"] == "succeeded"
    approvals = store.list_approvals(run_id)
    assert len(approvals) == 1 and approvals[0]["status"] == "approved"


def test_failure_triggers_reverse_saga_rollback(tmp_path: Path) -> None:
    """Critical failure automatically restores files and runs explicit compensations in reverse order."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    existing = workspace / "existing.txt"
    existing.write_text("v1-original", encoding="utf-8")

    wf = WorkflowSpec.model_validate(
        {
            "name": "saga-rollback-demo",
            "entry": "step_1_modify",
            "rollback_on_failure": True,
            "sandbox": {"workspace_root": str(workspace), "allowed_commands": ["python3"]},
            "nodes": {
                "step_1_modify": {
                    "type": "tool",
                    "tool": "fs_write",
                    "args": {"path": "existing.txt", "content": "v2-dirty"},
                    "edges": [{"to": "step_2_create"}],
                },
                "step_2_create": {
                    "type": "tool",
                    "tool": "fs_write",
                    "args": {"path": "created.txt", "content": "temporary"},
                    "edges": [{"to": "step_3_custom_comp"}],
                },
                "step_3_custom_comp": {
                    "type": "tool",
                    "tool": "exec",
                    "args": {"cmd": ["python3", "-c", "print('did external op')"]},
                    "compensate": {
                        "tool": "fs_write",
                        "args": {"path": "comp.log", "content": "compensated_step_3"},
                    },
                    "edges": [{"to": "step_4_fail"}],
                },
                "step_4_fail": {
                    "type": "tool",
                    "tool": "exec",
                    "args": {"cmd": ["python3", "-c", "import sys; sys.exit(1)"]},
                },
            },
        }
    )

    store = SQLiteStore(tmp_path / "saga.db")
    res = DurableEngine(store).start(wf, run_id="run_saga_01")

    assert res.status == "rolled_back"
    assert existing.read_text(encoding="utf-8") == "v1-original"
    assert not (workspace / "created.txt").exists()
    assert (workspace / "comp.log").read_text(encoding="utf-8") == "compensated_step_3"

    comp_attempts = store.list_attempts("run_saga_01", kind="compensate")
    assert [a["node_id"] for a in comp_attempts] == [
        "step_3_custom_comp",
        "step_2_create",
        "step_1_modify",
    ]
    assert all(a["status"] == "succeeded" for a in comp_attempts)


def test_sigkill_mid_rollback_resumes_remaining_compensations(tmp_path: Path) -> None:
    """Even if SIGKILL hits during Saga rollback, resume finishes remaining compensations."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    db_path = tmp_path / "mid_rollback.db"
    run_id = "run_mid_rb_01"

    file_a = workspace / "a.txt"
    file_a.write_text("orig-a", encoding="utf-8")
    comp2_started = workspace / "comp2.started"
    block_comp = workspace / "block_comp.flag"
    block_comp.write_text("hold", encoding="utf-8")

    comp_script = (
        "import pathlib, time; "
        "pathlib.Path('comp2.started').write_text('1'); "
        "\nwhile pathlib.Path('block_comp.flag').exists():\n"
        "    time.sleep(0.05)\n"
        "pathlib.Path('comp2.done').write_text('ok')"
    )

    wf = {
        "name": "sigkill-mid-rollback",
        "entry": "step_1",
        "rollback_on_failure": True,
        "sandbox": {
            "workspace_root": str(workspace),
            "allowed_commands": ["python3"],
            "default_timeout_sec": 30.0,
        },
        "nodes": {
            "step_1": {
                "type": "tool",
                "tool": "fs_write",
                "args": {"path": "a.txt", "content": "dirty-a"},
                "edges": [{"to": "step_2"}],
            },
            "step_2": {
                "type": "tool",
                "tool": "exec",
                "args": {"cmd": ["python3", "-c", "print('step2')"]},
                "compensate": {
                    "tool": "exec",
                    "args": {"cmd": ["python3", "-c", comp_script]},
                },
                "edges": [{"to": "step_3_boom"}],
            },
            "step_3_boom": {
                "type": "tool",
                "tool": "exec",
                "args": {"cmd": ["python3", "-c", "import sys; sys.exit(1)"]},
            },
        },
    }
    wf_path = tmp_path / "mid_rb.yaml"
    wf_path.write_text(yaml.safe_dump(wf), encoding="utf-8")

    proc1 = subprocess.Popen(
        [sys.executable, "-m", "agentrt.cli", "run", str(wf_path), "--db", str(db_path), "--run-id", run_id],
        env=cli_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    wait_until(lambda: comp2_started.exists())
    store = SQLiteStore(db_path)
    wait_until(
        lambda: any(
            a["node_id"] == "step_2" and a["kind"] == "compensate" and a["status"] == "running"
            for a in store.list_attempts(run_id)
        )
    )

    # Kill mid-rollback!
    os.kill(proc1.pid, signal.SIGKILL)
    assert proc1.wait(timeout=5.0) == -signal.SIGKILL

    mid_run = store.get_run(run_id)
    assert mid_run is not None and mid_run["status"] == "rolling_back"
    assert file_a.read_text(encoding="utf-8") == "dirty-a"

    # Unblock compensation and resume in a new process
    block_comp.unlink()
    proc2 = subprocess.run(
        [sys.executable, "-m", "agentrt.cli", "resume", run_id, "--db", str(db_path)],
        env=cli_env(),
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    # Exit code 1 because run ended as rolled_back (not succeeded)
    assert proc2.returncode == 1

    final_run = store.get_run(run_id)
    assert final_run is not None and final_run["status"] == "rolled_back"
    assert (workspace / "comp2.done").read_text(encoding="utf-8") == "ok"
    assert file_a.read_text(encoding="utf-8") == "orig-a"

    comp2_atts = store.list_attempts(run_id, node_id="step_2", kind="compensate")
    assert [(a["attempt_no"], a["status"]) for a in comp2_atts] == [
        (1, "interrupted"),
        (2, "succeeded"),
    ]


def test_hitl_reject_triggers_automatic_rollback(tmp_path: Path) -> None:
    """Rejecting a high-risk node rolls back prior file mutations cleanly."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    db_path = tmp_path / "reject.db"
    run_id = "run_reject_01"

    wf = {
        "name": "hitl-reject-rollback",
        "entry": "prep",
        "rollback_on_failure": True,
        "sandbox": {"workspace_root": str(workspace)},
        "nodes": {
            "prep": {
                "type": "tool",
                "tool": "fs_write",
                "args": {"path": "staged.txt", "content": "temp-change"},
                "edges": [{"to": "dangerous_step"}],
            },
            "dangerous_step": {
                "type": "tool",
                "tool": "fs_write",
                "requires_approval": True,
                "args": {"path": "prod.flag", "content": "YES"},
            },
        },
    }
    wf_path = tmp_path / "reject.yaml"
    wf_path.write_text(yaml.safe_dump(wf), encoding="utf-8")

    p1 = subprocess.run(
        [sys.executable, "-m", "agentrt.cli", "run", str(wf_path), "--db", str(db_path), "--run-id", run_id],
        env=cli_env(),
        capture_output=True,
        text=True,
        timeout=10.0,
    )
    assert p1.returncode == 2
    assert (workspace / "staged.txt").exists()

    p2 = subprocess.run(
        [
            sys.executable,
            "-m",
            "agentrt.cli",
            "reject",
            run_id,
            "--db",
            str(db_path),
            "--comment",
            "Too risky",
            "--resume",
        ],
        env=cli_env(),
        capture_output=True,
        text=True,
        timeout=10.0,
    )
    assert p2.returncode == 1
    assert not (workspace / "staged.txt").exists()
    assert not (workspace / "prod.flag").exists()
    run_row = SQLiteStore(db_path).get_run(run_id)
    assert run_row is not None and run_row["status"] == "rolled_back"
