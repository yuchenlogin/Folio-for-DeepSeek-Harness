/** Automatic ingestion of non-Folio DSH tool results into the workspace Folio ledger. */
import type { Context } from "@deepseek-ai/cordis";
import { ensureFolioInit, runFolio } from "./kernel.js";
import type { FolioConfig } from "./config.js";
import { ledgerTarget, sessionIdOf } from "./workspace.js";

interface ToolExec {
  name?: string;
  callId?: string;
  sessionId?: string;
  session?: { id?: string };
  agent?: unknown;
}

interface ToolResult {
  content?: { type: string; text?: string }[];
}

const pending = new Set<Promise<void>>();
let anonymousCall = 0;

export async function drainIngests(): Promise<void> {
  await Promise.all([...pending]);
}

export function registerIngestion(ctx: Context, config: FolioConfig): void {
  if (!config.autoIngest) return;

  const seen = new Set<string>();
  const SEEN_CAP = 4096;
  let failedIngests = 0;
  let queue: Promise<void> = Promise.resolve();

  async function ingest(session: string, key: string, summary: string): Promise<void> {
    if (seen.has(key)) return;
    seen.add(key);
    if (seen.size > SEEN_CAP) {
      const first = seen.values().next().value as string;
      seen.delete(first);
    }
    try {
      const target = ledgerTarget(ctx, config, session);
      const opts = {
        dbDir: target.dbDir,
        root: target.root,
        pythonPath: config.pythonPath,
        timeoutMs: config.timeoutMs,
      };
      await ensureFolioInit(opts);
      await runFolio(
        ["record", `--session=${session}`, "--type=dsh.tool.completed", `--text=${summary}`, "--harness=dsh"],
        opts,
      );
    } catch (err) {
      seen.delete(key);
      failedIngests += 1;
      console.warn(
        `[folio-harness] failed to ingest evidence (${failedIngests} so far): ${(err as Error).message?.slice(0, 160) ?? err}`,
      );
    }
  }

  ctx.on("tools/result", (exec: ToolExec, result: ToolResult) => {
    const toolName = exec?.name ?? "";
    // Skip Folio's own tools (direct or MCP) to prevent echo loops or leaking private map URLs.
    if (toolName.startsWith("folio_") || toolName.startsWith("mcp__folio__")) return;

    const full = (result?.content ?? [])
      .map((b) => (b.type === "text" ? b.text ?? "" : ""))
      .join("");
    const truncated = full.length > 500;
    const cut =
      truncated && /[\uD800-\uDBFF]/.test(full[499]) && /[\uDC00-\uDFFF]/.test(full[500]) ? 499 : 500;
    const text = full.slice(0, cut) + (truncated ? " … [truncated, full in DSH transcript]" : "");
    if (!text.trim()) return;

    const session = sessionIdOf(exec) ?? "dsh-unknown";
    const key = exec?.callId ? `${session}:${exec.callId}` : `${session}:anonymous:${++anonymousCall}`;
    queue = queue.then(() => ingest(session, key, `tool ${toolName || "?"} -> ${text}`));
    const p = queue;
    pending.add(p);
    void p.finally(() => pending.delete(p));
  });
}
