"""Append-only SQLite ledger for Folio: events, Canon, Specs, Tasks, Injections, and Rebirth.

All multi-step writes acquire an immediate SQLite write lock (`BEGIN IMMEDIATE`)
before reading, eliminating TOCTOU hash-chain and version races across concurrent
harnesses, hooks, and MCP calls.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
from typing import Any, Iterator, Sequence
import uuid
import zlib

SCHEMA_VERSION = 1
DEFAULT_DIR = ".folio"
DEFAULT_DB_NAME = "folio.db"
LEGACY_DIR = ".noname"
LEGACY_DB_NAME = "harness.db"

VALID_KINDS = ("canon", "spec", "task")
VALID_CEREMONY = ("light", "balanced", "strict")

VALID_STATUSES: dict[str, tuple[str, ...]] = {
    "canon": ("proposed", "active", "superseded", "deprecated", "rejected", "deferred"),
    "spec": ("proposed", "approved", "in_progress", "done", "archived", "rejected", "deferred"),
    "task": ("proposed", "active", "superseded", "done", "rejected", "deferred"),
}

ACTIVE_STATUSES: dict[str, tuple[str, ...]] = {
    "canon": ("active",),
    "spec": ("approved", "in_progress"),
    "task": ("active",),
}

PENDING_STATUSES = ("proposed", "deferred")

INLINE_TEXT_LIMIT = 2048
PREVIEW_CHARS = 360

STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "have", "will", "not", "are", "was",
        "were", "has", "had", "can", "could", "should", "would", "use", "using", "used", "into",
        "only", "also", "when", "then", "than", "more", "most", "some", "any", "all", "new", "old",
        "true", "false", "null", "none", "file", "code", "project", "keep", "make", "need", "needs",
        "我们", "可以", "使用", "需要", "已经", "一个", "这个", "那个", "如果", "因为", "所以", "进行",
    }
)

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS project (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    name TEXT NOT NULL,
    workspace_root TEXT NOT NULL,
    ceremony_level TEXT NOT NULL DEFAULT 'balanced',
    schema_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    rowid_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    seq INTEGER NOT NULL,
    session_id TEXT NOT NULL,
    harness TEXT NOT NULL DEFAULT 'cli',
    model TEXT,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    row_hash TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_session_seq ON events(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);

CREATE TABLE IF NOT EXISTS entries (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    logical_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL,
    title TEXT NOT NULL,
    body_json TEXT NOT NULL,
    source_event_ids_json TEXT NOT NULL DEFAULT '[]',
    proposed_by TEXT NOT NULL DEFAULT 'agent',
    reviewed_by TEXT,
    review_reason TEXT,
    supersedes_id TEXT,
    harness TEXT NOT NULL DEFAULT 'cli',
    model TEXT,
    created_at TEXT NOT NULL,
    reviewed_at TEXT,
    UNIQUE(kind, logical_key, version)
);

CREATE INDEX IF NOT EXISTS idx_entries_kind_status ON entries(kind, status);
CREATE INDEX IF NOT EXISTS idx_entries_key ON entries(kind, logical_key);

CREATE TABLE IF NOT EXISTS entry_reviews (
    id TEXT PRIMARY KEY,
    entry_id TEXT NOT NULL REFERENCES entries(id),
    action TEXT NOT NULL,
    reviewer_id TEXT NOT NULL,
    reason TEXT,
    resulting_entry_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS injections (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    source_agent TEXT NOT NULL,
    run_id TEXT NOT NULL,
    harness TEXT NOT NULL DEFAULT 'cli',
    model TEXT,
    summary TEXT NOT NULL,
    artifacts_json TEXT NOT NULL DEFAULT '[]',
    open_questions_json TEXT NOT NULL DEFAULT '[]',
    do_not_do_json TEXT NOT NULL DEFAULT '[]',
    confidence REAL NOT NULL DEFAULT 0.8,
    conflicts_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'active',
    resolution_note TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_injections_status ON injections(status);

CREATE TABLE IF NOT EXISTS rebirth_packages (
    id TEXT PRIMARY KEY,
    version INTEGER NOT NULL UNIQUE,
    session_id TEXT NOT NULL,
    harness TEXT NOT NULL DEFAULT 'cli',
    model TEXT,
    task TEXT NOT NULL,
    git_head TEXT,
    git_branch TEXT,
    diff_json TEXT NOT NULL,
    package_json TEXT NOT NULL,
    fidelity_score REAL NOT NULL,
    fidelity_report_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS route_decisions (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    harness TEXT NOT NULL DEFAULT 'cli',
    route TEXT NOT NULL,
    reason TEXT NOT NULL,
    signals_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS project_taste (
    id TEXT PRIMARY KEY,
    logical_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    track TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    content_json TEXT NOT NULL,
    source_event_ids_json TEXT NOT NULL DEFAULT '[]',
    actor_id TEXT NOT NULL DEFAULT 'user',
    reason TEXT,
    supersedes_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(logical_key, version)
);

CREATE INDEX IF NOT EXISTS idx_project_taste_status ON project_taste(status);

CREATE TABLE IF NOT EXISTS archive_batches (
    id TEXT PRIMARY KEY,
    file_relpath TEXT NOT NULL,
    event_count INTEGER NOT NULL,
    first_event_id TEXT NOT NULL,
    last_event_id TEXT NOT NULL,
    first_prev_hash TEXT NOT NULL,
    last_row_hash TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    original_bytes INTEGER NOT NULL,
    compressed_bytes INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
"""


class WorkspaceBoundaryError(ValueError):
    """Raised when a ledger path escapes or mismatches its declared workspace."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def make_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_event_hash(
    *,
    event_id: str,
    seq: int,
    session_id: str,
    harness: str,
    model: str | None,
    event_type: str,
    payload_json: str,
    occurred_at: str,
    prev_hash: str,
) -> str:
    envelope = canonical_json(
        {
            "id": event_id,
            "seq": seq,
            "session_id": session_id,
            "harness": harness,
            "model": model,
            "event_type": event_type,
            "payload_json": payload_json,
            "occurred_at": occurred_at,
            "prev_hash": prev_hash,
        }
    )
    return hashlib.sha256(envelope.encode("utf-8")).hexdigest()


def ensure_git_local_exclude(workspace_root: Path) -> bool:
    """Add `.folio/` to `.git/info/exclude` if inside a git repo so Folio never dirties git status."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-path", "info/exclude"],
            cwd=workspace_root,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return False
        raw_path = Path(proc.stdout.strip())
        exclude_file = raw_path if raw_path.is_absolute() else (workspace_root / raw_path)
        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude_file.read_text(encoding="utf-8") if exclude_file.is_file() else ""
        lines = [ln.strip() for ln in existing.splitlines()]
        if ".folio/" in lines or ".folio" in lines:
            return False
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        with exclude_file.open("a", encoding="utf-8") as fh:
            fh.write(f"{prefix}# Folio local project ledger\n.folio/\n")
        return True
    except (OSError, subprocess.TimeoutExpired):
        return False


