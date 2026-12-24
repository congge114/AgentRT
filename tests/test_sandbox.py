"""Tests for process-level tool sandbox isolation, allowlists, PGID timeout, and snapshots."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from agentrt.sandbox import (
    SandboxTimeoutError,
    SandboxViolationError,
    ToolSandbox,
    restore_fs_snapshot,
)
from agentrt.schema import OutputValidationError, SandboxSpec


def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def test_path_isolation_blocks_traversal_and_symlink_escape(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")
    (workspace / "escape_link").symlink_to(outside)

    sandbox = ToolSandbox(SandboxSpec(workspace_root=str(workspace)), tmp_path / "snaps")

    with pytest.raises(SandboxViolationError):
        sandbox.execute("fs_read", {"path": "../secret.txt"})
    with pytest.raises(SandboxViolationError):
        sandbox.execute("fs_read", {"path": str(outside)})
    with pytest.raises(SandboxViolationError):
        sandbox.execute("fs_read", {"path": "escape_link"})


def test_command_allowlist_and_env_filtering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setenv("SUPER_SECRET_TOKEN", "do-not-leak")

    sandbox = ToolSandbox(
        SandboxSpec(
            workspace_root=str(workspace),
            allowed_commands=["python3"],
            allowed_env=["PATH"],
        ),
        tmp_path / "snaps",
    )

    # Disallowed command or explicit path rejected
    with pytest.raises(SandboxViolationError):
        sandbox.execute("exec", {"cmd": ["sh", "-c", "echo hi"]})
    with pytest.raises(SandboxViolationError):
        sandbox.execute("exec", {"cmd": ["/usr/bin/env"]})

    # Allowed command runs without secret env var
    res = sandbox.execute(
        "exec",
        {
            "cmd": ["python3", "-c", "import json, os; print(json.dumps({'leaked': 'SUPER_SECRET_TOKEN' in os.environ}))"],
            "parse_json": True,
        },
        output_schema={
            "type": "object",
            "required": ["leaked"],
            "properties": {"leaked": {"type": "boolean"}},
        },
    )
    assert res.output == {"leaked": False}

    # Schema mismatch raises OutputValidationError
    with pytest.raises(OutputValidationError):
        sandbox.execute(
            "exec",
            {"cmd": ["python3", "-c", "print('{\"wrong\": 1}')"], "parse_json": True},
            output_schema={"type": "object", "required": ["expected_key"]},
        )


def test_exec_timeout_kills_entire_process_group_including_grandchild(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    child_pid_file = workspace / "grandchild.pid"

    # Spawn a grandchild sleep process, write its PID, then sleep forever
    script = (
        "import pathlib, subprocess, sys, time; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "pathlib.Path('grandchild.pid').write_text(str(p.pid)); "
        "time.sleep(30)"
    )

    sandbox = ToolSandbox(
        SandboxSpec(workspace_root=str(workspace), allowed_commands=["python3"], default_timeout_sec=0.6),
        tmp_path / "snaps",
    )

    with pytest.raises(SandboxTimeoutError):
        sandbox.execute("exec", {"cmd": ["python3", "-c", script]}, timeout_sec=0.6)

    assert child_pid_file.exists(), "Grandchild PID file should have been written before timeout"
    grandchild_pid = int(child_pid_file.read_text(encoding="utf-8").strip())

    # Give OS a brief moment to reap the killed process group
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and _is_pid_alive(grandchild_pid):
        time.sleep(0.05)
    assert not _is_pid_alive(grandchild_pid), f"Grandchild PID {grandchild_pid} survived PGID kill!"


def test_fs_write_and_delete_snapshot_restore(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    sandbox = ToolSandbox(SandboxSpec(workspace_root=str(workspace)), tmp_path / "snaps")

    target = workspace / "config.txt"
    target.write_text("original-v1", encoding="utf-8")

    # Overwrite existing file -> rollback restores original content
    res_mod = sandbox.execute("fs_write", {"path": "config.txt", "content": "mutated-v2"})
    assert target.read_text(encoding="utf-8") == "mutated-v2"
    assert res_mod.rollback_meta is not None
    restore_fs_snapshot(workspace, res_mod.rollback_meta)
    assert target.read_text(encoding="utf-8") == "original-v1"

    # Create new file -> rollback removes it
    res_new = sandbox.execute("fs_write", {"path": "new.txt", "content": "hello"})
    assert (workspace / "new.txt").exists()
    assert res_new.rollback_meta is not None
    restore_fs_snapshot(workspace, res_new.rollback_meta)
    assert not (workspace / "new.txt").exists()
