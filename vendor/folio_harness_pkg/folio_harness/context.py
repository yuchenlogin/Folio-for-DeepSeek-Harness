"""4-Layer Context Package assembly with per-layer budgets + The Folio Pulse.

Fixes from simulation & design critique:
- Explicit per-layer UTF-8 byte budgets (Canon 35%, Specs+Task 30%, Injections 15%,
  Taste 10%, Drift+Pending 10%) so Taste and Drift Alerts are NEVER silently amputated!
- All Taste kinds (`judgment`, `good_enough`, `reference`, custom dicts) render every
  non-empty field cleanly (never blank `Stop when:`).
- Active `good_enough` stopping criteria also surface right beside active Tasks.
- Pulse uses clear units (`Window: 11/35 events`), avoids double-counting Canon
  conflicts inside Drift, hides default `voice:direct` noise, and guides cleanly when
  proposals are waiting on an otherwise empty folio.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any

from .reconcile import reconcile_workspace
from .router import Router
from .store import FolioStore, git_info, parse_utc
from .taste import TasteVault


def _human_age(iso_ts: str | None) -> str:
    dt = parse_utc(iso_ts)
    if dt is None:
        return "just now"
    delta = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


def _human_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.2f} MB"


def _relevance_score(entry: dict[str, Any], task_terms: set[str]) -> int:
    if not task_terms:
        return 0
    hay = f"{entry['logical_key']} {entry['title']} {json.dumps(entry['body'], ensure_ascii=False)}".lower()
    return sum(1 for t in task_terms if t in hay)


def format_taste_line(item: dict[str, Any]) -> str:
    """Format any Taste entry cleanly without ever dropping non-empty fields."""
    c = item.get("content") or {}
    kind = item.get("kind", "judgment")
    parts: list[str] = []

    if kind == "judgment":
        if c.get("keep"):
            parts.append(f"Keep: {c['keep']}")
        if c.get("reject"):
            parts.append(f"Reject: {c['reject']}")
        if c.get("because"):
            parts.append(f"Because: {c['because']}")
        used = {"keep", "reject", "because"}
    elif kind == "good_enough":
        domain = c.get("domain")
        if domain:
            parts.append(f"[{domain}]")
        if c.get("stop_when"):
            parts.append(f"Stop when: {c['stop_when']}")
        if c.get("avoid_polishing"):
            parts.append(f"Avoid over-polishing: {c['avoid_polishing']}")
        if c.get("keep"):
            parts.append(f"Keep: {c['keep']}")
        if c.get("reject"):
            parts.append(f"Skip: {c['reject']}")
        if c.get("because"):
            parts.append(f"Because: {c['because']}")
        used = {"domain", "stop_when", "avoid_polishing", "keep", "reject", "because"}
    elif kind == "reference":
        title = c.get("title") or item["logical_key"]
        med = f" ({c['medium']})" if c.get("medium") else ""
        parts.append(f"{title}{med}")
        if c.get("what_works"):
            parts.append(f"What works: {c['what_works']}")
        if c.get("url_or_path"):
            parts.append(f"Ref: {c['url_or_path']}")
        used = {"title", "medium", "what_works", "url_or_path"}
    else:
        used = set()

    # Include any extra custom fields so user data is NEVER silently dropped!
    for k, v in c.items():
        if k not in used and v not in (None, "", [], {}):
            parts.append(f"{k}: {v}")

    return " | ".join(parts) if parts else json.dumps(c, ensure_ascii=False)


def assemble_brief(
    store: FolioStore,
    vault: TasteVault,
    *,
    task: str = "",
    session_id: str = "default",
    harness: str = "cli",
    model: str | None = None,
    include_reconcile: bool = True,
    record_route: bool = False,
) -> dict[str, Any]:
    """Assemble the canonical 4-layer Context Package."""
    proj = store.project()
    root = Path(proj["workspace_root"])
    git = git_info(root)

    task_terms = {
        t.lower()
        for t in re.findall(r"[a-zA-Z0-9_\-]{3,}|[\u4e00-\u9fff]{2,}", task or "")
    }

    canon = store.list_entries(kind="canon", active_only=True)
    if task_terms:
        canon.sort(
            key=lambda e: (
                bool(e["body"].get("non_negotiable")),
                _relevance_score(e, task_terms),
                e["created_at"],
            ),
            reverse=True,
        )

    specs = store.list_entries(kind="spec", active_only=True)
    tasks = store.list_entries(kind="task", active_only=True)
    injections = store.list_injections(active_only=True)

    personal_taste = vault.list_taste(scope="personal", status="active")
    project_taste = vault.list_taste(store=store, scope="project", status="active")
    pending_taste = vault.list_taste(store=store, status="candidate")
    writing_voice = vault.get_writing_voice()

    pending_entries = store.list_entries(pending_only=True)
    router = Router(store)
    route = router.decide(
        session_id=session_id,
        harness=harness,
        model=model,
        record=record_route,
    )

    reconcile = reconcile_workspace(store, vault) if include_reconcile else None
    storage = store.storage_stats()
    last_act = store.last_activity()
    last_rebirth = store.latest_rebirth()

    return {
        "schema": "folio.brief.v1",
        "project": proj,
        "canon_version": store.canon_version(),
        "task_query": task,
        "git": git,
        "route": route.to_dict(),
        "last_activity": last_act,
        "last_rebirth": {
            "id": last_rebirth["id"],
            "harness": last_rebirth["harness"],
            "model": last_rebirth["model"],
            "fidelity_score": last_rebirth["fidelity_score"],
            "created_at": last_rebirth["created_at"],
        }
        if last_rebirth
        else None,
        "layers": {
            "canon": canon,
            "specs": specs,
            "tasks": tasks,
            "injections": injections,
            "taste": {
                "influence": "soft",
                "writing_voice": writing_voice,
                "personal": personal_taste,
                "project": project_taste,
            },
        },
        "pending": {
            "entries": pending_entries,
            "taste": pending_taste,
            "conflict_count": sum(len(i["conflicts"]) for i in injections),
        },
        "reconcile": reconcile,
        "storage": storage,
    }


def render_pulse(brief: dict[str, Any]) -> str:
    """Render the calm 3-line Folio Pulse receipt."""
    proj_name = brief["project"]["name"]
    canon_list = brief["layers"]["canon"]
    specs = brief["layers"]["specs"]
    tasks = brief["layers"]["tasks"]
    p_taste = brief["layers"]["taste"]["personal"]
    proj_taste = brief["layers"]["taste"]["project"]
    voice = brief["layers"]["taste"]["writing_voice"]
    pending_count = len(brief["pending"]["entries"]) + len(brief["pending"]["taste"])
    conflicts = brief["pending"]["conflict_count"]
    route = brief["route"]
    storage = brief["storage"]
    reconcile = brief.get("reconcile")

    is_empty = not canon_list and not specs and not tasks and not brief.get("last_rebirth")
    taste_label = f"{len(p_taste)} personal" + (f"+{len(proj_taste)} project" if proj_taste else "")
    voice_suffix = " · voice:off" if voice["style"] == "off" else ""

    if is_empty:
        lines = [f"◈ Folio · {proj_name} · Ready · Taste {taste_label}{voice_suffix}"]
        if pending_count:
            lines.append(
                f"  {pending_count} proposal(s) awaiting your ratification — run `folio inbox` or `folio map`."
            )
        else:
            lines.append("  Blank folio — decisions, specs, and handoffs you ratify will compound here.")
        return "\n".join(lines)

    canon_ver = brief["canon_version"]
    header = (
        f"◈ Folio · {proj_name} · Canon v{canon_ver} ({len(canon_list)} active) · "
        f"Specs {len(specs)} · Taste {taste_label}{voice_suffix}"
    )

    last_act = brief.get("last_activity")
    active_next = ""
    if tasks:
        t0 = tasks[0]
        active_next = t0["body"].get("next_step") or t0["body"].get("objective") or t0["title"]
    elif last_act:
        active_next = last_act.get("summary") or ""
    if len(active_next) > 88:
        active_next = active_next[:85].rstrip() + "…"

    if last_act:
        who = last_act.get("harness") or "cli"
        if last_act.get("model"):
            who = f"{who}/{last_act['model']}"
        age = _human_age(last_act.get("at"))
        line2 = f"  Continuity: {who} ({age})" + (f' → "{active_next}"' if active_next else "")
    else:
        line2 = f'  Next: "{active_next}"' if active_next else "  Continuity: Canon loaded."

    sig = route["signals"]
    parts = [f"Window: {sig['events_since_rebirth']}/{sig['rebirth_threshold']} events ({route['route']})"]
    if pending_count:
        parts.append(f"Pending: {pending_count} review")
    if conflicts:
        parts.append(f"⚠ {conflicts} Canon conflict")
    code_drift = reconcile.get("code_drift_count", 0) if reconcile else 0
    if code_drift:
        parts.append(f"Drift: {code_drift} code")
    parts.append(f"Ledger: {_human_bytes(storage['total_bytes'])}")
    if storage.get("suggest_tidy"):
        parts.append("run `folio tidy`")

    return "\n".join([header, line2, "  " + " · ".join(parts)])


def _fit_section(title: str, items: list[str], budget_bytes: int | None) -> str:
    header = f"## {title}\n"
    if not items:
        return header + "_None._\n"
    if budget_bytes is None:
        return header + "\n".join(items) + "\n"
    out = [header.rstrip("\n")]
    used = len(header.encode("utf-8"))
    omitted = 0
    for item in items:
        sz = len(item.encode("utf-8")) + 1
        if used + sz <= budget_bytes or len(out) == 1:
            out.append(item)
            used += sz
        else:
            omitted += 1
    if omitted:
        out.append(f"_({omitted} more item(s) omitted to fit layer budget; run `folio brief` for full view.)_")
    return "\n".join(out) + "\n"


def render_brief_markdown(
    brief: dict[str, Any],
    *,
    include_pulse: bool = True,
    max_bytes: int | None = None,
) -> str:
    """Render a model-agnostic 4-layer Context Package with explicit per-layer budgets."""
    proj = brief["project"]
    git = brief["git"]
    git_label = f"`{git['branch']}@{git['short_head']}`" if git.get("is_git") else "non-git"
    if git.get("dirty_count"):
        git_label += f" ({git['dirty_count']} dirty)"

    preamble_lines: list[str] = []
    if include_pulse:
        preamble_lines.append(render_pulse(brief))
        preamble_lines.append("")
    preamble_lines.extend(
        [
            f"# Folio Context Package · {proj['name']}",
            f"- Workspace: `{proj['workspace_root']}` · Git: {git_label} · Ceremony: `{proj['ceremony_level']}`",
            f"- Route: **{brief['route']['route']}** — {brief['route']['reason']}",
        ]
    )
    preamble = "\n".join(preamble_lines) + "\n"

    # Per-layer explicit budgets (honoring architecture.md §2.3) so Taste & Drift are NEVER dropped
    body_budget = max(1200, max_bytes - len(preamble.encode("utf-8"))) if max_bytes is not None else None
    b_canon = int(body_budget * 0.35) if body_budget else None
    b_work = int(body_budget * 0.30) if body_budget else None
    b_inj = int(body_budget * 0.15) if body_budget else None
    b_taste = int(body_budget * 0.12) if body_budget else None
    b_tail = int(body_budget * 0.10) if body_budget else None

    sections: list[str] = [preamble]
    sec_num = 1

    # Layer 1: Canon
    canon_items: list[str] = []
    for item in brief["layers"]["canon"]:
        tag = " **[NON-NEGOTIABLE]**" if item["body"].get("non_negotiable") else ""
        lines = [f"- **`{item['logical_key']}`** (v{item['version']}){tag}: {item['title']}"]
        if item["body"].get("decision") and item["body"]["decision"] != item["title"]:
            lines.append(f"  - Decision: {item['body']['decision']}")
        if item["body"].get("rationale"):
            lines.append(f"  - Rationale: {item['body']['rationale']}")
        if item["body"].get("consequences"):
            lines.append(f"  - Consequences: {item['body']['consequences']}")
        canon_items.append("\n".join(lines))
    sections.append(_fit_section(f"{sec_num}. Canon (Project Constitution · Read-Only)", canon_items, b_canon))
    sec_num += 1

    # Layer 2: Specs, Task & Good-Enough stopping bars
    work_items: list[str] = []
    for sp in brief["layers"]["specs"]:
        lines = [f"- **Spec `{sp['logical_key']}`** [`{sp['status']}` v{sp['version']}]: {sp['title']}"]
        if sp["body"].get("goal"):
            lines.append(f"  - Goal: {sp['body']['goal']}")
        acc = sp["body"].get("acceptance")
        if isinstance(acc, list) and acc:
            lines.append(f"  - Acceptance: {'; '.join(str(a) for a in acc)}")
        elif acc:
            lines.append(f"  - Acceptance: {acc}")
        if sp["body"].get("paths"):
            lines.append(f"  - Paths: {', '.join(str(p) for p in sp['body']['paths'])}")
        work_items.append("\n".join(lines))
    for t in brief["layers"]["tasks"]:
        lines = [f"- **Task `{t['logical_key']}`** (by `{t['harness']}`): {t['title']}"]
        if t["body"].get("objective"):
            lines.append(f"  - Objective: {t['body']['objective']}")
        if t["body"].get("next_step"):
            lines.append(f"  - Next step: {t['body']['next_step']}")
        if t["body"].get("blockers"):
            lines.append(f"  - Blockers: {t['body']['blockers']}")
        work_items.append("\n".join(lines))
    good_enough = [
        t for t in (brief["layers"]["taste"]["personal"] + brief["layers"]["taste"]["project"])
        if t["kind"] == "good_enough"
    ]
    for ge in good_enough[:3]:
        work_items.append(f"- **Good-Enough Bar (`{ge['logical_key']}`)**: {format_taste_line(ge)}")
    sections.append(_fit_section(f"{sec_num}. Active Specs & Task State", work_items, b_work))
    sec_num += 1

    # Layer 3: Multi-agent Injections (only if present, sequential numbering!)
    injections = brief["layers"]["injections"]
    if injections:
        inj_items: list[str] = []
        for inj in injections:
            lines = [
                f"- **From `{inj['source_agent']}`** (`{inj['id']}`, conf {inj['confidence']:.2f}, `{inj['harness']}`): {inj['summary']}"
            ]
            if inj["do_not_do"]:
                lines.append(f"  - Do NOT do: {'; '.join(inj['do_not_do'])}")
            if inj["artifacts"]:
                lines.append(f"  - Artifacts: {', '.join(inj['artifacts'])}")
            if inj["open_questions"]:
                lines.append(f"  - Open questions: {'; '.join(inj['open_questions'])}")
            for cf in inj["conflicts"]:
                lines.append(
                    f"  - **⚠ CONFLICT WITH CANON `{cf['canon_key']}` (v{cf['canon_version']})**: "
                    f"{cf['reason']} (adjudicate via `folio review {inj['id']} --action resolve|dismiss`)"
                )
            inj_items.append("\n".join(lines))
        sections.append(_fit_section(f"{sec_num}. Appended Injections (Spliced · Never Mutates Canon)", inj_items, b_inj))
        sec_num += 1

    # Layer 4: Taste (Personal + Project)
    taste = brief["layers"]["taste"]
    taste_items: list[str] = []
    for item in taste["personal"] + taste["project"]:
        scope_badge = "Personal" if item["scope"] == "personal" else "Project"
        stale = " _(revisit soon)_" if item.get("due_for_revisit") else ""
        taste_items.append(f"- [{scope_badge} · {item['kind']} · `{item['logical_key']}`] {format_taste_line(item)}{stale}")
    sections.append(_fit_section(f"{sec_num}. Taste (Soft Influence · Examples & Judgments)", taste_items, b_taste))
    sec_num += 1

    # Layer 5: Drift & Pending
    tail_items: list[str] = []
    reconcile = brief.get("reconcile")
    if reconcile and reconcile.get("findings"):
        for f in reconcile["findings"][:6]:
            tail_items.append(f"- **[{f['severity'].upper()}]** {f['message']}")
    for pe in brief["pending"]["entries"][:6]:
        tail_items.append(f"- Pending `{pe['kind']}/{pe['logical_key']}` (`{pe['id']}`): {pe['title']}")
    for pt in brief["pending"]["taste"][:4]:
        tail_items.append(f"- Pending `taste/{pt['logical_key']}` (`{pt['id']}`, {pt['scope']}): awaiting adoption")
    if tail_items:
        sections.append(_fit_section(f"{sec_num}. Drift & Pending Judgment (Unapproved)", tail_items, b_tail))

    return "\n".join(sections).strip() + "\n"
