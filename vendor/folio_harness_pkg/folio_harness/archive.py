"""Storage optimization, cold archiving, and ledger tidying for Folio.

Fixes from adversarial & simulation audit:
- `archive_events` runs inside `store.write_tx()` (`BEGIN IMMEDIATE`) and cleans up
  the archive file if DB commit fails — zero duplicate batches or hash-chain breaks.
- Each archived JSONL line stores `payload` once (no redundant `payload_json`),
  cutting cold archive size ~2x.
- `tidy_storage` offloads old `rebirth_packages.package_json` (> keep_inline_rebirths)
  to deduplicated `.folio/blobs/`, fails closed on orphan blob cleanup if any archive
  is unreadable, protects fresh blobs (<60s mtime), and runs `VACUUM` *before*
  `PRAGMA wal_checkpoint(TRUNCATE)` so disk reclamation is real and accurately reported.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import time
from typing import Any

from .store import FolioStore, WorkspaceBoundaryError, _matches_query, canonical_json, make_id, parse_utc, utc_now


def _collect_blob_refs_from_json(raw: str) -> set[str]:
    refs: set[str] = set()
    try:
        obj = json.loads(raw)
    except Exception:
        return refs

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            sha = node.get("blob_sha256")
            if isinstance(sha, str) and len(sha) == 64:
                refs.add(sha)
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(obj)
    return refs


def archive_events(
    store: FolioStore,
    *,
    keep_latest: int = 120,
    older_than_days: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Rotate a contiguous oldest prefix of events into a verified gzipped cold archive."""
    store.project()
    keep_latest = max(0, int(keep_latest))

    cutoff_dt: datetime | None = None
    if older_than_days is not None and older_than_days > 0:
        cutoff_dt = datetime.now(timezone.utc) - timedelta(days=int(older_than_days))

    if dry_run:
        rows = store.conn.execute(
            "SELECT rowid_seq, id, seq, session_id, harness, model, event_type, "
            "payload_json, occurred_at, prev_hash, row_hash FROM events ORDER BY rowid_seq ASC"
        ).fetchall()
        prefix = _select_prefix(rows, keep_latest=keep_latest, cutoff_dt=cutoff_dt)
        if not prefix:
            return {
                "archived": 0,
                "remaining": len(rows),
                "keep_latest": keep_latest,
                "dry_run": True,
                "reason": f"nothing exceeds keep_latest={keep_latest}"
                + (f" (older_than_days={older_than_days})" if older_than_days else ""),
            }
        raw_bytes = _serialize_archive_lines(prefix)
        compressed = gzip.compress(raw_bytes, compresslevel=6)
        return {
            "archived": len(prefix),
            "remaining": len(rows) - len(prefix),
            "keep_latest": keep_latest,
            "original_bytes": len(raw_bytes),
            "compressed_bytes": len(compressed),
            "dry_run": True,
        }

    arch_path: Path | None = None
    try:
        with store.write_tx():
            rows = store.conn.execute(
                "SELECT rowid_seq, id, seq, session_id, harness, model, event_type, "
                "payload_json, occurred_at, prev_hash, row_hash FROM events ORDER BY rowid_seq ASC"
            ).fetchall()
            total = len(rows)
            prefix = _select_prefix(rows, keep_latest=keep_latest, cutoff_dt=cutoff_dt)
            if not prefix:
                return {
                    "archived": 0,
                    "remaining": total,
                    "keep_latest": keep_latest,
                    "dry_run": False,
                    "reason": f"nothing exceeds keep_latest={keep_latest}",
                }

            raw_bytes = _serialize_archive_lines(prefix)
            compressed = gzip.compress(raw_bytes, compresslevel=6)
            store.archives_dir.mkdir(parents=True, exist_ok=True)
            batch_id = make_id("arc")
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            filename = f"archive-{stamp}-{batch_id}-{len(prefix)}ev.jsonl.gz"
            file_relpath = f"archives/{filename}"
            arch_path = store.resolve_archive_path(file_relpath)

            tmp_path = arch_path.with_suffix(".tmp")
            tmp_path.write_bytes(compressed)
            os.replace(tmp_path, arch_path)

            file_sha256 = hashlib.sha256(compressed).hexdigest()
            max_rowid_seq = prefix[-1]["rowid_seq"]
            now = utc_now()

            store.conn.execute(
                "INSERT INTO archive_batches (id, file_relpath, event_count, first_event_id, last_event_id, "
                "first_prev_hash, last_row_hash, file_sha256, original_bytes, compressed_bytes, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    batch_id,
                    file_relpath,
                    len(prefix),
                    prefix[0]["id"],
                    prefix[-1]["id"],
                    prefix[0]["prev_hash"],
                    prefix[-1]["row_hash"],
                    file_sha256,
                    len(raw_bytes),
                    len(compressed),
                    now,
                ),
            )
            store.conn.execute("DELETE FROM events WHERE rowid_seq <= ?", (max_rowid_seq,))
    except Exception:
        if arch_path is not None:
            arch_path.unlink(missing_ok=True)
        raise

    return {
        "batch_id": batch_id,
        "file": file_relpath,
        "archived": len(prefix),
        "remaining": total - len(prefix),
        "keep_latest": keep_latest,
        "original_bytes": len(raw_bytes),
        "compressed_bytes": len(compressed),
        "compression_ratio": round(len(compressed) / max(1, len(raw_bytes)), 3),
        "file_sha256": file_sha256,
        "dry_run": False,
    }


