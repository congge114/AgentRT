"""SQLite WAL persistence layer for runs, step_attempts, and approvals."""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .sandbox import redact_secrets
from .schema import WorkflowSpec

_SELECT_RUN_BY_ID_SQL = "SELECT * FROM runs WHERE id = ?"
_FINISH_ATTEMPT_SQL = """
UPDATE step_attempts
SET status = ?,
    output_json = COALESCE(?, output_json),
    rollback_meta_json = COALESCE(?, rollback_meta_json),
    error = COALESCE(?, error),
    model_tier = COALESCE(?, model_tier),
    model_name = COALESCE(?, model_name),
    duration_ms = COALESCE(?, duration_ms),
    prompt_tokens = COALESCE(?, prompt_tokens),
    completion_tokens = COALESCE(?, completion_tokens),
    total_tokens = COALESCE(?, total_tokens),
    finished_at = ?
WHERE id = ?
"""


@dataclass(frozen=True)
class AttemptStart:
    run_id: str
    node_id: str
    kind: str
    attempt_no: int
    input_data: Any = None
    model_tier: str | None = None
    model_name: str | None = None


@dataclass(frozen=True)
class StepCompletion:
    attempt_id: int
    run_id: str
    output_data: Any
    new_context: dict[str, Any]
    next_node_id: str | None
    run_status: str
    rollback_meta: dict[str, Any] | None = None
    model_tier: str | None = None
    model_name: str | None = None
    duration_ms: int | None = None
    usage: dict[str, Any] | None = None


_RUN_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id                      TEXT PRIMARY KEY,
    workflow_name           TEXT NOT NULL,
    workflow_snapshot_json  TEXT NOT NULL,
    status                  TEXT NOT NULL CHECK (status IN (
                              'pending', 'running', 'waiting_approval',
                              'succeeded', 'failed', 'rolling_back', 'rolled_back', 'cancelled'
                            )),
    current_node_id         TEXT,
    context_json            TEXT NOT NULL DEFAULT '{}',
    owner_pid               INTEGER,
    error                   TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    rev                     INTEGER NOT NULL DEFAULT 0
);
"""

SCHEMA_SQL = _RUN_SCHEMA + """

CREATE TABLE IF NOT EXISTS step_attempts (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id             TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    node_id            TEXT NOT NULL,
    kind               TEXT NOT NULL CHECK (kind IN ('execute', 'compensate')),
    attempt_no         INTEGER NOT NULL,
    status             TEXT NOT NULL CHECK (status IN (
                         'running', 'succeeded', 'failed', 'interrupted'
                       )),
    model_tier         TEXT,
    model_name         TEXT,
    duration_ms        INTEGER,
    prompt_tokens      INTEGER,
    completion_tokens  INTEGER,
    total_tokens       INTEGER,
    input_json         TEXT,
    output_json        TEXT,
    rollback_meta_json TEXT,
    error              TEXT,
    started_at         TEXT NOT NULL,
    finished_at        TEXT,
    UNIQUE (run_id, node_id, kind, attempt_no)
);

