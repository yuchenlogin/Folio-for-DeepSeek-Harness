/** Folio for DeepSeek Harness (companion to Folio core). */
import type { Context } from "@deepseek-ai/cordis";
import { resolveConfig, type FolioConfig } from "./config.js";
import { registerFolioTools } from "./tools.js";
import { registerIngestion } from "./ingest.js";
import { pingKernel, resolveKernelRoot } from "./kernel.js";
import { ledgerTarget } from "./workspace.js";
import { registerPromptSections } from "./output-preferences.js";

export const name = "folio-harness";
export const inject = ["tools", "systemPrompt"];

export interface Config extends Partial<FolioConfig> {}

export function apply(ctx: Context, config?: Config): void {
  const resolved = resolveConfig(config);
  registerPromptSections(ctx, resolved);
  registerFolioTools(ctx, resolved);
  registerIngestion(ctx, resolved);

  ctx.effect(() => {
    void (async () => {
      const target = ledgerTarget(ctx, resolved);
      if (!resolveKernelRoot()) {
        console.warn("[folio-harness] bundled Folio kernel missing in vendor/folio_harness_pkg.");
        return;
      }
      // Avoid creating an unused fallback global DB on multi-workspace hosts before a session opens.
      if (target.scope === "global") {
        console.log(
          `[folio-harness] ready (per-workspace .folio/ mode; autoIngest=${resolved.autoIngest}; writingStyle=${resolved.writingStyle})`,
        );
        return;
      }
      const ok = await pingKernel({
        dbDir: target.dbDir,
        root: target.root,
        pythonPath: resolved.pythonPath,
        timeoutMs: resolved.timeoutMs,
      });
      if (!ok) {
        console.warn(
          "[folio-harness] sidecar unavailable. Check pythonPath (Python 3.10+) and vendor/folio_harness_pkg.",
        );
      } else {
        console.log(
          `[folio-harness] ready (ledger: ${target.dbDir}; autoIngest=${resolved.autoIngest}; writingStyle=${resolved.writingStyle})`,
        );
      }
    })();
    return () => {};
  });
}

export default { name, inject, apply };
