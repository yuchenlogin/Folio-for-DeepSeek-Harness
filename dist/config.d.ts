import z from "@deepseek-ai/schemastery";
export declare const ledgerDirName = ".folio";
export declare function defaultDbDir(): string;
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
export declare const Config: z<Schemastery.ObjectS<NoInfer<{
    writingStyle: z<"direct" | "off", "direct" | "off", "defined">;
    pythonPath: z<string, string, "defined">;
    dbDir: z<string, string, "defined">;
    autoIngest: z<boolean, boolean, "defined">;
    timeoutMs: z<number, number, "defined">;
}>>, Schemastery.ObjectT<NoInfer<{
    writingStyle: z<"direct" | "off", "direct" | "off", "defined">;
    pythonPath: z<string, string, "defined">;
    dbDir: z<string, string, "defined">;
    autoIngest: z<boolean, boolean, "defined">;
    timeoutMs: z<number, number, "defined">;
}>>, "plain">;
export declare function resolveConfig(partial?: Partial<FolioConfig>): FolioConfig;
