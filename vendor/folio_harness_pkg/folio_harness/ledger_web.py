"""Museum-grade local Web Map & hardened loopback review server for Folio.

Security & UX invariants:
- Strictly binds to 127.0.0.1 (no reverse DNS lookup).
- Zero inline `onclick="..."` handlers (delegated `data-action` listener + strict CSP nonce).
- Token accepted via `X-Folio-Token` on all `/api/*` endpoints; initial `/?token=` stripped via
  `history.replaceState`, with `Referrer-Policy: no-referrer` and `X-Frame-Options: DENY`.
- POST mutations validate `Host`, `Origin`/`Sec-Fetch-Site`, `Content-Type: application/json`,
  and `0 <= Content-Length <= 262_144`.
- Editorial cards render Canon, Before/After diffs, Taste judgments/good-enough/references,
  visual 5-point Rebirth checklists, and inline review inputs (zero `window.prompt()`).
"""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socketserver
import html
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

from .archive import list_archive_batches, tidy_storage
from .context import assemble_brief, render_pulse
from .store import FolioStore
from .taste import TasteVault


def build_map_payload(store: FolioStore, vault: TasteVault) -> dict[str, Any]:
    brief = assemble_brief(store, vault, include_reconcile=True, record_route=False)
    return {
        "pulse": render_pulse(brief),
        "brief": brief,
        "canon_history": store.list_entries(kind="canon", limit=120),
        "spec_history": store.list_entries(kind="spec", limit=120),
        # Omit heavy full `package` snapshots from Web Map payload (10-50x leaner)
        "rebirths": store.list_rebirths(limit=25, include_package=False),
        "archives": list_archive_batches(store),
        "recent_events": store.list_events(limit=60),
        "taste_all": vault.list_taste(store=store, status=("active", "candidate", "paused", "retired")),
        "integrity": store.verify_integrity(),
    }


