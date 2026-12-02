/** Validated configuration for Folio for DeepSeek Harness. */
import { homedir } from "node:os";
import { join } from "node:path";
import z from "@deepseek-ai/schemastery";

export const ledgerDirName = ".folio";

export function defaultDbDir(): string {
  return process.env.DSH_HOME
    ? join(process.env.DSH_HOME, "folio")
    : join(homedir(), ".dsh", "folio");
}

export interface FolioConfig {
  /** Pre-generation direct writing voice (`direct` or `off`). */
  writingStyle: "direct" | "off";
  /** Python interpreter for the Folio kernel sidecar. */
  pythonPath: string;
  /** Optional explicit ledger directory override; empty = per-DSH-workspace `<workspace>/.folio`. */
  dbDir: string;
  /** Automatically ingest non-Folio DSH tool results into the append-only ledger. */
  autoIngest: boolean;
  /** Sidecar call timeout in milliseconds. */
  timeoutMs: number;
}

export const Config = z.object({
  writingStyle: z.union([z.const("direct"), z.const("off")]).default("direct"),
  pythonPath: z.string().default("python3"),
  dbDir: z.string().default(""),
  autoIngest: z.boolean().default(true),
  timeoutMs: z.natural().default(30_000),
});

export function resolveConfig(partial?: Partial<FolioConfig>): FolioConfig {
  return Config({
    writingStyle: partial?.writingStyle ?? "direct",
    pythonPath: partial?.pythonPath ?? "python3",
    dbDir: partial?.dbDir ?? "",
    autoIngest: partial?.autoIngest ?? true,
    timeoutMs: partial?.timeoutMs ?? 30_000,
  }) as FolioConfig;
}