CREATE TABLE IF NOT EXISTS approvals (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id         TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    node_id        TEXT NOT NULL,
    action_summary TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected')),
    comment        TEXT,
    created_at     TEXT NOT NULL,
    decided_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_attempts_run_node ON step_attempts(run_id, node_id, kind);
CREATE INDEX IF NOT EXISTS idx_approvals_run_status ON approvals(run_id, status);
"""


class RunLockedError(RuntimeError):
    """Raised when another live process currently owns a run."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dumps(data: Any) -> str | None:
    if data is None:
        return None
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def _loads(raw: str | None, default: Any = None) -> Any:
    if raw is None:
        return default
    return json.loads(raw)


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _build_attempt_where(
    run_id: str,
    *,
    node_id: str | None = None,
    kind: str | None = None,
    extra_clause: str | None = None,
) -> tuple[str, list[Any]]:
    clauses = ["run_id = ?"]
    params: list[Any] = [run_id]
    if extra_clause is not None:
        clauses.append(extra_clause)
    if node_id is not None:
        clauses.append("node_id = ?")
        params.append(node_id)
    if kind is not None:
        clauses.append("kind = ?")
        params.append(kind)
    return " AND ".join(clauses), params


def _bump_run_rev(conn: sqlite3.Connection, run_id: str, now: str) -> None:
    conn.execute("UPDATE runs SET rev = rev + 1, updated_at = ? WHERE id = ?", (now, run_id))


def _attempt_run_id(conn: sqlite3.Connection, attempt_id: int) -> str:
    row = conn.execute("SELECT run_id FROM step_attempts WHERE id = ?", (attempt_id,)).fetchone()
    if row is None:
        raise KeyError(f"Attempt {attempt_id} not found")
    return row["run_id"]


def _wall_ms(first: str | None, last: str | None, longest: int) -> int:
    if not first or not last:
        return longest
    elapsed = datetime.fromisoformat(last) - datetime.fromisoformat(first)
    return max(longest, int(elapsed.total_seconds() * 1000))


def _finish_attempt_row(
    conn: sqlite3.Connection, attempt_id: int, status: str, fields: dict[str, Any]
) -> None:
    _bump_run_rev(conn, _attempt_run_id(conn, attempt_id), fields["finished_at"])
    usage = fields.get("usage") or {}
    conn.execute(
        _FINISH_ATTEMPT_SQL,
        (
            status,
            _dumps(redact_secrets(fields.get("output_data"))),
            _dumps(fields.get("rollback_meta")),
            redact_secrets(fields.get("error")),
            fields.get("model_tier"),
            fields.get("model_name"),
            fields.get("duration_ms"),
            usage.get("prompt_tokens"),
            usage.get("completion_tokens"),
            usage.get("total_tokens"),
            fields["finished_at"],
            attempt_id,
        ),
    )


class SQLiteStore:
    """Thin WAL-backed SQLite store with atomic checkpoint writes."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,  # explicit BEGIN / COMMIT transactions
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    @contextmanager
    def _tx(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(SCHEMA_SQL)
            conn.execute("PRAGMA foreign_keys=OFF")
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                names = [r["name"] for r in conn.execute("PRAGMA table_info(runs)")]
                if "rev" not in names:
                    conn.execute("ALTER TABLE runs ADD COLUMN rev INTEGER NOT NULL DEFAULT 0")
                    names.append("rev")
                ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name='runs'").fetchone()[0]
                if "'cancelled'" not in ddl:
                    conn.execute(_RUN_SCHEMA.replace("IF NOT EXISTS runs", "runs_v11"))
                    columns = ", ".join(names)
                    conn.execute(f"INSERT INTO runs_v11 ({columns}) SELECT {columns} FROM runs")
                    conn.execute("DROP TABLE runs")
                    conn.execute("ALTER TABLE runs_v11 RENAME TO runs")
                    if conn.execute("PRAGMA foreign_key_check").fetchone():
                        raise sqlite3.IntegrityError("Invalid reference after runs migration")
        finally:
            conn.close()
        with self._tx(immediate=True) as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(step_attempts)")}
            for name in ("duration_ms", "prompt_tokens", "completion_tokens", "total_tokens"):
                if name not in columns:
                    conn.execute(f"ALTER TABLE step_attempts ADD COLUMN {name} INTEGER")

    # --- Runs ---

    def create_run(
        self,
        run_id: str,
        workflow_snapshot: dict[str, Any],
        *,
        initial_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        ctx = initial_context or {}
        workflow_name = str(workflow_snapshot["name"])
        entry_node = str(workflow_snapshot["entry"])
        with self._tx(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    id, workflow_name, workflow_snapshot_json, status,
                    current_node_id, context_json, owner_pid, error, created_at, updated_at
                ) VALUES (?, ?, ?, 'pending', ?, ?, NULL, NULL, ?, ?)
                """,
                (run_id, workflow_name, _dumps(workflow_snapshot), entry_node, _dumps(ctx), now, now),
            )
        return self.get_run(run_id)  # type: ignore[return-value]

    def fork_run(
        self,
        source_run_id: str,
        from_node_id: str,
        *,
        new_run_id: str | None = None,
        node_overrides: dict[str, dict[str, Any]] | None = None,
        context_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        new_run_id = new_run_id or f"run_{uuid.uuid4().hex[:12]}"
        with self._tx(immediate=True) as conn:
            row = conn.execute(_SELECT_RUN_BY_ID_SQL, (source_run_id,)).fetchone()
            if row is None:
                raise KeyError(f"Run '{source_run_id}' not found")
            source = self._decode_run(row)
            snapshot = deepcopy(source["workflow_snapshot"])
            nodes = snapshot["nodes"]
            if from_node_id not in nodes:
                raise ValueError(f"Unknown fork node '{from_node_id}'")
            if conn.execute("SELECT 1 FROM runs WHERE id = ?", (new_run_id,)).fetchone():
                raise ValueError(f"Run '{new_run_id}' already exists")
            # Branches execute under their parallel parent, which owns the outgoing edges.
            entry = next((nid for nid, node in nodes.items()
                          if node.get("type") == "parallel" and from_node_id in node["branches"]),
                         from_node_id)
            checkpoint_ids = [from_node_id]
            if nodes[from_node_id].get("type") == "parallel":
                checkpoint_ids.extend(nodes[from_node_id]["branches"])
            for nid, changes in (node_overrides or {}).items():
                if nid not in nodes:
                    raise ValueError(f"Unknown override node '{nid}'")
                nodes[nid].update(changes)
            WorkflowSpec.model_validate(snapshot)

            # Start at the first attempt, including child phases created before the parent.
            placeholders = ",".join("?" for _ in checkpoint_ids)
            cutoff = conn.execute(
                f"""SELECT MIN(id) FROM step_attempts WHERE run_id = ? AND kind = 'execute'
                    AND (node_id IN ({placeholders}) OR instr(node_id, ?) = 1)""",
                (source_run_id, *checkpoint_ids, f"{from_node_id}::"),
            ).fetchone()[0]
            if cutoff is None and entry != source["current_node_id"]:
                raise ValueError(f"Fork node '{from_node_id}' has not been reached")
            now = _utc_now()
            conn.execute(
                """INSERT INTO runs (id, workflow_name, workflow_snapshot_json, status,
                                     current_node_id, created_at, updated_at)
                   VALUES (?, ?, ?, 'pending', ?, ?, ?)""",
                (new_run_id, snapshot["name"], _dumps(snapshot), entry, now, now),
            )
            columns = """node_id, kind, attempt_no, status, model_tier, model_name,
                         duration_ms, prompt_tokens, completion_tokens, total_tokens,
                         input_json, output_json, rollback_meta_json, error, started_at, finished_at"""
            copied = columns.replace("rollback_meta_json", "NULL")
            conn.execute(
                f"""INSERT INTO step_attempts (run_id, {columns})
                    SELECT ?, {copied} FROM step_attempts
                    WHERE run_id = ? AND kind = 'execute' AND status = 'succeeded'
                      AND (? IS NULL OR id < ?)
                    ORDER BY id""",
                (new_run_id, source_run_id, cutoff, cutoff),
            )
            context = source["context"].copy()
            context["steps"] = {
                nid: _loads(output) for nid, output in conn.execute(
                    "SELECT node_id, output_json FROM step_attempts WHERE run_id = ? ORDER BY id",
                    (new_run_id,),
                ) if nid in nodes
            }
            context.update(context_overrides or {})
            context.pop("_worktrees", None)
            context["_forked_from"] = {"run_id": source_run_id, "from_node_id": from_node_id}
            conn.execute("UPDATE runs SET context_json = ? WHERE id = ?", (_dumps(context), new_run_id))
            return self._decode_run(conn.execute(_SELECT_RUN_BY_ID_SQL, (new_run_id,)).fetchone())

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(_SELECT_RUN_BY_ID_SQL, (run_id,)).fetchone()
            if row is None:
                return None
            return self._decode_run(row)
        finally:
            conn.close()

    def get_run_usage(self, run_id: str) -> dict[str, int]:
        with self._tx() as conn:
            return dict(conn.execute(
                """SELECT COALESCE(SUM(total_tokens), 0) AS total_tokens, COUNT(*) AS executed_steps
                   FROM step_attempts WHERE run_id = ? AND kind = 'execute'""", (run_id,),
            ).fetchone())

    def update_latest_succeeded_attempt_output(
        self, run_id: str, node_id: str, new_output: Any,
    ) -> bool:
        with self._tx(immediate=True) as conn:
            changed = conn.execute(
                """UPDATE step_attempts SET output_json = ? WHERE id = (
                       SELECT id FROM step_attempts WHERE run_id = ? AND node_id = ?
                         AND kind = 'execute' AND status = 'succeeded' ORDER BY id DESC LIMIT 1
                   )""", (_dumps(redact_secrets(new_output)), run_id, node_id),
            ).rowcount
            if changed:
                _bump_run_rev(conn, run_id, _utc_now())
            return bool(changed)

    def update_run_context(self, run_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        with self._tx(immediate=True) as conn:
            row = conn.execute("SELECT context_json FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"Run '{run_id}' not found")
            context = _loads(row[0], {})
            context.update(patch)
            conn.execute("UPDATE runs SET context_json = ? WHERE id = ?", (_dumps(context), run_id))
            _bump_run_rev(conn, run_id, _utc_now())
            return context

    def get_run_summary(self, run_id: str) -> dict[str, Any] | None:
        run = self.get_run(run_id)
        if run is None:
            return None
        attempts = self.list_attempts(run_id)
        tier_counts: dict[str, int] = {}
        for attempt in attempts:
            tier = attempt["model_tier"]
            if tier:
                tier_counts[tier] = tier_counts.get(tier, 0) + 1

        def total(field: str) -> int:
            return sum(a[field] or 0 for a in attempts)

        first = min((a["started_at"] for a in attempts), default=None)
        last = max((a["finished_at"] for a in attempts if a["finished_at"]), default=None)
        if run["status"] in ("running", "rolling_back") or any(a["status"] == "running" for a in attempts):
            last = _utc_now()
        longest = max((a["duration_ms"] or 0 for a in attempts), default=0)
        compensations = [a["output"] or {} for a in attempts
                         if a["kind"] == "compensate" and a["status"] == "succeeded"]
        external = 0
        for attempt in attempts:
            data = attempt["input"]
            if attempt["kind"] == "execute" and isinstance(data, dict) and (
                data.get("tool") == "exec" or data.get("harness") not in (None, "", "llm_local", "llm_cloud")
            ):
                external += 1
        return {
            "run": run,
            "timing": {
                "wall_duration_ms": _wall_ms(first, last, longest),
                "cumulative_duration_ms": total("duration_ms"),
            },
            "rollback_summary": {
                "restored_files": sum("fs_restore" in out for out in compensations),
                "compensated_steps": sum("explicit" in out for out in compensations),
                "external_steps": external,
            },
            "attempts": attempts,
            "approvals": self.list_approvals(run_id),
            "metrics": {
                "total_duration_ms": total("duration_ms"),
                "total_prompt_tokens": total("prompt_tokens"),
                "total_completion_tokens": total("completion_tokens"),
                "total_tokens": total("total_tokens"),
                "tier_counts": tier_counts,
            },
        }

    def delete_run(self, run_id: str) -> bool:
        with self._tx(immediate=True) as conn:
            row = conn.execute("SELECT status, owner_pid FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                return False
            if _is_pid_alive(row["owner_pid"] or 0):
                raise RunLockedError(f"Run '{run_id}' is active")
            conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))
            return True

    def list_runs_summary(
        self, *, limit: int = 40, offset: int = 0, q: str | None = None, status: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        sql = """
            WITH matches AS (
                SELECT id, workflow_name, status, current_node_id, created_at, updated_at, rev
                FROM runs
                WHERE (:status IS NULL OR status = :status)
                  AND (instr(lower(workflow_name), lower(:q)) OR instr(lower(id), lower(:q)))
            ), page AS (
                SELECT * FROM matches ORDER BY updated_at DESC, id LIMIT :limit OFFSET :offset
            ), stats AS (
                SELECT a.run_id, a.model_tier, count(*) AS n,
                       sum(a.duration_ms) AS total_duration_ms, sum(a.prompt_tokens) AS total_prompt_tokens,
                       sum(a.completion_tokens) AS total_completion_tokens, sum(a.total_tokens) AS total_tokens,
                       min(a.started_at) AS first_start, max(a.finished_at) AS last_finish,
                       max(a.duration_ms) AS longest, max(a.status = 'running') AS active
                FROM page p JOIN step_attempts a ON a.run_id = p.id GROUP BY a.run_id, a.model_tier
            ), pending AS (
                SELECT run_id, count(*) AS pending_approvals FROM page p
                JOIN approvals a ON a.run_id = p.id WHERE a.status = 'pending' GROUP BY run_id
            )
            SELECT totals.total, p.*, s.*, coalesce(pending_approvals, 0) AS pending_approvals
            FROM (SELECT count(*) AS total FROM matches) totals
            LEFT JOIN page p ON 1 LEFT JOIN stats s ON s.run_id = p.id
            LEFT JOIN pending ON pending.run_id = p.id ORDER BY p.updated_at DESC, p.id
        """
        conn = self._connect()
        try:
            rows = conn.execute(sql, dict(limit=max(0, limit), offset=max(0, offset),
                                          q=(q or "").strip(), status=status or None)).fetchall()
        finally:
            conn.close()
        keys = ("total_duration_ms", "total_prompt_tokens", "total_completion_tokens", "total_tokens")
        cards = {}
        now = _utc_now()
        for row in rows:
            rid = row["id"]
            if rid is None:
                continue
            if rid not in cards:
                cards[rid] = {key: row[key] for key in (
                    "id", "workflow_name", "status", "current_node_id", "created_at",
                    "updated_at", "rev", "pending_approvals",
                )}
                cards[rid]["metrics"] = dict.fromkeys(keys, 0)
                cards[rid]["metrics"]["tier_counts"] = {}
                cards[rid]["wall_duration_ms"] = 0
                first, last = now, ""
            card = cards[rid]
            metrics = card["metrics"]
            for key in keys:
                metrics[key] += row[key] or 0
            if row["model_tier"]:
                metrics["tier_counts"][row["model_tier"]] = row["n"]
            if row["first_start"]:
                first = min(first, row["first_start"])
                active = row["active"] or row["status"] in ("running", "rolling_back")
                last = max(last, now if active else row["last_finish"] or "")
                card["wall_duration_ms"] = _wall_ms(first, last, max(card["wall_duration_ms"], row["longest"] or 0))
        return list(cards.values()), rows[0]["total"]

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY updated_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [self._decode_run(r) for r in rows]
        finally:
            conn.close()

    def acquire_run(self, run_id: str, pid: int | None = None) -> dict[str, Any]:
        owner = pid if pid is not None else os.getpid()
        now = _utc_now()
        with self._tx(immediate=True) as conn:
            row = conn.execute(_SELECT_RUN_BY_ID_SQL, (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"Run '{run_id}' not found")
            existing_pid = row["owner_pid"]
            if existing_pid is not None and existing_pid != owner and _is_pid_alive(existing_pid):
                raise RunLockedError(
                    f"Run '{run_id}' is currently locked by live process PID {existing_pid}"
                )
            new_status = row["status"]
            if new_status == "pending":
                new_status = "running"
            conn.execute(
                "UPDATE runs SET owner_pid = ?, status = ?, updated_at = ? WHERE id = ?",
                (owner, new_status, now, run_id),
            )
            _bump_run_rev(conn, run_id, now)
            updated = conn.execute(_SELECT_RUN_BY_ID_SQL, (run_id,)).fetchone()
            return self._decode_run(updated)

    def stop_run(self, run_id: str, *, failed: bool = False, owned: bool = False) -> str:
        """Finalize cancellation or a failed background launch in one write transaction."""
        now = _utc_now()
        with self._tx(immediate=True) as conn:
            row = conn.execute("SELECT owner_pid, status FROM runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                if failed:
                    return "deleted"
                raise KeyError(f"Run '{run_id}' not found")
            if _is_pid_alive(row["owner_pid"] or 0) and not (owned and row["owner_pid"] == os.getpid()):
                if failed:
                    return row["status"]
                raise RunLockedError(f"Run '{run_id}' is active in another worker")
            if row["status"] not in ("pending", "running", "rolling_back", "waiting_approval"):
                return row["status"]
            if failed and row["status"] == "waiting_approval":
                return row["status"]
            status = "failed" if failed else "cancelled"
            error = "Background execution failed" if failed else "Cancelled by operator"
            conn.execute(
                """UPDATE step_attempts SET status='interrupted', finished_at=?, error=COALESCE(error, ?)
                   WHERE run_id=? AND status='running'""", (now, error, run_id),
            )
            conn.execute(
                """UPDATE approvals SET status='rejected', comment=?, decided_at=?
                   WHERE run_id=? AND status='pending'""", (error, now, run_id),
            )
            conn.execute(
                "UPDATE runs SET owner_pid=NULL, status=?, error=? WHERE id=?", (status, error, run_id),
            )
            _bump_run_rev(conn, run_id, now)
            return status

    def release_run(self, run_id: str, status: str | None = None, error: str | None = None) -> None:
        now = _utc_now()
        with self._tx(immediate=True) as conn:
            _bump_run_rev(conn, run_id, now)
            if status is not None:
                conn.execute(
                    "UPDATE runs SET owner_pid = NULL, status = ?, error = COALESCE(?, error), updated_at = ? WHERE id = ?",
                    (status, error, now, run_id),
                )
            else:
                conn.execute(
                    "UPDATE runs SET owner_pid = NULL, updated_at = ? WHERE id = ?",
                    (now, run_id),
                )

    def set_run_status(
        self, run_id: str, status: str, error: str | None = None, *, clear_error: bool = False,
    ) -> None:
        now = _utc_now()
        with self._tx(immediate=True) as conn:
            if clear_error and status == "running":
                conn.execute(
                    """UPDATE approvals SET status='rejected', comment='Superseded by worker retry', decided_at=?
                       WHERE run_id=? AND status='pending'""", (now, run_id),
                )
            _bump_run_rev(conn, run_id, now)
            conn.execute(
                "UPDATE runs SET status = ?, error = CASE WHEN ? THEN NULL ELSE coalesce(?, error) END WHERE id = ?",
                (status, clear_error, error, run_id),
            )

    @staticmethod
    def _decode_run(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "workflow_name": row["workflow_name"],
            "rev": row["rev"],
            "workflow_snapshot": _loads(row["workflow_snapshot_json"], {}),
            "status": row["status"],
            "current_node_id": row["current_node_id"],
            "context": _loads(row["context_json"], {}),
            "owner_pid": row["owner_pid"],
            "error": row["error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    # --- Step Attempts ---

    def list_attempts(
        self,
        run_id: str,
        node_id: str | None = None,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        where_sql, params = _build_attempt_where(run_id, node_id=node_id, kind=kind)
        sql = f"SELECT * FROM step_attempts WHERE {where_sql} ORDER BY id ASC"
        conn = self._connect()
        try:
            return [self._decode_attempt(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def mark_running_attempts_interrupted(
        self, run_id: str, node_id: str | None = None, kind: str | None = None
    ) -> int:
        now = _utc_now()
        where_sql, where_params = _build_attempt_where(
            run_id, node_id=node_id, kind=kind, extra_clause="status = 'running'"
        )
        params = [now, "Process interrupted before completion", *where_params]
        with self._tx(immediate=True) as conn:
            cur = conn.execute(
                f"UPDATE step_attempts SET status = 'interrupted', finished_at = ?, error = COALESCE(error, ?) WHERE {where_sql}",
                params,
            )
            if cur.rowcount:
                _bump_run_rev(conn, run_id, now)
            return cur.rowcount

    def start_attempt(self, spec: AttemptStart) -> int:
        now = _utc_now()
        with self._tx(immediate=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO step_attempts (
                    run_id, node_id, kind, attempt_no, status,
                    model_tier, model_name, input_json, started_at
                ) VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?)
                """,
                (
                    spec.run_id,
                    spec.node_id,
                    spec.kind,
                    spec.attempt_no,
                    spec.model_tier,
                    spec.model_name,
                    _dumps(redact_secrets(spec.input_data)),
                    now,
                ),
            )
            _bump_run_rev(conn, spec.run_id, now)
            return int(cur.lastrowid)

    def update_attempt_rollback_meta(self, attempt_id: int, rollback_meta: dict[str, Any]) -> None:
        with self._tx(immediate=True) as conn:
            _bump_run_rev(conn, _attempt_run_id(conn, attempt_id), _utc_now())
            conn.execute("UPDATE step_attempts SET rollback_meta_json = ? WHERE id = ?",
                         (_dumps(rollback_meta), attempt_id))

    def complete_attempt_and_advance(self, completion: StepCompletion) -> None:
        """Atomically persist step output, rollback snapshot, context, and next node pointer."""
        now = _utc_now()
        with self._tx(immediate=True) as conn:
            _finish_attempt_row(
                conn,
                completion.attempt_id,
                "succeeded",
                {
                    "output_data": completion.output_data,
                    "rollback_meta": completion.rollback_meta,
                    "model_tier": completion.model_tier,
                    "model_name": completion.model_name,
                    "duration_ms": completion.duration_ms,
                    "usage": completion.usage,
                    "finished_at": now,
                },
            )
            conn.execute(
                """
                UPDATE runs
                SET context_json = ?,
                    current_node_id = ?,
                    status = ?,
                    owner_pid = CASE WHEN ? IN ('succeeded', 'failed', 'rolled_back') THEN NULL ELSE owner_pid END,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    _dumps(completion.new_context),
                    completion.next_node_id,
                    completion.run_status,
                    completion.run_status,
                    now,
                    completion.run_id,
                ),
            )

    def complete_compensation_attempt(self, attempt_id: int, output_data: Any = None) -> None:
        with self._tx(immediate=True) as conn:
            _finish_attempt_row(
                conn,
                attempt_id,
                "succeeded",
                {"output_data": output_data, "finished_at": _utc_now()},
            )

    def complete_branch_attempt(
        self,
        attempt_id: int,
        output_data: Any,
        *,
        rollback_meta: dict[str, Any] | None = None,
        model_tier: str | None = None,
        model_name: str | None = None,
        duration_ms: int | None = None,
        usage: dict[str, Any] | None = None,
    ) -> None:
        with self._tx(immediate=True) as conn:
            _finish_attempt_row(
                conn,
                attempt_id,
                "succeeded",
                {
                    "output_data": output_data,
                    "rollback_meta": rollback_meta,
                    "model_tier": model_tier,
                    "model_name": model_name,
                    "duration_ms": duration_ms,
                    "usage": usage,
                    "finished_at": _utc_now(),
                },
            )

    def fail_attempt(
        self,
        attempt_id: int,
        error: str,
        *,
        model_tier: str | None = None,
        model_name: str | None = None,
        duration_ms: int | None = None,
        usage: dict[str, Any] | None = None,
    ) -> None:
        with self._tx(immediate=True) as conn:
            _finish_attempt_row(
                conn,
                attempt_id,
                "failed",
                {
                    "error": error,
                    "model_tier": model_tier,
                    "model_name": model_name,
                    "duration_ms": duration_ms,
                    "usage": usage,
                    "finished_at": _utc_now(),
                },
            )

    def get_succeeded_execute_attempts(self, run_id: str) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM step_attempts
                WHERE run_id = ? AND kind = 'execute' AND status = 'succeeded'
                ORDER BY id ASC
                """,
                (run_id,),
            ).fetchall()
            return [self._decode_attempt(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def _decode_attempt(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "run_id": row["run_id"],
            "node_id": row["node_id"],
            "kind": row["kind"],
            "attempt_no": row["attempt_no"],
            "status": row["status"],
            "model_tier": row["model_tier"],
            "model_name": row["model_name"],
            "duration_ms": row["duration_ms"],
            "prompt_tokens": row["prompt_tokens"],
            "completion_tokens": row["completion_tokens"],
            "total_tokens": row["total_tokens"],
            "input": _loads(row["input_json"]),
            "output": _loads(row["output_json"]),
            "rollback_meta": _loads(row["rollback_meta_json"]),
            "error": row["error"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
        }

    # --- Approvals (HITL) ---

    def request_approval(self, run_id: str, node_id: str, action_summary: str) -> dict[str, Any]:
        now = _utc_now()
        with self._tx(immediate=True) as conn:
            cur = conn.execute(
                """
                INSERT INTO approvals (run_id, node_id, action_summary, status, created_at)
                VALUES (?, ?, ?, 'pending', ?)
                """,
                (run_id, node_id, action_summary, now),
            )
            conn.execute(
                "UPDATE runs SET status = 'waiting_approval', owner_pid = NULL, updated_at = ? WHERE id = ?",
                (now, run_id),
            )
            _bump_run_rev(conn, run_id, now)
            row = conn.execute("SELECT * FROM approvals WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(row)

    def get_latest_approval(self, run_id: str, node_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT * FROM approvals
                WHERE run_id = ? AND node_id = ?
                ORDER BY id DESC LIMIT 1
                """,
                (run_id, node_id),
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def get_pending_approval(self, run_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT * FROM approvals
                WHERE run_id = ? AND status = 'pending'
                ORDER BY id DESC LIMIT 1
                """,
                (run_id,),
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def list_approvals(self, run_id: str) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM approvals WHERE run_id = ? ORDER BY id ASC", (run_id,)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def decide_pending_approval(
        self, run_id: str, decision: str, comment: str | None = None
    ) -> dict[str, Any]:
        if decision not in ("approved", "rejected"):
            raise ValueError("Decision must be 'approved' or 'rejected'")
        now = _utc_now()
        with self._tx(immediate=True) as conn:
            row = conn.execute(
                """
                SELECT * FROM approvals
                WHERE run_id = ? AND status = 'pending'
                ORDER BY id DESC LIMIT 1
                """,
                (run_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"No pending approval found for run '{run_id}'")
            conn.execute(
                "UPDATE approvals SET status = ?, comment = ?, decided_at = ? WHERE id = ?",
                (decision, comment, now, row["id"]),
            )
            conn.execute(
                "UPDATE runs SET status = 'pending', updated_at = ? WHERE id = ? AND status = 'waiting_approval'",
                (now, run_id),
            )
            _bump_run_rev(conn, run_id, now)
            updated = conn.execute("SELECT * FROM approvals WHERE id = ?", (row["id"],)).fetchone()
            return dict(updated)
