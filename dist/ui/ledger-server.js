import { resolve } from "node:path";
import { dbFile, runFolio } from "../kernel.js";
const IDLE_TIMEOUT_SECONDS = 3600;
const owners = new WeakMap();
const activeOwners = new Set();
function ownerFor(ctx) {
    let owner = owners.get(ctx);
    if (owner)
        return owner;
    owner = { entries: new Map(), closed: false };
    owners.set(ctx, owner);
    activeOwners.add(owner);
    const current = owner;
    if (typeof ctx.effect === "function") {
        ctx.effect(() => () => stopOwner(current));
    }
    return owner;
}
function validateHandle(value) {
    const url = new URL(value.url);
    if (url.protocol !== "http:" ||
        url.hostname !== "127.0.0.1" ||
        !url.port ||
        !url.searchParams.get("token") ||
        !Number.isSafeInteger(value.pid) ||
        value.pid <= 0) {
        throw new Error("folio map returned an invalid loopback handle");
    }
    return value;
}
async function reachable(server) {
    try {
        const res = await fetch(`http://127.0.0.1:${server.port}/api/health`, {
            headers: { "X-Folio-Token": server.token },
            signal: AbortSignal.timeout(1500),
            redirect: "error",
        });
        const body = (await res.json());
        return res.ok && body.ok === true;
    }
    catch {
        return false;
    }
}
async function stopServer(server) {
    try {
        const res = await fetch(`http://127.0.0.1:${server.port}/api/stop`, {
            method: "POST",
            headers: {
                "X-Folio-Token": server.token,
                "Content-Type": "application/json",
            },
            body: "{}",
            signal: AbortSignal.timeout(1500),
            redirect: "error",
        });
        await res.arrayBuffer();
    }
    catch {
        // Already exited or timed out.
    }
}
async function stopOwner(owner) {
    owner.closed = true;
    const entries = [...owner.entries.values()];
    owner.entries.clear();
    activeOwners.delete(owner);
    await Promise.allSettled(entries.map(async (e) => stopServer(await e)));
}
export async function stopMapServers(ctx) {
    if (ctx) {
        const owner = owners.get(ctx);
        if (owner)
            await stopOwner(owner);
    }
    else {
        await Promise.all([...activeOwners].map(stopOwner));
    }
}
export async function openMapServer(ctx, opts) {
    if (opts.signal?.aborted)
        throw new Error("map server call aborted");
    const owner = ownerFor(ctx);
    if (owner.closed)
        throw new Error("map server context disposed");
    const key = resolve(dbFile(opts));
    const existing = owner.entries.get(key);
    if (existing) {
        const srv = await existing;
        if (await reachable(srv))
            return srv.url;
        await stopServer(srv);
        if (owner.entries.get(key) === existing)
            owner.entries.delete(key);
    }
    let launching = owner.entries.get(key);
    if (!launching) {
        launching = (async () => {
            const handle = validateHandle(await runFolio(["map", "--idle-timeout", String(IDLE_TIMEOUT_SECONDS)], { ...opts, signal: undefined, timeoutMs: Math.max(opts.timeoutMs ?? 30_000, 20_000) }));
            if (owner.closed || opts.signal?.aborted) {
                await stopServer(handle);
                throw new Error("map server cancelled during launch");
            }
            return handle;
        })();
        owner.entries.set(key, launching);
    }
    try {
        return (await launching).url;
    }
    catch (err) {
        if (owner.entries.get(key) === launching)
            owner.entries.delete(key);
        throw err;
    }
}
