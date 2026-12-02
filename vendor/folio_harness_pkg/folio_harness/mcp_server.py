"""Universal zero-dependency stdio MCP server for Folio.

Fixes from adversarial & simulation audit:
- Binary byte-accurate `Content-Length` (LSP) + newline-delimited JSON-RPC framing
  (safe for CJK / multi-byte UTF-8, 10 MB frame cap, malformed-header error handling).
- Treats any message without `"id"` as a JSON-RPC notification.
- Coerces accidental string inputs for list parameters (`paths`, `do_not_do`, etc.)
  instead of splitting characters.
- `folio_review` handles BOTH `ent_*` entries AND `inj_*` conflict injections!
- Caches active loopback Web Map handle per workspace (checks `/api/health`) instead
  of leaking detached processes.
- Never auto-initializes `$HOME/.folio/folio.db` when launched globally without a project.
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
from typing import Any, BinaryIO, TextIO
from urllib.request import Request, urlopen

from .archive import archive_events, search_archives, tidy_storage
from .context import assemble_brief, format_taste_line, render_brief_markdown, render_pulse
from .rebirth import create_rebirth
from .reconcile import reconcile_workspace
from .store import FolioStore, find_workspace_root, open_project_store
from .taste import TasteVault

SERVER_NAME = "folio"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
MAX_FRAME_BYTES = 10 * 1024 * 1024


def _as_str_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        return [val] if val.strip() else []
    if isinstance(val, (list, tuple)):
        return [str(x) for x in val if str(x).strip()]
    return [str(val)]


TOOLS: list[dict[str, Any]] = [
    {
        "name": "folio_brief",
        "description": (
            "Load the Folio Pulse and 4-layer Context Package (Canon constitution, active Specs, "
            "Task checkpoint, appended multi-agent Injections with conflict flags, Personal+Project Taste, "
            "Route recommendation, and Drift alerts). Call at the start of work or before switching context."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "Current task or question to prioritize relevant Canon"},
                "workspace": {"type": "string", "description": "Optional explicit workspace directory"},
                "session_id": {"type": "string"},
                "harness": {"type": "string"},
                "model": {"type": "string"},
                "format": {"type": "string", "enum": ["markdown", "json"], "default": "markdown"},
            },
        },
    },
    {
        "name": "folio_canon",
        "description": (
            "Propose a project Canon decision (ADR with decision + rationale), a Spec "
            "(goal + acceptance + paths), or update the active Task checkpoint (objective + next_step). "
            "Canon and Specs always await human ratification; Task checkpoints update immediately in balanced/light ceremony. "
            "Reuse the same logical `key` when revising an earlier decision."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["kind", "key", "title"],
            "properties": {
                "kind": {"type": "string", "enum": ["canon", "spec", "task"]},
                "key": {"type": "string", "description": "Stable topic key, e.g. 'storage', 'auth-spec', 'current'"},
                "title": {"type": "string", "description": "Concise one-line headline"},
                "decision": {"type": "string", "description": "For canon: the architectural decision or rule"},
                "rationale": {"type": "string", "description": "Why this decision holds (required for high-fidelity continuity)"},
                "consequences": {"type": "string"},
                "non_negotiable": {"type": "boolean"},
                "goal": {"type": "string", "description": "For spec: what this spec delivers"},
                "acceptance": {"type": "string", "description": "For spec: verifiable completion criteria"},
                "paths": {"type": "array", "items": {"type": "string"}, "description": "Referenced repo paths for drift reconciliation"},
                "objective": {"type": "string", "description": "For task: current work objective"},
                "next_step": {"type": "string", "description": "For task: concrete next action"},
                "blockers": {"type": "string"},
                "workspace": {"type": "string"},
                "session_id": {"type": "string"},
                "harness": {"type": "string"},
                "model": {"type": "string"},
            },
        },
    },
    {
        "name": "folio_review",
        "description": (
            "Act on a Canon/Spec/Task entry (`ent_*`: accept, reject, defer, transition, deprecate) "
            "OR adjudicate a multi-agent Injection (`inj_*`: resolve, dismiss). "
            "ONLY invoke accept/reject/deprecate on Canon/Specs after explicit human instruction."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["entry_id", "action"],
            "properties": {
                "entry_id": {"type": "string", "description": "Entry ID (`ent_...`) or Injection ID (`inj_...`)"},
                "action": {
                    "type": "string",
                    "enum": ["accept", "reject", "defer", "transition", "deprecate", "resolve", "dismiss"],
                },
                "next_status": {"type": "string", "description": "Required for action='transition' (in_progress, done, archived)"},
                "reason": {"type": "string"},
                "reviewer_id": {"type": "string", "default": "user"},
                "workspace": {"type": "string"},
            },
        },
    },
    {
        "name": "folio_rebirth",
        "description": (
            "Commit a versioned Context Package (pkg_vN) at a phase boundary or before switching models/harnesses. "
            "Blocks if unresolved Canon conflicts exist unless force=true. Runs the 5-part Rebirth Fidelity Check."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["task"],
            "properties": {
                "task": {"type": "string"},
                "next_step": {"type": "string"},
                "blockers": {"type": "string"},
                "force": {"type": "boolean", "default": False},
                "workspace": {"type": "string"},
                "session_id": {"type": "string"},
                "harness": {"type": "string"},
                "model": {"type": "string"},
            },
        },
    },
    {
        "name": "folio_inject",
        "description": (
            "Append a structured subagent/reviewer summary beside Canon and Task without mutating them. "
            "Automatically flags tension or conflicts with active Canon for explicit adjudication."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["source_agent", "summary"],
            "properties": {
                "source_agent": {"type": "string"},
                "summary": {"type": "string"},
                "artifacts": {"type": "array", "items": {"type": "string"}},
                "open_questions": {"type": "array", "items": {"type": "string"}},
                "do_not_do": {"type": "array", "items": {"type": "string"}},
                "confidence": {"type": "number", "default": 0.8},
                "related_canon_keys": {"type": "array", "items": {"type": "string"}},
                "workspace": {"type": "string"},
                "session_id": {"type": "string"},
                "harness": {"type": "string"},
                "model": {"type": "string"},
            },
        },
    },
    {
        "name": "folio_taste",
        "description": (
            "Inspect or record Taste as concrete examples, judgments (`keep`/`reject`/`because`), references, "
            "or `good_enough` stopping criteria. Personal taste lives in `~/.folio/vault.db` and travels across "
            "every project and harness. Only use `add_authored` for explicit user statements; use `propose_adopted` for inferred moments."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["operation"],
            "properties": {
                "operation": {"type": "string", "enum": ["list", "add_authored", "propose_adopted", "review", "voice"]},
                "scope": {"type": "string", "enum": ["personal", "project"], "default": "personal"},
                "key": {"type": "string"},
                "kind": {"type": "string", "enum": ["judgment", "reference", "good_enough", "voice"], "default": "judgment"},
                "content": {"type": "object"},
                "taste_id": {"type": "string"},
                "action": {"type": "string", "enum": ["adopt", "pause", "resume", "retire", "edit", "refresh"]},
                "style": {"type": "string", "enum": ["direct", "off"]},
                "reason": {"type": "string"},
                "workspace": {"type": "string"},
            },
        },
    },
    {
        "name": "folio_reconcile",
        "description": (
            "Reconcile active Canon and Specs against actual workspace files and git commits. "
            "Surfaces missing paths, uncheckpointed commits, stale specs, and unresolved conflicts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"workspace": {"type": "string"}},
        },
    },
    {
        "name": "folio_search",
        "description": (
            "Search Canon, Specs, Tasks, Injections, live events, and optionally cold gzipped archives. "
            "Supports CJK substring and ASCII word matching."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string"},
                "include_archive": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 20},
                "workspace": {"type": "string"},
            },
        },
    },
    {
        "name": "folio_tidy",
        "description": (
            "Inspect ledger storage usage or run safe cold-archiving + orphan blob cleanup + SQLite VACUUM "
            "without breaking hash-chain integrity. Defaults to dry_run=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "dry_run": {"type": "boolean", "default": True},
                "keep_latest_events": {"type": "integer", "default": 200},
                "older_than_days": {"type": "integer"},
                "workspace": {"type": "string"},
            },
        },
    },
    {
        "name": "folio_map",
        "description": (
            "Open or reuse the local 127.0.0.1 interactive Folio Web Map (with one-click Canon/Spec review) "
            "and return its private URL alongside the terminal Folio Pulse."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "export_offline": {"type": "boolean", "default": False},
                "workspace": {"type": "string"},
            },
        },
    },
]

RESOURCES: list[dict[str, Any]] = [
    {"uri": "folio://pulse", "name": "Folio Pulse", "mimeType": "text/plain", "description": "3-line continuity & drift banner"},
    {"uri": "folio://brief", "name": "Folio Context Package", "mimeType": "text/markdown", "description": "Full 4-layer Context Package"},
    {"uri": "folio://reconcile", "name": "Folio Reconciliation Report", "mimeType": "application/json", "description": "Spec vs code drift findings"},
    {"uri": "folio://storage", "name": "Folio Storage Stats", "mimeType": "application/json", "description": "Live DB, blobs, and cold archive metrics"},
]

PROMPTS: list[dict[str, Any]] = [
    {
        "name": "folio_start",
        "description": "Start a session with Folio continuity: read the brief and surface a crisp 1-line acknowledgment.",
        "arguments": [{"name": "task", "description": "Optional current task focus", "required": False}],
    },
    {
        "name": "folio_rebirth",
        "description": "Compact the completed phase into a verified Rebirth Package before opening a fresh window or switching models.",
        "arguments": [{"name": "next_step", "description": "Concrete next step", "required": False}],
    },
    {
        "name": "folio_reconcile",
        "description": "Check active Canon and Specs against real files and git commits and propose drift fixes.",
        "arguments": [],
    },
]


def _map_is_healthy(info: dict[str, Any]) -> bool:
    try:
        port = info.get("port")
        token = info.get("token")
        if not port or not token:
            return False
        req = Request(f"http://127.0.0.1:{port}/api/health", headers={"X-Folio-Token": str(token)})
        with urlopen(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return resp.status == 200 and data.get("ok") is True
    except Exception:
        return False


class FolioMCPServer:
    """MCP handler backed by FolioStore + TasteVault with cached Web Map handles."""

    def __init__(
        self,
        *,
        workspace: Path | str | None = None,
        harness: str = "mcp",
        vault_path: Path | str | None = None,
    ):
        self._explicit_workspace = Path(workspace).expanduser().resolve() if workspace else None
        self.workspace = find_workspace_root(workspace or os.environ.get("FOLIO_WORKSPACE"))
        self.default_harness = harness
        self.vault_path = Path(vault_path) if vault_path else None
        self._live_maps: dict[str, dict[str, Any]] = {}

    def _resolve_ws(self, ws_override: str | None = None) -> Path:
        if ws_override:
            return find_workspace_root(ws_override)
        if self._explicit_workspace:
            return self._explicit_workspace
        return find_workspace_root(os.environ.get("FOLIO_WORKSPACE") or os.getcwd())

    def _open(self, ws_override: str | None = None, *, allow_auto_init: bool = True) -> tuple[FolioStore, TasteVault]:
        ws = self._resolve_ws(ws_override)
        # Never accidentally initialize `$HOME/.folio/folio.db` when launched globally from $HOME!
        is_home = ws.resolve() == Path.home().resolve()
        store = open_project_store(ws, auto_init=(allow_auto_init and not is_home))
        vault = TasteVault(self.vault_path)
        return store, vault

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method")
        has_id = "id" in req and req["id"] is not None
        req_id = req.get("id")
        params = req.get("params") or {}

        if not has_id:
            return None

        try:
            if method == "initialize":
                proto = params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION
                result = {
                    "protocolVersion": proto,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                        "prompts": {"listChanged": False},
                    },
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                name = params.get("name", "")
                arguments = params.get("arguments") or {}
                text_out, is_error = self._call_tool(name, arguments)
                result = {
                    "content": [{"type": "text", "text": text_out}],
                    "isError": is_error,
                }
            elif method == "resources/list":
                result = {"resources": RESOURCES}
            elif method == "resources/read":
                uri = params.get("uri", "")
                result = self._read_resource(uri)
            elif method == "prompts/list":
                result = {"prompts": PROMPTS}
            elif method == "prompts/get":
                result = self._get_prompt(params.get("name", ""), params.get("arguments") or {})
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": str(exc)},
            }

    def _call_tool(self, name: str, args: dict[str, Any]) -> tuple[str, bool]:
        ws_override = args.get("workspace")
        store, vault = self._open(ws_override)
        try:
            harness = str(args.get("harness") or self.default_harness)
            model = args.get("model")
            session_id = str(args.get("session_id") or "mcp-session")

            if name == "folio_brief":
                brief = assemble_brief(
                    store,
                    vault,
                    task=str(args.get("task") or ""),
                    session_id=session_id,
                    harness=harness,
                    model=model,
                    record_route=True,
                )
                if args.get("format") == "json":
                    return json.dumps(brief, ensure_ascii=False, indent=2), False
                return render_brief_markdown(brief, include_pulse=True), False

            if name == "folio_canon":
                kind = str(args["kind"])
                key = str(args["key"])
                title = str(args["title"])
                body: dict[str, Any] = {}
                for field in ("decision", "rationale", "consequences", "non_negotiable", "goal", "acceptance", "objective", "next_step", "blockers"):
                    if field in args and args[field] is not None:
                        body[field] = args[field]
                if "paths" in args and args["paths"] is not None:
                    body["paths"] = _as_str_list(args["paths"])
                if not body:
                    body = {"decision": title} if kind == "canon" else ({"goal": title} if kind == "spec" else {"objective": title})
                ev = store.append_event(
                    session_id=session_id,
                    event_type=f"{kind}.proposed",
                    payload={"key": key, "title": title, **body},
                    harness=harness,
                    model=model,
                )
                entry = store.propose_entry(
                    kind=kind,
                    logical_key=key,
                    title=title,
                    body=body,
                    source_event_ids=[ev.id],
                    proposed_by=harness,
                    harness=harness,
                    model=model,
                )
                status_note = (
                    "Active immediately (task working checkpoint)."
                    if entry["status"] == "active"
                    else f"Pending human ratification (`folio review {entry['id']} --action accept` or `folio map`)."
                )
                return (
                    f"{kind.upper()} `{entry['logical_key']}` v{entry['version']} (`{entry['id']}`) → {entry['status']}\n"
                    f"Title: {entry['title']}\n{status_note}",
                    False,
                )

            if name == "folio_review":
                target_id = str(args["entry_id"])
                action = str(args["action"])
                reason = args.get("reason")
                if target_id.startswith("inj_"):
                    status = "resolved" if action in ("resolve", "accept") else "dismissed"
                    inj = store.resolve_injection(target_id, status=status, note=reason)
                    return f"Injection `{inj['id']}` ({inj['source_agent']}) → {inj['status']}.", False
                updated = store.review_entry(
                    target_id,
                    action=action,
                    reviewer_id=str(args.get("reviewer_id") or "user"),
                    reason=reason,
                    next_status=args.get("next_status"),
                )
                return f"{updated['kind'].upper()} `{updated['logical_key']}` v{updated['version']} (`{updated['id']}`) → {updated['status']}.", False

            if name == "folio_rebirth":
                res = create_rebirth(
                    store,
                    vault,
                    task=str(args["task"]),
                    next_step=args.get("next_step"),
                    blockers=args.get("blockers"),
                    session_id=session_id,
                    harness=harness,
                    model=model,
                    force=bool(args.get("force", False)),
                )
                fid = res["fidelity"]
                header = f"◈ Rebirth committed: `{res['package_id']}` · Fidelity: {fid['score']:.2f} ({fid['verdict']})\n"
                if fid["warnings"]:
                    header += "Warnings:\n" + "\n".join(f"- {w}" for w in fid["warnings"]) + "\n"
                return header + "\n" + res["handoff_markdown"], False

            if name == "folio_inject":
                inj = store.add_injection(
                    session_id=session_id,
                    source_agent=str(args["source_agent"]),
                    summary=str(args["summary"]),
                    harness=harness,
                    model=model,
                    artifacts=_as_str_list(args.get("artifacts")),
                    open_questions=_as_str_list(args.get("open_questions")),
                    do_not_do=_as_str_list(args.get("do_not_do")),
                    confidence=float(args.get("confidence", 0.8)),
                    related_canon_keys=_as_str_list(args.get("related_canon_keys")),
                )
                msg = f"Injected `{inj['id']}` from `{inj['source_agent']}` (Canon untouched)."
                if inj["conflicts"]:
                    msg += "\n⚠ CONFLICTS DETECTED WITH ACTIVE CANON:\n" + "\n".join(
                        f"- Canon `{c['canon_key']}` (v{c['canon_version']}): {c['reason']} (`folio_review` with `{inj['id']}`)"
                        for c in inj["conflicts"]
                    )
                return msg, False

            if name == "folio_taste":
                op = str(args["operation"])
                scope = str(args.get("scope") or "personal")
                if op == "list":
                    voice = vault.get_writing_voice()
                    items = vault.list_taste(store=store)
                    lines = [f"Writing voice: {voice['style']}"]
                    for it in items:
                        lines.append(f"- [{it['scope']} · {it['kind']} · {it['status']}] `{it['logical_key']}` (`{it['id']}`): {format_taste_line(it)}")
                    if not items:
                        lines.append("_No active or pending taste yet._")
                    return "\n".join(lines), False
                if op == "voice":
                    style = args.get("style")
                    res = vault.set_writing_voice(str(style)) if style else vault.get_writing_voice()
                    return f"Writing voice: {res['style']} (enabled={res['enabled']})", False
                if op == "add_authored":
                    rec = vault.add_authored(
                        logical_key=str(args["key"]),
                        kind=str(args.get("kind") or "judgment"),
                        content=dict(args["content"]),
                        scope=scope,
                        store=store,
                        reason=args.get("reason"),
                    )
                    return f"Recorded authored {rec['scope']} taste `{rec['logical_key']}` (`{rec['id']}`): {format_taste_line(rec)}", False
                if op == "propose_adopted":
                    rec = vault.propose_adopted(
                        logical_key=str(args["key"]),
                        kind=str(args.get("kind") or "judgment"),
                        content=dict(args["content"]),
                        scope=scope,
                        store=store,
                        proposed_by=harness,
                        reason=args.get("reason"),
                    )
                    return f"Proposed adopted {rec['scope']} taste candidate `{rec['logical_key']}` (`{rec['id']}`, awaiting adoption).", False
                if op == "review":
                    rec = vault.review(
                        str(args["taste_id"]),
                        action=str(args["action"]),
                        edited_content=args.get("content"),
                        reason=args.get("reason"),
                        store=store,
                    )
                    return f"Taste `{rec['logical_key']}` (`{rec['id']}`) → {rec['status']}.", False
                return f"Unknown taste operation: {op}", True

            if name == "folio_reconcile":
                rep = reconcile_workspace(store, vault)
                lines = [f"Reconcile: {rep['status']} ({rep['drift_count']} warning/error finding(s))"]
                for f in rep["findings"]:
                    lines.append(f"- [{f['severity'].upper()}] {f['message']}")
                if not rep["findings"]:
                    lines.append("- Canon, Specs, and workspace files are aligned.")
                return "\n".join(lines), False

            if name == "folio_search":
                res = store.search(str(args["query"]), limit=int(args.get("limit", 20)))
                archived = search_archives(store, str(args["query"]), limit=int(args.get("limit", 20))) if args.get("include_archive") else []
                lines = [f"Search `{res['query']}`: {len(res['entries'])} entries, {len(res['injections'])} injections, {len(res['events'])} live events" + (f", {len(archived)} archived" if archived else "")]
                for e in res["entries"][:8]:
                    lines.append(f"- [{e['kind']}/{e['status']}] `{e['logical_key']}` (`{e['id']}`): {e['title']}")
                for inj in res["injections"][:5]:
                    lines.append(f"- [injection/{inj['status']}] `{inj['source_agent']}` (`{inj['id']}`): {inj['summary'][:120]}")
                for ev in res["events"][:8]:
                    lines.append(f"- [event `{ev['event_type']}`] {ev['id']} ({ev['harness']}): {json.dumps(ev['payload'], ensure_ascii=False)[:140]}")
                for ae in archived[:5]:
                    lines.append(f"- [archive `{ae['archive_batch_id']}`] {ae['id']}: {json.dumps(ae.get('payload'), ensure_ascii=False)[:140]}")
                return "\n".join(lines), False

            if name == "folio_tidy":
                dry = bool(args.get("dry_run", True))
                keep = int(args.get("keep_latest_events", 200))
                older = args.get("older_than_days")
                if dry:
                    preview = archive_events(store, keep_latest=keep, older_than_days=older, dry_run=True)
                    st = store.storage_stats()
                    return (
                        f"Storage dry-run: {st['total_bytes']} B total ({st['live_events']} live / {st['archived_events']} archived, {st['blob_count']} blobs).\n"
                        f"Archive preview (keep_latest={keep}): would archive {preview['archived']} event(s)."
                    ), False
                res = tidy_storage(store, keep_latest_events=keep, older_than_days=older)
                return (
                    f"Tidy complete: reclaimed {res['reclaimed_bytes']} B "
                    f"(archived {res['archive'].get('archived', 0)} events, compacted {res['compacted_rebirths']} rebirths, "
                    f"removed {res['removed_orphan_blobs']} orphan blobs). Integrity: {'OK' if res['integrity_ok'] else 'FAILED'}."
                ), False

            if name == "folio_map":
                from .ledger_web import export_offline_map, start_background_map

                brief = assemble_brief(store, vault, session_id=session_id, harness=harness)
                pulse = render_pulse(brief)
                db_key = str(store.db_path)
                cached = self._live_maps.get(db_key)
                if cached and _map_is_healthy(cached):
                    info = cached
                else:
                    info = start_background_map(store.db_path, vault.vault_path)
                    self._live_maps[db_key] = info
                lines = [pulse, "", f"Live Web Map (127.0.0.1, private token): {info['url']}"]
                if args.get("export_offline"):
                    out_path = store.folio_dir / "map.html"
                    export_offline_map(store, vault, out_path)
                    lines.append(f"Offline snapshot: {out_path}")
                return "\n".join(lines), False

            return f"Unknown tool: {name}", True
        except Exception as exc:
            return f"Folio tool error ({name}): {exc}", True
        finally:
            vault.close()
            store.close()

    def _read_resource(self, uri: str) -> dict[str, Any]:
        store, vault = self._open()
        try:
            brief = assemble_brief(store, vault)
            if uri == "folio://pulse":
                return {"contents": [{"uri": uri, "mimeType": "text/plain", "text": render_pulse(brief)}]}
            if uri == "folio://brief":
                return {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": render_brief_markdown(brief)}]}
            if uri == "folio://reconcile":
                return {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": "application/json",
                            "text": json.dumps(reconcile_workspace(store, vault), ensure_ascii=False, indent=2),
                        }
                    ]
                }
            if uri == "folio://storage":
                return {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": "application/json",
                            "text": json.dumps(store.storage_stats(), ensure_ascii=False, indent=2),
                        }
                    ]
                }
            raise ValueError(f"unknown resource uri: {uri}")
        finally:
            vault.close()
            store.close()

    def _get_prompt(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "folio_start":
            task = args.get("task", "")
            return {
                "description": "Start work with Folio continuity",
                "messages": [
                    {
                        "role": "user",
                        "content": {
                            "type": "text",
                            "text": (
                                f"Call `folio_brief` (task={task!r}) first. Open your response with a crisp 1-line "
                                "Folio continuity receipt (Canon version, last checkpoint, any drift or pending reviews), "
                                "then proceed directly with the work."
                            ),
                        },
                    }
                ],
            }
        if name == "folio_rebirth":
            nxt = args.get("next_step", "")
            return {
                "description": "Commit a verified Rebirth Package",
                "messages": [
                    {
                        "role": "user",
                        "content": {
                            "type": "text",
                            "text": (
                                "Run `folio_reconcile` first to verify specs match the code, propose any newly ratified "
                                f"Canon decisions via `folio_canon`, then call `folio_rebirth` (next_step={nxt!r}) "
                                "and show the fidelity score and portable handoff summary."
                            ),
                        },
                    }
                ],
            }
        if name == "folio_reconcile":
            return {
                "description": "Reconcile Specs & Canon against real code",
                "messages": [
                    {
                        "role": "user",
                        "content": {
                            "type": "text",
                            "text": "Call `folio_reconcile` and report every real drift item with concrete file/commit evidence.",
                        },
                    }
                ],
            }
        raise ValueError(f"unknown prompt: {name}")


def _read_exact_bytes(stream: BinaryIO, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def _read_message_bytes(stream: BinaryIO) -> tuple[dict[str, Any] | None, str]:
    """Byte-accurate JSON-RPC reader supporting both newline-delimited JSON and Content-Length framing."""
    while True:
        line = stream.readline()
        if not line:
            return None, "jsonl"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            raw_len = stripped.split(b":", 1)[1].strip()
            length = int(raw_len)
            if length < 0 or length > MAX_FRAME_BYTES:
                raise ValueError(f"invalid Content-Length: {length}")
            while True:
                hdr = stream.readline()
                if not hdr or hdr.strip() == b"":
                    break
            body = _read_exact_bytes(stream, length)
            if len(body) != length:
                return None, "lsp"
            return json.loads(body.decode("utf-8")), "lsp"
        return json.loads(stripped.decode("utf-8")), "jsonl"


def _write_message_bytes(stream: BinaryIO, payload: dict[str, Any], framing: str) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if framing == "lsp":
        stream.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
    else:
        stream.write(raw + b"\n")
    stream.flush()


def serve_stdio(
    *,
    workspace: Path | str | None = None,
    harness: str = "mcp",
    vault_path: Path | str | None = None,
    in_stream: TextIO | BinaryIO | None = None,
    out_stream: TextIO | BinaryIO | None = None,
) -> int:
    server = FolioMCPServer(workspace=workspace, harness=harness, vault_path=vault_path)

    if in_stream is None:
        bin_in: BinaryIO = sys.stdin.buffer
    elif isinstance(in_stream, io.TextIOBase):
        bin_in = io.BytesIO(in_stream.read().encode("utf-8"))
    else:
        bin_in = in_stream  # type: ignore[assignment]

    text_out_target: TextIO | None = None
    if out_stream is None:
        bin_out: BinaryIO = sys.stdout.buffer
    elif isinstance(out_stream, io.TextIOBase):
        text_out_target = out_stream
        bin_out = io.BytesIO()
    else:
        bin_out = out_stream  # type: ignore[assignment]

    try:
        while True:
            try:
                msg, framing = _read_message_bytes(bin_in)
            except (json.JSONDecodeError, ValueError, UnicodeDecodeError) as exc:
                _write_message_bytes(
                    bin_out,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                    "jsonl",
                )
                continue
            if msg is None:
                return 0
            resp = server.handle_request(msg)
            if resp is not None:
                _write_message_bytes(bin_out, resp, framing)
    finally:
        if text_out_target is not None and isinstance(bin_out, io.BytesIO):
            text_out_target.write(bin_out.getvalue().decode("utf-8"))
            text_out_target.flush()
