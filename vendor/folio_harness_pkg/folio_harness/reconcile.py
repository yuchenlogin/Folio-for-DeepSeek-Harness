"""Reconciliation pass: compare Canon & Specs against real workspace & git facts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import subprocess
from typing import Any

from .store import FolioStore, git_info, parse_utc
from .taste import TasteVault

PATH_TOKEN_RE = re.compile(r"`([A-Za-z0-9_.\-/]+\.[A-Za-z0-9_]+)`")
HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _commits_since(root: Path, since_sha: str) -> list[str]:
    if not HEX_SHA_RE.fullmatch(since_sha or ""):
        return []
    try:
        proc = subprocess.run(
            ["git", "log", f"{since_sha}..HEAD", "--oneline", "-n", "20", "--"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode != 0:
            return []
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    except (OSError, subprocess.TimeoutExpired):
        return []


def _extract_referenced_paths(entry: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    body = entry.get("body", {})
    raw_paths = body.get("paths")
    if isinstance(raw_paths, list):
        for p in raw_paths:
            if isinstance(p, str) and p.strip():
                paths.append(p.strip())
    elif isinstance(raw_paths, str) and raw_paths.strip():
        paths.append(raw_paths.strip())

    for val in body.values():
        if isinstance(val, str):
            for match in PATH_TOKEN_RE.findall(val):
                if "/" in match and not match.startswith(("http://", "https://")):
                    paths.append(match)
    seen: list[str] = []
    for p in paths:
        if p not in seen:
            seen.append(p)
    return seen


def reconcile_workspace(
    store: FolioStore,
    vault: TasteVault | None = None,
    *,
    stale_spec_days: int = 14,
) -> dict[str, Any]:
    """Run a read-only reconciliation pass between Folio memory and workspace reality."""
    proj = store.project()
    root = Path(proj["workspace_root"]).resolve()
    git = git_info(root)
    findings: list[dict[str, Any]] = []

    active_canon = store.list_entries(kind="canon", active_only=True)
    active_specs = store.list_entries(kind="spec", active_only=True)
    active_tasks = store.list_entries(kind="task", active_only=True)

    # 1. Check referenced paths in Canon & Specs against disk
    for entry in active_canon + active_specs:
        for rel in _extract_referenced_paths(entry):
            if rel.startswith("/") or ".." in Path(rel).parts:
                continue
            target = (root / rel).resolve(strict=False)
            if not target.is_relative_to(root):
                continue
            if not target.exists():
                findings.append(
                    {
                        "severity": "error",
                        "category": "missing_path",
                        "entry_id": entry["id"],
                        "entry_kind": entry["kind"],
                        "logical_key": entry["logical_key"],
                        "path": rel,
                        "message": (
                            f"{entry['kind'].title()} `{entry['logical_key']}` references `{rel}`, "
                            "which no longer exists on disk."
                        ),
                    }
                )

    # 2. Check commits landed since last checkpoint / rebirth
    anchor_sha: str | None = None
    last_rebirth = store.latest_rebirth()
    if last_rebirth and last_rebirth.get("git_head"):
        anchor_sha = last_rebirth["git_head"]
    elif active_tasks and active_tasks[0]["body"].get("git_head"):
        anchor_sha = active_tasks[0]["body"]["git_head"]

    if git.get("is_git") and anchor_sha and git.get("head") and anchor_sha != git["head"]:
        commits = _commits_since(root, anchor_sha)
        if commits:
            findings.append(
                {
                    "severity": "warn" if len(commits) >= 5 else "info",
                    "category": "uncheckpointed_commits",
                    "commit_count": len(commits),
                    "commits": commits[:10],
                    "message": (
                        f"{len(commits)} git commit(s) landed since last checkpoint ({anchor_sha[:8]}): "
                        f"latest `{commits[0]}`."
                    ),
                }
            )

    # 3. Check stale active specs
    stale_cutoff = datetime.now(timezone.utc) - timedelta(days=stale_spec_days)
    for sp in active_specs:
        dt = parse_utc(sp["created_at"])
        if dt is not None and dt < stale_cutoff:
            findings.append(
                {
                    "severity": "warn",
                    "category": "stale_spec",
                    "entry_id": sp["id"],
                    "logical_key": sp["logical_key"],
                    "message": f"Spec `{sp['logical_key']}` has been `{sp['status']}` for >{stale_spec_days} days; update or archive it.",
                }
            )

    # 4. Unresolved injection conflicts
    for inj in store.list_injections(active_only=True):
        if inj["conflicts"]:
            keys = ", ".join(c["canon_key"] for c in inj["conflicts"])
            findings.append(
                {
                    "severity": "warn",
                    "category": "canon_conflict",
                    "injection_id": inj["id"],
                    "source_agent": inj["source_agent"],
                    "message": f"Injection `{inj['id']}` from `{inj['source_agent']}` conflicts with Canon `{keys}` — resolve via `folio review {inj['id']} --action resolve|dismiss`.",
                }
            )

    # 5. Taste revisit nudges (anti-overfitting)
    if vault is not None:
        due = [t for t in vault.list_taste(store=store, status="active") if t.get("due_for_revisit")]
        if due:
            findings.append(
                {
                    "severity": "info",
                    "category": "taste_revisit",
                    "count": len(due),
                    "message": f"{len(due)} active Taste item(s) are >90 days old — consider revisiting so preferences stay alive.",
                }
            )

    drift_count = sum(1 for f in findings if f["severity"] in ("error", "warn"))
    code_drift_count = sum(
        1 for f in findings if f["severity"] in ("error", "warn") and f["category"] != "canon_conflict"
    )
    return {
        "status": "drift_detected" if drift_count > 0 else "healthy",
        "drift_count": drift_count,
        "code_drift_count": code_drift_count,
        "findings": findings,
        "git": git,
        "checked": {
            "canon": len(active_canon),
            "specs": len(active_specs),
            "tasks": len(active_tasks),
        },
    }
