"""Detached worker checkouts and reviewable Git changes."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class WorktreeInfo:
    worker_id: str
    repo_root: Path
    worktree_path: Path
    base_commit: str


def _git(root: Path, *args: str, data: bytes | None = None, timeout: int = 30) -> bytes:
    result = subprocess.run(
        ["git", "--literal-pathspecs", *args], cwd=root, input=data,
        capture_output=True, timeout=timeout,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace").strip() or f"git {args[0]} failed")
    return result.stdout


def find_git_root(path: Path) -> Path | None:
    try:
        root = _git(path, "rev-parse", "--show-toplevel", timeout=5)
        _git(path, "rev-parse", "--verify", "HEAD", timeout=5)
        return Path(os.fsdecode(root.rstrip(b"\n"))).resolve()
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return None


def worker_path(base_dir: Path, worker_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", worker_id)
    if safe != worker_id or safe in ("", ".", "..", ".git") or len(safe) > 180:
        safe = f"worker_{safe[:120]}_{hashlib.sha256(worker_id.encode()).hexdigest()[:12]}"
    path = base_dir.resolve() / safe
    if path.is_symlink() or path.resolve().parent != base_dir.resolve():
        raise ValueError("Unsafe worktree path")
    return path


def _registered(repo: Path, path: Path) -> bool:
    if path.is_symlink() or path.resolve() == repo.resolve():
        return False
    entries = _git(repo, "worktree", "list", "--porcelain", "-z").split(b"\0\0")
    expected = b"worktree " + os.fsencode(path.resolve())
    return any(entry.split(b"\0", 1)[0] == expected for entry in entries[1:])


def ensure_worker_worktree(repo_root: Path, base_dir: Path, worker_id: str) -> WorktreeInfo:
    repo = repo_root.resolve()
    path = worker_path(base_dir, worker_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if not _registered(repo, path) or find_git_root(path) != path:
            raise RuntimeError(f"Unrecognized worktree: {path}")
    else:
        _git(repo, "worktree", "add", "--detach", str(path), "HEAD")
    base = _git(path, "rev-parse", "--verify", "HEAD").decode().strip()
    return WorktreeInfo(worker_id, repo, path, base)


def resolve_safe_path(root: Path, name: str) -> Path:
    relative = Path(name)
    if relative.is_absolute() or not relative.parts:
        raise ValueError(f"Unsafe path: {name}")
    target = root.resolve()
    for part in relative.parts:
        target /= part
        if part.lower() in ("..", ".git") or target.is_symlink():
            raise ValueError(f"Unsafe path: {name}")
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Unsafe path: {name}")
    return target


def _changes(root: Path, base: str) -> tuple[list[tuple[str, list[str]]], list[str]]:
    if base != "HEAD" and not re.fullmatch("[0-9a-fA-F]{4,64}", base):
        raise ValueError("Invalid base commit")
    status = _git(root, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames")
    untracked = [os.fsdecode(s[3:]) for s in status.split(b"\0") if s.startswith(b"?? ")]
    # Compare against the original commit so worker commits are visible too.
    raw = _git(root, "diff", "--no-ext-diff", "--name-status", "-z", "-M", base, "--")
    parts = iter(raw.split(b"\0")[:-1])
    tracked = []
    for code in parts:
        names = [os.fsdecode(next(parts))]
        if code.startswith(b"R"):
            names.append(os.fsdecode(next(parts)))
        tracked.append((chr(code[0]) if code[:1] in (b"A", b"D", b"R") else "M", names))
    return tracked, untracked


def inspect_worktree_diff(
    worktree_path: Path, base_commit: str | None = None, *,
    worker_id: str = "workspace", max_bytes: int = 200_000,
) -> dict[str, Any]:
    base = base_commit or "HEAD"
    tracked, untracked = _changes(worktree_path, base)
    remaining = max(0, max_bytes)
    files = []
    truncated = False

    def add(name: str, status: str, patch: bytes) -> None:
        nonlocal remaining, truncated
        if len(patch) > remaining:
            truncated = True
        preview = patch[:remaining].decode(errors="replace")
        remaining -= min(len(patch), remaining)
        additions = deletions = 0
        in_hunk = False
        for line in preview.splitlines():
            if line.startswith("@@"):
                in_hunk = True
            elif in_hunk:
                additions += line.startswith("+")
                deletions += line.startswith("-")
        files.append({"path": name, "status": status, "additions": additions,
                      "deletions": deletions, "diff": preview})

    for status, names in tracked:
        patch = _git(worktree_path, "diff", "--no-ext-diff", "--no-textconv", "--no-color",
                     "-M", base, "--", *names) if remaining else b""
        if not remaining:
            truncated = True
        add(names[-1], status, patch)
    for name in untracked:
        try:
            path = resolve_safe_path(worktree_path, name)
        except ValueError:
            continue
        if not path.is_file():
            continue
        with path.open("rb") as stream:
            data = stream.read(remaining + 1)
        if b"\0" in data:
            continue
        lines = data.splitlines()
        header = f"--- /dev/null\n+++ b/{name}\n@@ -0,0 +1,{len(lines)} @@\n".encode(errors="replace")
        add(name, "A", header + b"".join(b"+" + line + b"\n" for line in lines))
    return {
        "worker_id": worker_id, "worktree_path": str(worktree_path), "base_commit": base_commit,
        "files": files, "total_additions": sum(f["additions"] for f in files),
        "total_deletions": sum(f["deletions"] for f in files), "truncated": truncated,
    }


def apply_worktree_changes(repo_root: Path, worktree_path: Path, base_commit: str) -> dict[str, Any]:
    if not _registered(repo_root, worktree_path) or find_git_root(worktree_path) != worktree_path.resolve():
        raise RuntimeError("Unrecognized worktree")
    tracked, untracked = _changes(worktree_path, base_commit)
    for _, names in tracked:
        for name in names:
            resolve_safe_path(repo_root, name)
    copies = []
    for name in untracked:
        source = resolve_safe_path(worktree_path, name)
        target = resolve_safe_path(repo_root, name)
        if target.exists() or not source.is_file():
            raise RuntimeError(f"Untracked file conflict: {name}")
        copies.append((source, target))
    patch = _git(worktree_path, "diff", "--no-ext-diff", "--no-textconv", "--binary", base_commit, "--")
    if patch:
        _git(repo_root, "apply", "--check", data=patch)
    created = []
    try:
        # Exclusive creation preserves pre-existing files even if a conflict races the check.
        for source, target in copies:
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.open("rb") as src, target.open("xb") as dst:
                created.append(target)
                shutil.copyfileobj(src, dst)
            shutil.copymode(source, target)
        if patch:
            _git(repo_root, "apply", data=patch)  # Includes tracked deletions.
    except Exception:
        for target in created:
            target.unlink(missing_ok=True)
        raise
    removed = remove_worktree(repo_root, worktree_path)
    return {"applied_files": [names[-1] for _, names in tracked] + untracked,
            "removed_worktree": removed}


def remove_worktree(repo_root: Path, worktree_path: Path) -> bool:
    if not _registered(repo_root, worktree_path):
        return not worktree_path.exists()
    try:
        _git(repo_root, "worktree", "remove", "--force", str(worktree_path.resolve()), timeout=15)
    except (RuntimeError, subprocess.TimeoutExpired):
        shutil.rmtree(worktree_path, ignore_errors=True)
    _git(repo_root, "worktree", "prune", timeout=15)
    return not worktree_path.exists()
