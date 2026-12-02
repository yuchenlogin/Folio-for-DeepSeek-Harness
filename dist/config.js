/** Validated configuration for Folio for DeepSeek Harness. */
import { homedir } from "node:os";
import { join } from "node:path";
import z from "@deepseek-ai/schemastery";
export const ledgerDirName = ".folio";
export function defaultDbDir() {
    return process.env.DSH_HOME
        ? join(process.env.DSH_HOME, "folio")
        : join(homedir(), ".dsh", "folio");
}
export const Config = z.object({
    writingStyle: z.union([z.const("direct"), z.const("off")]).default("direct"),
    pythonPath: z.string().default("python3"),
    dbDir: z.string().default(""),
    autoIngest: z.boolean().default(true),
    timeoutMs: z.natural().default(30_000),
});
export function resolveConfig(partial) {
    return Config({
        writingStyle: partial?.writingStyle ?? "direct",
        pythonPath: partial?.pythonPath ?? "python3",
        dbDir: partial?.dbDir ?? "",
        autoIngest: partial?.autoIngest ?? true,
        timeoutMs: partial?.timeoutMs ?? 30_000,
    });
}
