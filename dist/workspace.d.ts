import type { Context } from "@deepseek-ai/cordis";
import { type FolioConfig } from "./config.js";
interface WorkspaceLike {
    id?: string;
    path?: string;
    title?: string;
    sessionIds?: readonly string[];
}
export interface LedgerTarget {
    dbDir: string;
    root: string;
    scope: "config" | "workspace" | "global";
    title?: string;
    detail: {
        sessionId?: string;
        registry: boolean;
        workspaces: number;
    };
}
export declare function describeLedgerTarget(target: LedgerTarget): string;
export declare function sessionIdOf(exec: unknown): string | undefined;
export declare function resolveWorkspace(ctx: Context | undefined, sessionId?: string): {
    workspace?: WorkspaceLike;
    registry: boolean;
    workspaces: number;
};
export declare function ledgerTarget(ctx: Context | undefined, config: FolioConfig, sessionId?: string): LedgerTarget;
export {};
