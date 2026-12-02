/** Automatic ingestion of non-Folio DSH tool results into the workspace Folio ledger. */
import type { Context } from "@deepseek-ai/cordis";
import type { FolioConfig } from "./config.js";
export declare function drainIngests(): Promise<void>;
export declare function registerIngestion(ctx: Context, config: FolioConfig): void;
