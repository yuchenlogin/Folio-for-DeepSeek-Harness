import { defineTool } from "@deepseek-ai/dsh-tools";
import { join } from "node:path";
import { ensureFolioInit, runFolio } from "./kernel.js";
import { openMapServer } from "./ui/ledger-server.js";
import { describeLedgerTarget, ledgerTarget, sessionIdOf } from "./workspace.js";
export const FOLIO_TOOL_NAMES = [
    "folio_brief",
    "folio_canon",
    "folio_review",
    "folio_rebirth",
    "folio_inject",
    "folio_taste",
    "folio_reconcile",
    "folio_record",
    "folio_search",
    "folio_tidy",
    "folio_map",
    "folio_verify",
];
function text(value) {
    return [{ type: "text", text: typeof value === "string" ? value : JSON.stringify(value, null, 2) }];
}
function optsFor(ctx, config, exec) {
    const target = ledgerTarget(ctx, config, sessionIdOf(exec));
    const signal = exec?.signal;
    return {
        dbDir: target.dbDir,
        root: target.root,
        pythonPath: config.pythonPath,
        timeoutMs: config.timeoutMs,
        signal,
    };
}
export function registerFolioTools(ctx, config) {
    ctx.tools.register(defineTool({
        name: "folio_brief",
        description: "Load the Folio Pulse and 4-layer Context Package (Canon, Specs, Task checkpoint, " +
            "multi-agent Injections with conflict alerts, Personal+Project Taste, Route signal, and Drift alerts).",
        parameters: {
            task: { type: "string", description: "Optional current task focus" },
            session: { type: "string", description: "Optional session id" },
            model: { type: "string", description: "Optional active model name" },
        },
        output: { schema: { type: "string" }, render: (_a, v) => text(v) },
        async execute(args, exec) {
            const opts = optsFor(ctx, config, exec);
            await ensureFolioInit(opts);
            const sess = args.session || sessionIdOf(exec) || "dsh-session";
            const cmd = ["brief", "--harness=dsh", `--session=${sess}`];
            if (args.task)
                cmd.push(`--task=${args.task}`);
            if (args.model)
                cmd.push(`--model=${args.model}`);
            return await runFolio(cmd, { ...opts, raw: true });
        },
    }));
    ctx.tools.register(defineTool({
        name: "folio_canon",
        description: "Propose a Canon decision (ADR with explicit decision + rationale), a Spec (goal + acceptance + paths), " +
            "or update the active Task checkpoint. Canon and Specs await human ratification; Task checkpoints update immediately.",
        parameters: {
            kind: { type: "string", required: true, description: "canon | spec | task" },
            key: { type: "string", required: true, description: "Stable topic key (reuse when revising)" },
            title: { type: "string", required: true, description: "Concise headline" },
            decision: { type: "string", description: "For canon: architectural rule or decision" },
            rationale: { type: "string", description: "For canon: required explanation of WHY this decision holds" },
            consequences: { type: "string", description: "For canon: trade-offs or follow-on consequences" },
            non_negotiable: { type: "boolean", description: "For canon: mark as non-negotiable" },
            paths: { type: "string", description: "Comma-separated workspace paths for drift reconciliation" },
            goal: { type: "string", description: "For spec: what this spec delivers" },
            acceptance: { type: "string", description: "For spec: verifiable completion criteria" },
            objective: { type: "string", description: "For task: active objective" },
            next_step: { type: "string", description: "For task: concrete next action" },
            blockers: { type: "string", description: "For task: current blockers" },
        },
        output: { schema: { type: "string" }, render: (_a, v) => text(v) },
        async execute(args, exec) {
            const opts = optsFor(ctx, config, exec);
            await ensureFolioInit(opts);
            const pathItems = (args.paths ?? "")
                .split(",")
                .map((p) => p.trim())
                .filter(Boolean);
            if (args.kind === "canon") {
                if (!args.rationale?.trim()) {
                    throw new Error("folio_canon: `rationale` is required for Canon entries so future sessions understand WHY");
                }
                const cmd = [
                    "canon", "propose",
                    `--key=${args.key}`,
                    `--title=${args.title}`,
                    `--decision=${args.decision || args.title}`,
                    `--rationale=${args.rationale.trim()}`,
                    "--harness=dsh",
                ];
                if (args.consequences?.trim())
                    cmd.push(`--consequences=${args.consequences.trim()}`);
                if (args.non_negotiable)
                    cmd.push("--non-negotiable");
                for (const p of pathItems)
                    cmd.push(`--path=${p}`);
                return JSON.stringify(await runFolio(cmd, opts), null, 2);
            }
            if (args.kind === "spec") {
                const cmd = [
                    "spec", "propose",
                    `--key=${args.key}`,
                    `--title=${args.title}`,
                    `--goal=${args.goal || args.title}`,
                    "--harness=dsh",
                ];
                if (args.acceptance?.trim())
                    cmd.push(`--acceptance=${args.acceptance.trim()}`);
                for (const p of pathItems)
                    cmd.push(`--path=${p}`);
                return JSON.stringify(await runFolio(cmd, opts), null, 2);
            }
            if (args.kind === "task") {
                const cmd = [
                    "task",
                    `--key=${args.key}`,
                    `--objective=${args.objective || args.title}`,
                    "--harness=dsh",
                ];
                if (args.next_step?.trim())
                    cmd.push(`--next-step=${args.next_step.trim()}`);
                if (args.blockers?.trim())
                    cmd.push(`--blockers=${args.blockers.trim()}`);
                return JSON.stringify(await runFolio(cmd, opts), null, 2);
            }
            throw new Error("folio_canon: kind must be canon, spec, or task");
        },
    }));
    ctx.tools.register(defineTool({
        name: "folio_review",
        description: "Act on a Canon/Spec/Task entry (`ent_*`: accept, reject, defer, transition, deprecate) " +
            "or adjudicate a multi-agent Injection (`inj_*`: resolve, dismiss). " +
            "ONLY call accept/reject/deprecate on Canon/Specs after explicit human instruction.",
        parameters: {
            entry_id: { type: "string", required: true, description: "Entry id (`ent_...`) or Injection id (`inj_...`)" },
            action: { type: "string", required: true, description: "accept | reject | defer | transition | deprecate | resolve | dismiss" },
            next_status: { type: "string", description: "Target status for transition" },
            reason: { type: "string", description: "Audit reason" },
        },
        output: { schema: { type: "string" }, render: (_a, v) => text(v) },
        async execute(args, exec) {
            const opts = optsFor(ctx, config, exec);
            await ensureFolioInit(opts);
            const cmd = ["review", `--action=${args.action}`];
            if (args.next_status)
                cmd.push(`--next-status=${args.next_status}`);
            if (args.reason)
                cmd.push(`--reason=${args.reason}`);
            cmd.push("--", args.entry_id);
            return JSON.stringify(await runFolio(cmd, opts), null, 2);
        },
    }));
    ctx.tools.register(defineTool({
        name: "folio_rebirth",
        description: "Commit a versioned Rebirth Package (pkg_vN) with 5-part Rebirth Fidelity Check " +
            "for clean handoff to a fresh session, another model, or another harness. Blocks on unresolved Canon conflicts unless force=true.",
        parameters: {
            task: { type: "string", required: true, description: "Active objective summary" },
            next_step: { type: "string", description: "Concrete next action" },
            blockers: { type: "string", description: "Optional blockers" },
            model: { type: "string", description: "Optional model tag" },
            force: { type: "boolean", description: "Override unresolved conflict gate" },
        },
        output: { schema: { type: "string" }, render: (_a, v) => text(v) },
        async execute(args, exec) {
            const opts = optsFor(ctx, config, exec);
            await ensureFolioInit(opts);
            const cmd = [
                "rebirth",
                `--task=${args.task}`,
                `--session=${sessionIdOf(exec) || "dsh-session"}`,
                "--harness=dsh",
            ];
            if (args.next_step)
                cmd.push(`--next-step=${args.next_step}`);
            if (args.blockers)
                cmd.push(`--blockers=${args.blockers}`);
            if (args.model)
                cmd.push(`--model=${args.model}`);
            if (args.force)
                cmd.push("--force");
            return await runFolio(cmd, { ...opts, raw: true });
        },
    }));
    ctx.tools.register(defineTool({
        name: "folio_inject",
        description: "Splice a structured subagent/reviewer summary beside Canon without mutating Canon. " +
            "Automatically detects and surfaces Canon conflicts for explicit adjudication.",
        parameters: {
            source_agent: { type: "string", required: true, description: "Subagent or reviewer name" },
            summary: { type: "string", required: true, description: "Structured conclusion" },
            do_not_do: { type: "string", description: "Optional boundary/warning (single line)" },
            canon_key: { type: "string", description: "Optional related Canon logical key" },
            confidence: { type: "number", description: "Confidence 0..1" },
        },
        output: { schema: { type: "string" }, render: (_a, v) => text(v) },
        async execute(args, exec) {
            const opts = optsFor(ctx, config, exec);
            await ensureFolioInit(opts);
            const cmd = [
                "inject",
                `--agent=${args.source_agent}`,
                `--summary=${args.summary}`,
                `--session=${sessionIdOf(exec) || "dsh-session"}`,
                "--harness=dsh",
            ];
            if (args.do_not_do)
                cmd.push(`--do-not-do=${args.do_not_do}`);
            if (args.canon_key)
                cmd.push(`--canon-key=${args.canon_key}`);
            if (typeof args.confidence === "number")
                cmd.push(`--confidence=${args.confidence}`);
            return JSON.stringify(await runFolio(cmd, opts), null, 2);
        },
    }));
    ctx.tools.register(defineTool({
        name: "folio_taste",
        description: "List, add user-authored taste (`add`), propose model-observed taste (`propose_adopted`), " +
            "review existing taste records, or toggle writing voice.",
        parameters: {
            operation: { type: "string", required: true, description: "list | add | propose_adopted | review | voice" },
            scope: { type: "string", description: "personal (default, global vault) | project" },
            key: { type: "string", description: "Stable taste key for add / propose_adopted" },
            kind: { type: "string", description: "judgment | reference | good_enough" },
            content_json: { type: "string", description: "JSON object of concrete examples/judgments" },
            taste_id: { type: "string", description: "For review" },
            action: { type: "string", description: "adopt | pause | resume | retire | refresh" },
            style: { type: "string", description: "For voice: direct | off" },
        },
        output: { schema: { type: "string" }, render: (_a, v) => text(v) },
        async execute(args, exec) {
            const opts = optsFor(ctx, config, exec);
            await ensureFolioInit(opts);
            if (args.operation === "list") {
                return JSON.stringify(await runFolio(["taste", "list"], opts), null, 2);
            }
            if (args.operation === "voice") {
                const cmd = ["taste", "voice"];
                if (args.style)
                    cmd.push(args.style);
                return JSON.stringify(await runFolio(cmd, opts), null, 2);
            }
            if (args.operation === "add" || args.operation === "propose_adopted") {
                if (!args.key || !args.content_json) {
                    throw new Error(`folio_taste ${args.operation} requires key and content_json`);
                }
                const sub = args.operation === "add" ? "add" : "propose";
                const cmd = [
                    "taste", sub,
                    `--key=${args.key}`,
                    `--kind=${args.kind || "judgment"}`,
                    `--scope=${args.scope || "personal"}`,
                    `--content-json=${args.content_json}`,
                ];
                return JSON.stringify(await runFolio(cmd, opts), null, 2);
            }
            if (args.operation === "review") {
                if (!args.taste_id || !args.action) {
                    throw new Error("folio_taste review requires taste_id and action");
                }
                return JSON.stringify(await runFolio(["taste", "review", `--action=${args.action}`, "--", args.taste_id], opts), null, 2);
            }
            throw new Error(`folio_taste: unknown operation '${args.operation}'`);
        },
    }));
    ctx.tools.register(defineTool({
        name: "folio_reconcile",
        description: "Compare active Canon & Specs against real workspace files and git commits to surface drift.",
        parameters: {},
        output: { schema: { type: "string" }, render: (_a, v) => text(v) },
        async execute(_args, exec) {
            const opts = optsFor(ctx, config, exec);
            await ensureFolioInit(opts);
            return JSON.stringify(await runFolio(["reconcile"], opts), null, 2);
        },
    }));
    ctx.tools.register(defineTool({
        name: "folio_record",
        description: "Record one high-signal evidence event (does not auto-approve Canon).",
        parameters: {
            event_type: { type: "string", required: true, description: "Event type, e.g. decision | finding" },
            text: { type: "string", required: true, description: "Evidence content" },
        },
        output: { schema: { type: "string" }, render: (_a, v) => text(v) },
        async execute(args, exec) {
            if (!args.text.trim())
                throw new Error("folio_record: text cannot be empty");
            const opts = optsFor(ctx, config, exec);
            await ensureFolioInit(opts);
            return JSON.stringify(await runFolio([
                "record",
                `--session=${sessionIdOf(exec) || "dsh-session"}`,
                `--type=${args.event_type}`,
                `--text=${args.text}`,
                "--harness=dsh",
            ], opts), null, 2);
        },
    }));
    ctx.tools.register(defineTool({
        name: "folio_search",
        description: "Search Canon, Specs, Events, and optionally cold gzipped archives (supports CJK substring & ASCII).",
        parameters: {
            query: { type: "string", required: true, description: "Search query" },
            include_archive: { type: "boolean", description: "Also search cold gzipped archive batches" },
        },
        output: { schema: { type: "string" }, render: (_a, v) => text(v) },
        async execute(args, exec) {
            const opts = optsFor(ctx, config, exec);
            await ensureFolioInit(opts);
            const cmd = ["search"];
            if (args.include_archive)
                cmd.push("--include-archive");
            cmd.push("--", args.query);
            return JSON.stringify(await runFolio(cmd, opts), null, 2);
        },
    }));
    ctx.tools.register(defineTool({
        name: "folio_tidy",
        description: "Inspect ledger storage or run safe cold-archiving + orphan blob cleanup + SQLite VACUUM.",
        parameters: {
            dry_run: { type: "boolean", description: "Defaults to true (preview only)" },
            keep_latest: { type: "number", description: "Number of latest live events to keep (default 200)" },
        },
        output: { schema: { type: "string" }, render: (_a, v) => text(v) },
        async execute(args, exec) {
            const opts = optsFor(ctx, config, exec);
            await ensureFolioInit(opts);
            const keep = String(Math.max(0, Math.floor(args.keep_latest ?? 200)));
            if (args.dry_run !== false) {
                return JSON.stringify(await runFolio(["archive", `--keep-latest=${keep}`, "--dry-run"], opts), null, 2);
            }
            return JSON.stringify(await runFolio(["tidy", `--keep-latest=${keep}`], opts), null, 2);
        },
    }));
    ctx.tools.register(defineTool({
        name: "folio_map",
        description: "Open the local 127.0.0.1 interactive Folio Web Map and return its URL, offline HTML snapshot, and Folio Pulse.",
        parameters: {},
        output: { schema: { type: "string" }, render: (_a, v) => text(v) },
        async execute(_args, exec) {
            const opts = optsFor(ctx, config, exec);
            await ensureFolioInit(opts);
            const pulse = await runFolio(["pulse", "--harness=dsh"], { ...opts, raw: true });
            const url = await openMapServer(ctx, opts);
            const offlinePath = join(opts.dbDir, "map.html");
            await runFolio(["map", `--export=${offlinePath}`], opts);
            return `${pulse}\n\nLive Web Map (127.0.0.1, private token): ${url}\nOffline snapshot: ${offlinePath}`;
        },
    }));
    ctx.tools.register(defineTool({
        name: "folio_verify",
        description: "Verify SHA-256 hash chain across live ledger and cold archives, plus ledger scope.",
        parameters: {},
        output: { schema: { type: "string" }, render: (_a, v) => text(v) },
        async execute(_args, exec) {
            const target = ledgerTarget(ctx, config, sessionIdOf(exec));
            const opts = optsFor(ctx, config, exec);
            await ensureFolioInit(opts);
            const rep = await runFolio(["verify"], { ...opts, acceptExitCodes: [1] });
            return `${rep.ok ? "VERIFIED" : "FAILED"} (${rep.checked_events} live / ${rep.archived_events} archived)\n${describeLedgerTarget(target)}\n${JSON.stringify(rep, null, 2)}`;
        },
    }));
}
