/** Register the shared Folio writing voice + continuity prompt section in DSH. */
import type { Context } from "@deepseek-ai/cordis";
import type {} from "@deepseek-ai/dsh-system-prompt";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import type { FolioConfig } from "./config.js";
import { resolveKernelRoot } from "./kernel.js";

export const CONTINUITY_SECTION = "folio:continuity-and-voice";

const CONTINUITY_DIRECTIVE = [
  "<folio-continuity>",
  "Folio continuity layer is installed in this DSH workspace (shared with Claude Code, Codex, Antigravity, and OpenCode via `.folio/` and `~/.folio/vault.db`).",
  "- At the start of a project session, call `folio_brief` to read active Canon, Specs, Task checkpoint, Personal Taste, and Drift alerts, and acknowledge continuity concisely in 1 calm line when resuming existing work.",
  "- Propose lasting architectural decisions via `folio_canon` (always include rationale; never silently ratify Canon/Specs without explicit user approval).",
  "- Before switching sessions or models at a phase boundary, run `folio_reconcile` and `folio_rebirth` to commit a verified handoff package.",
  "</folio-continuity>",
].join("\n");

export function readWritingPolicy(): string {
  const root = resolveKernelRoot();
  if (!root) throw new Error("Folio writing policy requires the bundled kernel snapshot");
  const policy = readFileSync(join(root, "folio_harness", "policies", "direct-writing.md"), "utf8").trim();
  if (!policy.startsWith('<folio-writing-voice version="1">') || !policy.endsWith("</folio-writing-voice>")) {
    throw new Error("Folio writing policy asset is invalid; run npm run sync:kernel");
  }
  return policy;
}

export function registerPromptSections(ctx: Context, config: FolioConfig): void {
  const parts: string[] = [];
  if (config.writingStyle !== "off") {
    parts.push(readWritingPolicy());
  }
  parts.push(CONTINUITY_DIRECTIVE);

  ctx.systemPrompt.section({
    name: CONTINUITY_SECTION,
    order: 9500,
    text: parts.join("\n\n"),
    interpolate: false,
  });
}
