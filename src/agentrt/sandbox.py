"""Process-level tool sandbox: path isolation, command allowlist, PGID timeout, snapshots."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .schema import OutputValidationError, SandboxSpec, validate_output_schema

_SECRET = re.compile(
    r"sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|Bearer [A-Za-z0-9._-]{12,}|AKIA[0-9A-Z]{16}"
)


def redact_secrets(value: Any) -> Any:
    if isinstance(value, str):
        return _SECRET.sub("[REDACTED]", value)
    if isinstance(value, dict):
        return {redact_secrets(k): redact_secrets(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_secrets(item) for item in value]
    return value


def harness_search_path(home_dir: Path, path_env: str | None = None) -> str:
    path = os.environ.get("PATH", "") if path_env is None else path_env
    dirs = [path, str(home_dir / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin"]
    return os.pathsep.join(filter(None, dirs))


class SandboxViolationError(PermissionError):
    """Raised when a tool call violates path isolation or command allowlist."""


class SandboxTimeoutError(TimeoutError):
    """Raised when a sandboxed command exceeds its timeout and is killed."""


@dataclass
class ToolResult:
    output: Any
    rollback_meta: dict[str, Any] | None = None


def resolve_safe_path(workspace_root: Path, target: str) -> Path:
    """Resolve target within workspace_root, rejecting traversal and symlink escapes."""
    root = workspace_root.resolve()
    candidate = Path(target)
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved = (root / candidate).resolve()
    if not resolved.is_relative_to(root):
        raise SandboxViolationError(
            f"Path '{target}' escapes workspace_root '{root}'"
        )
    return resolved


def _snapshot_file(target_path: Path, snapshot_dir: Path, rel_path: str) -> dict[str, Any]:
    if not target_path.exists():
        return {"type": "fs_restore", "path": rel_path, "existed": False, "backup_path": None}
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    backup_path = snapshot_dir / f"{uuid.uuid4().hex}.bak"
    shutil.copy2(target_path, backup_path)
    return {
        "type": "fs_restore",
        "path": rel_path,
        "existed": True,
        "backup_path": str(backup_path),
    }


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".agentrt_tmp_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def restore_fs_snapshot(workspace_root: Path, rollback_meta: dict[str, Any]) -> dict[str, Any]:
    """Restore a file to its pre-operation state from rollback_meta."""
    rel_path = rollback_meta["path"]
    target = resolve_safe_path(workspace_root, rel_path)
    if rollback_meta.get("existed"):
        backup = Path(rollback_meta["backup_path"])
        if not backup.exists():
            raise FileNotFoundError(f"Rollback snapshot missing: {backup}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(backup, target)
        return {"restored": rel_path, "action": "restored_from_backup"}
    if target.exists():
        target.unlink()
    return {"restored": rel_path, "action": "removed_created_file"}


class ToolSandbox:
    """Constrained local tool executor with workspace isolation and snapshots."""

    def __init__(self, spec: SandboxSpec, snapshot_dir: str | Path) -> None:
        self.spec = spec
        self.workspace_root = Path(spec.workspace_root).resolve()
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.snapshot_dir = Path(snapshot_dir).resolve()

    def execute(
        self,
        tool: str,
        args: dict[str, Any],
        *,
        timeout_sec: float | None = None,
        output_schema: dict[str, Any] | None = None,
        capture_rollback: bool = True,
    ) -> ToolResult:
        if tool == "fs_read":
            result = self._fs_read(args)
        elif tool == "fs_write":
            result = self._fs_write(args, capture_rollback=capture_rollback)
        elif tool == "fs_delete":
            result = self._fs_delete(args, capture_rollback=capture_rollback)
        elif tool == "exec":
            result = self._exec(args, timeout_sec=timeout_sec)
        else:
            raise SandboxViolationError(f"Unknown sandbox tool '{tool}'")

        if output_schema is not None:
            validate_output_schema(result.output, output_schema)
        return result

    def _fs_read(self, args: dict[str, Any]) -> ToolResult:
        rel_path = str(args["path"])
        target = resolve_safe_path(self.workspace_root, rel_path)
        content = target.read_text(encoding="utf-8")
        return ToolResult(output={"path": rel_path, "content": content})

    def _fs_write(self, args: dict[str, Any], *, capture_rollback: bool) -> ToolResult:
        rel_path = str(args["path"])
        content = str(args.get("content", ""))
        append = bool(args.get("append", False))
        target = resolve_safe_path(self.workspace_root, rel_path)
        rollback_meta = (
            _snapshot_file(target, self.snapshot_dir, rel_path) if capture_rollback else None
        )
        if append and target.exists():
            existing = target.read_text(encoding="utf-8")
            _atomic_write_text(target, existing + content)
        else:
            _atomic_write_text(target, content)
        return ToolResult(
            output={"path": rel_path, "bytes": len(content.encode("utf-8"))},
            rollback_meta=rollback_meta,
        )

    def _fs_delete(self, args: dict[str, Any], *, capture_rollback: bool) -> ToolResult:
        rel_path = str(args["path"])
        target = resolve_safe_path(self.workspace_root, rel_path)
        rollback_meta = (
            _snapshot_file(target, self.snapshot_dir, rel_path) if capture_rollback else None
        )
        existed = target.exists()
        if existed:
            target.unlink()
        return ToolResult(output={"path": rel_path, "deleted": existed}, rollback_meta=rollback_meta)

    def _exec(self, args: dict[str, Any], *, timeout_sec: float | None) -> ToolResult:
        cmd = args.get("cmd")
        if not isinstance(cmd, list) or not cmd or not all(isinstance(c, str) for c in cmd):
            raise SandboxViolationError("'exec' requires 'cmd' as a non-empty list of strings")

        program = cmd[0]
        if "/" in program or "\\" in program:
            raise SandboxViolationError(
                f"Command '{program}' must be a bare executable name in allowed_commands"
            )
        if program not in self.spec.allowed_commands:
            raise SandboxViolationError(
                f"Command '{program}' is not in allowed_commands: {self.spec.allowed_commands}"
            )

        cwd_arg = args.get("cwd", ".")
        safe_cwd = resolve_safe_path(self.workspace_root, str(cwd_arg))

        safe_env = {k: os.environ[k] for k in self.spec.allowed_env if k in os.environ}
        if isinstance(args.get("env"), dict):
            for k, v in args["env"].items():
                if k in self.spec.allowed_env:
                    safe_env[str(k)] = str(v)

        return self._run_subprocess(cmd, safe_cwd, safe_env, timeout_sec, bool(args.get("parse_json")))

    def execute_harness(
        self, cmd: list[str], *, cwd: str = ".", timeout_sec: float | None = None,
        output_schema: dict[str, Any] | None = None, parse_json: bool = False,
    ) -> ToolResult:
        if not isinstance(cmd, list) or not cmd or not all(isinstance(c, str) for c in cmd):
            raise SandboxViolationError("Harness requires a non-empty list of strings")
        binary = Path(cmd[0]).absolute()
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise SandboxViolationError(f"Harness executable unavailable: {binary}")
        safe_cwd = resolve_safe_path(self.workspace_root, cwd)
        safe_env = {
            key: os.environ[key] for key in self.spec.allowed_env
            if not re.search(r"token|secret|key|password|credential|auth|bearer", key, re.I)
            and key in os.environ
        }
        safe_env["PATH"] = harness_search_path(Path.home())
        result = self._run_subprocess([str(binary), *cmd[1:]], safe_cwd, safe_env, timeout_sec, parse_json)
        if output_schema is not None:
            validate_output_schema(result.output, output_schema)
        return result

    def _run_subprocess(
        self, cmd: list[str], safe_cwd: Path, safe_env: dict[str, str],
        timeout_sec: float | None, parse_json: bool = False,
    ) -> ToolResult:
        effective_timeout = timeout_sec if timeout_sec is not None else self.spec.default_timeout_sec
        if (self.spec.os_isolation == "macos_seatbelt" and sys.platform == "darwin"
                and shutil.which("sandbox-exec")):
            root = json.dumps(str(self.workspace_root), ensure_ascii=False)
            profile = (
                "(version 1)\n(allow default)\n(deny file-write*)\n"
                f'(allow file-write* (subpath {root}) (subpath "/private/tmp") (subpath "/tmp"))'
            )
            if not self.spec.allow_network:
                profile += "\n(deny network*)"
            cmd = ["sandbox-exec", "-p", profile, *cmd]

        proc = subprocess.Popen(
            cmd,
            cwd=str(safe_cwd),
            env=safe_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=effective_timeout)
        except subprocess.TimeoutExpired as exc:
            self._kill_process_group(proc)
            raise SandboxTimeoutError(
                f"Command {cmd} timed out after {effective_timeout}s"
            ) from exc

        limit = self.spec.max_output_bytes
        log_path = None
        if not parse_json and (len(stdout.encode()) > limit or len(stderr.encode()) > limit):
            log_path = self.snapshot_dir / "logs" / f"{uuid.uuid4().hex}.log"
            _atomic_write_text(log_path, redact_secrets(stdout + stderr))

            def truncate(stream: str) -> str:
                marker = "\n...[truncated]"
                data = stream.encode()
                if len(data) <= limit:
                    return stream
                return data[:limit - len(marker)].decode(errors="ignore") + marker

            stdout, stderr = truncate(stdout), truncate(stderr)

        if proc.returncode != 0:
            log_hint = f" (full log: {log_path})" if log_path else ""
            raise RuntimeError(
                f"Command {cmd} exited with code {proc.returncode}: {stderr.strip() or stdout.strip()}{log_hint}"
            )

        parsed_json: Any = None
        if parse_json:
            try:
                parsed_json = json.loads(stdout)
            except json.JSONDecodeError as exc:
                raise OutputValidationError(
                    f"Command stdout is not valid JSON: {exc}"
                ) from exc

        output: dict[str, Any] = {
            "returncode": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
        }
        if log_path:
            output.update(truncated=True, full_log_path=str(log_path))
        if parse_json:
            output["json"] = parsed_json
            # Allow JSON schema validation directly on parsed JSON when parse_json is True
            return ToolResult(output=parsed_json)
        return ToolResult(output=output)

    @staticmethod
    def _kill_process_group(proc: subprocess.Popen[str]) -> None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=0.5)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            proc.communicate(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
