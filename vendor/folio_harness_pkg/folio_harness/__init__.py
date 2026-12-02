"""Folio — Context as an asset across every AI coding harness.

Formerly known as NoName Agent Harness.
"""

from __future__ import annotations

__version__ = "1.0.0"

from .store import FolioStore, WorkspaceBoundaryError, find_workspace_root, open_project_store
from .taste import TasteVault, read_writing_voice_policy
from .router import Router, RouteDecision
from .context import assemble_brief, render_brief_markdown, render_pulse
from .rebirth import create_rebirth, evaluate_rebirth_fidelity
from .reconcile import reconcile_workspace
from .archive import archive_events, list_archive_batches, read_archive_batch, search_archives, tidy_storage

__all__ = [
    "__version__",
    "FolioStore",
    "WorkspaceBoundaryError",
    "find_workspace_root",
    "open_project_store",
    "TasteVault",
    "read_writing_voice_policy",
    "Router",
    "RouteDecision",
    "assemble_brief",
    "render_brief_markdown",
    "render_pulse",
    "create_rebirth",
    "evaluate_rebirth_fidelity",
    "reconcile_workspace",
    "archive_events",
    "list_archive_batches",
    "read_archive_batch",
    "search_archives",
    "tidy_storage",
]
