/** Folio for DeepSeek Harness (companion to Folio core). */
import type { Context } from "@deepseek-ai/cordis";
import { type FolioConfig } from "./config.js";
export declare const name = "folio-harness";
export declare const inject: string[];
export interface Config extends Partial<FolioConfig> {
}
export declare function apply(ctx: Context, config?: Config): void;
declare const _default: {
    name: string;
    inject: string[];
    apply: typeof apply;
};
export default _default;