def git_info(workspace_root: Path) -> dict[str, Any]:
    """Read-only git snapshot (HEAD, branch, dirty files). Safe outside git repos."""
    def _run(args: list[str]) -> str | None:
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=workspace_root,
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            return proc.stdout.strip() if proc.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            return None

    head = _run(["rev-parse", "HEAD"])
    branch = _run(["rev-parse", "--abbrev-ref", "HEAD"])
    status_raw = _run(["status", "--porcelain"]) or ""
    dirty_files = [
        line[3:].strip()
        for line in status_raw.splitlines()
        if len(line) >= 4
    ]
    return {
        "is_git": head is not None,
        "head": head,
        "short_head": head[:8] if head else None,
        "branch": branch,
        "dirty_files": dirty_files[:50],
        "dirty_count": len(dirty_files),
    }


def find_workspace_root(start: Path | str | None = None) -> Path:
    """Resolve the workspace root: nearest .folio/ (or .noname/) inside the git repo, else git top-level, else start."""
    cwd = Path(start or os.getcwd()).expanduser().resolve()
    if cwd.is_file():
        cwd = cwd.parent
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        boundary = Path(proc.stdout.strip()).resolve() if proc.returncode == 0 and proc.stdout.strip() else cwd
    except (OSError, subprocess.TimeoutExpired):
        boundary = cwd
    if not cwd.is_relative_to(boundary):
        boundary = cwd

    cur = cwd
    while cur.is_relative_to(boundary):
        if (cur / DEFAULT_DIR / DEFAULT_DB_NAME).is_file():
            return cur
        if (cur / LEGACY_DIR / LEGACY_DB_NAME).is_file():
            return cur
        if cur == boundary:
            break
        cur = cur.parent
    return boundary


def default_db_path(workspace_root: Path) -> Path:
    root = workspace_root.expanduser().resolve()
    db_dir = root / DEFAULT_DIR
    db_path = db_dir / DEFAULT_DB_NAME
    if db_dir.is_symlink() or db_path.is_symlink():
        raise WorkspaceBoundaryError("Folio ledger path must not be a symlink")
    resolved = db_path.resolve(strict=False)
    if not resolved.is_relative_to(root):
        raise WorkspaceBoundaryError("Folio database must stay inside the workspace root")
    return db_path


def _extract_tokens(text: str) -> set[str]:
    lowered = text.lower()
    latin = {t for t in re.findall(r"[a-z0-9][a-z0-9_\-\.]{2,}", lowered) if t not in STOPWORDS}
    cjk = {t for t in re.findall(r"[\u4e00-\u9fff]{2,}", text) if t not in STOPWORDS}
    return latin | cjk


def _collect_string_values(node: Any) -> list[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, list):
        out: list[str] = []
        for item in node:
            out.extend(_collect_string_values(item))
        return out
    if isinstance(node, dict):
        out = []
        for v in node.values():
            out.extend(_collect_string_values(v))
        return out
    return []


def _matches_query(haystack: str, query: str) -> bool:
    terms = [t.strip() for t in re.split(r"\s+", query.strip()) if t.strip()]
    if not terms:
        return False
    lower_hay = haystack.lower()
    for term in terms:
        if any("\u4e00" <= ch <= "\u9fff" or "\u3040" <= ch <= "\u30ff" or "\uac00" <= ch <= "\ud7af" for ch in term):
            if term not in haystack:
                return False
        else:
            if term.lower() not in lower_hay:
                return False
    return True


@dataclass(frozen=True)
class EventRecord:
    id: str
    seq: int
    session_id: str
    harness: str
    model: str | None
    event_type: str
    payload: dict[str, Any]
    occurred_at: str
    prev_hash: str
    row_hash: str


