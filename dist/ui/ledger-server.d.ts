/** Lifecycle manager for Folio's loopback 127.0.0.1 interactive Web Map servers. */
import type { Context } from "@deepseek-ai/cordis";
import { type FolioRunOptions } from "../kernel.js";
export declare function stopMapServers(ctx?: Context): Promise<void>;
export declare function openMapServer(ctx: Context, opts: FolioRunOptions): Promise<string>;
