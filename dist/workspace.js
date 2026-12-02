/** Resolve one Folio ledger per DSH workspace (project), sharing `.folio/` across harnesses. */
import { basename, dirname, join } from "node:path";
import { defaultDbDir, ledgerDirName } from "./config.js";
export function describeLedgerTarget(target) {
    const { sessionId, registry, workspaces } = target.detail;
    const session = sessionId ? `session=${sessionId}` : "session=(none)";
    if (target.scope === "workspace") {
        return `scope=workspace title=${target.title ?? "?"} ${session} db=${target.dbDir}`;
    }
    if (target.scope === "config") {
        return `scope=config (explicit dbDir) ${session} db=${target.dbDir}`;
    }
    const why = registry ? `registry=yes workspaces=${workspaces}` : "registry=no";
    return `scope=global (${why}) ${session} db=${target.dbDir}`;
}
export function sessionIdOf(exec) {
    const e = exec;
    for (const candidate of [e?.sessionId, e?.session?.id, e?.agent?.sessionId, e?.agent?.session?.id]) {
        if (typeof candidate === "string" && candidate.length > 0)
            return candidate;
    }
    return undefined;
}
function registryOf(ctx) {
    for (const strict of [true, false]) {
        try {
            const reg = ctx?.get?.("workspaceRegistry", strict);
            if (reg && typeof reg.list === "function")
                return reg;
        }
        catch {
            // Inactive provider fiber on strict lookup; retry non-strict.
        }
    }
    return undefined;
}
export function resolveWorkspace(ctx, sessionId) {
    const registry = registryOf(ctx);
    if (!registry)
        return { registry: false, workspaces: 0 };
    let list;
    try {
        list = registry.list();
    }
    catch {
        return { registry: false, workspaces: 0 };
    }
    if (!Array.isArray(list))
        return { registry: true, workspaces: 0 };
    if (sessionId) {
        const owner = list.find((w) => Array.isArray(w?.sessionIds) && w.sessionIds.includes(sessionId));
        if (owner?.path)
            return { workspace: owner, registry: true, workspaces: list.length };
    }
    const usable = list.filter((w) => typeof w?.path === "string" && w.path.length > 0);
    return {
        workspace: usable.length === 1 ? usable[0] : undefined,
        registry: true,
        workspaces: list.length,
    };
}
export function ledgerTarget(ctx, config, sessionId) {
    if (config.dbDir) {
        const inferredRoot = basename(config.dbDir) === ledgerDirName ? dirname(config.dbDir) : config.dbDir;
        return {
            dbDir: config.dbDir,
            root: inferredRoot,
            scope: "config",
            detail: { sessionId, registry: false, workspaces: 0 },
        };
    }
    const { workspace, registry, workspaces } = resolveWorkspace(ctx, sessionId);
    if (workspace?.path) {
        return {
            dbDir: join(workspace.path, ledgerDirName),
            root: workspace.path,
            scope: "workspace",
            title: workspace.title,
            detail: { sessionId, registry, workspaces },
        };
    }
    const fallback = defaultDbDir();
    return {
        dbDir: fallback,
        root: fallback,
        scope: "global",
        detail: { sessionId, registry, workspaces },
    };
}
