/** Register the shared Folio writing voice + continuity prompt section in DSH. */
import type { Context } from "@deepseek-ai/cordis";
import type { FolioConfig } from "./config.js";
export declare const CONTINUITY_SECTION = "folio:continuity-and-voice";
export declare function readWritingPolicy(): string;
export declare function registerPromptSections(ctx: Context, config: FolioConfig): void;