def _safe_json_for_script(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_map_html(
    payload: dict[str, Any],
    *,
    live: bool = False,
    token: str = "",
    nonce: str = "",
) -> str:
    proj_name = html.escape(str(payload["brief"]["project"]["name"]))
    data_json = _safe_json_for_script(payload)
    live_flag = "true" if live else "false"
    token_js = _safe_json_for_script(token)
    nonce_attr = f' nonce="{html.escape(nonce)}"' if nonce else ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Folio · {proj_name}</title>
<style>
:root {{
  --bg: #0b0d10;
  --bg-card: #12151d;
  --bg-soft: #171b25;
  --fg: #f2efe9;
  --fg-dim: rgba(242,239,233,.78);
  --muted: #8a8f98;
  --accent: #e07a5f;
  --accent-soft: rgba(224,122,95,.14);
  --ok: #81b29a;
  --ok-soft: rgba(129,178,154,.14);
  --warn: #f2cc8f;
  --err: #e06d53;
  --err-soft: rgba(224,109,83,.14);
  --line: rgba(242,239,233,.11);
  --serif: "Iowan Old Style","Songti SC","Noto Serif SC",Georgia,serif;
  --sans: -apple-system,BlinkMacSystemFont,"PingFang SC","Inter","Segoe UI",sans-serif;
  --mono: ui-monospace,"SF Mono",Menlo,Consolas,monospace;
}}
[data-theme="paper"] {{
  --bg: #faf8f4;
  --bg-card: #ffffff;
  --bg-soft: #f2eee7;
  --fg: #1c1917;
  --fg-dim: rgba(28,25,23,.78);
  --muted: #78716c;
  --accent: #c85a3b;
  --accent-soft: rgba(200,90,59,.10);
  --ok: #3a7d5c;
  --ok-soft: rgba(58,125,92,.10);
  --warn: #b47b21;
  --err: #b83b2a;
  --err-soft: rgba(184,59,42,.10);
  --line: rgba(28,25,23,.11);
}}
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
body {{ background: var(--bg); color: var(--fg); font-family: var(--sans); line-height: 1.65; -webkit-font-smoothing: antialiased; }}
.shell {{ max-width: 960px; margin: 0 auto; padding: 40px 24px 96px; }}
header {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 18px; border-bottom: 1px solid var(--line); padding-bottom: 22px; margin-bottom: 24px; }}
.kicker {{ font-family: var(--mono); font-size: 11px; letter-spacing: .24em; color: var(--accent); text-transform: uppercase; }}
h1 {{ font-family: var(--serif); font-size: clamp(1.75rem, 3.6vw, 2.35rem); font-weight: 600; margin-top: 6px; }}
.strip {{ margin-top: 12px; display: flex; gap: 10px 18px; flex-wrap: wrap; font-family: var(--mono); font-size: 12px; color: var(--muted); align-items: center; }}
.dot {{ width: 8px; height: 8px; border-radius: 50%; display: inline-block; margin-right: 6px; vertical-align: middle; }}
.dot.ok {{ background: var(--ok); }}
.dot.err {{ background: var(--err); }}
.toolbar {{ display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }}
.btn {{ font-family: var(--mono); font-size: 12px; padding: 6px 12px; border-radius: 4px; border: 1px solid var(--line); background: var(--bg-card); color: var(--fg); cursor: pointer; transition: border-color .2s, background .2s; }}
.btn:hover {{ border-color: var(--accent); }}
.btn.primary {{ border-color: var(--accent); background: var(--accent-soft); }}
.btn.ok {{ border-color: var(--ok); background: var(--ok-soft); }}
.btn.danger:hover {{ border-color: var(--err); color: var(--err); }}
nav.tabs {{ display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 26px; border-bottom: 1px solid var(--line); padding-bottom: 12px; }}
.tab {{ font-family: var(--mono); font-size: 12px; padding: 6px 13px; border-radius: 4px; border: 1px solid transparent; background: transparent; color: var(--muted); cursor: pointer; }}
.tab.active {{ color: var(--fg); border-color: var(--line); background: var(--bg-card); }}
.tab .badge {{ display: inline-block; margin-left: 6px; padding: 0 6px; border-radius: 99px; background: var(--accent-soft); color: var(--accent); font-size: 11px; }}
.panel {{ display: none; }}
.panel.active {{ display: block; }}
.sec-title {{ font-family: var(--serif); font-size: 1.22rem; margin: 26px 0 12px; font-weight: 600; }}
.sec-title:first-child {{ margin-top: 0; }}
.card {{ background: var(--bg-card); border: 1px solid var(--line); border-radius: 6px; padding: 18px 20px; margin-bottom: 12px; }}
.card.accent {{ border-color: rgba(224,122,95,.45); }}
.card.warn {{ border-left: 3px solid var(--warn); }}
.card.err {{ border-left: 3px solid var(--err); }}
.meta {{ font-family: var(--mono); font-size: 11.5px; color: var(--muted); display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 8px; align-items: center; }}
.pill {{ padding: 1px 7px; border-radius: 3px; background: var(--bg-soft); color: var(--fg-dim); }}
.pill.ok {{ color: var(--ok); background: var(--ok-soft); }}
.pill.accent {{ color: var(--accent); background: var(--accent-soft); }}
.pill.warn {{ color: var(--warn); }}
.pill.err {{ color: var(--err); background: var(--err-soft); }}
.card h3 {{ font-family: var(--serif); font-size: 1.08rem; font-weight: 600; margin-bottom: 8px; }}
.card p {{ font-size: 0.94rem; color: var(--fg-dim); margin-bottom: 6px; }}
.kv {{ display: grid; grid-template-columns: 110px 1fr; gap: 4px 14px; font-size: 0.92rem; margin: 8px 0; }}
.kv dt {{ font-family: var(--mono); font-size: 11.5px; color: var(--muted); padding-top: 2px; }}
.kv dd {{ color: var(--fg-dim); }}
.diff-box {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin: 10px 0; }}
.diff-col {{ padding: 10px 12px; border-radius: 4px; background: var(--bg-soft); font-size: 0.88rem; }}
.diff-col.before {{ border-left: 2px solid var(--muted); opacity: .82; }}
.diff-col.after {{ border-left: 2px solid var(--accent); }}
.taste-cols {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin: 8px 0; }}
.taste-keep {{ padding: 10px 12px; border-radius: 4px; background: var(--ok-soft); border-left: 2px solid var(--ok); font-size: 0.91rem; }}
.taste-reject {{ padding: 10px 12px; border-radius: 4px; background: var(--accent-soft); border-left: 2px solid var(--accent); font-size: 0.91rem; }}
.taste-because {{ font-family: var(--serif); font-style: italic; color: var(--fg-dim); margin-top: 8px; font-size: 0.95rem; }}
.actions {{ display: flex; gap: 8px; flex-wrap: wrap; margin-top: 12px; align-items: center; }}
.reason-input {{ flex: 1; min-width: 180px; padding: 6px 10px; border-radius: 4px; border: 1px solid var(--line); background: var(--bg-soft); color: var(--fg); font-family: var(--sans); font-size: 12.5px; }}
.form-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-top: 10px; }}
.form-grid input, .form-grid select {{ width: 100%; padding: 7px 10px; border-radius: 4px; border: 1px solid var(--line); background: var(--bg-soft); color: var(--fg); font-size: 13px; }}
.check-row {{ font-family: var(--mono); font-size: 12px; padding: 3px 0; color: var(--fg-dim); }}
.check-row .ok {{ color: var(--ok); margin-right: 6px; }}
.check-row .warn {{ color: var(--warn); margin-right: 6px; }}
.empty {{ color: var(--muted); font-size: 0.92rem; padding: 10px 0; font-style: italic; }}
details summary {{ font-family: var(--mono); font-size: 12px; color: var(--muted); cursor: pointer; margin-top: 10px; }}
pre.raw {{ font-family: var(--mono); font-size: 11.5px; color: var(--fg-dim); background: var(--bg-soft); padding: 12px; border-radius: 4px; overflow-x: auto; margin-top: 8px; }}
.toast {{ position: fixed; bottom: 20px; right: 20px; background: var(--bg-card); border: 1px solid var(--accent); color: var(--fg); padding: 10px 16px; border-radius: 6px; font-family: var(--mono); font-size: 12px; display: none; z-index: 99; }}
@media (max-width: 680px) {{ .diff-box, .taste-cols, .form-grid {{ grid-template-columns: 1fr; }} }}
</style>
</head>
<body>
<div class="shell">
  <header>
    <div style="flex:1">
      <div class="kicker">FOLIO · CONTEXT AS AN ASSET</div>
      <h1>{proj_name}</h1>
      <div class="strip" id="status-strip"></div>
    </div>
    <div class="toolbar">
      <button class="btn" data-action="toggle-theme">Paper / Ink</button>
      <button class="btn" id="refresh-btn" data-action="refresh" style="display:none">Refresh</button>
    </div>
  </header>

  <nav class="tabs" id="tabs"></nav>

  <section class="panel active" id="panel-now"></section>
  <section class="panel" id="panel-canon"></section>
  <section class="panel" id="panel-pending"></section>
  <section class="panel" id="panel-taste"></section>
  <section class="panel" id="panel-archive"></section>
</div>
<div class="toast" id="toast"></div>

