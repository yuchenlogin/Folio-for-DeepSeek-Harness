"""Context Compaction + Deterministic Rebirth Fidelity Test + Honest Conflict Gate."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .context import assemble_brief, render_brief_markdown
from .store import FolioStore, git_info
from .taste import TasteVault


def evaluate_rebirth_fidelity(brief: dict[str, Any]) -> dict[str, Any]:
    """Verify whether a fresh model/harness can accurately take over from this package."""
    canon = brief["layers"]["canon"]
    specs = brief["layers"]["specs"]
    tasks = brief["layers"]["tasks"]
    injections = brief["layers"]["injections"]

    checks: list[dict[str, Any]] = []

    has_objective = any(
        bool(t["body"].get("objective") or t["title"]) for t in tasks
    ) or any(bool(s["body"].get("goal") or s["title"]) for s in specs)
    checks.append(
        {
            "dimension": "objective",
            "passed": has_objective,
            "weight": 0.25,
            "detail": "Clear current objective or active spec present."
            if has_objective
            else "Missing active Task objective or Spec goal — a fresh window will not know what to build.",
        }
    )

    if not canon:
        rationale_ok = True
        rationale_detail = "No Canon entries yet (neutral)."
        rationale_score = 0.15
    else:
        with_rationale = [c for c in canon if str(c["body"].get("rationale", "")).strip()]
        ratio = len(with_rationale) / len(canon)
        rationale_ok = ratio >= 0.8
        rationale_score = 0.25 * ratio
        rationale_detail = (
            f"{len(with_rationale)}/{len(canon)} Canon entries include explicit rationale."
            if rationale_ok
            else f"Only {len(with_rationale)}/{len(canon)} Canon entries explain WHY — add rationales to prevent cross-model drift."
        )
    checks.append(
        {
            "dimension": "decisions_and_rationale",
            "passed": rationale_ok,
            "weight": 0.25,
            "score": round(rationale_score, 3),
            "detail": rationale_detail,
        }
    )

    has_next = any(bool(str(t["body"].get("next_step", "")).strip()) for t in tasks)
    checks.append(
        {
            "dimension": "next_step",
            "passed": has_next,
            "weight": 0.20,
            "detail": "Concrete next step recorded in active Task checkpoint."
            if has_next
            else "No explicit `next_step` in active Task — add one before handing off.",
        }
    )

    unresolved_conflicts = brief["pending"]["conflict_count"]
    has_guardrails = any(c["body"].get("non_negotiable") for c in canon) or any(
        i["do_not_do"] for i in injections
    )
    guard_ok = unresolved_conflicts == 0
    checks.append(
        {
            "dimension": "guardrails_and_conflicts",
            "passed": guard_ok,
            "weight": 0.15,
            "detail": (
                "No unresolved Canon conflicts"
                + (" and explicit guardrails recorded." if has_guardrails else ".")
                if guard_ok
                else f"{unresolved_conflicts} unresolved injection conflict(s) with Canon — adjudicate before handoff."
            ),
        }
    )

    has_git = bool(brief["git"].get("head"))
    has_sources = any(e["source_event_ids"] for e in (canon + specs + tasks))
    prov_ok = has_git or has_sources
    checks.append(
        {
            "dimension": "provenance",
            "passed": prov_ok,
            "weight": 0.15,
            "detail": "Package anchored to git HEAD and/or append-only source events."
            if prov_ok
            else "No git commit or source event provenance found.",
        }
    )

    score = 0.0
    for ch in checks:
        if "score" in ch:
            score += ch["score"]
        elif ch["passed"]:
            score += ch["weight"]
    score = round(min(1.0, score), 3)

    verdict = "ready" if score >= 0.75 and unresolved_conflicts == 0 else "needs_attention"
    warnings = [c["detail"] for c in checks if not c["passed"]]
    return {
        "score": score,
        "verdict": verdict,
        "checks": checks,
        "warnings": warnings,
    }


def _compute_diff(prev_pkg: dict[str, Any] | None, current_brief: dict[str, Any]) -> dict[str, Any]:
    cur_canon = {e["logical_key"]: (e["version"], e["title"]) for e in current_brief["layers"]["canon"]}
    cur_specs = {e["logical_key"]: (e["status"], e["version"], e["title"]) for e in current_brief["layers"]["specs"]}
    cur_tasks = {e["logical_key"]: (e["version"], e["title"]) for e in current_brief["layers"]["tasks"]}

    if prev_pkg is None:
        return {
            "initial": True,
            "canon_added": sorted(cur_canon.keys()),
            "canon_changed": [],
            "canon_removed": [],
            "specs_changed": sorted(cur_specs.keys()),
            "tasks_changed": sorted(cur_tasks.keys()),
        }

    prev_layers = prev_pkg.get("layers", {})
    prev_canon = {e["logical_key"]: (e["version"], e["title"]) for e in prev_layers.get("canon", [])}
    prev_specs = {e["logical_key"]: (e["status"], e["version"], e["title"]) for e in prev_layers.get("specs", [])}
    prev_tasks = {e["logical_key"]: (e["version"], e["title"]) for e in prev_layers.get("tasks", [])}

    return {
        "initial": False,
        "canon_added": sorted(k for k in cur_canon if k not in prev_canon),
        "canon_changed": sorted(k for k in cur_canon if k in prev_canon and cur_canon[k] != prev_canon[k]),
        "canon_removed": sorted(k for k in prev_canon if k not in cur_canon),
        "specs_changed": sorted(k for k in cur_specs if prev_specs.get(k) != cur_specs[k]),
        "tasks_changed": sorted(k for k in cur_tasks if prev_tasks.get(k) != cur_tasks[k]),
    }


def _takeover_check_block(brief: dict[str, Any]) -> str:
    tasks = brief["layers"]["tasks"]
    canon = brief["layers"]["canon"]
    injections = brief["layers"]["injections"]
    obj = tasks[0]["body"].get("objective") if tasks else (brief["layers"]["specs"][0]["title"] if brief["layers"]["specs"] else "(none)")
    nxt = tasks[0]["body"].get("next_step") if tasks else "(define next step)"
    non_neg = [f"`{c['logical_key']}`" for c in canon if c["body"].get("non_negotiable")]
    dnt = [d for i in injections for d in i.get("do_not_do", [])][:3]
    lines = [
        "## Takeover Check (For the Receiving Window / Model)",
        f"- **Objective**: {obj}",
        f"- **Active Non-Negotiables**: {', '.join(non_neg) if non_neg else 'None marked'}",
        f"- **Concrete Next Step**: {nxt or '(not set)'}",
        f"- **Do Not Touch**: {'; '.join(dnt) if dnt else 'Respect ratified Canon above'}",
    ]
    return "\n".join(lines) + "\n"


def create_rebirth(
    store: FolioStore,
    vault: TasteVault,
    *,
    task: str,
    next_step: str | None = None,
    blockers: str | None = None,
    session_id: str = "default",
    harness: str = "cli",
    model: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Checkpoint current Task state, run Rebirth Fidelity Test, and commit pkg_vN.

    Honors architecture.md §13.1: refuses to commit when unresolved Canon conflicts
    exist unless `force=True` is explicitly passed.
    """
    proj = store.project()
    active_inj = store.list_injections(active_only=True)
    conflicts = [c for i in active_inj for c in i["conflicts"]]
    if conflicts and not force:
        ids = ", ".join(sorted({i["id"] for i in active_inj if i["conflicts"]}))
        raise ValueError(
            f"Refusing rebirth while {len(conflicts)} Canon conflict(s) remain unresolved ({ids}). "
            f"Adjudicate via `folio review <inj_id> --action resolve|dismiss` or pass `--force`."
        )

    git = git_info(Path(proj["workspace_root"]))
    ev = store.append_event(
        session_id=session_id,
        event_type="rebirth.requested",
        payload={
            "task": task,
            "next_step": next_step,
            "blockers": blockers,
            "git_head": git.get("head"),
            "git_branch": git.get("branch"),
        },
        harness=harness,
        model=model,
    )
    if task.strip():
        body: dict[str, Any] = {
            "objective": task.strip(),
            "git_head": git.get("head"),
            "git_branch": git.get("branch"),
        }
        if next_step and next_step.strip():
            body["next_step"] = next_step.strip()
        if blockers and blockers.strip():
            body["blockers"] = blockers.strip()
        store.propose_entry(
            kind="task",
            logical_key="current",
            title=task.strip()[:120],
            body=body,
            source_event_ids=[ev.id],
            proposed_by=harness,
            harness=harness,
            model=model,
            auto_accept=proj["ceremony_level"] != "strict",
        )

    brief = assemble_brief(
        store,
        vault,
        task=task,
        session_id=session_id,
        harness=harness,
        model=model,
        include_reconcile=True,
        record_route=False,
    )
    fidelity = evaluate_rebirth_fidelity(brief)
    prev = store.latest_rebirth()
    diff = _compute_diff(prev["package"] if prev else None, brief)

    saved = store.save_rebirth_package(
        session_id=session_id,
        harness=harness,
        model=model,
        task=task.strip() or "Session handoff",
        git_head=git.get("head"),
        git_branch=git.get("branch"),
        diff=diff,
        package=brief,
        fidelity_score=fidelity["score"],
        fidelity_report=fidelity,
    )
    # Re-assemble post-commit brief so the rendered handoff immediately reflects 0/35 fresh window!
    post_brief = assemble_brief(
        store,
        vault,
        task=task,
        session_id=session_id,
        harness=harness,
        model=model,
        include_reconcile=True,
        record_route=False,
    )
    handoff_md = render_brief_markdown(post_brief, include_pulse=True) + "\n" + _takeover_check_block(post_brief)
    return {
        "package_id": saved["id"],
        "version": saved["version"],
        "harness": harness,
        "model": model,
        "git_head": saved["git_head"],
        "git_branch": saved["git_branch"],
        "diff": diff,
        "fidelity": fidelity,
        "handoff_markdown": handoff_md,
        "created_at": saved["created_at"],
    }
