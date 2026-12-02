"""Multi-harness native lifecycle hooks and safe installers.

Hardened from simulation & security audit:
- Antigravity global skills -> `~/.agents/skills`, expanded `PostToolUse` matcher,
  multi-workspace scan across `workspacePaths`.
- OpenCode skills -> `~/.config/opencode/skills` & `.opencode/skills`.
- Claude Code gets `/folio`, `/folio-rebirth`, `/folio-reconcile` commands.
- Stable hook matching signature (survives Python/venv path changes cleanly).
- `_backup_once` preserves file permissions (`0o600` stays `0o600`) AND never
  snapshots files freshly created by Folio on idempotent re-install!
- Safe against `null` config keys, duplicate `[mcp_servers.folio]` TOML tables,
  symlinked project directories, and non-Folio workspaces (never silently injects
  Chinese writing voice into non-opted-in repos).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
from typing import Any

from .context import assemble_brief, render_brief_markdown, render_pulse
from .store import DEFAULT_DB_NAME, DEFAULT_DIR, LEGACY_DB_NAME, LEGACY_DIR, WorkspaceBoundaryError, find_workspace_root, open_project_store
from .taste import TasteVault

SUPPORTED_HARNESSES = ("claude", "codex", "antigravity", "opencode")
STARTUP_CONTEXT_BUDGET_BYTES = 10_000
MAX_HOOK_TEXT_CHARS = 1800

SKILLS: dict[str, dict[str, str]] = {
    "folio-brief": {
        "description": "Load the Folio Pulse and 4-layer Context Package (Canon, Specs, Task, Taste, Drift) at the start of work or after switching harnesses.",
        "body": (
            "# Folio Brief\n\n"
            "Call MCP tool `folio_brief` (or run `folio brief`) to inspect the active Canon, Specs, Task checkpoint, "
            "multi-agent Injections, Personal+Project Taste, and Reconciliation drift.\n\n"
            "Open with a crisp 1-line continuity acknowledgment when resuming work, then proceed directly."
        ),
    },
    "folio-canon": {
        "description": "Propose a lasting Canon decision (ADR with rationale), a Spec, or update the active Task checkpoint.",
        "body": (
            "# Folio Canon & Spec\n\n"
            "Use `folio_canon` (or `folio canon propose` / `folio spec propose`) at meaningful architectural decisions "
            "or phase boundaries. Always include WHY (`rationale`). Reuse the same logical `key` when revising an "
            "earlier decision so Folio chains versions cleanly.\n\n"
            "Never silently approve Canon or Specs without explicit user instruction."
        ),
    },
    "folio-rebirth": {
        "description": "Compact the current phase into a verified versioned Rebirth Package (pkg_vN) for a fresh window or another model/harness.",
        "body": (
            "# Folio Rebirth\n\n"
            "1. Run `folio_reconcile` to catch any Spec-vs-Code drift.\n"
            "2. Propose any newly established decisions via `folio_canon`.\n"
            "3. Call `folio_rebirth` with a clear `task` and concrete `next_step`.\n"
            "4. Report the Rebirth Fidelity score, warnings (if any), and the handoff summary."
        ),
    },
    "folio-taste": {
        "description": "Record or inspect concrete Taste examples, keep/reject judgments, good-enough stopping criteria, or toggle direct writing voice.",
        "body": (
            "# Folio Taste\n\n"
            "Use `folio_taste` (or `folio taste`). Store concrete examples and judgments (`keep`, `reject`, `because`) "
            "or `good_enough` stopping criteria — never vague adjectives. Personal taste lives in `~/.folio/vault.db` "
            "and carries across every project and harness. Only use `add_authored` for explicit user statements; "
            "use `propose_adopted` for observed model moments."
        ),
    },
    "folio-reconcile": {
        "description": "Compare active Canon and Specs against actual workspace files and git commits to surface drift.",
        "body": (
            "# Folio Reconcile\n\n"
            "Call `folio_reconcile` (or run `folio reconcile`) to verify referenced file paths, uncheckpointed git commits, "
            "stale specs, and unresolved Canon conflicts from subagent injections."
        ),
    },
    "folio-map": {
        "description": "Open the interactive local Folio Web Map (127.0.0.1) to visually browse Canon, Taste, Rebirth history, and ratify pending proposals.",
        "body": (
            "# Folio Map\n\n"
            "Call `folio_map` (or run `folio map`) to start the local loopback Web Map and return the private URL "
            "alongside the terminal Folio Pulse."
        ),
    },
}


def _atomic_write(path: Path, text: str, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    target_mode = mode if mode is not None else (path.stat().st_mode & 0o777 if path.exists() else 0o644)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".folio-", delete=False) as tf:
            tmp_path = Path(tf.name)
            tf.write(text.encode("utf-8"))
            tf.flush()
            os.fsync(tf.fileno())
        os.chmod(tmp_path, target_mode)
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _backup_if_user_owned(path: Path, *, already_managed: bool) -> None:
    """Back up an existing user config once, preserving permissions (e.g., 0o600)."""
    if not path.is_file() or already_managed:
        return
    backup = path.with_name(path.name + ".before-folio")
    if not backup.exists():
        mode = path.stat().st_mode & 0o777
        _atomic_write(backup, path.read_text(encoding="utf-8"), mode=mode)


def _read_json_obj(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return obj


def _ensure_dict(parent: dict[str, Any], key: str) -> dict[str, Any]:
    val = parent.get(key)
    if not isinstance(val, dict):
        val = {}
        parent[key] = val
    return val


def _assert_inside_workspace(path: Path, ws_dir: Path) -> None:
    cur = path
    while cur != cur.parent:
        if cur.is_symlink():
            raise WorkspaceBoundaryError(f"refusing symlinked path inside project install: {cur}")
        if cur == ws_dir:
            return
        cur = cur.parent


def _folio_repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _folio_command(python: Path | None = None) -> list[str]:
    py = str((python or Path(sys.executable)).expanduser().absolute())
    return [py, "-m", "folio_harness"]


def _folio_env() -> dict[str, str]:
    repo = str(_folio_repo_root())
    existing = os.environ.get("PYTHONPATH", "")
    return {"PYTHONPATH": f"{repo}:{existing}" if existing else repo}


def _bounded(text: str, limit: int = MAX_HOOK_TEXT_CHARS) -> str:
    clean = text.strip()
    if len(clean) <= limit:
        return clean
    return clean[:limit].rstrip() + f" … [truncated {len(clean)} chars]"


def _is_folio_hook_command(cmd: str, target: str) -> bool:
    return (
        f"folio_harness hook --harness {target}" in cmd
        or f"bin/folio hook --harness {target}" in cmd
    )


# ======================================================================
# Unified Runtime Hook Dispatcher (Claude Code, Codex, Antigravity)
# ======================================================================
def _workspace_is_opted_in(cwd: Path) -> tuple[Path | None, bool]:
    """Return (workspace_root, is_legacy_only)."""
    if not cwd.exists():
        return None, False
    root = find_workspace_root(cwd)
    if (root / DEFAULT_DIR / DEFAULT_DB_NAME).is_file():
        return root, False
    if (root / LEGACY_DIR / LEGACY_DB_NAME).is_file():
        return root, True
    return None, False


def _build_startup_payload(
    *,
    root: Path,
    session_id: str,
    harness: str,
    model: str | None,
    vault_path: Path | None = None,
) -> tuple[str, str]:
    store = open_project_store(root, auto_init=True)
    vault = TasteVault(vault_path)
    try:
        brief = assemble_brief(
            store,
            vault,
            session_id=session_id,
            harness=harness,
            model=model,
            include_reconcile=True,
            record_route=False,
        )
        pulse = render_pulse(brief)
        policy = vault.active_writing_policy_text()
        brief_md = render_brief_markdown(brief, include_pulse=False, max_bytes=STARTUP_CONTEXT_BUDGET_BYTES)

        guidance = (
            "Folio continuity layer is active for this workspace. "
            "Canon entries are ratified project constraints; Specs and Tasks track work; "
            "Taste is a soft personal/project preference (never overrides explicit user instructions — "
            "and when a non-obvious alternative genuinely beats past taste, present it explicitly with rationale); "
            "Pending items are unapproved.\n"
            "When resuming non-empty work, acknowledge continuity calmly in 1 line when helpful, "
            "and propose Canon/Spec updates via `folio_canon` only at real decisions."
        )
        parts = [p for p in (policy, guidance, pulse, brief_md) if p]
        context = "\n\n".join(parts)

        store.append_event(
            session_id=session_id,
            event_type="hook.session_start",
            payload={
                "canon_version": brief["canon_version"],
                "route": brief["route"]["route"],
                "writing_voice": brief["layers"]["taste"]["writing_voice"]["style"],
            },
            harness=harness,
            model=model,
        )
        return pulse, context
    finally:
        vault.close()
        store.close()


def handle_hook(
    harness: str,
    raw_stdin: str,
    *,
    vault_path: Path | None = None,
) -> dict[str, Any]:
    """Process one native lifecycle hook payload for claude, codex, or antigravity."""
    data = json.loads(raw_stdin) if raw_stdin.strip() else {}
    if not isinstance(data, dict):
        return {}

    if harness == "antigravity":
        event = str(data.get("hookEventName") or "")
        session_id = str(data.get("conversationId") or "antigravity-session")
        model = data.get("modelName")
        candidates: list[Path] = []
        if data.get("cwd"):
            candidates.append(Path(str(data["cwd"])))
        for p in data.get("workspacePaths") or []:
            if isinstance(p, str) and p:
                candidates.append(Path(p))
        if not candidates:
            candidates.append(Path(os.getcwd()))

        root: Path | None = None
        is_legacy = False
        for c in candidates:
            r, leg = _workspace_is_opted_in(c)
            if r is not None:
                root, is_legacy = r, leg
                break

        if root is None:
            return {}

        if event == "SessionStart":
            pulse, context = _build_startup_payload(
                root=root, session_id=session_id, harness="antigravity", model=model, vault_path=vault_path
            )
            return {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": context,
                            "metadata": {"user_markdown": f"```text\n{pulse}\n```"},
                        }
                    }
                ]
            }

        if event == "PostToolUse":
            tool_call = data.get("toolCall") or {}
            tool_name = str(tool_call.get("name") or "")
            if tool_name.startswith(("folio_", "mcp__folio__")):
                return {}
            with open_project_store(root, auto_init=is_legacy) as store:
                store.append_event(
                    session_id=session_id,
                    event_type="hook.tool_used",
                    payload={"tool": tool_name, "error": data.get("error") or None},
                    harness="antigravity",
                    model=model,
                )
            return {}

        if event == "Stop":
            last_input = str(data.get("lastUserInput") or "")
            with open_project_store(root, auto_init=is_legacy) as store:
                store.append_event(
                    session_id=session_id,
                    event_type="hook.turn_stop",
                    payload={
                        "termination_reason": data.get("terminationReason"),
                        "last_user_input": _bounded(last_input, 600) if last_input else None,
                    },
                    harness="antigravity",
                    model=model,
                )
            return {}
        return {}

    # Claude Code & Codex
    event = str(data.get("hook_event_name") or data.get("event") or "")
    session_id = str(data.get("session_id") or f"{harness}-session")
    model = data.get("model")
    cwd = Path(str(data.get("cwd") or os.getcwd()))
    root, is_legacy = _workspace_is_opted_in(cwd)
    harness_tag = "claude-code" if harness == "claude" else harness

    if root is None:
        return {}

    if event == "SessionStart":
        pulse, context = _build_startup_payload(
            root=root, session_id=session_id, harness=harness_tag, model=model, vault_path=vault_path
        )
        return {
            "systemMessage": pulse,
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": context,
            },
        }

    if event == "UserPromptSubmit":
        prompt = str(data.get("prompt") or data.get("user_prompt") or "")
        if prompt.strip():
            with open_project_store(root, auto_init=is_legacy) as store:
                store.append_event(
                    session_id=session_id,
                    event_type="user.prompt",
                    payload={"text": _bounded(prompt)},
                    harness=harness_tag,
                    model=model,
                )
        return {}

    if event == "Stop":
        reply = str(data.get("last_assistant_message") or data.get("assistant_message") or "")
        with open_project_store(root, auto_init=is_legacy) as store:
            store.append_event(
                session_id=session_id,
                event_type="assistant.stop",
                payload={"text": _bounded(reply)} if reply.strip() else {"stop": True},
                harness=harness_tag,
                model=model,
            )
        return {}

    return {}


# ======================================================================
# Skill, Command & Launcher Writers
# ======================================================================
def _write_skills(skills_dir: Path, *, remove: bool = False) -> list[str]:
    touched: list[str] = []
    for name, spec in SKILLS.items():
        target_dir = skills_dir / name
        skill_file = target_dir / "SKILL.md"
        if remove:
            if skill_file.is_file() and "<!-- managed by folio -->" in skill_file.read_text(encoding="utf-8"):
                skill_file.unlink()
                try:
                    target_dir.rmdir()
                except OSError:
                    pass
                touched.append(str(skill_file))
            continue
        content = (
            f"---\nname: {name}\ndescription: {json.dumps(spec['description'], ensure_ascii=False)}\n---\n"
            f"<!-- managed by folio -->\n\n{spec['body']}\n"
        )
        _atomic_write(skill_file, content)
        touched.append(str(skill_file))
    return touched


def _write_launcher(bin_path: Path, python: Path, *, remove: bool = False) -> str:
    if remove:
        if bin_path.is_file() and "# managed by folio" in bin_path.read_text(encoding="utf-8"):
            bin_path.unlink()
        return str(bin_path)
    repo = str(_folio_repo_root())
    script = (
        "#!/bin/sh\n# managed by folio\n"
        f"PYTHONPATH={shlex.quote(repo)}${{PYTHONPATH:+:$PYTHONPATH}} "
        f"exec {shlex.quote(str(python.absolute()))} -m folio_harness \"$@\"\n"
    )
    _atomic_write(bin_path, script, mode=0o755)
    return str(bin_path)


def _merge_hook_list(
    existing_groups: Any,
    command: str,
    target: str,
    *,
    remove: bool,
    extra_fields: dict[str, Any] | None = None,
) -> tuple[list[Any], bool]:
    groups_in = existing_groups if isinstance(existing_groups, list) else []
    had_folio = False
    kept_groups: list[Any] = []
    for group in groups_in:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            kept_groups.append(group)
            continue
        kept_handlers = []
        for h in group["hooks"]:
            if isinstance(h, dict) and _is_folio_hook_command(str(h.get("command") or ""), target):
                had_folio = True
                continue
            kept_handlers.append(h)
        if kept_handlers:
            kept_groups.append({**group, "hooks": kept_handlers})
    if not remove:
        handler: dict[str, Any] = {"type": "command", "command": command, "timeout": 15}
        if extra_fields:
            handler.update(extra_fields)
        kept_groups.append({"hooks": [handler]})
    return kept_groups, had_folio


def _upsert_codex_toml_mcp(toml_path: Path, command: str, args: list[str], env: dict[str, str], *, remove: bool) -> None:
    start_marker = "# >>> folio mcp >>>"
    end_marker = "# <<< folio mcp <<<"
    existing = toml_path.read_text(encoding="utf-8") if toml_path.is_file() else ""
    has_managed = start_marker in existing
    pattern = re.compile(re.escape(start_marker) + r".*?" + re.escape(end_marker) + r"\n?", re.DOTALL)
    cleaned = pattern.sub("", existing).rstrip()

    if remove:
        if toml_path.is_file() and cleaned != existing.rstrip():
            _atomic_write(toml_path, (cleaned + "\n") if cleaned else "")
        return

    # Guard against manual duplicate [mcp_servers.folio] outside markers
    if re.search(r"(?m)^\s*\[mcp_servers\.folio\]\s*$", cleaned):
        raise ValueError(f"{toml_path} already defines [mcp_servers.folio] manually; remove or move it first")

    _backup_if_user_owned(toml_path, already_managed=has_managed)
    args_toml = ", ".join(json.dumps(a) for a in args)
    env_lines = "\n".join(f"{k} = {json.dumps(v)}" for k, v in env.items())
    block = (
        f"{start_marker}\n"
        "[mcp_servers.folio]\n"
        f"command = {json.dumps(command)}\n"
        f"args = [{args_toml}]\n"
        "[mcp_servers.folio.env]\n"
        f"{env_lines}\n"
        f"{end_marker}\n"
    )
    merged = (cleaned + "\n\n" + block) if cleaned else block
    mode = toml_path.stat().st_mode & 0o777 if toml_path.exists() else 0o600
    _atomic_write(toml_path, merged, mode=mode)


# ======================================================================
# Public Installers / Uninstallers for All 4 Harnesses
# ======================================================================
def install_harness(
    target: str,
    *,
    scope: str = "global",
    workspace: Path | None = None,
    home: Path | None = None,
    python: Path | None = None,
    remove: bool = False,
) -> dict[str, Any]:
    """Install or uninstall Folio integration for claude, codex, antigravity, or opencode."""
    if target not in SUPPORTED_HARNESSES:
        raise ValueError(f"unsupported harness '{target}'; choose from {SUPPORTED_HARNESSES}")
    if scope not in ("global", "project"):
        raise ValueError("scope must be 'global' or 'project'")

    home_dir = (home or Path.home()).expanduser().resolve()
    ws_dir = (workspace or find_workspace_root()).expanduser().resolve()
    py = (python or Path(sys.executable)).expanduser().absolute()
    cmd_parts = _folio_command(py)
    env_map = _folio_env()
    repo_env_prefix = f"PYTHONPATH={shlex.quote(str(_folio_repo_root()))}${{PYTHONPATH:+:$PYTHONPATH}} "

    if target == "claude":
        settings_path = (home_dir / ".claude/settings.json") if scope == "global" else (ws_dir / ".claude/settings.json")
        mcp_path = (home_dir / ".claude.json") if scope == "global" else (ws_dir / ".mcp.json")
        cmd_dir = (home_dir / ".claude/commands") if scope == "global" else (ws_dir / ".claude/commands")
        if scope == "project":
            for p in (settings_path, mcp_path, cmd_dir):
                _assert_inside_workspace(p, ws_dir)

        hook_cmd = f"{repo_env_prefix}{shlex.quote(str(py))} -m folio_harness hook --harness claude"
        settings = _read_json_obj(settings_path)
        hooks = _ensure_dict(settings, "hooks")
        had_folio_hook = False
        for ev in ("SessionStart", "UserPromptSubmit", "Stop"):
            groups, found = _merge_hook_list(hooks.get(ev, []), hook_cmd, "claude", remove=remove)
            had_folio_hook = had_folio_hook or found
            if groups:
                hooks[ev] = groups
            else:
                hooks.pop(ev, None)
        if not hooks:
            settings.pop("hooks", None)
        if settings_path.exists() or not remove:
            _backup_if_user_owned(settings_path, already_managed=had_folio_hook)
            _atomic_write(settings_path, json.dumps(settings, ensure_ascii=False, indent=2) + "\n")

        mcp_cfg = _read_json_obj(mcp_path)
        servers = _ensure_dict(mcp_cfg, "mcpServers")
        had_folio_mcp = "folio" in servers
        if remove:
            servers.pop("folio", None)
            if not servers:
                mcp_cfg.pop("mcpServers", None)
        else:
            servers["folio"] = {
                "command": cmd_parts[0],
                "args": [*cmd_parts[1:], "mcp", "--harness", "claude-code"],
                "env": env_map,
            }
        if mcp_path.exists() or not remove:
            _backup_if_user_owned(mcp_path, already_managed=had_folio_mcp)
            _atomic_write(mcp_path, json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n")

        claude_cmds = {
            "folio.md": (
                "<!-- managed by folio -->\n"
                "Call `folio_brief` (and `folio_reconcile` if drift is suspected). Show the Folio Pulse, "
                "surface pending reviews/conflicts, and proceed with: $ARGUMENTS\n"
            ),
            "folio-rebirth.md": (
                "<!-- managed by folio -->\n"
                "Run `folio_reconcile`, propose any new Canon decisions via `folio_canon`, then call `folio_rebirth` "
                "with a clear task & next_step ($ARGUMENTS) and present the fidelity score and handoff sheet.\n"
            ),
            "folio-reconcile.md": (
                "<!-- managed by folio -->\n"
                "Call `folio_reconcile` and report every missing path, uncheckpointed commit, or Canon conflict clearly.\n"
            ),
        }
        cmd_files: list[str] = []
        for fname, body in claude_cmds.items():
            f = cmd_dir / fname
            if remove:
                if f.is_file() and "<!-- managed by folio -->" in f.read_text(encoding="utf-8"):
                    f.unlink()
                    cmd_files.append(str(f))
            else:
                _atomic_write(f, body)
                cmd_files.append(str(f))

        return {
            "harness": "claude",
            "action": "uninstalled" if remove else "installed",
            "scope": scope,
            "files": [str(settings_path), str(mcp_path), *cmd_files],
        }

    if target == "codex":
        codex_home = home_dir / ".codex"
        skills_dir = home_dir / ".agents/skills"
        bin_path = codex_home / "bin/folio"
        hooks_path = codex_home / "hooks.json"
        toml_path = codex_home / "config.toml"
        _write_launcher(bin_path, py, remove=remove)
        hook_cmd = f"{shlex.quote(str(bin_path))} hook --harness codex"

        hooks_doc = _read_json_obj(hooks_path)
        hooks = _ensure_dict(hooks_doc, "hooks")
        had_folio_hook = False
        for ev in ("SessionStart", "UserPromptSubmit", "Stop"):
            extra = {"statusMessage": "◈ Folio · loading project continuity", "additionalContextLimit": 0} if ev == "SessionStart" else None
            groups, found = _merge_hook_list(hooks.get(ev, []), hook_cmd, "codex", remove=remove, extra_fields=extra)
            had_folio_hook = had_folio_hook or found
            if groups:
                hooks[ev] = groups
            else:
                hooks.pop(ev, None)
        if not hooks:
            hooks_doc.pop("hooks", None)
        if hooks_path.exists() or not remove:
            _backup_if_user_owned(hooks_path, already_managed=had_folio_hook)
            _atomic_write(hooks_path, json.dumps(hooks_doc, ensure_ascii=False, indent=2) + "\n")

        _upsert_codex_toml_mcp(
            toml_path,
            cmd_parts[0],
            [*cmd_parts[1:], "mcp", "--harness", "codex"],
            env_map,
            remove=remove,
        )
        skills = _write_skills(skills_dir, remove=remove)
        return {
            "harness": "codex",
            "action": "uninstalled" if remove else "installed",
            "scope": "global",
            "files": [str(bin_path), str(hooks_path), str(toml_path), *skills],
        }

    if target == "antigravity":
        base = (home_dir / ".gemini/config") if scope == "global" else (ws_dir / ".agents")
        mcp_path = base / "mcp_config.json"
        hooks_path = base / "hooks.json"
        # Global Antigravity skills live in ~/.agents/skills; workspace skills live in .agents/skills
        skills_dir = (home_dir / ".agents/skills") if scope == "global" else (ws_dir / ".agents/skills")
        if scope == "project":
            for p in (mcp_path, hooks_path, skills_dir):
                _assert_inside_workspace(p, ws_dir)

        hook_cmd = f"{repo_env_prefix}{shlex.quote(str(py))} -m folio_harness hook --harness antigravity"
        mcp_cfg = _read_json_obj(mcp_path)
        servers = _ensure_dict(mcp_cfg, "mcpServers")
        had_folio_mcp = "folio" in servers
        if remove:
            servers.pop("folio", None)
            if not servers:
                mcp_cfg.pop("mcpServers", None)
        else:
            servers["folio"] = {
                "command": cmd_parts[0],
                "args": [*cmd_parts[1:], "mcp", "--harness", "antigravity"],
                "env": env_map,
            }
        if mcp_path.exists() or not remove:
            _backup_if_user_owned(mcp_path, already_managed=had_folio_mcp)
            _atomic_write(mcp_path, json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n")

        hooks_cfg = _read_json_obj(hooks_path)
        had_folio_hook = "folio" in hooks_cfg
        if remove:
            hooks_cfg.pop("folio", None)
        else:
            hooks_cfg["folio"] = {
                "enabled": True,
                "SessionStart": [{"type": "command", "command": hook_cmd, "timeout": 15}],
                "PostToolUse": [
                    {
                        "matcher": "run_command|edit_file|write_file|write_to_file|replace_file_content|multi_replace_file_content",
                        "hooks": [{"type": "command", "command": hook_cmd, "timeout": 10}],
                    }
                ],
                "Stop": [{"type": "command", "command": hook_cmd, "timeout": 10}],
            }
        if hooks_path.exists() or not remove:
            _backup_if_user_owned(hooks_path, already_managed=had_folio_hook)
            _atomic_write(hooks_path, json.dumps(hooks_cfg, ensure_ascii=False, indent=2) + "\n")

        skills = _write_skills(skills_dir, remove=remove)
        return {
            "harness": "antigravity",
            "action": "uninstalled" if remove else "installed",
            "scope": scope,
            "files": [str(mcp_path), str(hooks_path), *skills],
        }

    # OpenCode
    cfg_path = (home_dir / ".config/opencode/opencode.json") if scope == "global" else (ws_dir / "opencode.json")
    skills_dir = (home_dir / ".config/opencode/skills") if scope == "global" else (ws_dir / ".opencode/skills")
    if scope == "project":
        for p in (cfg_path, skills_dir):
            _assert_inside_workspace(p, ws_dir)

    cfg = _read_json_obj(cfg_path)
    mcp_block = _ensure_dict(cfg, "mcp")
    had_folio_mcp = "folio" in mcp_block
    if remove:
        mcp_block.pop("folio", None)
        if not mcp_block:
            cfg.pop("mcp", None)
    else:
        if "$schema" not in cfg:
            cfg["$schema"] = "https://opencode.ai/config.json"
        mcp_block["folio"] = {
            "type": "local",
            "command": [*cmd_parts, "mcp", "--harness", "opencode"],
            "environment": env_map,
            "enabled": True,
        }
    if cfg_path.exists() or not remove:
        _backup_if_user_owned(cfg_path, already_managed=had_folio_mcp)
        _atomic_write(cfg_path, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")

    skills = _write_skills(skills_dir, remove=remove)
    return {
        "harness": "opencode",
        "action": "uninstalled" if remove else "installed",
        "scope": scope,
        "files": [str(cfg_path), *skills],
    }


def agents_md_snippet() -> str:
    """Concise AGENTS.md / CLAUDE.md continuity snippet for any harness."""
    return (
        "## Folio Continuity\n\n"
        "- At the start of a session, call `folio_brief` (or read `folio://brief`) to load active Canon, Specs, Task checkpoint, and Taste.\n"
        "- At meaningful architectural decisions, propose a Canon entry with rationale via `folio_canon` (never silently approve Canon/Specs).\n"
        "- Before switching windows, models, or harnesses, run `folio_reconcile` and commit a verified `folio_rebirth` package.\n"
        "- Subagents should splice structured findings via `folio_inject` instead of mutating Canon.\n"
    )
