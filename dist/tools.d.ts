/** Cohesive Folio 1.0 tool surface for DeepSeek Harness — exact parity with Folio MCP. */
import type { Context } from "@deepseek-ai/cordis";
import type { FolioConfig } from "./config.js";
export declare const FOLIO_TOOL_NAMES: readonly ["folio_brief", "folio_canon", "folio_review", "folio_rebirth", "folio_inject", "folio_taste", "folio_reconcile", "folio_record", "folio_search", "folio_tidy", "folio_map", "folio_verify"];
export declare function registerFolioTools(ctx: Context, config: FolioConfig): void;
