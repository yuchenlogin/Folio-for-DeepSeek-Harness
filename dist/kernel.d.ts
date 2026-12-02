export declare function resolveKernelRoot(): string | null;
export interface FolioRunOptions {
    dbPath?: string;
    dbDir: string;
    root?: string;
    pythonPath?: string;
    signal?: AbortSignal;
    timeoutMs?: number;
    raw?: boolean;
    acceptExitCodes?: number[];
    env?: Record<string, string>;
}
export declare class FolioBridgeError extends Error {
    readonly code: "spawn_failed" | "kernel_missing" | "nonzero_exit" | "bad_json" | "timeout" | "aborted";
    readonly stderr: string;
    readonly exitCode: number | null;
    constructor(message: string, code: "spawn_failed" | "kernel_missing" | "nonzero_exit" | "bad_json" | "timeout" | "aborted", stderr?: string, exitCode?: number | null);
}
export declare function dbFile(opts: FolioRunOptions): string;
/** Run `python -m folio_harness <args>` and parse JSON (unless opts.raw is true). */
export declare function runFolio<T = unknown>(args: string[], opts: FolioRunOptions): Promise<T>;
export declare function ensureFolioInit(opts: FolioRunOptions & {
    name?: string;
}): Promise<{
    created: boolean;
}>;
export declare function pingKernel(opts: FolioRunOptions): Promise<boolean>;
