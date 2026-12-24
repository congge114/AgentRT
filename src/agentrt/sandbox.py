"""Process-level tool sandbox: path isolation, command allowlist, PGID timeout, snapshots."""

from __future__ import annotations

import codecs
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .schema import OutputValidationError, SandboxSpec, validate_output_schema

_SECRET = re.compile(
    r"sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|Bearer [A-Za-z0-9._-]{12,}|AKIA[0-9A-Z]{16}"
)
_SECRET_TAIL = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{0,11}|ghp_[A-Za-z0-9]{0,19}|Bearer [A-Za-z0-9._-]{0,11}"
    r"|AKIA[0-9A-Z]{0,15}|s|sk|g|gh|ghp|B|Be|Bea|Bear|Beare|Bearer|A|AK|AKI)\Z"
)
_JSON_LIMIT = 16 * 1024 * 1024


def _check_json_depth(value: Any, depth: int = 0) -> None:
    if not isinstance(value, (dict, list)):
        return
    if depth >= 512:
        raise ValueError("JSON nesting exceeds 512 levels")
    for child in value.values() if isinstance(value, dict) else value:
        _check_json_depth(child, depth + 1)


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


class RunCancelledError(RuntimeError):
    pass


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise RunCancelledError("Run cancelled by operator")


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
    try:
        resolved = (root / candidate).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise SandboxViolationError("Invalid workspace path") from exc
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
        on_snapshot: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> ToolResult:
        _check_cancelled(cancel_event)
        hooks = dict(on_snapshot=on_snapshot, cancel_event=cancel_event, on_output=on_output)
        if tool == "fs_read":
            result = self._fs_read(args)
        elif tool == "fs_write":
            result = self._fs_write(args, capture_rollback=capture_rollback, **hooks)
        elif tool == "fs_delete":
            result = self._fs_delete(args, capture_rollback=capture_rollback, **hooks)
        elif tool == "exec":
            result = self._exec(args, timeout_sec=timeout_sec, **hooks)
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

    def _fs_write(
        self, args: dict[str, Any], *, capture_rollback: bool,
        on_snapshot: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> ToolResult:
        _check_cancelled(cancel_event)
        rel_path = str(args["path"])
        content = str(args.get("content", ""))
        append = bool(args.get("append", False))
        target = resolve_safe_path(self.workspace_root, rel_path)
        rollback_meta = (
            _snapshot_file(target, self.snapshot_dir, rel_path) if capture_rollback else None
        )
        if rollback_meta is not None and on_snapshot is not None:
            on_snapshot(rollback_meta)
        _check_cancelled(cancel_event)
        if append and target.exists():
            existing = target.read_text(encoding="utf-8")
            _atomic_write_text(target, existing + content)
        else:
            _atomic_write_text(target, content)
        return ToolResult(
            output={"path": rel_path, "bytes": len(content.encode("utf-8"))},
            rollback_meta=rollback_meta,
        )

    def _fs_delete(
        self, args: dict[str, Any], *, capture_rollback: bool,
        on_snapshot: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> ToolResult:
        _check_cancelled(cancel_event)
        rel_path = str(args["path"])
        target = resolve_safe_path(self.workspace_root, rel_path)
        rollback_meta = (
            _snapshot_file(target, self.snapshot_dir, rel_path) if capture_rollback else None
        )
        if rollback_meta is not None and on_snapshot is not None:
            on_snapshot(rollback_meta)
        _check_cancelled(cancel_event)
        existed = target.exists()
        if existed:
            target.unlink()
        return ToolResult(output={"path": rel_path, "deleted": existed}, rollback_meta=rollback_meta)

    def _exec(
        self, args: dict[str, Any], *, timeout_sec: float | None,
        on_snapshot: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> ToolResult:
        _check_cancelled(cancel_event)
        cmd = args.get("cmd")
        if not isinstance(cmd, list) or not cmd or not all(isinstance(c, str) for c in cmd):
            raise SandboxViolationError("'exec' requires 'cmd' as a non-empty list of strings")

        program = cmd[0]
        if not program or "/" in program or "\\" in program or any("\0" in arg for arg in cmd):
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
                    if k == "PATH" and str(v) != safe_env.get("PATH"):
                        # A child PATH override must not select the allowlisted executable.
                        executable = shutil.which(program, path=safe_env.get("PATH", os.defpath))
                        if executable is None:
                            raise FileNotFoundError(f"Command not found: {program}")
                        cmd = [os.path.abspath(executable), *cmd[1:]]
                    safe_env[str(k)] = str(v)

        return self._run_subprocess(
            cmd, safe_cwd, safe_env, timeout_sec, bool(args.get("parse_json")),
            on_snapshot=on_snapshot, cancel_event=cancel_event, on_output=on_output,
        )

    def execute_harness(
        self, cmd: list[str], *, cwd: str = ".", timeout_sec: float | None = None,
        output_schema: dict[str, Any] | None = None, parse_json: bool = False,
        on_snapshot: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> ToolResult:
        _check_cancelled(cancel_event)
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
        result = self._run_subprocess(
            [str(binary), *cmd[1:]], safe_cwd, safe_env, timeout_sec, parse_json,
            on_snapshot=on_snapshot, cancel_event=cancel_event, on_output=on_output,
        )
        if output_schema is not None:
            validate_output_schema(result.output, output_schema)
        return result

    def _run_subprocess(
        self, cmd: list[str], safe_cwd: Path, safe_env: dict[str, str],
        timeout_sec: float | None, parse_json: bool = False, *,
        on_snapshot: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
        on_output: Callable[[str], None] | None = None,
    ) -> ToolResult:
        _check_cancelled(cancel_event)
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

        limit = self.spec.max_output_bytes
        buffers = [bytearray(), bytearray()]
        truncated = [False, False]
        errors: list[Exception] = []
        log_lock = threading.Lock()
        log_path = None
        log = None
        prefixes = ["", ""]
        # Preserve large JSON documents for validation without retaining raw output in RAM.
        json_file = tempfile.SpooledTemporaryFile(max_size=limit) if parse_json else None

        def emit(index: int, clean: str) -> None:
            nonlocal log_path, log
            if not clean:
                return
            encoded = clean.encode()
            room = limit - len(buffers[index])
            buffers[index].extend(encoded[:room])
            if len(encoded) > room:
                truncated[index] = True
            with log_lock:
                if log is None and truncated[index]:
                    log_path = self.snapshot_dir / "logs" / f"{uuid.uuid4().hex}.log"
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    log = log_path.open("w", encoding="utf-8")
                    log.writelines(prefixes)
                    prefixes.clear()
                if log is None:
                    prefixes[index] += clean
                else:
                    log.write(clean)
                    log.flush()
            if on_output is not None:
                on_output(clean)

        def read_pipe(index: int, pipe: Any) -> None:
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            pending = ""
            continuation = None

            def mask(match: re.Match[str]) -> str:
                nonlocal continuation
                if match.end() == len(match.string):
                    if match[0].startswith("sk-"):
                        continuation = r"^[A-Za-z0-9_-]+"
                    elif match[0].startswith("ghp_"):
                        continuation = r"^[A-Za-z0-9]+"
                    elif match[0].startswith("Bearer "):
                        continuation = r"^[A-Za-z0-9._-]+"
                return "[REDACTED]"

            try:
                with pipe:
                    while data := pipe.read1(8192):
                        if index == 0 and json_file is not None:
                            if json_file.tell() + len(data) > max(limit, _JSON_LIMIT):
                                raise OutputValidationError("Command JSON exceeds the size limit")
                            json_file.write(data)
                        chunk = pending + decoder.decode(data)
                        pending = ""
                        # Hold possible credential prefixes across pipe reads. Once a
                        # long token is masked, discard its continuation in bounded space.
                        if continuation:
                            chunk = re.sub(continuation, "", chunk)
                            if not chunk:
                                continue
                            continuation = None
                        chunk = _SECRET.sub(mask, chunk)
                        tail = _SECRET_TAIL.search(chunk)
                        if tail:
                            pending = tail.group()
                            chunk = chunk[:tail.start()]
                        emit(index, chunk)
                    emit(index, pending + decoder.decode(b"", final=True))
            except Exception as exc:
                errors.append(exc)

        try:
            proc = subprocess.Popen(
                cmd, cwd=str(safe_cwd), env=safe_env, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=True,
            )
        except BaseException:
            if json_file is not None:
                json_file.close()
            raise
        readers = []
        deadline = time.monotonic() + effective_timeout
        try:
            pipes = (proc.stdout, proc.stderr)
            if not all(isinstance(pipe, io.BufferedIOBase) for pipe in pipes):
                # Process adapters without buffered pipes expose only communicate().
                try:
                    output = proc.communicate(timeout=effective_timeout)
                except subprocess.TimeoutExpired as exc:
                    raise SandboxTimeoutError(f"Command {redact_secrets(cmd)} timed out after {effective_timeout}s") from exc
                pipes = tuple(io.BytesIO(part.encode() if isinstance(part, str) else part) for part in output)
            readers = [threading.Thread(target=read_pipe, args=(i, pipe), daemon=True)
                       for i, pipe in enumerate(pipes)]
            for reader in readers:
                reader.start()
            while proc.poll() is None or any(reader.is_alive() for reader in readers):
                _check_cancelled(cancel_event)
                if errors:
                    raise errors[0]
                if time.monotonic() >= deadline:
                    raise SandboxTimeoutError(f"Command {redact_secrets(cmd)} timed out after {effective_timeout}s")
                if cancel_event is None:
                    time.sleep(0.05)
                else:
                    cancel_event.wait(0.05)
            _check_cancelled(cancel_event)
            if errors:
                raise errors[0]

            def captured(index: int) -> str:
                marker = b"\n...[truncated]"
                data = buffers[index]
                if truncated[index]:
                    data = data[:max(0, limit - len(marker))] + marker[:limit]
                return data.decode(errors="ignore")

            stdout, stderr = captured(0), captured(1)
            if proc.returncode != 0:
                log_hint = f" (full log: {log_path})" if log_path else ""
                raise RuntimeError(
                    f"Command {redact_secrets(cmd)} exited with code {proc.returncode}: {stderr.strip() or stdout.strip()}{log_hint}"
                )
            if json_file is not None:
                json_file.seek(0)
                try:
                    document = json.load(json_file)
                    _check_json_depth(document)
                    return ToolResult(output=document)
                except (ValueError, RecursionError) as exc:
                    raise OutputValidationError(f"Command stdout is not valid JSON: {exc}") from exc
        except BaseException:
            if proc.poll() is None or any(reader.is_alive() for reader in readers):
                self._kill_process_group(proc)
            raise
        finally:
            for reader in readers:
                if reader.ident is not None:
                    reader.join(timeout=1)
            if log is not None:
                log.close()
            if json_file is not None:
                json_file.close()

        output: dict[str, Any] = {
            "returncode": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
        }
        if log_path:
            output.update(truncated=True, full_log_path=str(log_path))
        return ToolResult(output=output)

    @staticmethod
    def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
            # Descendants may ignore SIGTERM even if the leader already exited.
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=2.0)