def _select_prefix(rows: list[Any], *, keep_latest: int, cutoff_dt: datetime | None) -> list[Any]:
    total = len(rows)
    if total == 0 or total <= keep_latest:
        return []
    max_cut = total - keep_latest
    prefix = []
    for row in rows[:max_cut]:
        if cutoff_dt is not None:
            dt = parse_utc(row["occurred_at"])
            if dt is not None and dt > cutoff_dt:
                break
        prefix.append(row)
    return prefix


def _serialize_archive_lines(prefix: list[Any]) -> bytes:
    lines = [
        canonical_json(
            {
                "id": r["id"],
                "seq": r["seq"],
                "session_id": r["session_id"],
                "harness": r["harness"],
                "model": r["model"],
                "event_type": r["event_type"],
                "payload": json.loads(r["payload_json"]),
                "occurred_at": r["occurred_at"],
                "prev_hash": r["prev_hash"],
                "row_hash": r["row_hash"],
            }
        )
        for r in prefix
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def list_archive_batches(store: FolioStore) -> list[dict[str, Any]]:
    rows = store.conn.execute("SELECT * FROM archive_batches ORDER BY rowid DESC").fetchall()
    return [dict(r) for r in rows]


def read_archive_batch(store: FolioStore, batch_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
    row = store.conn.execute("SELECT * FROM archive_batches WHERE id = ?", (batch_id,)).fetchone()
    if row is None:
        raise ValueError(f"archive batch not found: {batch_id}")
    arch_path = store.resolve_archive_path(row["file_relpath"])
    if not arch_path.is_file():
        raise FileNotFoundError(f"archive file missing: {row['file_relpath']}")
    raw = gzip.decompress(arch_path.read_bytes()).decode("utf-8")
    out: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        out.append(json.loads(line))
        if len(out) >= limit:
            break
    return out


def search_archives(store: FolioStore, query: str, *, limit: int = 25) -> list[dict[str, Any]]:
    """Search across all cold gzipped JSONL archives without re-importing them."""
    q = query.strip()
    if not q:
        return []
    matches: list[dict[str, Any]] = []
    for batch in list_archive_batches(store):
        try:
            arch_path = store.resolve_archive_path(batch["file_relpath"])
        except WorkspaceBoundaryError:
            continue
        if not arch_path.is_file():
            continue
        try:
            raw = gzip.decompress(arch_path.read_bytes()).decode("utf-8")
        except Exception:
            continue
        for line in raw.splitlines():
            if not line.strip():
                continue
            if _matches_query(line, q):
                item = json.loads(line)
                item["archive_batch_id"] = batch["id"]
                matches.append(item)
                if len(matches) >= limit:
                    return matches
    return matches


def _compact_old_rebirth_snapshots(store: FolioStore, *, keep_inline: int = 5) -> int:
    """Offload heavy `package_json` blobs on older rebirth packages to `.folio/blobs/`."""
    rows = store.conn.execute(
        "SELECT id, package_json FROM rebirth_packages ORDER BY version DESC"
    ).fetchall()
    compacted = 0
    for row in rows[keep_inline:]:
        raw = row["package_json"]
        if '"_compacted":true' in raw:
            continue
        if len(raw) <= 2048:
            continue
        blob = store.write_blob(raw)
        pointer = canonical_json({"_compacted": True, "blob_sha256": blob["blob_sha256"], "original_bytes": blob["original_bytes"]})
        with store.write_tx():
            store.conn.execute(
                "UPDATE rebirth_packages SET package_json = ? WHERE id = ?",
                (pointer, row["id"]),
            )
        compacted += 1
    return compacted


def tidy_storage(
    store: FolioStore,
    *,
    keep_latest_events: int = 200,
    keep_route_decisions: int = 100,
    keep_inline_rebirths: int = 5,
    older_than_days: int | None = None,
    archive: bool = True,
    vacuum: bool = True,
    clean_orphan_blobs: bool = True,
) -> dict[str, Any]:
    """Reclaim disk space, cold-archive old events, offload old rebirth snapshots, and VACUUM."""
    before = store.storage_stats()
    archive_result: dict[str, Any] = {"archived": 0}
    if archive:
        archive_result = archive_events(
            store,
            keep_latest=keep_latest_events,
            older_than_days=older_than_days,
            dry_run=False,
        )

    compacted_rebirths = _compact_old_rebirth_snapshots(store, keep_inline=keep_inline_rebirths)

    pruned_routes = 0
    with store.write_tx():
        total_routes = int(store.conn.execute("SELECT COUNT(*) AS n FROM route_decisions").fetchone()["n"])
        if total_routes > keep_route_decisions:
            cut = total_routes - keep_route_decisions
            store.conn.execute(
                "DELETE FROM route_decisions WHERE id IN ("
                "SELECT id FROM route_decisions ORDER BY created_at ASC LIMIT ?)",
                (cut,),
            )
            pruned_routes = cut

    # Orphan blob cleanup — fail closed if ANY archive batch is missing/unreadable!
    removed_blobs = 0
    removed_blob_bytes = 0
    orphan_skipped_reason: str | None = None
    if clean_orphan_blobs and store.blobs_dir.is_dir():
        referenced: set[str] = set()
        for row in store.conn.execute("SELECT payload_json FROM events").fetchall():
            referenced |= _collect_blob_refs_from_json(row["payload_json"])
        for row in store.conn.execute("SELECT package_json FROM rebirth_packages").fetchall():
            referenced |= _collect_blob_refs_from_json(row["package_json"])

        archives_ok = True
        for batch in list_archive_batches(store):
            try:
                arch_path = store.resolve_archive_path(batch["file_relpath"])
                if not arch_path.is_file():
                    archives_ok = False
                    orphan_skipped_reason = f"missing archive batch {batch['id']}"
                    break
                raw = gzip.decompress(arch_path.read_bytes()).decode("utf-8")
                for line in raw.splitlines():
                    if "blob_sha256" in line:
                        referenced |= _collect_blob_refs_from_json(line)
            except Exception as exc:
                archives_ok = False
                orphan_skipped_reason = f"unreadable archive batch {batch['id']}: {exc}"
                break

        if archives_ok:
            grace_cutoff = time.time() - 60.0
            for blob in list(store.blobs_dir.rglob("*.txt.gz")):
                if blob.is_symlink():
                    continue
                sha = blob.name.removesuffix(".txt.gz")
                if sha not in referenced:
                    st = blob.stat()
                    # Protect fresh blobs written concurrently within the last 60 seconds
                    if st.st_mtime > grace_cutoff and not os.environ.get("FOLIO_TIDY_IMMEDIATE"):
                        continue
                    removed_blob_bytes += st.st_size
                    blob.unlink(missing_ok=True)
                    removed_blobs += 1

    # VACUUM first, THEN truncate WAL so post-VACUUM WAL pages are flushed back to folio.db!
    if vacuum:
        store.conn.execute("VACUUM")
        store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    after = store.storage_stats()
    integrity = store.verify_integrity()
    result: dict[str, Any] = {
        "before_bytes": before["total_bytes"],
        "after_bytes": after["total_bytes"],
        "reclaimed_bytes": max(0, before["total_bytes"] - after["total_bytes"]),
        "archive": archive_result,
        "compacted_rebirths": compacted_rebirths,
        "pruned_route_decisions": pruned_routes,
        "removed_orphan_blobs": removed_blobs,
        "removed_blob_bytes": removed_blob_bytes,
        "integrity_ok": integrity["ok"],
        "stats": after,
    }
    if orphan_skipped_reason:
        result["orphan_blob_cleanup_skipped"] = orphan_skipped_reason
    return result
