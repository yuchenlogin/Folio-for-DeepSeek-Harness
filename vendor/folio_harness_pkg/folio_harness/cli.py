"""Folio CLI — calm, human-first terminal output by default; `--json` opt-in everywhere."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Sequence

from .archive import archive_events, list_archive_batches, read_archive_batch, search_archives, tidy_storage
from .context import _human_bytes, assemble_brief, format_taste_line, render_brief_markdown, render_pulse
from .harnesses import SUPPORTED_HARNESSES, agents_md_snippet, handle_hook, install_harness
from .ledger_web import export_offline_map, serve_map, start_background_map
from .mcp_server import serve_stdio
from .rebirth import create_rebirth
from .reconcile import reconcile_workspace
from .store import FolioStore, default_db_path, find_workspace_root, open_project_store
from .taste import TasteVault


def _emit_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _open(args: argparse.Namespace, *, auto_init: bool = False) -> tuple[FolioStore, TasteVault]:
    ws = getattr(args, "workspace", None)
    db = getattr(args, "db", None)
    store = open_project_store(ws, auto_init=auto_init, db_path=db)
    vault = TasteVault()
    return store, vault


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--workspace", help="Workspace directory (defaults to git root / cwd)")
    common.add_argument("--db", help="Explicit SQLite database path")
    common.add_argument("--json", action="store_true", help="Output structured JSON")

    parser = argparse.ArgumentParser(
        prog="folio",
        description="Folio — Context as an asset across Claude Code, Codex, Antigravity, OpenCode, and DSH.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", parents=[common], help="Initialize Folio in this workspace (auto-migrates .noname/)")
    p_init.add_argument("--name", help="Project name")
    p_init.add_argument("--ceremony", choices=["light", "balanced", "strict"], default="balanced")

    # ceremony
    p_cer = sub.add_parser("ceremony", parents=[common], help="Inspect or change this project's ceremony dial")
    p_cer.add_argument("level", nargs="?", choices=["light", "balanced", "strict"])

    # pulse / status
    p_pulse = sub.add_parser("pulse", parents=[common], help="Show the calm 3-line Folio Pulse receipt")
    p_pulse.add_argument("--harness", default="cli")

    p_status = sub.add_parser("status", parents=[common], help="Show Folio Pulse + storage + integrity summary")
    p_status.add_argument("--harness", default="cli")

    # brief
    p_brief = sub.add_parser("brief", parents=[common], help="Assemble the 4-layer Context Package")
    p_brief.add_argument("--task", default="", help="Focus task to prioritize relevant Canon")
    p_brief.add_argument("--session", default="cli-session")
    p_brief.add_argument("--harness", default="cli")
    p_brief.add_argument("--model")

    # canon / spec / task
    p_canon = sub.add_parser("canon", parents=[common], help="Manage Canon decisions (propose/add/list)")
    canon_sub = p_canon.add_subparsers(dest="subcmd", required=True)
    for act in ("propose", "add"):
        sp = canon_sub.add_parser(act, parents=[common])
        sp.add_argument("--key", required=True)
        sp.add_argument("--title", required=True)
        sp.add_argument("--decision", required=True)
        sp.add_argument("--rationale", required=True)
        sp.add_argument("--consequences", default="")
        sp.add_argument("--non-negotiable", action="store_true")
        sp.add_argument("--path", action="append", default=[], dest="paths")
        sp.add_argument("--harness", default="cli")
        sp.add_argument("--model")
    canon_sub.add_parser("list", parents=[common])

    p_spec = sub.add_parser("spec", parents=[common], help="Manage Spec-native entries (propose/add/list)")
    spec_sub = p_spec.add_subparsers(dest="subcmd", required=True)
    for act in ("propose", "add"):
        sp = spec_sub.add_parser(act, parents=[common])
        sp.add_argument("--key", required=True)
        sp.add_argument("--title", required=True)
        sp.add_argument("--goal", required=True)
        sp.add_argument("--acceptance", action="append", default=[], help="Repeatable verifiable acceptance criterion")
        sp.add_argument("--path", action="append", default=[], dest="paths")
        sp.add_argument("--harness", default="cli")
    spec_sub.add_parser("list", parents=[common])

    p_task = sub.add_parser("task", parents=[common], help="Show active Task checkpoint or update it")
    p_task.add_argument("--objective", help="Update active objective (omit to display current checkpoint)")
    p_task.add_argument("--next-step", default="")
    p_task.add_argument("--blockers", default="")
    p_task.add_argument("--key", default="current")
    p_task.add_argument("--harness", default="cli")
    p_task.add_argument("--model")

    # review (handles BOTH ent_* entries AND inj_* injections!)
    p_rev = sub.add_parser("review", parents=[common], help="Ratify/reject/transition an entry (ent_*) or resolve/dismiss an injection (inj_*)")
    p_rev.add_argument("entry_id")
    p_rev.add_argument(
        "--action",
        choices=["accept", "reject", "defer", "transition", "deprecate", "resolve", "dismiss"],
        required=True,
    )
    p_rev.add_argument("--next-status")
    p_rev.add_argument("--reason")
    p_rev.add_argument("--reviewer", default="user")

    # inbox
    sub.add_parser("inbox", parents=[common], help="List pending Canon/Spec/Taste items and Canon conflicts")

    # rebirth
    p_reb = sub.add_parser("rebirth", parents=[common], help="Commit a verified versioned Rebirth Package (pkg_vN)")
    p_reb.add_argument("--task", required=True)
    p_reb.add_argument("--next-step")
    p_reb.add_argument("--blockers")
    p_reb.add_argument("--force", action="store_true", help="Commit even if Canon conflicts remain unresolved")
    p_reb.add_argument("--session", default="cli-session")
    p_reb.add_argument("--harness", default="cli")
    p_reb.add_argument("--model")

    # inject
    p_inj = sub.add_parser("inject", parents=[common], help="Splice a subagent/reviewer summary without mutating Canon")
    p_inj.add_argument("--agent", required=True)
    p_inj.add_argument("--summary", required=True)
    p_inj.add_argument("--do-not-do", action="append", default=[])
    p_inj.add_argument("--artifact", action="append", default=[])
    p_inj.add_argument("--question", action="append", default=[])
    p_inj.add_argument("--canon-key", action="append", default=[])
    p_inj.add_argument("--confidence", type=float, default=0.8)
    p_inj.add_argument("--session", default="cli-session")
    p_inj.add_argument("--harness", default="cli")

    # taste
    p_taste = sub.add_parser("taste", parents=[common], help="Manage global Personal Taste Vault & Project Taste")
    taste_sub = p_taste.add_subparsers(dest="subcmd", required=True)
    taste_sub.add_parser("list", parents=[common])
    for t_op in ("add", "propose"):
        t_cmd = taste_sub.add_parser(t_op, parents=[common])
        t_cmd.add_argument("--key", required=True)
        t_cmd.add_argument("--kind", choices=["judgment", "reference", "good_enough"], default="judgment")
        t_cmd.add_argument("--scope", choices=["personal", "project"], default="personal")
        t_cmd.add_argument("--keep")
        t_cmd.add_argument("--reject")
        t_cmd.add_argument("--because")
        t_cmd.add_argument("--domain", help="For good_enough: domain name")
        t_cmd.add_argument("--stop-when", help="For good_enough: concrete stopping condition")
        t_cmd.add_argument("--avoid-polishing", help="For good_enough: what not to over-polish")
        t_cmd.add_argument("--title", help="For reference: title of work/song/product")
        t_cmd.add_argument("--medium", help="For reference: ui|prose|code|music|photo|product")
        t_cmd.add_argument("--what-works", help="For reference: why it resonates")
        t_cmd.add_argument("--url-or-path", help="For reference: URL or path")
        t_cmd.add_argument("--content-json", help="Optional custom JSON dict")
        t_cmd.add_argument("--reason")
    t_voice = taste_sub.add_parser("voice", parents=[common])
    t_voice.add_argument("style", nargs="?", choices=["direct", "off"])
    t_rev = taste_sub.add_parser("review", parents=[common])
    t_rev.add_argument("taste_id")
    t_rev.add_argument("--action", choices=["adopt", "pause", "resume", "retire", "refresh"], required=True)

    # reconcile
    sub.add_parser("reconcile", parents=[common], help="Check Canon & Specs against real workspace files & git")

    # record & search
    p_rec = sub.add_parser("record", parents=[common], help="Append a raw evidence event")
    p_rec.add_argument("--session", default="cli-session")
    p_rec.add_argument("--type", required=True, dest="event_type")
    p_rec.add_argument("--text", required=True)
    p_rec.add_argument("--harness", default="cli")
    p_rec.add_argument("--model")

    p_search = sub.add_parser("search", parents=[common], help="Search Canon, Specs, Events, and optional Cold Archives")
    p_search.add_argument("query")
    p_search.add_argument("--include-archive", action="store_true")
    p_search.add_argument("--limit", type=int, default=20)

    # archive & tidy
    p_arc = sub.add_parser("archive", parents=[common], help="Rotate old raw events into verified gzipped cold archives (default keeps latest 120)")
    p_arc.add_argument("--keep-latest", type=int, default=120, help="Live events to retain (default: 120)")
    p_arc.add_argument("--older-than-days", type=int)
    p_arc.add_argument("--dry-run", action="store_true")
    p_arc.add_argument("--list", action="store_true", dest="list_batches")
    p_arc.add_argument("--read-batch")

    p_tidy = sub.add_parser("tidy", parents=[common], help="Archive old events, offload old rebirth snapshots, clean orphan blobs, and VACUUM SQLite")
    p_tidy.add_argument("--keep-latest", type=int, default=200, help="Live events to retain (default: 200)")
    p_tidy.add_argument("--older-than-days", type=int)
    p_tidy.add_argument("--no-archive", action="store_true")

    # map
    p_map = sub.add_parser("map", parents=[common], help="Open local interactive Folio Web Map (127.0.0.1)")
    p_map.add_argument("--export", help="Export read-only offline HTML map to path")
    p_map.add_argument("--port", type=int, default=0)
    p_map.add_argument("--idle-timeout", type=float, default=3600.0)
    p_map.add_argument("--serve-foreground", action="store_true")

    # verify
    sub.add_parser("verify", parents=[common], help="Verify SHA-256 hash chain across live ledger and cold archives")

    # mcp & hook
    p_mcp = sub.add_parser("mcp", parents=[common], help="Run universal stdio MCP server")
    p_mcp.add_argument("--harness", default="mcp")

    p_hook = sub.add_parser("hook", parents=[common], help="Process native harness lifecycle hook on stdin")
    p_hook.add_argument("--harness", choices=["claude", "codex", "antigravity"], required=True)

    # install / uninstall / snippet
    p_inst = sub.add_parser("install", parents=[common], help="Install Folio into AI coding harnesses")
    p_inst.add_argument("target", nargs="?", choices=[*SUPPORTED_HARNESSES, "all"], default="all")
    p_inst.add_argument("--scope", choices=["global", "project"], default="global")
    p_inst.add_argument("--home", type=Path)

    p_uninst = sub.add_parser("uninstall", parents=[common], help="Uninstall Folio from AI coding harnesses")
    p_uninst.add_argument("target", nargs="?", choices=[*SUPPORTED_HARNESSES, "all"], default="all")
    p_uninst.add_argument("--scope", choices=["global", "project"], default="global")
    p_uninst.add_argument("--home", type=Path)

    p_snip = sub.add_parser("snippet", parents=[common], help="Print concise AGENTS.md / CLAUDE.md continuity snippet")
    p_snip.add_argument("kind", nargs="?", choices=["agents"], default="agents")

    return parser


def _build_taste_content(args: argparse.Namespace) -> dict[str, Any]:
    if args.content_json:
        obj = json.loads(args.content_json)
        if not isinstance(obj, dict) or not obj:
            raise ValueError("--content-json must be a non-empty JSON object")
        return obj
    fields = {
        "keep": args.keep,
        "reject": args.reject,
        "because": args.because,
        "domain": args.domain,
        "stop_when": args.stop_when,
        "avoid_polishing": args.avoid_polishing,
        "title": args.title,
        "medium": args.medium,
        "what_works": args.what_works,
        "url_or_path": args.url_or_path,
    }
    content = {k: v for k, v in fields.items() if v}
    if not content:
        raise ValueError(
            "provide concrete taste fields (--keep/--reject/--because, --stop-when/--avoid-polishing, "
            "--title/--what-works, or --content-json)"
        )
    return content


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    cmd = args.command

    # Fail-open wrapper for native hooks: NEVER exit 2 (which blocks Claude Code / Codex!)
    if cmd == "hook":
        try:
            raw = sys.stdin.read()
            res = handle_hook(args.harness, raw)
            if res or args.harness == "antigravity":
                print(json.dumps(res or {}, ensure_ascii=False))
        except Exception as exc:
            print(f"folio hook warning ({args.harness}): {exc}", file=sys.stderr)
            if args.harness == "antigravity":
                print("{}")
        return 0

    try:
        if cmd == "mcp":
            return serve_stdio(workspace=args.workspace, harness=args.harness)

        if cmd in ("install", "uninstall"):
            targets = list(SUPPORTED_HARNESSES) if args.target == "all" else [args.target]
            results = [
                install_harness(
                    t,
                    scope=args.scope,
                    workspace=Path(args.workspace) if args.workspace else None,
                    home=args.home,
                    remove=(cmd == "uninstall"),
                )
                for t in targets
            ]
            if args.json:
                _emit_json(results if len(results) > 1 else results[0])
            else:
                for r in results:
                    mark = "✓" if r["action"] == "installed" else "−"
                    print(f"{mark} {r['harness']:11s} {r['action']} ({r['scope']}) · {len(r['files'])} file(s)")
            return 0

        if cmd == "snippet":
            print(agents_md_snippet())
            return 0

        if cmd == "init":
            root = find_workspace_root(args.workspace)
            db = Path(args.db) if args.db else default_db_path(root)
            with FolioStore(db) as store, TasteVault() as vault:
                proj = store.init_project(root, name=args.name, ceremony_level=args.ceremony)
                brief = assemble_brief(store, vault)
                if args.json:
                    _emit_json({"project": proj, "database": str(db)})
                else:
                    print(render_pulse(brief))
                    print(f"\nInitialized Folio at {db}")
                    if proj.get("git_exclude_added"):
                        print("Added `.folio/` to `.git/info/exclude` (working tree stays clean).")
                    if proj.get("migrated_from_noname"):
                        m = proj["migrated_from_noname"]
                        print(f"Migrated legacy .noname ledger: {m['entries']} entries, {m['taste']} taste, {m['events']} events.")
            return 0

        if cmd == "taste":
            store = None
            try:
                store = open_project_store(args.workspace, auto_init=False, db_path=args.db)
            except ValueError:
                store = None
            with TasteVault() as vault:
                try:
                    if args.subcmd == "list":
                        data = {"writing_voice": vault.get_writing_voice(), "taste": vault.list_taste(store=store)}
                        if args.json:
                            _emit_json(data)
                        else:
                            print(f"◈ Folio Taste · writing voice: {data['writing_voice']['style']}")
                            if not data["taste"]:
                                print("  No active taste yet. Add one with `folio taste add --key ... --keep ... --reject ... --because ...`")
                            for t in data["taste"]:
                                stale = " [revisit >90d]" if t.get("due_for_revisit") else ""
                                print(f"  [{t['scope']:8s} · {t['kind']:11s} · {t['status']}] {t['logical_key']} ({t['id']}){stale}")
                                print(f"    {format_taste_line(t)}")
                    elif args.subcmd == "voice":
                        res = vault.set_writing_voice(args.style) if args.style else vault.get_writing_voice()
                        if args.json:
                            _emit_json(res)
                        else:
                            print(f"◈ Writing voice: {res['style']} ({'enabled' if res['enabled'] else 'disabled'})")
                    elif args.subcmd in ("add", "propose"):
                        content = _build_taste_content(args)
                        if args.subcmd == "add":
                            res = vault.add_authored(
                                logical_key=args.key, kind=args.kind, content=content,
                                scope=args.scope, store=store, reason=args.reason,
                            )
                        else:
                            res = vault.propose_adopted(
                                logical_key=args.key, kind=args.kind, content=content,
                                scope=args.scope, store=store, reason=args.reason,
                            )
                        if args.json:
                            _emit_json(res)
                        else:
                            print(f"◈ Taste `{res['logical_key']}` ({res['id']}) [{res['scope']} · {res['status']}]: {format_taste_line(res)}")
                    elif args.subcmd == "review":
                        res = vault.review(args.taste_id, action=args.action, store=store)
                        if args.json:
                            _emit_json(res)
                        else:
                            print(f"◈ Taste `{res['logical_key']}` ({res['id']}) → {res['status']}")
                finally:
                    if store is not None:
                        store.close()
            return 0

        # Project-scoped commands
        store, vault = _open(args, auto_init=(cmd in ("pulse", "status", "brief", "map")))
        try:
            if cmd == "ceremony":
                proj = store.set_ceremony(args.level) if args.level else store.project()
                if args.json:
                    _emit_json({"ceremony_level": proj["ceremony_level"]})
                else:
                    print(f"◈ Ceremony level: {proj['ceremony_level']}")
            elif cmd == "pulse":
                brief = assemble_brief(store, vault, harness=args.harness)
                _emit_json(brief) if args.json else print(render_pulse(brief))
            elif cmd == "status":
                brief = assemble_brief(store, vault, harness=args.harness)
                integrity = store.verify_integrity()
                out = {
                    "pulse": render_pulse(brief),
                    "project": brief["project"],
                    "canon_version": brief["canon_version"],
                    "route": brief["route"],
                    "reconcile": brief["reconcile"],
                    "storage": brief["storage"],
                    "integrity": integrity,
                    "writing_voice": brief["layers"]["taste"]["writing_voice"],
                }
                if args.json:
                    _emit_json(out)
                else:
                    print(out["pulse"])
                    print(
                        f"  Integrity: {'OK' if integrity['ok'] else 'FAILED'} "
                        f"({integrity['checked_events']} live / {integrity['archived_events']} archived)"
                    )
            elif cmd == "brief":
                brief = assemble_brief(
                    store, vault, task=args.task, session_id=args.session,
                    harness=args.harness, model=args.model, record_route=True,
                )
                _emit_json(brief) if args.json else print(render_brief_markdown(brief))
            elif cmd == "canon":
                if args.subcmd == "list":
                    items = store.list_entries(kind="canon")
                    if args.json:
                        _emit_json(items)
                    else:
                        print(f"◈ Canon ({len(items)} revision(s))")
                        for c in items:
                            nn = " [NON-NEGOTIABLE]" if c["body"].get("non_negotiable") else ""
                            print(f"  [{c['status']:10s} v{c['version']}] {c['logical_key']} ({c['id']}){nn} — {c['title']}")
                else:
                    body: dict[str, Any] = {
                        "decision": args.decision,
                        "rationale": args.rationale,
                        "non_negotiable": bool(args.non_negotiable),
                    }
                    if args.consequences:
                        body["consequences"] = args.consequences
                    if args.paths:
                        body["paths"] = args.paths
                    ev = store.append_event(
                        "cli-session", "canon.authored" if args.subcmd == "add" else "canon.proposed",
                        {"key": args.key, "title": args.title, **body}, harness=args.harness, model=args.model,
                    )
                    res = store.propose_entry(
                        kind="canon", logical_key=args.key, title=args.title, body=body,
                        source_event_ids=[ev.id], proposed_by="user" if args.subcmd == "add" else args.harness,
                        harness=args.harness, model=args.model, auto_accept=(args.subcmd == "add"),
                    )
                    if args.json:
                        _emit_json(res)
                    else:
                        print(f"◈ Canon `{res['logical_key']}` v{res['version']} ({res['id']}) → {res['status']}")
                        if res["status"] == "proposed":
                            print(f"  Ratify: folio review {res['id']} --action accept")
            elif cmd == "spec":
                if args.subcmd == "list":
                    items = store.list_entries(kind="spec")
                    if args.json:
                        _emit_json(items)
                    else:
                        print(f"◈ Specs ({len(items)} revision(s))")
                        for s in items:
                            print(f"  [{s['status']:11s} v{s['version']}] {s['logical_key']} ({s['id']}) — {s['title']}")
                else:
                    body = {"goal": args.goal}
                    if args.acceptance:
                        body["acceptance"] = args.acceptance if len(args.acceptance) > 1 else args.acceptance[0]
                    if args.paths:
                        body["paths"] = args.paths
                    ev = store.append_event(
                        "cli-session", "spec.authored" if args.subcmd == "add" else "spec.proposed",
                        {"key": args.key, "title": args.title, **body}, harness=args.harness,
                    )
                    res = store.propose_entry(
                        kind="spec", logical_key=args.key, title=args.title, body=body,
                        source_event_ids=[ev.id], proposed_by="user" if args.subcmd == "add" else args.harness,
                        harness=args.harness, auto_accept=(args.subcmd == "add"),
                    )
                    if args.json:
                        _emit_json(res)
                    else:
                        print(f"◈ Spec `{res['logical_key']}` v{res['version']} ({res['id']}) → {res['status']}")
                        if res["status"] == "proposed":
                            print(f"  Ratify: folio review {res['id']} --action accept")
            elif cmd == "task":
                if not args.objective:
                    active_tasks = store.list_entries(kind="task", active_only=True)
                    if args.json:
                        _emit_json(active_tasks)
                    else:
                        if not active_tasks:
                            print("◈ No active task checkpoint yet. Set one with `folio task --objective \"...\" --next-step \"...\"`.")
                        for t in active_tasks:
                            print(f"◈ Task `{t['logical_key']}` v{t['version']} ({t['harness']})")
                            print(f"  Objective: {t['body'].get('objective') or t['title']}")
                            if t["body"].get("next_step"):
                                print(f"  Next step: {t['body']['next_step']}")
                            if t["body"].get("blockers"):
                                print(f"  Blockers:  {t['body']['blockers']}")
                else:
                    body = {"objective": args.objective}
                    if args.next_step:
                        body["next_step"] = args.next_step
                    if args.blockers:
                        body["blockers"] = args.blockers
                    ev = store.append_event("cli-session", "task.checkpoint", {"key": args.key, **body}, harness=args.harness, model=args.model)
                    res = store.propose_entry(
                        kind="task", logical_key=args.key, title=args.objective[:120], body=body,
                        source_event_ids=[ev.id], proposed_by=args.harness, harness=args.harness, model=args.model,
                    )
                    if args.json:
                        _emit_json(res)
                    else:
                        print(f"◈ Task `{res['logical_key']}` v{res['version']} ({res['id']}) → {res['status']}")
            elif cmd == "review":
                if args.entry_id.startswith("inj_"):
                    status = "resolved" if args.action in ("resolve", "accept") else "dismissed"
                    res = store.resolve_injection(args.entry_id, status=status, note=args.reason)
                    if args.json:
                        _emit_json(res)
                    else:
                        print(f"◈ Injection `{res['id']}` ({res['source_agent']}) → {res['status']}")
                else:
                    res = store.review_entry(
                        args.entry_id, action=args.action, reviewer_id=args.reviewer,
                        reason=args.reason, next_status=args.next_status,
                    )
                    if args.json:
                        _emit_json(res)
                    else:
                        print(f"◈ {res['kind'].title()} `{res['logical_key']}` v{res['version']} ({res['id']}) → {res['status']}")
            elif cmd == "inbox":
                out = {
                    "pending_entries": store.list_entries(pending_only=True),
                    "pending_taste": vault.list_taste(store=store, status="candidate"),
                    "active_injections": store.list_injections(active_only=True),
                }
                if args.json:
                    _emit_json(out)
                else:
                    pe, pt, inj = out["pending_entries"], out["pending_taste"], out["active_injections"]
                    if not pe and not pt and not inj:
                        print("◈ Inbox clear — nothing waiting for your judgment.")
                    if pe:
                        print(f"◈ Pending Proposals ({len(pe)})")
                        for p in pe:
                            rev = f" (revises {p['supersedes_id']})" if p.get("supersedes_id") else ""
                            print(f"  [{p['kind']:5s}] {p['logical_key']} v{p['version']} ({p['id']}){rev} — {p['title']}")
                            print(f"         folio review {p['id']} --action accept")
                    if inj:
                        print(f"◈ Active Injections ({len(inj)})")
                        for i in inj:
                            cf = f" ⚠ conflicts with {', '.join(c['canon_key'] for c in i['conflicts'])}" if i["conflicts"] else ""
                            print(f"  [{i['source_agent']}] ({i['id']}){cf}: {i['summary'][:100]}")
                            print(f"         folio review {i['id']} --action resolve|dismiss --reason \"...\"")
                    if pt:
                        print(f"◈ Taste Candidates ({len(pt)})")
                        for t in pt:
                            print(f"  [{t['scope']}] {t['logical_key']} ({t['id']}): {format_taste_line(t)}")
                            print(f"         folio taste review {t['id']} --action adopt")
            elif cmd == "rebirth":
                res = create_rebirth(
                    store, vault, task=args.task, next_step=args.next_step, blockers=args.blockers,
                    session_id=args.session, harness=args.harness, model=args.model, force=args.force,
                )
                if args.json:
                    _emit_json(res)
                else:
                    print(f"◈ Rebirth committed: {res['package_id']} · Fidelity {res['fidelity']['score']:.2f} ({res['fidelity']['verdict']})")
                    for w in res["fidelity"]["warnings"]:
                        print(f"  ⚠ {w}")
                    print("\n" + res["handoff_markdown"])
            elif cmd == "inject":
                res = store.add_injection(
                    session_id=args.session, source_agent=args.agent, summary=args.summary,
                    harness=args.harness, artifacts=args.artifact, open_questions=args.question,
                    do_not_do=args.do_not_do, confidence=args.confidence, related_canon_keys=args.canon_key,
                )
                if args.json:
                    _emit_json(res)
                else:
                    print(f"◈ Injected `{res['id']}` from `{res['source_agent']}` (Canon untouched).")
                    for cf in res["conflicts"]:
                        print(f"  ⚠ Conflicts with Canon `{cf['canon_key']}` v{cf['canon_version']}: {cf['reason']}")
                        print(f"    Adjudicate: folio review {res['id']} --action resolve|dismiss")
            elif cmd == "reconcile":
                rep = reconcile_workspace(store, vault)
                if args.json:
                    _emit_json(rep)
                else:
                    print(f"◈ Reconcile: {rep['status']} ({rep['drift_count']} warning/error finding(s))")
                    if not rep["findings"]:
                        print("  Canon, Specs, and workspace files are aligned.")
                    for f in rep["findings"]:
                        print(f"  [{f['severity'].upper():5s}] {f['message']}")
            elif cmd == "record":
                ev = store.append_event(
                    args.session, args.event_type, {"text": args.text},
                    harness=args.harness, model=args.model,
                )
                out = {"id": ev.id, "seq": ev.seq, "event_type": ev.event_type, "row_hash": ev.row_hash}
                if args.json:
                    _emit_json(out)
                else:
                    print(f"◈ Recorded {ev.id} ({ev.event_type})")
            elif cmd == "search":
                res = store.search(args.query, limit=args.limit)
                if args.include_archive:
                    res["archived_events"] = search_archives(store, args.query, limit=args.limit)
                if args.json:
                    _emit_json(res)
                else:
                    arch = res.get("archived_events", [])
                    print(
                        f"◈ Search `{res['query']}`: {len(res['entries'])} entries, "
                        f"{len(res['injections'])} injections, {len(res['events'])} live events"
                        + (f", {len(arch)} archived" if args.include_archive else "")
                    )
                    for e in res["entries"][:10]:
                        print(f"  [{e['kind']}/{e['status']}] {e['logical_key']} ({e['id']}): {e['title']}")
                    for i in res["injections"][:5]:
                        print(f"  [inject/{i['status']}] {i['source_agent']} ({i['id']}): {i['summary'][:100]}")
                    for ev in res["events"][:10]:
                        print(f"  [event {ev['event_type']}] {ev['id']} ({ev['harness']})")
                    for ae in arch[:10]:
                        print(f"  [archive {ae['archive_batch_id']}] {ae['id']} ({ae['event_type']})")
            elif cmd == "archive":
                if args.list_batches:
                    batches = list_archive_batches(store)
                    if args.json:
                        _emit_json(batches)
                    else:
                        print(f"◈ Cold Archives ({len(batches)} batch(es))")
                        for b in batches:
                            print(f"  {b['id']} · {b['event_count']} events · {_human_bytes(b['original_bytes'])} → {_human_bytes(b['compressed_bytes'])} · {b['file_relpath']}")
                elif args.read_batch:
                    _emit_json(read_archive_batch(store, args.read_batch))
                else:
                    res = archive_events(
                        store, keep_latest=args.keep_latest, older_than_days=args.older_than_days, dry_run=args.dry_run,
                    )
                    if args.json:
                        _emit_json(res)
                    else:
                        prefix = "[dry-run] " if res.get("dry_run") else ""
                        if res["archived"] == 0:
                            print(f"◈ {prefix}Archive: 0 events archived ({res.get('reason', 'up to date')})")
                        else:
                            print(
                                f"◈ {prefix}Archived {res['archived']} event(s) ({res['remaining']} live) · "
                                f"{_human_bytes(res['original_bytes'])} → {_human_bytes(res['compressed_bytes'])}"
                            )
            elif cmd == "tidy":
                res = tidy_storage(
                    store, keep_latest_events=args.keep_latest, older_than_days=args.older_than_days,
                    archive=not args.no_archive,
                )
                if args.json:
                    _emit_json(res)
                else:
                    print(
                        f"◈ Tidy complete: {_human_bytes(res['before_bytes'])} → {_human_bytes(res['after_bytes'])} "
                        f"(reclaimed {_human_bytes(res['reclaimed_bytes'])})"
                    )
                    print(
                        f"  Archived: {res['archive'].get('archived', 0)} events · Compacted rebirths: {res['compacted_rebirths']} · "
                        f"Orphan blobs removed: {res['removed_orphan_blobs']} · Integrity: {'OK' if res['integrity_ok'] else 'FAILED'}"
                    )
            elif cmd == "verify":
                rep = store.verify_integrity()
                if args.json:
                    _emit_json(rep)
                else:
                    print(
                        f"◈ Integrity: {'VERIFIED' if rep['ok'] else 'FAILED'} "
                        f"({rep['checked_events']} live / {rep['archived_events']} archived events, {len(rep['mismatches'])} mismatch(es))"
                    )
                return 0 if rep["ok"] else 1
            elif cmd == "map":
                if args.export:
                    out_p = export_offline_map(store, vault, Path(args.export))
                    if args.json:
                        _emit_json({"exported": str(out_p)})
                    else:
                        print(f"◈ Exported offline Folio Map to {out_p}")
                elif args.serve_foreground:
                    db_p = store.db_path
                    vp = vault.vault_path
                    vault.close()
                    store.close()

                    def _announce(info: dict[str, Any]) -> None:
                        print(json.dumps(info, ensure_ascii=False), flush=True)
                        # Detach stdout after printing readiness line so background parent pipe never breaks
                        try:
                            devnull = open(os.devnull, "w")
                            os.dup2(devnull.fileno(), sys.stdout.fileno())
                        except OSError:
                            pass

                    serve_map(
                        db_p, vp, port=args.port, idle_timeout=args.idle_timeout, ready_callback=_announce,
                    )
                    return 0
                else:
                    info = start_background_map(store.db_path, vault.vault_path, idle_timeout=args.idle_timeout)
                    if args.json:
                        _emit_json(info)
                    else:
                        brief = assemble_brief(store, vault)
                        print(render_pulse(brief))
                        print(f"\nLive Web Map (127.0.0.1, private token): {info['url']}")
        finally:
            vault.close()
            store.close()
        return 0
    except Exception as exc:
        print(f"folio error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