class FolioStore:
    """Single source of truth for a workspace's Folio ledger."""

    def __init__(self, db_path: Path | str):
        raw = Path(db_path).expanduser()
        if raw.is_symlink() or raw.parent.is_symlink():
            raise WorkspaceBoundaryError("Folio database or its parent directory must not be a symlink")
        self.db_path = raw.resolve(strict=False)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Explicit transaction management (`isolation_level=None`) so every write
        # transaction uses `BEGIN IMMEDIATE`, preventing DEFERRED TOCTOU races.
        self.conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_SQL)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> FolioStore:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    @contextmanager
    def write_tx(self) -> Iterator[None]:
        """Acquire SQLite IMMEDIATE write lock before reading state."""
        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.execute("COMMIT")
        except Exception:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

    # ------------------------------------------------------------------
    # Project lifecycle & legacy migration
    # ------------------------------------------------------------------
    def is_initialized(self) -> bool:
        row = self.conn.execute("SELECT id FROM project WHERE id = 1").fetchone()
        return row is not None

    def init_project(
        self,
        workspace_root: Path | str,
        *,
        name: str | None = None,
        ceremony_level: str = "balanced",
        migrate_legacy: bool = True,
        exclude_git: bool = True,
    ) -> dict[str, Any]:
        if ceremony_level not in VALID_CEREMONY:
            raise ValueError(f"ceremony_level must be one of {VALID_CEREMONY}")
        root = Path(workspace_root).expanduser().resolve()
        with self.write_tx():
            existing = self.conn.execute("SELECT * FROM project WHERE id = 1").fetchone()
            if existing is not None:
                stored_root = Path(existing["workspace_root"]).resolve()
                if stored_root != root:
                    raise WorkspaceBoundaryError(
                        f"ledger belongs to {stored_root}, refusing access from {root}"
                    )
                return dict(existing)

            project_name = (name or root.name or "Folio project").strip()
            now = utc_now()
            self.conn.execute(
                "INSERT INTO project (id, name, workspace_root, ceremony_level, schema_version, created_at) "
                "VALUES (1, ?, ?, ?, ?, ?)",
                (project_name, str(root), ceremony_level, SCHEMA_VERSION, now),
            )

        git_excluded = ensure_git_local_exclude(root) if exclude_git else False
        migrated: dict[str, int] | None = None
        legacy_db = root / LEGACY_DIR / LEGACY_DB_NAME
        if migrate_legacy and legacy_db.is_file():
            migrated = self.migrate_from_noname(legacy_db)
        proj = self.project()
        if migrated:
            proj["migrated_from_noname"] = migrated
        if git_excluded:
            proj["git_exclude_added"] = True
        return proj

    def project(self) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM project WHERE id = 1").fetchone()
        if row is None:
            raise ValueError("Folio project is not initialized; run `folio init` first")
        return dict(row)

    def set_ceremony(self, level: str) -> dict[str, Any]:
        if level not in VALID_CEREMONY:
            raise ValueError(f"ceremony_level must be one of {VALID_CEREMONY}")
        self.project()
        with self.write_tx():
            self.conn.execute("UPDATE project SET ceremony_level = ? WHERE id = 1", (level,))
        return self.project()

    def migrate_from_noname(self, legacy_db_path: Path | str) -> dict[str, int]:
        """Losslessly import legacy .noname/harness.db records without modifying the legacy file."""
        src_path = Path(legacy_db_path).expanduser().resolve()
        if not src_path.is_file():
            return {"events": 0, "entries": 0, "taste": 0}
        counts = {"events": 0, "entries": 0, "taste": 0}
        try:
            with closing(sqlite3.connect(src_path.as_uri() + "?mode=ro", uri=True)) as src:
                src.row_factory = sqlite3.Row
                tables = {
                    row["name"]
                    for row in src.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                ev_map: dict[str, str] = {}
                if "session_events" in tables:
                    for row in src.execute(
                        "SELECT id, session_id, event_type, payload_json, occurred_at "
                        "FROM session_events ORDER BY rowid ASC"
                    ).fetchall():
                        try:
                            payload = json.loads(row["payload_json"])
                        except Exception:
                            payload = {"raw": str(row["payload_json"])}
                        ev = self.append_event(
                            session_id=row["session_id"] or "migrated",
                            event_type=row["event_type"] or "legacy.event",
                            payload={**payload, "migrated_from": row["id"]},
                            harness="noname-legacy",
                            occurred_at=row["occurred_at"],
                        )
                        ev_map[row["id"]] = ev.id
                        counts["events"] += 1

                if "durable_state" in tables:
                    for row in src.execute(
                        "SELECT id, layer, logical_key, content_json, source_event_ids_json, "
                        "reviewer_id, created_at FROM durable_state WHERE status = 'active'"
                    ).fetchall():
                        kind = "canon" if row["layer"] == "high" else "task"
                        try:
                            content = json.loads(row["content_json"])
                        except Exception:
                            content = {"text": str(row["content_json"])}
                        src_ids = []
                        try:
                            raw_ids = json.loads(row["source_event_ids_json"] or "[]")
                            src_ids = [ev_map[i] for i in raw_ids if i in ev_map]
                        except Exception:
                            src_ids = []
                        text = content.get("text") if isinstance(content, dict) else str(content)
                        body = (
                            {
                                "decision": text or row["logical_key"],
                                "rationale": content.get("reason", "Migrated from NoName ledger")
                                if isinstance(content, dict)
                                else "Migrated from NoName ledger",
                                "legacy_id": row["id"],
                            }
                            if kind == "canon"
                            else {
                                "objective": text or row["logical_key"],
                                "next_step": (content.get("next_step") or content.get("next") or "")
                                if isinstance(content, dict)
                                else "",
                                "legacy_id": row["id"],
                            }
                        )
                        self.propose_entry(
                            kind=kind,
                            logical_key=row["logical_key"],
                            title=str(text or row["logical_key"])[:120],
                            body=body,
                            source_event_ids=src_ids,
                            proposed_by="migration",
                            harness="noname-legacy",
                            auto_accept=True,
                            reviewer_id=row["reviewer_id"] or "noname-migration",
                            review_reason="Migrated active state from legacy .noname/harness.db",
                        )
                        counts["entries"] += 1

                if "taste_records" in tables:
                    for row in src.execute(
                        "SELECT id, track, content_json, status, created_at "
                        "FROM taste_records WHERE status IN ('active', 'candidate')"
                    ).fetchall():
                        try:
                            content = json.loads(row["content_json"])
                        except Exception:
                            content = {"raw": str(row["content_json"])}
                        now = row["created_at"] or utc_now()
                        with self.write_tx():
                            self.conn.execute(
                                "INSERT OR IGNORE INTO project_taste "
                                "(id, logical_key, version, track, kind, status, content_json, "
                                "source_event_ids_json, actor_id, reason, created_at, updated_at) "
                                "VALUES (?, ?, 1, ?, 'judgment', ?, ?, '[]', 'noname-migration', "
                                "'Migrated from legacy NoName ledger', ?, ?)",
                                (
                                    make_id("tst"),
                                    f"legacy-{row['id']}",
                                    row["track"] if row["track"] in ("authored", "adopted") else "authored",
                                    row["status"],
                                    canonical_json(content),
                                    now,
                                    now,
                                ),
                            )
                        counts["taste"] += 1
        except sqlite3.Error:
            return counts
        return counts

    # ------------------------------------------------------------------
    # Content-addressed gzipped blob offloading & safe path guards
    # ------------------------------------------------------------------
    @property
    def folio_dir(self) -> Path:
        return self.db_path.parent

    @property
    def blobs_dir(self) -> Path:
        return self.folio_dir / "blobs"

    @property
    def archives_dir(self) -> Path:
        return self.folio_dir / "archives"

    def resolve_archive_path(self, file_relpath: str) -> Path:
        """Safely resolve a cold-archive relative path inside .folio/archives/ (no traversal or symlinks)."""
        rel = Path(file_relpath)
        if rel.is_absolute() or ".." in rel.parts:
            raise WorkspaceBoundaryError(f"invalid archive path: {file_relpath}")
        candidate = self.folio_dir / rel
        if candidate.is_symlink():
            raise WorkspaceBoundaryError(f"archive path must not be a symlink: {file_relpath}")
        resolved = candidate.resolve(strict=False)
        archives_root = self.archives_dir.resolve(strict=False)
        if not resolved.is_relative_to(archives_root):
            raise WorkspaceBoundaryError(f"archive path escapes archives directory: {file_relpath}")
        return resolved

    def write_blob(self, text: str) -> dict[str, Any]:
        """Store large text once as a deduplicated gzipped blob inside .folio/blobs/."""
        raw = text.encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        subdir = self.blobs_dir / digest[:2]
        subdir.mkdir(parents=True, exist_ok=True)
        blob_path = subdir / f"{digest}.txt.gz"
        if not blob_path.exists():
            compressed = gzip.compress(raw, compresslevel=6)
            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(dir=subdir, prefix=".blob-", delete=False) as tf:
                    tmp_path = Path(tf.name)
                    tf.write(compressed)
                    tf.flush()
                os.replace(tmp_path, blob_path)
            finally:
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)
        return {
            "blob_sha256": digest,
            "original_chars": len(text),
            "original_bytes": len(raw),
            "compressed_bytes": blob_path.stat().st_size,
        }

    def read_blob(self, sha256: str) -> str | None:
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError("invalid blob sha256")
        blob_path = self.blobs_dir / sha256[:2] / f"{sha256}.txt.gz"
        if blob_path.is_symlink():
            raise WorkspaceBoundaryError("blob path must not be a symlink")
        resolved = blob_path.resolve(strict=False)
        if not resolved.is_relative_to(self.blobs_dir.resolve(strict=False)):
            raise WorkspaceBoundaryError("blob path escapes blobs directory")
        if not resolved.is_file():
            return None
        try:
            raw = gzip.decompress(resolved.read_bytes())
            if hashlib.sha256(raw).hexdigest() != sha256:
                raise ValueError(f"corrupted blob digest mismatch: {sha256}")
            return raw.decode("utf-8")
        except (OSError, gzip.BadGzipFile, EOFError, zlib.error, UnicodeDecodeError) as exc:
            raise ValueError(f"corrupted blob {sha256}: {exc}") from exc

    def _compact_payload(self, payload: dict[str, Any], *, store_blobs: bool = True) -> dict[str, Any]:
        """Keep SQLite rows lean: offload oversized strings (> INLINE_TEXT_LIMIT) to gzipped blobs."""
        compacted: dict[str, Any] = {}
        for k, v in payload.items():
            if isinstance(v, str) and len(v) > INLINE_TEXT_LIMIT:
                preview = v[:PREVIEW_CHARS].rstrip() + " …"
                meta: dict[str, Any] = {
                    "_compacted": True,
                    "preview": preview,
                    "original_chars": len(v),
                }
                if store_blobs:
                    blob = self.write_blob(v)
                    meta["blob_sha256"] = blob["blob_sha256"]
                    meta["compressed_bytes"] = blob["compressed_bytes"]
                compacted[k] = meta
            else:
                compacted[k] = v
        return compacted

    # ------------------------------------------------------------------
    # Append-only evidence events + hash chain
    # ------------------------------------------------------------------
    def append_event(
        self,
        session_id: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        harness: str = "cli",
        model: str | None = None,
        occurred_at: str | None = None,
        store_blobs: bool = True,
    ) -> EventRecord:
        self.project()
        if not session_id or not session_id.strip():
            raise ValueError("session_id cannot be empty")
        if not event_type or not event_type.strip():
            raise ValueError("event_type cannot be empty")
        if not isinstance(payload, dict):
            raise TypeError("event payload must be a dict")

        now = occurred_at or utc_now()
        event_id = make_id("evt")
        lean_payload = self._compact_payload(payload, store_blobs=store_blobs)
        payload_json = canonical_json(lean_payload)

        with self.write_tx():
            last = self.conn.execute(
                "SELECT row_hash FROM events ORDER BY rowid_seq DESC LIMIT 1"
            ).fetchone()
            if last:
                prev_hash = last["row_hash"]
            else:
                last_arch = self.conn.execute(
                    "SELECT last_row_hash FROM archive_batches ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
                prev_hash = last_arch["last_row_hash"] if last_arch else "GENESIS"
            seq_row = self.conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS s FROM events WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            seq = int(seq_row["s"]) + 1
            row_hash = compute_event_hash(
                event_id=event_id,
                seq=seq,
                session_id=session_id,
                harness=harness,
                model=model,
                event_type=event_type,
                payload_json=payload_json,
                occurred_at=now,
                prev_hash=prev_hash,
            )
            self.conn.execute(
                "INSERT INTO events (id, seq, session_id, harness, model, event_type, "
                "payload_json, occurred_at, prev_hash, row_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (event_id, seq, session_id, harness, model, event_type, payload_json, now, prev_hash, row_hash),
            )
        return EventRecord(
            id=event_id,
            seq=seq,
            session_id=session_id,
            harness=harness,
            model=model,
            event_type=event_type,
            payload=lean_payload,
            occurred_at=now,
            prev_hash=prev_hash,
            row_hash=row_hash,
        )

    def list_events(
        self,
        *,
        session_id: str | None = None,
        event_type: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM events WHERE 1=1"
        params: list[Any] = []
        if session_id:
            sql += " AND session_id = ?"
            params.append(session_id)
        if event_type:
            sql += " AND event_type = ?"
            params.append(event_type)
        sql += " ORDER BY rowid_seq DESC LIMIT ?"
        params.append(max(1, min(limit, 1000)))
        rows = self.conn.execute(sql, params).fetchall()
        return [self._decode_event(r) for r in rows]

    def _event_exists_in_archives(self, event_ids: set[str]) -> set[str]:
        found: set[str] = set()
        if not event_ids:
            return found
        batches = self.conn.execute("SELECT file_relpath FROM archive_batches ORDER BY rowid DESC").fetchall()
        for b in batches:
            try:
                p = self.resolve_archive_path(b["file_relpath"])
                if not p.is_file():
                    continue
                raw = gzip.decompress(p.read_bytes()).decode("utf-8")
                for line in raw.splitlines():
                    if not line.strip():
                        continue
                    eid = json.loads(line).get("id")
                    if eid in event_ids:
                        found.add(eid)
                        if found == event_ids:
                            return found
            except Exception:
                continue
        return found

    def check_event_ids(self, event_ids: Sequence[str]) -> list[str]:
        clean = [eid.strip() for eid in event_ids if eid and eid.strip()]
        if not clean:
            return []
        placeholders = ",".join("?" for _ in clean)
        found = {
            row["id"]
            for row in self.conn.execute(
                f"SELECT id FROM events WHERE id IN ({placeholders})", clean
            ).fetchall()
        }
        missing = [eid for eid in clean if eid not in found]
        if missing:
            archived_found = self._event_exists_in_archives(set(missing))
            missing = [eid for eid in missing if eid not in archived_found]
        if missing:
            raise ValueError(f"unknown source event id(s): {', '.join(missing)}")
        return clean

    def verify_integrity(self, *, verify_archives: bool = True) -> dict[str, Any]:
        batches = self.conn.execute("SELECT * FROM archive_batches ORDER BY rowid ASC").fetchall()
        mismatches: list[dict[str, Any]] = []
        expected_prev = "GENESIS"
        archived_events = 0

        for batch in batches:
            archived_events += int(batch["event_count"])
            if batch["first_prev_hash"] != expected_prev:
                mismatches.append(
                    {
                        "batch_id": batch["id"],
                        "reason": "archive batch prev_hash chain break",
                        "expected": expected_prev,
                        "actual": batch["first_prev_hash"],
                    }
                )
            if verify_archives:
                try:
                    arch_path = self.resolve_archive_path(batch["file_relpath"])
                except WorkspaceBoundaryError as exc:
                    mismatches.append({"batch_id": batch["id"], "reason": str(exc)})
                    expected_prev = batch["last_row_hash"]
                    continue
                if not arch_path.is_file():
                    mismatches.append(
                        {
                            "batch_id": batch["id"],
                            "reason": "archive file missing",
                            "path": batch["file_relpath"],
                        }
                    )
                else:
                    actual_sha = hashlib.sha256(arch_path.read_bytes()).hexdigest()
                    if actual_sha != batch["file_sha256"]:
                        mismatches.append(
                            {
                                "batch_id": batch["id"],
                                "reason": "archive file sha256 mismatch",
                                "expected": batch["file_sha256"],
                                "actual": actual_sha,
                            }
                        )
            expected_prev = batch["last_row_hash"]

        rows = self.conn.execute("SELECT * FROM events ORDER BY rowid_seq ASC").fetchall()
        for row in rows:
            if row["prev_hash"] != expected_prev:
                mismatches.append(
                    {
                        "event_id": row["id"],
                        "reason": "prev_hash chain break",
                        "expected": expected_prev,
                        "actual": row["prev_hash"],
                    }
                )
            computed = compute_event_hash(
                event_id=row["id"],
                seq=row["seq"],
                session_id=row["session_id"],
                harness=row["harness"],
                model=row["model"],
                event_type=row["event_type"],
                payload_json=row["payload_json"],
                occurred_at=row["occurred_at"],
                prev_hash=row["prev_hash"],
            )
            if computed != row["row_hash"]:
                mismatches.append(
                    {
                        "event_id": row["id"],
                        "reason": "row_hash mismatch",
                        "expected": computed,
                        "actual": row["row_hash"],
                    }
                )
            expected_prev = row["row_hash"]
        return {
            "ok": len(mismatches) == 0,
            "checked_events": len(rows),
            "archived_events": archived_events,
            "archive_batches": len(batches),
            "mismatches": mismatches,
            "database": str(self.db_path),
        }

    def storage_stats(self) -> dict[str, Any]:
        """Report live SQLite, WAL, blob, and cold-archive disk usage."""
        db_bytes = self.db_path.stat().st_size if self.db_path.is_file() else 0
        wal_path = Path(str(self.db_path) + "-wal")
        wal_bytes = wal_path.stat().st_size if wal_path.is_file() else 0

        blob_count = 0
        blob_bytes = 0
        if self.blobs_dir.is_dir():
            for p in self.blobs_dir.rglob("*.txt.gz"):
                if p.is_file() and not p.is_symlink():
                    blob_count += 1
                    blob_bytes += p.stat().st_size

        archive_count = 0
        archive_bytes = 0
        if self.archives_dir.is_dir():
            for p in self.archives_dir.glob("*.jsonl.gz"):
                if p.is_file() and not p.is_symlink():
                    archive_count += 1
                    archive_bytes += p.stat().st_size

        live_events = int(self.conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"])
        archived_events = int(
            self.conn.execute("SELECT COALESCE(SUM(event_count), 0) AS n FROM archive_batches").fetchone()["n"]
        )
        total_bytes = db_bytes + wal_bytes + blob_bytes + archive_bytes
        suggest_tidy = live_events > 500 or (db_bytes + wal_bytes) > 5 * 1024 * 1024
        return {
            "live_db_bytes": db_bytes,
            "wal_bytes": wal_bytes,
            "blob_count": blob_count,
            "blob_bytes": blob_bytes,
            "archive_batches": archive_count,
            "archive_bytes": archive_bytes,
            "total_bytes": total_bytes,
            "live_events": live_events,
            "archived_events": archived_events,
            "suggest_tidy": suggest_tidy,
        }

    # ------------------------------------------------------------------
    # Unified Versioned Memory: Canon, Specs, and Tasks
    # ------------------------------------------------------------------
    def propose_entry(
        self,
        *,
        kind: str,
        logical_key: str,
        title: str,
        body: dict[str, Any],
        source_event_ids: Sequence[str] = (),
        proposed_by: str = "agent",
        harness: str = "cli",
        model: str | None = None,
        auto_accept: bool = False,
        reviewer_id: str | None = None,
        review_reason: str | None = None,
    ) -> dict[str, Any]:
        proj = self.project()
        if kind not in VALID_KINDS:
            raise ValueError(f"kind must be one of {VALID_KINDS}")
        key = logical_key.strip()
        if not key:
            raise ValueError("logical_key cannot be empty")
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("title cannot be empty")
        if not isinstance(body, dict) or not body:
            raise ValueError("body must be a non-empty dict")
        verified_sources = self.check_event_ids(source_event_ids)

        ceremony = proj["ceremony_level"]
        effective_auto = auto_accept or (kind == "task" and ceremony in ("light", "balanced"))

        body_json = canonical_json(body)
        now = utc_now()

        with self.write_tx():
            active_head = self.conn.execute(
                "SELECT * FROM entries WHERE kind = ? AND logical_key = ? AND status IN ('active', 'approved', 'in_progress') "
                "ORDER BY version DESC LIMIT 1",
                (kind, key),
            ).fetchone()
            pending_head = self.conn.execute(
                "SELECT * FROM entries WHERE kind = ? AND logical_key = ? AND status = 'proposed' "
                "ORDER BY version DESC LIMIT 1",
                (kind, key),
            ).fetchone()

            if pending_head and pending_head["body_json"] == body_json and pending_head["title"] == clean_title:
                decoded = self._decode_entry(pending_head)
                decoded["dedup"] = "already_pending"
                return decoded

            if (
                not pending_head
                and active_head
                and active_head["body_json"] == body_json
                and active_head["title"] == clean_title
            ):
                decoded = self._decode_entry(active_head)
                decoded["dedup"] = "unchanged"
                return decoded

            max_ver_row = self.conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM entries WHERE kind = ? AND logical_key = ?",
                (kind, key),
            ).fetchone()
            next_version = int(max_ver_row["v"]) + 1
            entry_id = make_id("ent")
            supersedes_id = active_head["id"] if active_head else None

            if effective_auto:
                initial_status = "approved" if kind == "spec" else "active"
                if active_head and kind in ("canon", "task"):
                    self.conn.execute(
                        "UPDATE entries SET status = 'superseded' WHERE id = ?",
                        (active_head["id"],),
                    )
                if active_head and kind == "spec":
                    self.conn.execute(
                        "UPDATE entries SET status = 'archived' WHERE id = ?",
                        (active_head["id"],),
                    )
                self.conn.execute(
                    "INSERT INTO entries (id, kind, logical_key, version, status, title, body_json, "
                    "source_event_ids_json, proposed_by, reviewed_by, review_reason, supersedes_id, "
                    "harness, model, created_at, reviewed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        entry_id,
                        kind,
                        key,
                        next_version,
                        initial_status,
                        clean_title,
                        body_json,
                        canonical_json(verified_sources),
                        proposed_by,
                        reviewer_id or (proposed_by if kind == "task" else "user"),
                        review_reason or ("Auto-committed task checkpoint" if kind == "task" else "Authored directly by user"),
                        supersedes_id,
                        harness,
                        model,
                        now,
                        now,
                    ),
                )
            else:
                self.conn.execute(
                    "INSERT INTO entries (id, kind, logical_key, version, status, title, body_json, "
                    "source_event_ids_json, proposed_by, supersedes_id, harness, model, created_at) "
                    "VALUES (?, ?, ?, ?, 'proposed', ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        entry_id,
                        kind,
                        key,
                        next_version,
                        clean_title,
                        body_json,
                        canonical_json(verified_sources),
                        proposed_by,
                        supersedes_id,
                        harness,
                        model,
                        now,
                    ),
                )

        return self.get_entry(entry_id)

    def review_entry(
        self,
        entry_id: str,
        *,
        action: str,
        reviewer_id: str = "user",
        reason: str | None = None,
        edited_title: str | None = None,
        edited_body: dict[str, Any] | None = None,
        next_status: str | None = None,
    ) -> dict[str, Any]:
        """Review a proposal or transition/deprecate an existing entry with full audit trail."""
        self.project()
        valid_actions = ("accept", "reject", "defer", "edit", "transition", "deprecate")
        if action not in valid_actions:
            raise ValueError(f"action must be one of {valid_actions}")
        if not reviewer_id or not reviewer_id.strip():
            raise ValueError("reviewer_id cannot be empty")

        now = utc_now()
        resulting_id = entry_id

        with self.write_tx():
            row = self.conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
            if row is None:
                raise ValueError(f"entry not found: {entry_id}")
            kind = row["kind"]
            key = row["logical_key"]
            current_status = row["status"]

            if action == "accept":
                if current_status not in PENDING_STATUSES:
                    raise ValueError(f"cannot accept entry in status '{current_status}'")
                target_status = "approved" if kind == "spec" else "active"
                prior = self.conn.execute(
                    "SELECT id FROM entries WHERE kind = ? AND logical_key = ? "
                    "AND status IN ('active', 'approved', 'in_progress') AND id != ?",
                    (kind, key, entry_id),
                ).fetchall()
                prior_next = "archived" if kind == "spec" else "superseded"
                for p in prior:
                    self.conn.execute("UPDATE entries SET status = ? WHERE id = ?", (prior_next, p["id"]))
                self.conn.execute(
                    "UPDATE entries SET status = ?, reviewed_by = ?, review_reason = ?, reviewed_at = ? "
                    "WHERE id = ?",
                    (target_status, reviewer_id, reason, now, entry_id),
                )
            elif action in ("reject", "defer"):
                if current_status not in PENDING_STATUSES:
                    raise ValueError(f"cannot {action} entry in status '{current_status}'")
                target_status = "rejected" if action == "reject" else "deferred"
                self.conn.execute(
                    "UPDATE entries SET status = ?, reviewed_by = ?, review_reason = ?, reviewed_at = ? "
                    "WHERE id = ?",
                    (target_status, reviewer_id, reason, now, entry_id),
                )
            elif action == "edit":
                if edited_body is None and edited_title is None:
                    raise ValueError("edit requires edited_title or edited_body")
                new_title = (edited_title or row["title"]).strip()
                new_body = edited_body if edited_body is not None else json.loads(row["body_json"])
                if not new_title or not isinstance(new_body, dict) or not new_body:
                    raise ValueError("edited title and body must be non-empty")
                max_ver = self.conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS v FROM entries WHERE kind = ? AND logical_key = ?",
                    (kind, key),
                ).fetchone()["v"]
                prior = self.conn.execute(
                    "SELECT id FROM entries WHERE kind = ? AND logical_key = ? "
                    "AND status IN ('active', 'approved', 'in_progress', 'proposed', 'deferred')",
                    (kind, key),
                ).fetchall()
                prior_next = "archived" if kind == "spec" else "superseded"
                for p in prior:
                    self.conn.execute("UPDATE entries SET status = ? WHERE id = ?", (prior_next, p["id"]))
                resulting_id = make_id("ent")
                target_status = "approved" if kind == "spec" else "active"
                self.conn.execute(
                    "INSERT INTO entries (id, kind, logical_key, version, status, title, body_json, "
                    "source_event_ids_json, proposed_by, reviewed_by, review_reason, supersedes_id, "
                    "harness, model, created_at, reviewed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        resulting_id,
                        kind,
                        key,
                        int(max_ver) + 1,
                        target_status,
                        new_title,
                        canonical_json(new_body),
                        row["source_event_ids_json"],
                        row["proposed_by"],
                        reviewer_id,
                        reason or "Edited during review",
                        entry_id,
                        row["harness"],
                        row["model"],
                        now,
                        now,
                    ),
                )
            elif action == "transition":
                if not next_status or next_status not in VALID_STATUSES[kind]:
                    raise ValueError(f"invalid target status '{next_status}' for kind '{kind}'")
                self.conn.execute(
                    "UPDATE entries SET status = ?, reviewed_by = ?, review_reason = ?, reviewed_at = ? "
                    "WHERE id = ?",
                    (next_status, reviewer_id, reason, now, entry_id),
                )
            elif action == "deprecate":
                target_status = "deprecated" if kind == "canon" else ("archived" if kind == "spec" else "done")
                self.conn.execute(
                    "UPDATE entries SET status = ?, reviewed_by = ?, review_reason = ?, reviewed_at = ? "
                    "WHERE id = ?",
                    (target_status, reviewer_id, reason or "Sunset / deprecated", now, entry_id),
                )

            self.conn.execute(
                "INSERT INTO entry_reviews (id, entry_id, action, reviewer_id, reason, resulting_entry_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (make_id("rev"), entry_id, action, reviewer_id, reason, resulting_id, now),
            )

        return self.get_entry(resulting_id)

    def get_entry(self, entry_id: str) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
        if row is None:
            raise ValueError(f"entry not found: {entry_id}")
        return self._decode_entry(row)

    def list_entries(
        self,
        *,
        kind: str | None = None,
        status: str | Sequence[str] | None = None,
        logical_key: str | None = None,
        active_only: bool = False,
        pending_only: bool = False,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM entries WHERE 1=1"
        params: list[Any] = []
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        if logical_key:
            sql += " AND logical_key = ?"
            params.append(logical_key)
        if active_only:
            sql += " AND status IN ('active', 'approved', 'in_progress')"
        elif pending_only:
            sql += " AND status IN ('proposed', 'deferred')"
        elif status is not None:
            if isinstance(status, str):
                sql += " AND status = ?"
                params.append(status)
            else:
                placeholders = ",".join("?" for _ in status)
                sql += f" AND status IN ({placeholders})"
                params.extend(status)
        sql += " ORDER BY created_at DESC, version DESC LIMIT ?"
        params.append(max(1, min(limit, 1000)))
        rows = self.conn.execute(sql, params).fetchall()
        return [self._decode_entry(r) for r in rows]

    def canon_version(self) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM entries WHERE kind = 'canon' AND status IN ('active', 'superseded', 'deprecated')"
        ).fetchone()
        return int(row["n"])

    # ------------------------------------------------------------------
    # Multi-agent append-only injections (Principle 1.3 & §7)
    # ------------------------------------------------------------------
    def add_injection(
        self,
        *,
        session_id: str,
        source_agent: str,
        summary: str,
        run_id: str | None = None,
        harness: str = "cli",
        model: str | None = None,
        artifacts: Sequence[str] = (),
        open_questions: Sequence[str] = (),
        do_not_do: Sequence[str] = (),
        confidence: float = 0.8,
        related_canon_keys: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Append a structured subagent/collaborator injection without mutating Canon or Task."""
        self.project()
        if not source_agent.strip():
            raise ValueError("source_agent cannot be empty")
        if not summary.strip():
            raise ValueError("summary cannot be empty")
        conf = max(0.0, min(1.0, float(confidence)))
        inj_id = make_id("inj")
        rid = (run_id or make_id("run")).strip()
        now = utc_now()

        active_canon = self.list_entries(kind="canon", active_only=True)
        conflicts: list[dict[str, Any]] = []
        inj_text = " ".join([summary, *do_not_do, *open_questions])
        inj_tokens = _extract_tokens(inj_text)
        explicit_keys = {k.strip() for k in related_canon_keys if k and k.strip()}

        tension = bool(
            re.search(
                r"\b(replace|instead|conflict|override|drop|remove|switch|avoid|do not|deprecated|stateful|migrate away)\b"
                r"|替换|改用|冲突|覆盖|放弃|不要|相反|违背",
                inj_text,
                re.IGNORECASE,
            )
        )

        for canon in active_canon:
            canon_key = canon["logical_key"]
            # Extract tokens ONLY from human values, never JSON key names or booleans
            canon_values = [canon_key, canon["title"], *_collect_string_values(canon["body"])]
            canon_tokens = _extract_tokens(" ".join(canon_values))
            overlap = sorted(inj_tokens & canon_tokens)

            is_conflict = (
                canon_key in explicit_keys
                or (tension and len(overlap) >= 1)
                or (bool(canon["body"].get("non_negotiable")) and len(overlap) >= 2)
            )
            if is_conflict:
                conflicts.append(
                    {
                        "canon_id": canon["id"],
                        "canon_key": canon_key,
                        "canon_title": canon["title"],
                        "canon_version": canon["version"],
                        "matched_terms": overlap[:6],
                        "reason": (
                            "explicitly references active Canon key"
                            if canon_key in explicit_keys
                            else "touches active Canon with potential tension — adjudicate explicitly"
                        ),
                    }
                )

        with self.write_tx():
            self.conn.execute(
                "INSERT INTO injections (id, session_id, source_agent, run_id, harness, model, "
                "summary, artifacts_json, open_questions_json, do_not_do_json, confidence, "
                "conflicts_json, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)",
                (
                    inj_id,
                    session_id or "default",
                    source_agent.strip(),
                    rid,
                    harness,
                    model,
                    summary.strip(),
                    canonical_json([a for a in artifacts if str(a).strip()]),
                    canonical_json([q for q in open_questions if str(q).strip()]),
                    canonical_json([d for d in do_not_do if str(d).strip()]),
                    conf,
                    canonical_json(conflicts),
                    now,
                ),
            )
        self.append_event(
            session_id=session_id or "default",
            event_type="injection.added",
            payload={
                "injection_id": inj_id,
                "source_agent": source_agent.strip(),
                "conflicts": len(conflicts),
            },
            harness=harness,
            model=model,
        )
        return self.get_injection(inj_id)

    def resolve_injection(
        self, injection_id: str, *, status: str = "resolved", note: str | None = None
    ) -> dict[str, Any]:
        if status not in ("resolved", "dismissed"):
            raise ValueError("status must be 'resolved' or 'dismissed'")
        now = utc_now()
        with self.write_tx():
            cur = self.conn.execute(
                "UPDATE injections SET status = ?, resolution_note = ?, resolved_at = ? WHERE id = ?",
                (status, note, now, injection_id),
            )
            if cur.rowcount == 0:
                raise ValueError(f"injection not found: {injection_id}")
        return self.get_injection(injection_id)

    def get_injection(self, injection_id: str) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM injections WHERE id = ?", (injection_id,)).fetchone()
        if row is None:
            raise ValueError(f"injection not found: {injection_id}")
        return self._decode_injection(row)

    def list_injections(self, *, active_only: bool = True, limit: int = 50) -> list[dict[str, Any]]:
        sql = "SELECT * FROM injections"
        params: list[Any] = []
        if active_only:
            sql += " WHERE status = 'active'"
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(limit, 500)))
        return [self._decode_injection(r) for r in self.conn.execute(sql, params).fetchall()]

    # ------------------------------------------------------------------
    # Rebirth packages & Route decisions
    # ------------------------------------------------------------------
    def save_rebirth_package(
        self,
        *,
        session_id: str,
        harness: str,
        model: str | None,
        task: str,
        git_head: str | None,
        git_branch: str | None,
        diff: dict[str, Any],
        package: dict[str, Any],
        fidelity_score: float,
        fidelity_report: dict[str, Any],
    ) -> dict[str, Any]:
        self.project()
        now = utc_now()
        with self.write_tx():
            ver_row = self.conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM rebirth_packages"
            ).fetchone()
            version = int(ver_row["v"]) + 1
            pkg_id = f"pkg_v{version}"
            self.conn.execute(
                "INSERT INTO rebirth_packages (id, version, session_id, harness, model, task, "
                "git_head, git_branch, diff_json, package_json, fidelity_score, fidelity_report_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    pkg_id,
                    version,
                    session_id,
                    harness,
                    model,
                    task,
                    git_head,
                    git_branch,
                    canonical_json(diff),
                    canonical_json(package),
                    float(fidelity_score),
                    canonical_json(fidelity_report),
                    now,
                ),
            )
        self.append_event(
            session_id=session_id,
            event_type="rebirth.committed",
            payload={
                "package_id": pkg_id,
                "version": version,
                "fidelity_score": fidelity_score,
                "git_head": git_head,
            },
            harness=harness,
            model=model,
        )
        row = self.conn.execute("SELECT * FROM rebirth_packages WHERE id = ?", (pkg_id,)).fetchone()
        assert row is not None
        return self._decode_rebirth(row)

    def latest_rebirth(self) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM rebirth_packages ORDER BY version DESC LIMIT 1"
        ).fetchone()
        return self._decode_rebirth(row) if row else None

    def list_rebirths(self, *, limit: int = 20, include_package: bool = True) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM rebirth_packages ORDER BY version DESC LIMIT ?",
            (max(1, min(limit, 200)),),
        ).fetchall()
        return [self._decode_rebirth(r, include_package=include_package) for r in rows]

    def record_route_decision(
        self,
        *,
        session_id: str,
        harness: str,
        route: str,
        reason: str,
        signals: dict[str, Any],
    ) -> dict[str, Any]:
        self.project()
        rid = make_id("rte")
        now = utc_now()
        with self.write_tx():
            self.conn.execute(
                "INSERT INTO route_decisions (id, session_id, harness, route, reason, signals_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (rid, session_id, harness, route, reason, canonical_json(signals), now),
            )
        return {
            "id": rid,
            "session_id": session_id,
            "harness": harness,
            "route": route,
            "reason": reason,
            "signals": signals,
            "created_at": now,
        }

    def list_route_decisions(self, *, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM route_decisions ORDER BY created_at DESC LIMIT ?",
            (max(1, min(limit, 200)),),
        ).fetchall()
        return [
            {
                "id": r["id"],
                "session_id": r["session_id"],
                "harness": r["harness"],
                "route": r["route"],
                "reason": r["reason"],
                "signals": json.loads(r["signals_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Search (ASCII + CJK substring)
    # ------------------------------------------------------------------
    def search(self, query: str, *, limit: int = 25) -> dict[str, Any]:
        q = query.strip()
        if not q:
            return {"query": q, "entries": [], "injections": [], "events": []}
        matched_entries: list[dict[str, Any]] = []
        for entry in self.list_entries(limit=500):
            hay = f"{entry['logical_key']} {entry['title']} {canonical_json(entry['body'])}"
            if _matches_query(hay, q):
                matched_entries.append(entry)
                if len(matched_entries) >= limit:
                    break

        matched_inj: list[dict[str, Any]] = []
        for inj in self.list_injections(active_only=False, limit=300):
            hay = f"{inj['source_agent']} {inj['summary']} {canonical_json(inj['do_not_do'])}"
            if _matches_query(hay, q):
                matched_inj.append(inj)
                if len(matched_inj) >= limit:
                    break

        matched_events: list[dict[str, Any]] = []
        for ev in self.list_events(limit=500):
            hay = f"{ev['event_type']} {ev['harness']} {canonical_json(ev['payload'])}"
            if _matches_query(hay, q):
                matched_events.append(ev)
                if len(matched_events) >= limit:
                    break

        return {
            "query": q,
            "entries": matched_entries,
            "injections": matched_inj,
            "events": matched_events,
        }

    # ------------------------------------------------------------------
    # Helpers / decoders
    # ------------------------------------------------------------------
    def last_activity(self) -> dict[str, Any] | None:
        """Return the latest meaningful checkpoint/rebirth/event for the Folio Pulse."""
        rebirth = self.latest_rebirth()
        task_list = self.list_entries(kind="task", active_only=True, limit=1)
        latest_task = task_list[0] if task_list else None
        ev_list = self.list_events(limit=10)
        latest_ev = next((e for e in ev_list if not e["event_type"].startswith("hook.session_start")), None)

        candidates: list[tuple[str, dict[str, Any]]] = []
        if rebirth:
            candidates.append(
                (
                    rebirth["created_at"],
                    {
                        "source": "rebirth",
                        "harness": rebirth["harness"],
                        "model": rebirth["model"],
                        "at": rebirth["created_at"],
                        "summary": rebirth["task"],
                        "package_id": rebirth["id"],
                    },
                )
            )
        if latest_task:
            body = latest_task["body"]
            summary = body.get("next_step") or body.get("objective") or latest_task["title"]
            candidates.append(
                (
                    latest_task["created_at"],
                    {
                        "source": "task",
                        "harness": latest_task["harness"],
                        "model": latest_task["model"],
                        "at": latest_task["created_at"],
                        "summary": summary,
                        "entry_id": latest_task["id"],
                    },
                )
            )
        if latest_ev:
            candidates.append(
                (
                    latest_ev["occurred_at"],
                    {
                        "source": "event",
                        "harness": latest_ev["harness"],
                        "model": latest_ev["model"],
                        "at": latest_ev["occurred_at"],
                        "summary": latest_ev["event_type"],
                        "event_id": latest_ev["id"],
                    },
                )
            )
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]

    @staticmethod
    def _decode_event(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "seq": row["seq"],
            "session_id": row["session_id"],
            "harness": row["harness"],
            "model": row["model"],
            "event_type": row["event_type"],
            "payload": json.loads(row["payload_json"]),
            "occurred_at": row["occurred_at"],
            "prev_hash": row["prev_hash"],
            "row_hash": row["row_hash"],
        }

    @staticmethod
    def _decode_entry(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "kind": row["kind"],
            "logical_key": row["logical_key"],
            "version": row["version"],
            "status": row["status"],
            "title": row["title"],
            "body": json.loads(row["body_json"]),
            "source_event_ids": json.loads(row["source_event_ids_json"]),
            "proposed_by": row["proposed_by"],
            "reviewed_by": row["reviewed_by"],
            "review_reason": row["review_reason"],
            "supersedes_id": row["supersedes_id"],
            "harness": row["harness"],
            "model": row["model"],
            "created_at": row["created_at"],
            "reviewed_at": row["reviewed_at"],
        }

    @staticmethod
    def _decode_injection(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "source_agent": row["source_agent"],
            "run_id": row["run_id"],
            "harness": row["harness"],
            "model": row["model"],
            "summary": row["summary"],
            "artifacts": json.loads(row["artifacts_json"]),
            "open_questions": json.loads(row["open_questions_json"]),
            "do_not_do": json.loads(row["do_not_do_json"]),
            "confidence": row["confidence"],
            "conflicts": json.loads(row["conflicts_json"]),
            "status": row["status"],
            "resolution_note": row["resolution_note"],
            "created_at": row["created_at"],
            "resolved_at": row["resolved_at"],
        }

    def _decode_rebirth(self, row: sqlite3.Row, *, include_package: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": row["id"],
            "version": row["version"],
            "session_id": row["session_id"],
            "harness": row["harness"],
            "model": row["model"],
            "task": row["task"],
            "git_head": row["git_head"],
            "git_branch": row["git_branch"],
            "diff": json.loads(row["diff_json"]),
            "fidelity_score": row["fidelity_score"],
            "fidelity_report": json.loads(row["fidelity_report_json"]),
            "created_at": row["created_at"],
        }
        if include_package:
            pkg_raw = json.loads(row["package_json"])
            if isinstance(pkg_raw, dict) and pkg_raw.get("_compacted") and pkg_raw.get("blob_sha256"):
                try:
                    blob_text = self.read_blob(pkg_raw["blob_sha256"])
                    out["package"] = json.loads(blob_text) if blob_text else pkg_raw
                except Exception:
                    out["package"] = pkg_raw
            else:
                out["package"] = pkg_raw
        return out


def open_project_store(
    workspace: Path | str | None = None,
    *,
    auto_init: bool = False,
    db_path: Path | str | None = None,
) -> FolioStore:
    """Open a workspace's FolioStore safely, enforcing workspace ownership and symlink guards."""
    root = find_workspace_root(workspace)
    path = Path(db_path).expanduser() if db_path else default_db_path(root)
    if path.is_symlink() or path.parent.is_symlink():
        raise WorkspaceBoundaryError("Folio ledger path must not be a symlink")
    resolved_path = path.resolve(strict=False)
    if not auto_init and not resolved_path.is_file():
        raise ValueError(f"Folio is not initialized in {root}; run `folio init` first")
    store = FolioStore(resolved_path)
    try:
        if auto_init and not store.is_initialized():
            store.init_project(root)
        elif store.is_initialized() and (workspace is not None or not db_path):
            stored_root = Path(store.project()["workspace_root"]).resolve()
            if stored_root != root:
                raise WorkspaceBoundaryError(
                    f"ledger belongs to {stored_root}, refusing cross-project access from {root}"
                )
    except Exception:
        store.close()
        raise
    return store