<script{nonce_attr}>
const LIVE = {live_flag};
const TOKEN = {token_js};
let STATE = {data_json};
let ACTIVE_TAB = null;

// Immediately strip ?token= from browser address bar so it never leaks in history or Referer
if (LIVE && window.location.search.includes("token=")) {{
  try {{ window.history.replaceState(null, "", "/"); }} catch (_) {{}}
}}

function esc(s) {{
  return String(s ?? "").replace(/[&<>'"]/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;","'":"&#39;",'"':"&quot;"}}[c]));
}}
function fmtBytes(n) {{
  const num = Number(n) || 0;
  if (num < 1024) return num + " B";
  if (num < 1048576) return (num / 1024).toFixed(1) + " KB";
  return (num / 1048576).toFixed(2) + " MB";
}}
function relAge(iso) {{
  if (!iso) return "";
  const ms = Date.now() - Date.parse(iso);
  if (Number.isNaN(ms) || ms < 60000) return "just now";
  if (ms < 3600000) return Math.floor(ms / 60000) + "m ago";
  if (ms < 86400000) return Math.floor(ms / 3600000) + "h ago";
  return Math.floor(ms / 86400000) + "d ago";
}}
function showToast(msg) {{
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  setTimeout(() => {{ el.style.display = "none"; }}, 3200);
}}

async function api(path, body) {{
  const headers = {{ "X-Folio-Token": TOKEN }};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(path, {{
    method: body !== undefined ? "POST" : "GET",
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  }});
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "Request failed");
  return data;
}}

async function refresh() {{
  if (!LIVE) return;
  STATE = await api("/api/state");
  render();
}}

function findById(list, id) {{
  return (list || []).find(item => item.id === id) || null;
}}

function renderBodyFields(body) {{
  if (!body || typeof body !== "object") return "";
  const labels = [
    ["decision", "Decision"], ["rationale", "Why"], ["consequences", "Trade-offs"],
    ["goal", "Goal"], ["acceptance", "Acceptance"], ["objective", "Objective"],
    ["next_step", "Next step"], ["blockers", "Blockers"], ["paths", "Paths"]
  ];
  const rows = [];
  for (const [key, label] of labels) {{
    const val = body[key];
    if (val === undefined || val === null || val === "" || (Array.isArray(val) && !val.length)) continue;
    const text = Array.isArray(val) ? val.join(", ") : String(val);
    rows.push(`<dt>${{esc(label)}}</dt><dd>${{esc(text)}}</dd>`);
  }}
  return rows.length ? `<dl class="kv">${{rows.join("")}}</dl>` : "";
}}

function renderTasteBody(t) {{
  const c = t.content || {{}};
  if (t.kind === "judgment" && (c.keep || c.reject)) {{
    return `
      <div class="taste-cols">
        <div class="taste-keep"><strong>Keep</strong><br>${{esc(c.keep || "—")}}</div>
        <div class="taste-reject"><strong>Reject</strong><br>${{esc(c.reject || "—")}}</div>
      </div>
      ${{c.because ? `<p class="taste-because">“${{esc(c.because)}}”</p>` : ""}}
    `;
  }}
  if (t.kind === "good_enough") {{
    return `<dl class="kv">
      ${{c.domain ? `<dt>Domain</dt><dd>${{esc(c.domain)}}</dd>` : ""}}
      ${{c.stop_when ? `<dt>Stop when</dt><dd>${{esc(c.stop_when)}}</dd>` : ""}}
      ${{c.avoid_polishing ? `<dt>Skip polishing</dt><dd>${{esc(c.avoid_polishing)}}</dd>` : ""}}
      ${{c.keep ? `<dt>Keep</dt><dd>${{esc(c.keep)}}</dd>` : ""}}
      ${{c.reject ? `<dt>Skip</dt><dd>${{esc(c.reject)}}</dd>` : ""}}
      ${{c.because ? `<dt>Why</dt><dd>${{esc(c.because)}}</dd>` : ""}}
    </dl>`;
  }}
  if (t.kind === "reference") {{
    return `<dl class="kv">
      ${{c.title ? `<dt>Reference</dt><dd>${{esc(c.title)}} ${{c.medium ? `(${{esc(c.medium)}})` : ""}}</dd>` : ""}}
      ${{c.what_works ? `<dt>What works</dt><dd>${{esc(c.what_works)}}</dd>` : ""}}
      ${{c.url_or_path ? `<dt>Source</dt><dd><code>${{esc(c.url_or_path)}}</code></dd>` : ""}}
    </dl>`;
  }}
  const pairs = Object.entries(c).filter(([,v]) => v !== null && v !== "").map(([k,v]) => `<dt>${{esc(k)}}</dt><dd>${{esc(v)}}</dd>`);
  return pairs.length ? `<dl class="kv">${{pairs.join("")}}</dl>` : "";
}}

function render() {{
  const b = STATE.brief;
  const st = b.storage;
  const integ = STATE.integrity;
  if (LIVE) document.getElementById("refresh-btn").style.display = "inline-block";

  const act = b.last_activity;
  const contText = act ? `${{esc(act.harness)}}${{act.model ? "/" + esc(act.model) : ""}} · ${{esc(relAge(act.at))}}` : "Ready";
  const sig = b.route.signals;
  document.getElementById("status-strip").innerHTML = `
    <span><span class="dot ${{integ.ok ? "ok" : "err"}}"></span>${{integ.ok ? "Verified" : "Integrity alert"}}</span>
    <span>Canon v${{esc(b.canon_version)}}</span>
    <span>Ceremony: <strong>${{esc(b.project.ceremony_level)}}</strong></span>
    <span>Continuity: ${{contText}}</span>
    <span>Window: ${{esc(sig.events_since_rebirth)}}/${{esc(sig.rebirth_threshold)}} events</span>
    <span>Ledger: ${{esc(fmtBytes(st.total_bytes))}}</span>
  `;

  const pendingTotal = b.pending.entries.length + b.pending.taste.length + b.pending.conflict_count;
  if (!ACTIVE_TAB) ACTIVE_TAB = (b.pending.conflict_count > 0 || b.pending.entries.length > 0) ? "pending" : "now";
  const tabs = [
    ["now", "Now · 此刻", 0],
    ["canon", "Canon · 法典", b.layers.canon.length],
    ["pending", "Decisions · 待裁决", pendingTotal],
    ["taste", "Taste · 品味", b.layers.taste.personal.length + b.layers.taste.project.length],
    ["archive", "Rebirth & Storage · 重生与归档", STATE.rebirths.length],
  ];
  document.getElementById("tabs").innerHTML = tabs.map(([id, label, count]) =>
    `<button class="tab ${{id === ACTIVE_TAB ? "active" : ""}}" data-action="tab" data-id="${{esc(id)}}">${{esc(label)}}${{count ? `<span class="badge">${{esc(count)}}</span>` : ""}}</button>`
  ).join("");
  document.querySelectorAll(".panel").forEach(p => p.classList.remove("active"));
  document.getElementById("panel-" + ACTIVE_TAB)?.classList.add("active");

  // 1. NOW
  const specs = b.layers.specs;
  const tasks = b.layers.tasks;
  const goodEnough = [...b.layers.taste.personal, ...b.layers.taste.project].filter(t => t.kind === "good_enough");
  const rec = b.reconcile || {{ status: "healthy", findings: [] }};
  document.getElementById("panel-now").innerHTML = `
    <h2 class="sec-title">Current Work &amp; Continuity</h2>
    ${{tasks.length ? tasks.map(t => `
      <div class="card accent">
        <div class="meta"><span class="pill accent">${{esc(t.harness)}}</span>${{t.model ? `<span>${{esc(t.model)}}</span>` : ""}}<span>v${{esc(t.version)}} · ${{esc(relAge(t.created_at))}}</span></div>
        <h3>${{esc(t.title)}}</h3>
        ${{renderBodyFields(t.body)}}
      </div>`).join("") : '<p class="empty">No active task checkpoint yet.</p>'}}

    ${{goodEnough.length ? `<h2 class="sec-title">“Good Enough” Stopping Bars</h2>` + goodEnough.map(g => `
      <div class="card">
        <div class="meta"><span class="pill ok">${{esc(g.scope)}}</span><code>${{esc(g.logical_key)}}</code></div>
        ${{renderTasteBody(g)}}
      </div>`).join("") : ""}}

    <h2 class="sec-title">Active Specs</h2>
    ${{specs.length ? specs.map(s => `
      <div class="card">
        <div class="meta"><span class="pill ok">${{esc(s.status === "in_progress" ? "In progress" : "Approved")}}</span><code>${{esc(s.logical_key)}}</code><span>v${{esc(s.version)}} · ${{esc(relAge(s.created_at))}}</span></div>
        <h3>${{esc(s.title)}}</h3>
        ${{renderBodyFields(s.body)}}
        ${{LIVE ? `<div class="actions">
          ${{s.status === "approved" ? `<button class="btn primary" data-action="entry" data-op="transition" data-next="in_progress" data-id="${{esc(s.id)}}">Start work</button>` : ""}}
          <button class="btn ok" data-action="entry" data-op="transition" data-next="done" data-id="${{esc(s.id)}}">Mark done</button>
          <button class="btn" data-action="entry" data-op="deprecate" data-id="${{esc(s.id)}}">Archive</button>
        </div>` : ""}}
      </div>`).join("") : '<p class="empty">No active Specs yet.</p>'}}

    <h2 class="sec-title">Reality Check · 现实对账</h2>
    ${{rec.findings.length ? rec.findings.map(f => `
      <div class="card ${{f.severity === "error" ? "err" : "warn"}}">
        <div class="meta"><span class="pill ${{f.severity === "error" ? "err" : "warn"}}">${{esc(f.severity)}}</span><span>${{esc(f.category)}}</span></div>
        <p>${{esc(f.message)}}</p>
      </div>`).join("") : '<p class="empty">Canon, Specs, and workspace files are aligned.</p>'}}
  `;

  // 2. CANON
  const historyOld = (STATE.canon_history || []).filter(c => c.status === "superseded" || c.status === "deprecated");
  document.getElementById("panel-canon").innerHTML = `
    <div class="card">
      <div class="meta"><span class="pill accent">CEREMONY DIAL</span><span>How strict should ratification be?</span></div>
      <p><strong>light / balanced</strong>: Canon &amp; Specs need ratification; Task checkpoints update freely. <strong>strict</strong>: every update awaits approval.</p>
      ${{LIVE ? `<div class="actions">
        ${{["light", "balanced", "strict"].map(lv => `<button class="btn ${{b.project.ceremony_level === lv ? "primary" : ""}}" data-action="ceremony" data-id="${{esc(lv)}}">${{esc(lv)}}</button>`).join("")}}
      </div>` : ""}}
    </div>

    <h2 class="sec-title">Ratified Constitution · 已生效法典</h2>
    ${{b.layers.canon.length ? b.layers.canon.map(c => `
      <div class="card ${{c.body.non_negotiable ? "accent" : ""}}">
        <div class="meta">
          <span class="pill ok">active v${{esc(c.version)}}</span>
          <code>${{esc(c.logical_key)}}</code>
          ${{c.body.non_negotiable ? '<span class="pill accent">NON-NEGOTIABLE</span>' : ""}}
          <span>via ${{esc(c.harness)}} · ${{esc(relAge(c.created_at))}}</span>
        </div>
        <h3>${{esc(c.title)}}</h3>
        ${{renderBodyFields(c.body)}}
        ${{LIVE ? `<div class="actions">
          <input class="reason-input" id="reason-${{esc(c.id)}}" placeholder="Optional sunset reason…" />
          <button class="btn danger" data-action="entry" data-op="deprecate" data-id="${{esc(c.id)}}">Sunset</button>
        </div>` : ""}}
      </div>`).join("") : '<p class="empty">No ratified Canon entries yet.</p>'}}

    ${{historyOld.length ? `<details><summary>Sunset &amp; Superseded Lineage (${{esc(historyOld.length)}})</summary>${{historyOld.map(h => `
      <div class="card" style="margin-top:8px;opacity:.82">
        <div class="meta"><span class="pill">${{esc(h.status)}} v${{esc(h.version)}}</span><code>${{esc(h.logical_key)}}</code><span>${{esc(relAge(h.reviewed_at || h.created_at))}}</span></div>
        <h3>${{esc(h.title)}}</h3>
        ${{h.review_reason ? `<p><em>Why ended: ${{esc(h.review_reason)}}</em></p>` : ""}}
        ${{renderBodyFields(h.body)}}
      </div>`).join("")}}</details>` : ""}}
  `;

  // 3. PENDING DECISIONS & CONFLICTS (with Before/After Diff & Inline Review!)
  const pendEntries = b.pending.entries;
  const pendTaste = b.pending.taste;
  const activeInj = b.layers.injections;
  const allHist = [...(STATE.canon_history || []), ...(STATE.spec_history || [])];
  document.getElementById("panel-pending").innerHTML = `
    <h2 class="sec-title">Pending Canon &amp; Spec Proposals</h2>
    ${{pendEntries.length ? pendEntries.map(p => {{
      const prior = p.supersedes_id ? findById(allHist, p.supersedes_id) : null;
      return `
      <div class="card accent">
        <div class="meta">
          <span class="pill accent">${{esc(p.kind)}}</span>
          <code>${{esc(p.logical_key)}}</code>
          <span>${{prior ? `v${{esc(prior.version)}} → v${{esc(p.version)}}` : `v${{esc(p.version)}}`}} · by ${{esc(p.proposed_by)}} (${{esc(p.harness)}}) · ${{esc(relAge(p.created_at))}}</span>
        </div>
        <h3>${{esc(p.title)}}</h3>
        ${{prior ? `
          <div class="diff-box">
            <div class="diff-col before"><strong>Before (v${{esc(prior.version)}})</strong><div>${{esc(prior.title)}}</div>${{renderBodyFields(prior.body)}}</div>
            <div class="diff-col after"><strong>Proposed (v${{esc(p.version)}})</strong><div>${{esc(p.title)}}</div>${{renderBodyFields(p.body)}}</div>
          </div>` : renderBodyFields(p.body)}}
        ${{LIVE ? `<div class="actions">
          <input class="reason-input" id="reason-${{esc(p.id)}}" placeholder="Optional judgment note…" />
          <button class="btn primary" data-action="entry" data-op="accept" data-id="${{esc(p.id)}}">Ratify</button>
          <button class="btn" data-action="entry" data-op="defer" data-id="${{esc(p.id)}}">Defer</button>
          <button class="btn danger" data-action="entry" data-op="reject" data-id="${{esc(p.id)}}">Reject</button>
        </div>` : '<p class="empty">Read-only snapshot — run `folio map` to ratify live.</p>'}}
      </div>`;
    }}).join("") : '<p class="empty">Nothing waiting for ratification.</p>'}}

    <h2 class="sec-title">Multi-Agent Injections &amp; Conflicts</h2>
    ${{activeInj.length ? activeInj.map(i => `
      <div class="card ${{i.conflicts.length ? "err" : ""}}">
        <div class="meta"><span class="pill">${{esc(i.source_agent)}}</span><span>conf ${{esc(i.confidence)}}</span><span>${{esc(i.harness)}} · ${{esc(relAge(i.created_at))}}</span></div>
        <p>${{esc(i.summary)}}</p>
        ${{i.do_not_do.length ? `<p><strong>Do NOT do:</strong> ${{esc(i.do_not_do.join("; "))}}</p>` : ""}}
        ${{i.conflicts.map(c => `<p style="color:var(--err)"><strong>⚠ Conflicts with Canon <code>${{esc(c.canon_key)}}</code> v${{esc(c.canon_version)}}:</strong> ${{esc(c.reason)}}</p>`).join("")}}
        ${{LIVE ? `<div class="actions">
          <input class="reason-input" id="reason-${{esc(i.id)}}" placeholder="Resolution note…" />
          <button class="btn primary" data-action="injection" data-op="resolved" data-id="${{esc(i.id)}}">Resolve</button>
          <button class="btn" data-action="injection" data-op="dismissed" data-id="${{esc(i.id)}}">Dismiss</button>
        </div>` : ""}}
      </div>`).join("") : '<p class="empty">No active subagent injections.</p>'}}

    <h2 class="sec-title">Taste Candidates Awaiting Adoption</h2>
    ${{pendTaste.length ? pendTaste.map(t => `
      <div class="card">
        <div class="meta"><span class="pill accent">${{esc(t.scope)}}</span><span>${{esc(t.kind)}}</span><code>${{esc(t.logical_key)}}</code></div>
        ${{renderTasteBody(t)}}
        ${{LIVE ? `<div class="actions">
          <button class="btn primary" data-action="taste" data-op="adopt" data-id="${{esc(t.id)}}">Adopt</button>
          <button class="btn danger" data-action="taste" data-op="retire" data-id="${{esc(t.id)}}">Retire</button>
        </div>` : ""}}
      </div>`).join("") : '<p class="empty">No taste candidates waiting.</p>'}}
  `;

  // 4. TASTE
  const voice = b.layers.taste.writing_voice;
  document.getElementById("panel-taste").innerHTML = `
    <div class="card accent">
      <div class="meta"><span class="pill accent">GLOBAL PERSONAL VAULT</span><span>Shared across Claude Code · Codex · Antigravity · OpenCode · DSH</span></div>
      <h3>Direct Writing Voice: ${{esc(voice.style)}}</h3>
      <p>Evidence-first, non-hedging prose across every harness. Toggle freely at any time.</p>
      ${{LIVE ? `<div class="actions">
        <button class="btn ${{voice.style === "direct" ? "primary" : ""}}" data-action="voice" data-id="direct">Direct (On)</button>
        <button class="btn ${{voice.style === "off" ? "primary" : ""}}" data-action="voice" data-id="off">Off</button>
      </div>` : ""}}
    </div>

    ${{LIVE ? `<details class="card"><summary>+ Capture a Taste Judgment</summary>
      <div class="form-grid">
        <input id="t-key" placeholder="Key (e.g. ui-restraint)" />
        <select id="t-scope"><option value="personal">Personal (all projects)</option><option value="project">This project only</option></select>
        <input id="t-keep" placeholder="Keep (what works)" />
        <input id="t-reject" placeholder="Reject (what to avoid)" />
        <input id="t-because" placeholder="Because (why it matters)" style="grid-column:1/-1" />
      </div>
      <div class="actions"><button class="btn primary" data-action="add-taste">Save Authored Taste</button></div>
    </details>` : ""}}

    <h2 class="sec-title">Personal &amp; Project Taste</h2>
    ${{STATE.taste_all.length ? STATE.taste_all.map(t => `
      <div class="card">
        <div class="meta">
          <span class="pill ${{t.scope === "personal" ? "accent" : ""}}">${{esc(t.scope)}}</span>
          <span class="pill">${{esc(t.track)}} · ${{esc(t.kind)}}</span>
          <span class="pill ${{t.status === "active" ? "ok" : ""}}">${{esc(t.status)}}</span>
          ${{t.due_for_revisit ? '<span class="pill warn">Revisit (&gt;90d)</span>' : ""}}
          <code>${{esc(t.logical_key)}}</code>
        </div>
        ${{renderTasteBody(t)}}
        ${{LIVE && t.status === "active" ? `<div class="actions">
          ${{t.due_for_revisit ? `<button class="btn ok" data-action="taste" data-op="refresh" data-id="${{esc(t.id)}}">Still holds</button>` : ""}}
          <button class="btn" data-action="taste" data-op="pause" data-id="${{esc(t.id)}}">Pause</button>
          <button class="btn danger" data-action="taste" data-op="retire" data-id="${{esc(t.id)}}">Retire</button>
        </div>` : ""}}
        ${{LIVE && t.status === "paused" ? `<div class="actions"><button class="btn primary" data-action="taste" data-op="resume" data-id="${{esc(t.id)}}">Resume</button></div>` : ""}}
      </div>`).join("") : '<p class="empty">No taste records yet. Capture your first concrete judgment above or via `folio taste add`.</p>'}}
  `;

  // 5. REBIRTH & STORAGE
  document.getElementById("panel-archive").innerHTML = `
    <div class="card">
      <div class="meta"><span class="pill ${{integ.ok ? "ok" : "err"}}">Integrity: ${{integ.ok ? "VERIFIED" : "FAILED"}}</span><span>${{esc(st.live_events)}} live · ${{esc(st.archived_events)}} archived events</span></div>
      <h3>${{esc(fmtBytes(st.total_bytes))}} total</h3>
      <p>Live DB: ${{esc(fmtBytes(st.live_db_bytes + st.wal_bytes))}} · Deduplicated Blobs: ${{esc(fmtBytes(st.blob_bytes))}} (${{esc(st.blob_count)}}) · Cold Archives: ${{esc(fmtBytes(st.archive_bytes))}} (${{esc(st.archive_batches)}} batches)</p>
      ${{LIVE ? `<div class="actions"><button class="btn primary" data-action="tidy">Archive &amp; Vacuum (Tidy)</button></div>` : ""}}
    </div>

    <h2 class="sec-title">Rebirth Packages · 版本化接续包</h2>
    ${{STATE.rebirths.length ? STATE.rebirths.map(r => {{
      const checks = (r.fidelity_report && r.fidelity_report.checks) || [];
      const diff = r.diff || {{}};
      return `
      <div class="card">
        <div class="meta">
          <span class="pill accent">${{esc(r.id)}}</span>
          <span class="pill ${{Number(r.fidelity_score) >= 0.75 ? "ok" : "warn"}}">Fidelity ${{esc(Math.round(Number(r.fidelity_score) * 100))}}%</span>
          <span>${{esc(r.harness)}} ${{esc(r.model || "")}}</span>
          <span>${{esc(relAge(r.created_at))}}</span>
        </div>
        <h3>${{esc(r.task)}}</h3>
        <div>${{checks.map(ch => `<div class="check-row"><span class="${{ch.passed ? "ok" : "warn"}}">${{ch.passed ? "✓" : "⚠"}}</span>${{esc(ch.detail)}}</div>`).join("")}}</div>
        ${{diff.canon_added?.length || diff.canon_changed?.length ? `<p class="meta" style="margin-top:8px">${{diff.canon_added?.length ? `<span class="pill ok">+ ${{esc(diff.canon_added.join(", "))}}</span>` : ""}}${{diff.canon_changed?.length ? `<span class="pill accent">~ ${{esc(diff.canon_changed.join(", "))}}</span>` : ""}}</p>` : ""}}
      </div>`;
    }}).join("") : '<p class="empty">No Rebirth packages committed yet.</p>'}}

    <h2 class="sec-title">Cold Archive Batches · 冷归档</h2>
    ${{STATE.archives.length ? STATE.archives.map(a => `
      <div class="card">
        <div class="meta"><span class="pill">${{esc(a.id)}}</span><span>${{esc(a.event_count)}} events</span><span>${{esc(fmtBytes(a.original_bytes))}} → ${{esc(fmtBytes(a.compressed_bytes))}}</span></div>
        <p><code>${{esc(a.file_relpath)}}</code> · sha256 <code>${{esc(String(a.file_sha256 || "").slice(0, 16))}}…</code></p>
      </div>`).join("") : '<p class="empty">No cold archives yet — live ledger is still compact.</p>'}}

    <details>
      <summary>Raw Evidence Stream (${{esc(STATE.recent_events.length)}} latest events)</summary>
      <pre class="raw">${{esc(JSON.stringify(STATE.recent_events, null, 2))}}</pre>
    </details>
  `;
}}

document.addEventListener("click", async (ev) => {{
  const btn = ev.target.closest("[data-action]");
  if (!btn) return;
  const action = btn.dataset.action;
  const id = btn.dataset.id || "";
  const op = btn.dataset.op || "";
  try {{
    if (action === "toggle-theme") {{
      const cur = document.documentElement.getAttribute("data-theme");
      document.documentElement.setAttribute("data-theme", cur === "paper" ? "" : "paper");
    }} else if (action === "refresh") {{
      await refresh();
    }} else if (action === "tab") {{
      ACTIVE_TAB = id;
      render();
    }} else if (action === "entry" && LIVE) {{
      const inp = document.getElementById("reason-" + id);
      const reason = inp ? inp.value.trim() : "";
      const body = {{ entry_id: id, action: op, reason }};
      if (btn.dataset.next) body.next_status = btn.dataset.next;
      await api("/api/review-entry", body);
      showToast("Saved: " + op);
      await refresh();
    }} else if (action === "injection" && LIVE) {{
      const inp = document.getElementById("reason-" + id);
      const note = inp ? inp.value.trim() : "";
      await api("/api/resolve-injection", {{ injection_id: id, status: op, note }});
      showToast("Injection " + op);
      await refresh();
    }} else if (action === "taste" && LIVE) {{
      await api("/api/review-taste", {{ taste_id: id, action: op }});
      showToast("Taste " + op);
      await refresh();
    }} else if (action === "add-taste" && LIVE) {{
      const key = document.getElementById("t-key")?.value.trim();
      const scope = document.getElementById("t-scope")?.value || "personal";
      const keep = document.getElementById("t-keep")?.value.trim();
      const reject = document.getElementById("t-reject")?.value.trim();
      const because = document.getElementById("t-because")?.value.trim();
      if (!key || (!keep && !reject)) {{ showToast("Provide a key and Keep or Reject"); return; }}
      await api("/api/add-taste", {{ key, scope, keep, reject, because }});
      showToast("Taste saved to " + scope + " vault");
      await refresh();
    }} else if (action === "voice" && LIVE) {{
      await api("/api/voice", {{ style: id }});
      showToast("Writing voice → " + id);
      await refresh();
    }} else if (action === "ceremony" && LIVE) {{
      await api("/api/ceremony", {{ level: id }});
      showToast("Ceremony → " + id);
      await refresh();
    }} else if (action === "tidy" && LIVE) {{
      const r = await api("/api/tidy", {{}});
      showToast("Tidy done: reclaimed " + fmtBytes(r.reclaimed_bytes));
      await refresh();
    }}
  }} catch (err) {{
    showToast("Error: " + (err?.message || err));
  }}
}});

render();
</script>
</body>
</html>
"""


def export_offline_map(store: FolioStore, vault: TasteVault, out_path: Path) -> Path:
    payload = build_map_payload(store, vault)
    html_text = render_map_html(payload, live=False, token="", nonce="")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html_text, encoding="utf-8")
    return out_path


class _QuietLoopbackServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def server_bind(self) -> None:
        # Bypass HTTPServer.server_bind()'s socket.getfqdn("127.0.0.1"), which
        # stalls 5-30s on macOS runners with unresolvable reverse DNS.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


def serve_map(
    db_path: Path | str,
    vault_path: Path | str | None = None,
    *,
    port: int = 0,
    idle_timeout: float = 3600.0,
    ready_callback: Any | None = None,
) -> None:
    """Serve the interactive Folio Web Map on 127.0.0.1 with strict token, Host, Origin, and CSP checks."""
    token = secrets.token_urlsafe(24)
    last_touch = [time.monotonic()]
    db = Path(db_path).resolve()
    vp = Path(vault_path).resolve() if vault_path else None
    actual_port_box = [0]

    class Handler(BaseHTTPRequestHandler):
        def address_string(self) -> str:
            return self.client_address[0]

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _expected_host(self) -> str:
            return f"127.0.0.1:{actual_port_box[0]}"

        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").strip()
            return host == self._expected_host()

        def _authed(self, *, allow_query: bool = False) -> bool:
            hdr_tok = (self.headers.get("X-Folio-Token") or "").strip()
            if hdr_tok and secrets.compare_digest(hdr_tok, token):
                return True
            auth = (self.headers.get("Authorization") or "").strip()
            if auth.startswith("Bearer ") and secrets.compare_digest(auth[7:].strip(), token):
                return True
            if allow_query:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                supplied = (qs.get("token") or [""])[0]
                if supplied and secrets.compare_digest(supplied, token):
                    return True
            return False

        def _security_headers(self, *, csp: str | None = None) -> None:
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            if csp:
                self.send_header("Content-Security-Policy", csp)

        def _send_json(self, code: int, obj: Any) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self._security_headers()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if not self._host_ok():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid Host header"})
                return
            path = urlparse(self.path).path
            if not self._authed(allow_query=(path in ("/", "/index.html"))):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid or missing session token"})
                return
            last_touch[0] = time.monotonic()

            if path == "/api/health":
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            with FolioStore(db) as store, TasteVault(vp) as vault:
                payload = build_map_payload(store, vault)
            if path in ("/", "/index.html"):
                nonce = secrets.token_urlsafe(16)
                body = render_map_html(payload, live=True, token=token, nonce=nonce).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self._security_headers(
                    csp=f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"
                )
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/state":
                self._send_json(HTTPStatus.OK, payload)
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:
            if not self._host_ok():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid Host header"})
                return
            origin = (self.headers.get("Origin") or "").strip()
            if origin and origin != f"http://{self._expected_host()}":
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "cross-origin POST rejected"})
                return
            sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site and sec_site not in ("same-origin", "none"):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "cross-site POST rejected"})
                return
            if not self._authed(allow_query=False):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "invalid or missing X-Folio-Token"})
                return
            last_touch[0] = time.monotonic()

            path = urlparse(self.path).path
            if path == "/api/stop":
                self._send_json(HTTPStatus.OK, {"stopping": True})
                threading.Thread(target=server.shutdown, daemon=True).start()
                return

            ctype = (self.headers.get("Content-Type") or "").lower()
            if not ctype.startswith("application/json"):
                self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Content-Type must be application/json"})
                return

            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid Content-Length"})
                return
            if length < 0 or length > 262_144:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "payload size out of bounds"})
                return

            try:
                raw = self.rfile.read(length).decode("utf-8") if length else "{}"
                body = json.loads(raw) if raw.strip() else {}
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            try:
                with FolioStore(db) as store, TasteVault(vp) as vault:
                    if path == "/api/review-entry":
                        res = store.review_entry(
                            str(body["entry_id"]),
                            action=str(body["action"]),
                            reviewer_id=str(body.get("reviewer_id") or "user"),
                            reason=body.get("reason") or None,
                            next_status=body.get("next_status"),
                        )
                    elif path == "/api/resolve-injection":
                        res = store.resolve_injection(
                            str(body["injection_id"]),
                            status=str(body.get("status") or "resolved"),
                            note=body.get("note") or None,
                        )
                    elif path == "/api/review-taste":
                        res = vault.review(str(body["taste_id"]), action=str(body["action"]), store=store)
                    elif path == "/api/add-taste":
                        content = {
                            k: body[k] for k in ("keep", "reject", "because") if body.get(k)
                        }
                        res = vault.add_authored(
                            logical_key=str(body["key"]),
                            kind="judgment",
                            content=content,
                            scope=str(body.get("scope") or "personal"),
                            store=store,
                        )
                    elif path == "/api/voice":
                        res = vault.set_writing_voice(str(body["style"]))
                    elif path == "/api/ceremony":
                        res = store.set_ceremony(str(body["level"]))
                    elif path == "/api/tidy":
                        res = tidy_storage(store)
                    else:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                        return
                self._send_json(HTTPStatus.OK, res)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    server = _QuietLoopbackServer(("127.0.0.1", port), Handler)
    actual_port = server.server_address[1]
    actual_port_box[0] = actual_port
    url = f"http://127.0.0.1:{actual_port}/?token={token}"

    if ready_callback:
        ready_callback({"url": url, "port": actual_port, "token": token})

    def _watchdog() -> None:
        while True:
            time.sleep(5)
            if time.monotonic() - last_touch[0] > idle_timeout:
                server.shutdown()
                return

    if idle_timeout > 0:
        threading.Thread(target=_watchdog, daemon=True).start()

    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()


def start_background_map(
    db_path: Path | str,
    vault_path: Path | str | None = None,
    *,
    idle_timeout: float = 3600.0,
) -> dict[str, Any]:
    """Spawn a detached loopback Web Map process without leaking stdio pipes."""
    cmd = [
        sys.executable,
        "-B",
        "-m",
        "folio_harness",
        "map",
        "--db",
        str(Path(db_path).resolve()),
        "--serve-foreground",
        "--idle-timeout",
        str(idle_timeout),
        "--json",
    ]
    repo = str(Path(__file__).resolve().parents[1])
    existing_pp = os.environ.get("PYTHONPATH", "")
    env = {
        **os.environ,
        "PYTHONPATH": f"{repo}:{existing_pp}" if existing_pp else repo,
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if vault_path:
        env["FOLIO_HOME"] = str(Path(vault_path).resolve().parent)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        text=True,
        env=env,
        start_new_session=True,
    )
    assert proc.stdout is not None
    try:
        line = proc.stdout.readline().strip()
    finally:
        proc.stdout.close()
    if not line:
        raise RuntimeError("failed to start Folio Web Map loopback server")
    info = json.loads(line)
    info["pid"] = proc.pid
    return info
