"""First-class Taste Layer: Global Personal Vault (~/.folio/vault.db) + Project Taste.

Uses explicit `BEGIN IMMEDIATE` transactions and UTC-normalized timestamps.
Supports concrete Judgments (`keep/reject/because`), References (`title/medium/what_works`),
and `good_enough` stopping criteria (`domain/stop_when/avoid_polishing`).
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Iterator, Sequence

from .store import FolioStore, canonical_json, make_id, parse_utc, utc_now

VALID_TASTE_SCOPES = ("personal", "project")
VALID_TASTE_TRACKS = ("authored", "adopted")
VALID_TASTE_KINDS = ("judgment", "reference", "good_enough", "voice")
VALID_TASTE_STATUSES = ("active", "candidate", "paused", "retired", "superseded")
VALID_TASTE_ACTIONS = ("adopt", "edit", "pause", "resume", "retire", "refresh")
STALE_DAYS = 90

VAULT_SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS personal_taste (
    id TEXT PRIMARY KEY,
    logical_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    track TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    content_json TEXT NOT NULL,
    source_project TEXT,
    source_event_ids_json TEXT NOT NULL DEFAULT '[]',
    actor_id TEXT NOT NULL DEFAULT 'user',
    reason TEXT,
    supersedes_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(logical_key, version)
);

CREATE TABLE IF NOT EXISTS vault_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def default_folio_home() -> Path:
    env = os.environ.get("FOLIO_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".folio").resolve()


def default_vault_path() -> Path:
    return default_folio_home() / "vault.db"


def read_writing_voice_policy() -> str:
    """Read the shared direct-writing voice asset shipped inside folio_harness."""
    path = Path(__file__).resolve().parent / "policies" / "direct-writing.md"
    text = path.read_text(encoding="utf-8").strip()
    if not text.startswith('<folio-writing-voice version="1">') or not text.endswith("</folio-writing-voice>"):
        raise ValueError("Folio writing voice policy asset is malformed")
    return text


def _is_due_for_revisit(updated_at: str) -> bool:
    dt = parse_utc(updated_at)
    if dt is None:
        return False
    return datetime.now(timezone.utc) - dt > timedelta(days=STALE_DAYS)


@contextmanager
def _immediate_tx(conn: sqlite3.Connection) -> Iterator[None]:
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


class TasteVault:
    """Manages both Personal (cross-project) and Project taste layers."""

    def __init__(self, vault_path: Path | str | None = None):
        self.vault_path = Path(vault_path).expanduser().resolve(strict=False) if vault_path else default_vault_path()
        self.vault_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.vault_path), timeout=5.0, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(VAULT_SCHEMA_SQL)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> TasteVault:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def get_writing_voice(self) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT value_json, updated_at FROM vault_settings WHERE key = 'writing_voice'"
        ).fetchone()
        if row is None:
            return {"style": "direct", "enabled": True, "source": "default", "updated_at": None}
        val = json.loads(row["value_json"])
        style = val.get("style", "direct")
        return {
            "style": style,
            "enabled": style != "off",
            "source": "vault",
            "updated_at": row["updated_at"],
        }

    def set_writing_voice(self, style: str) -> dict[str, Any]:
        clean = style.strip().lower()
        if clean not in ("direct", "off"):
            raise ValueError("writing voice must be 'direct' or 'off'")
        now = utc_now()
        with _immediate_tx(self.conn):
            self.conn.execute(
                "INSERT INTO vault_settings (key, value_json, updated_at) VALUES ('writing_voice', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
                (canonical_json({"style": clean}), now),
            )
        return self.get_writing_voice()

    def active_writing_policy_text(self) -> str:
        voice = self.get_writing_voice()
        if not voice["enabled"]:
            return ""
        return read_writing_voice_policy()

    def add_authored(
        self,
        *,
        logical_key: str,
        kind: str,
        content: dict[str, Any],
        scope: str = "personal",
        store: FolioStore | None = None,
        source_event_ids: Sequence[str] = (),
        actor_id: str = "user",
        reason: str | None = None,
    ) -> dict[str, Any]:
        return self._insert(
            logical_key=logical_key,
            track="authored",
            kind=kind,
            status="active",
            content=content,
            scope=scope,
            store=store,
            source_event_ids=source_event_ids,
            actor_id=actor_id,
            reason=reason or "Authored directly by user",
        )

    def propose_adopted(
        self,
        *,
        logical_key: str,
        kind: str,
        content: dict[str, Any],
        scope: str = "personal",
        store: FolioStore | None = None,
        source_event_ids: Sequence[str] = (),
        proposed_by: str = "agent",
        reason: str | None = None,
    ) -> dict[str, Any]:
        return self._insert(
            logical_key=logical_key,
            track="adopted",
            kind=kind,
            status="candidate",
            content=content,
            scope=scope,
            store=store,
            source_event_ids=source_event_ids,
            actor_id=proposed_by,
            reason=reason or "Observed from model moment; awaiting adoption",
        )

    def _insert(
        self,
        *,
        logical_key: str,
        track: str,
        kind: str,
        status: str,
        content: dict[str, Any],
        scope: str,
        store: FolioStore | None,
        source_event_ids: Sequence[str],
        actor_id: str,
        reason: str | None,
    ) -> dict[str, Any]:
        if scope not in VALID_TASTE_SCOPES:
            raise ValueError(f"scope must be one of {VALID_TASTE_SCOPES}")
        if track not in VALID_TASTE_TRACKS:
            raise ValueError(f"track must be one of {VALID_TASTE_TRACKS}")
        if kind not in VALID_TASTE_KINDS:
            raise ValueError(f"kind must be one of {VALID_TASTE_KINDS}")
        key = logical_key.strip()
        if not key:
            raise ValueError("logical_key cannot be empty")
        if not isinstance(content, dict) or not content:
            raise ValueError("taste content must be a non-empty dict of concrete examples/judgments")

        conn, table = self._target(scope, store)
        now = utc_now()
        tid = make_id("tst")
        content_json = canonical_json(content)

        with _immediate_tx(conn):
            active = conn.execute(
                f"SELECT id FROM {table} WHERE logical_key = ? AND status = 'active' ORDER BY version DESC LIMIT 1",
                (key,),
            ).fetchone()
            ver = int(
                conn.execute(
                    f"SELECT COALESCE(MAX(version), 0) AS v FROM {table} WHERE logical_key = ?",
                    (key,),
                ).fetchone()["v"]
            ) + 1
            supersedes_id = active["id"] if active else None
            if status == "active" and active:
                conn.execute(
                    f"UPDATE {table} SET status = 'superseded', updated_at = ? WHERE id = ?",
                    (now, active["id"]),
                )

            if scope == "personal":
                src_proj = store.project()["name"] if (store and store.is_initialized()) else None
                conn.execute(
                    f"INSERT INTO {table} (id, logical_key, version, track, kind, status, content_json, "
                    "source_project, source_event_ids_json, actor_id, reason, supersedes_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        tid,
                        key,
                        ver,
                        track,
                        kind,
                        status,
                        content_json,
                        src_proj,
                        canonical_json(list(source_event_ids)),
                        actor_id,
                        reason,
                        supersedes_id,
                        now,
                        now,
                    ),
                )
            else:
                conn.execute(
                    f"INSERT INTO {table} (id, logical_key, version, track, kind, status, content_json, "
                    "source_event_ids_json, actor_id, reason, supersedes_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        tid,
                        key,
                        ver,
                        track,
                        kind,
                        status,
                        content_json,
                        canonical_json(list(source_event_ids)),
                        actor_id,
                        reason,
                        supersedes_id,
                        now,
                        now,
                    ),
                )

        return self.get(tid, store=store)

    def review(
        self,
        taste_id: str,
        *,
        action: str,
        reviewer_id: str = "user",
        edited_content: dict[str, Any] | None = None,
        reason: str | None = None,
        store: FolioStore | None = None,
    ) -> dict[str, Any]:
        if action not in VALID_TASTE_ACTIONS:
            raise ValueError(f"action must be one of {VALID_TASTE_ACTIONS}")
        found = self._locate(taste_id, store)
        if found is None:
            raise ValueError(f"taste record not found: {taste_id}")
        scope, conn, table, row = found
        if row["status"] == "superseded":
            raise ValueError(f"taste {taste_id} has been superseded; act on the current head instead")

        now = utc_now()
        if action == "refresh":
            # Confirm an older taste still holds true without duplicating versions
            with _immediate_tx(conn):
                conn.execute(f"UPDATE {table} SET updated_at = ? WHERE id = ?", (now, taste_id))
            return self.get(taste_id, store=store)

        new_id = make_id("tst")
        key = row["logical_key"]

        if action == "adopt":
            if row["status"] != "candidate":
                raise ValueError("only candidate taste can be adopted")
            new_status = "active"
            new_content = json.loads(row["content_json"])
        elif action == "edit":
            if not isinstance(edited_content, dict) or not edited_content:
                raise ValueError("edit requires non-empty edited_content dict")
            new_status = "active"
            new_content = edited_content
        elif action == "pause":
            new_status = "paused"
            new_content = json.loads(row["content_json"])
        elif action == "resume":
            new_status = "active"
            new_content = json.loads(row["content_json"])
        else:  # retire
            new_status = "retired"
            new_content = json.loads(row["content_json"])

        with _immediate_tx(conn):
            conn.execute(f"UPDATE {table} SET status = 'superseded', updated_at = ? WHERE id = ?", (now, taste_id))
            if new_status == "active":
                conn.execute(
                    f"UPDATE {table} SET status = 'superseded', updated_at = ? "
                    "WHERE logical_key = ? AND status = 'active' AND id != ?",
                    (now, key, taste_id),
                )
            ver = int(
                conn.execute(
                    f"SELECT COALESCE(MAX(version), 0) AS v FROM {table} WHERE logical_key = ?",
                    (key,),
                ).fetchone()["v"]
            ) + 1
            if scope == "personal":
                conn.execute(
                    f"INSERT INTO {table} (id, logical_key, version, track, kind, status, content_json, "
                    "source_project, source_event_ids_json, actor_id, reason, supersedes_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        new_id,
                        key,
                        ver,
                        row["track"],
                        row["kind"],
                        new_status,
                        canonical_json(new_content),
                        row["source_project"],
                        row["source_event_ids_json"],
                        reviewer_id,
                        reason or f"Taste review: {action}",
                        taste_id,
                        now,
                        now,
                    ),
                )
            else:
                conn.execute(
                    f"INSERT INTO {table} (id, logical_key, version, track, kind, status, content_json, "
                    "source_event_ids_json, actor_id, reason, supersedes_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        new_id,
                        key,
                        ver,
                        row["track"],
                        row["kind"],
                        new_status,
                        canonical_json(new_content),
                        row["source_event_ids_json"],
                        reviewer_id,
                        reason or f"Taste review: {action}",
                        taste_id,
                        now,
                        now,
                    ),
                )
        return self.get(new_id, store=store)

    def get(self, taste_id: str, *, store: FolioStore | None = None) -> dict[str, Any]:
        found = self._locate(taste_id, store)
        if found is None:
            raise ValueError(f"taste record not found: {taste_id}")
        scope, _, _, row = found
        return self._decode(row, scope)

    def list_taste(
        self,
        *,
        store: FolioStore | None = None,
        scope: str | None = None,
        status: str | Sequence[str] | None = ("active", "candidate"),
        include_superseded: bool = False,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        scopes = [scope] if scope in VALID_TASTE_SCOPES else ["personal", "project"]
        for sc in scopes:
            if sc == "project" and store is None:
                continue
            conn, table = self._target(sc, store)
            sql = f"SELECT * FROM {table} WHERE 1=1"
            params: list[Any] = []
            if not include_superseded:
                sql += " AND status != 'superseded'"
            if status is not None:
                if isinstance(status, str):
                    sql += " AND status = ?"
                    params.append(status)
                else:
                    placeholders = ",".join("?" for _ in status)
                    sql += f" AND status IN ({placeholders})"
                    params.extend(status)
            sql += " ORDER BY updated_at DESC, version DESC"
            for row in conn.execute(sql, params).fetchall():
                results.append(self._decode(row, sc))
        return results

    def _target(self, scope: str, store: FolioStore | None) -> tuple[sqlite3.Connection, str]:
        if scope == "personal":
            return self.conn, "personal_taste"
        if store is None:
            raise ValueError("project-scoped taste requires an open FolioStore")
        return store.conn, "project_taste"

    def _locate(
        self, taste_id: str, store: FolioStore | None
    ) -> tuple[str, sqlite3.Connection, str, sqlite3.Row] | None:
        row = self.conn.execute("SELECT * FROM personal_taste WHERE id = ?", (taste_id,)).fetchone()
        if row is not None:
            return "personal", self.conn, "personal_taste", row
        if store is not None:
            prow = store.conn.execute("SELECT * FROM project_taste WHERE id = ?", (taste_id,)).fetchone()
            if prow is not None:
                return "project", store.conn, "project_taste", prow
        return None

    @staticmethod
    def _decode(row: sqlite3.Row, scope: str) -> dict[str, Any]:
        item = {
            "id": row["id"],
            "scope": scope,
            "logical_key": row["logical_key"],
            "version": row["version"],
            "track": row["track"],
            "kind": row["kind"],
            "status": row["status"],
            "content": json.loads(row["content_json"]),
            "source_event_ids": json.loads(row["source_event_ids_json"]),
            "actor_id": row["actor_id"],
            "reason": row["reason"],
            "supersedes_id": row["supersedes_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "due_for_revisit": row["status"] == "active" and _is_due_for_revisit(row["updated_at"]),
        }
        if scope == "personal" and "source_project" in row.keys():
            item["source_project"] = row["source_project"]
        return item
