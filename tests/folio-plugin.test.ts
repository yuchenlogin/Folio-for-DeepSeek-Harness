/** End-to-end tests for Folio for DeepSeek Harness against the real bundled Folio Python kernel. */
import { execFile } from "node:child_process";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { Context } from "@deepseek-ai/cordis";
import { resolveConfig } from "../src/config.js";
import { drainIngests, registerIngestion } from "../src/ingest.js";
import { ensureFolioInit, pingKernel } from "../src/kernel.js";
import { CONTINUITY_SECTION, readWritingPolicy, registerPromptSections } from "../src/output-preferences.js";
import { FOLIO_TOOL_NAMES, registerFolioTools } from "../src/tools.js";
import { stopMapServers } from "../src/ui/ledger-server.js";
import { ledgerTarget } from "../src/workspace.js";

let tempDir: string;
let folioHome: string;
const prevFolioHome = process.env.FOLIO_HOME;

beforeEach(async () => {
  tempDir = await mkdtemp(join(tmpdir(), "folio-dsh-"));
  folioHome = join(tempDir, "folio-home");
  process.env.FOLIO_HOME = folioHome;
});

afterEach(async () => {
  await stopMapServers();
  if (prevFolioHome === undefined) delete process.env.FOLIO_HOME;
  else process.env.FOLIO_HOME = prevFolioHome;
  await rm(tempDir, { recursive: true, force: true });
});

function makeHarnessContext(workspacePath: string) {
  const registeredTools = new Map<string, { name: string; execute: (args: Record<string, unknown>, exec?: unknown) => Promise<string> }>();
  const sections: { name: string; text: string }[] = [];
  const listeners = new Map<string, ((...args: unknown[]) => void)[]>();

  const ctx = {
    tools: {
      register(tool: { name: string; execute: (args: Record<string, unknown>, exec?: unknown) => Promise<string> }) {
        registeredTools.set(tool.name, tool);
        return () => {};
      },
    },
    systemPrompt: {
      section(s: { name: string; text: string }) {
        sections.push(s);
        return () => {};
      },
    },
    on(event: string, fn: (...args: unknown[]) => void) {
      const list = listeners.get(event) ?? [];
      list.push(fn);
      listeners.set(event, list);
      return () => {};
    },
    get(service: string) {
      if (service === "workspaceRegistry") {
        return {
          list: () => [{ id: "ws1", title: "Demo", path: workspacePath, sessionIds: ["sess-1"] }],
        };
      }
      return undefined;
    },
    effect(fn: () => () => void) {
      fn();
    },
  } as unknown as Context;

  return {
    ctx,
    registeredTools,
    sections,
    emit(event: string, ...args: unknown[]) {
      for (const fn of listeners.get(event) ?? []) fn(...args);
    },
  };
}

describe("Folio for DeepSeek Harness", () => {
  it("registers all 12 Folio tools, prompt section, and workspace ledger scope", () => {
    const ws = join(tempDir, "project");
    const { ctx, registeredTools, sections } = makeHarnessContext(ws);
    const cfg = resolveConfig();
    registerPromptSections(ctx, cfg);
    registerFolioTools(ctx, cfg);

    expect([...registeredTools.keys()].sort()).toEqual([...FOLIO_TOOL_NAMES].sort());
    expect(sections.map((s) => s.name)).toContain(CONTINUITY_SECTION);
    expect(sections[0].text).toContain("folio_brief");
    expect(readWritingPolicy()).toContain("默认写作偏好");

    const target = ledgerTarget(ctx, cfg, "sess-1");
    expect(target.scope).toBe("workspace");
    expect(target.dbDir).toBe(join(ws, ".folio"));
  });

  it("runs the full continuity loop: canon -> review -> inject conflict -> rebirth -> reconcile -> tidy -> verify -> map", async () => {
    const ws = join(tempDir, "repo");
    const dbDir = join(ws, ".folio");
    await ensureFolioInit({ dbDir, root: ws, name: "DSH Demo" });
    await writeFile(join(ws, "main.py"), "print('ok')\n", "utf8");

    const { ctx, registeredTools } = makeHarnessContext(ws);
    const cfg = resolveConfig({ dbDir });
    registerFolioTools(ctx, cfg);

    const exec = { agent: { sessionId: "sess-1" } };

    // 1. Propose and accept a Canon decision
    const proposedRaw = await registeredTools.get("folio_canon")!.execute(
      {
        kind: "canon",
        key: "storage",
        title: "Keep SQLite local-first",
        decision: "Use SQLite with gzip cold archives",
        rationale: "Zero operational overhead and portable across harnesses",
        non_negotiable: true,
      },
      exec,
    );
    const proposed = JSON.parse(proposedRaw) as { id: string; status: string };
    expect(proposed.status).toBe("proposed");

    const acceptedRaw = await registeredTools.get("folio_review")!.execute(
      { entry_id: proposed.id, action: "accept", reason: "Ratified" },
      exec,
    );
    expect(JSON.parse(acceptedRaw).status).toBe("active");

    // 2. Add a personal taste item and check brief
    await registeredTools.get("folio_taste")!.execute(
      {
        operation: "add",
        scope: "personal",
        key: "restraint",
        kind: "judgment",
        content_json: JSON.stringify({ keep: "calm pulse", reject: "noisy spam", because: "focus" }),
      },
      exec,
    );

    // 3. Splice a conflicting subagent injection (Canon stays intact!)
    const injRaw = await registeredTools.get("folio_inject")!.execute(
      {
        source_agent: "reviewer",
        summary: "Replace storage with Postgres instead of SQLite",
        canon_key: "storage",
        do_not_do: "Do not break offline mode",
      },
      exec,
    );
    const inj = JSON.parse(injRaw) as { id: string; conflicts: { canon_key: string }[] };
    expect(inj.conflicts[0].canon_key).toBe("storage");

    // 4a. Rebirth blocks while Canon conflict is unresolved, then passes after folio_review resolves it!
    await expect(
      registeredTools.get("folio_rebirth")!.execute(
        { task: "Complete DSH integration", next_step: "Open in Claude Code" },
        exec,
      ),
    ).rejects.toThrow(/Refusing rebirth/);

    await registeredTools.get("folio_review")!.execute(
      { entry_id: inj.id, action: "resolve", reason: "Stay on SQLite for v1" },
      exec,
    );

    // 4b. Rebirth now succeeds cleanly!
    const rebirthText = await registeredTools.get("folio_rebirth")!.execute(
      { task: "Complete DSH integration", next_step: "Open in Claude Code" },
      exec,
    );
    expect(rebirthText).toContain("pkg_v1");
    expect(rebirthText).toContain("Takeover Check");

    // 4c. Leading-dash strings do NOT break argparse, and missing rationale is rejected on Canon
    await expect(
      registeredTools.get("folio_canon")!.execute(
        { kind: "canon", key: "bad", title: "No rationale" },
        exec,
      ),
    ).rejects.toThrow(/rationale/);

    await registeredTools.get("folio_record")!.execute(
      { event_type: "finding", text: "--flag-like leading dash text" },
      exec,
    );
    const dashSearch = JSON.parse(
      await registeredTools.get("folio_search")!.execute({ query: "--flag-like" }, exec),
    );
    expect(dashSearch.events.length).toBe(1);

    // 5. Brief shows the Folio Pulse
    const briefText = await registeredTools.get("folio_brief")!.execute({ task: "storage" }, exec);
    expect(briefText).toContain("◈ Folio");
    expect(briefText).toContain("Keep SQLite local-first");

    // 6. CJK record + search + tidy + verify
    await registeredTools.get("folio_record")!.execute(
      { event_type: "finding", text: "中文归档与检索验证记录" },
      exec,
    );
    const searchRaw = await registeredTools.get("folio_search")!.execute({ query: "归档与检索" }, exec);
    expect(JSON.parse(searchRaw).events.length).toBeGreaterThanOrEqual(1);

    const tidyRaw = await registeredTools.get("folio_tidy")!.execute({ dry_run: false, keep_latest: 2 }, exec);
    expect(JSON.parse(tidyRaw).integrity_ok).toBe(true);

    const verifyText = await registeredTools.get("folio_verify")!.execute({}, exec);
    expect(verifyText).toContain("VERIFIED");

    // 7. Live Web Map launches on 127.0.0.1 and shuts down cleanly
    const mapText = await registeredTools.get("folio_map")!.execute({}, exec);
    expect(mapText).toContain("http://127.0.0.1:");
    expect(mapText).toContain("Offline snapshot:");
    expect(await pingKernel({ dbDir, root: ws })).toBe(true);
  }, 30_000);

  it("ingests external DSH tool results while skipping folio_* tools to prevent echo loops", async () => {
    const ws = join(tempDir, "ingest-repo");
    const dbDir = join(ws, ".folio");
    const { ctx, registeredTools, emit } = makeHarnessContext(ws);
    const cfg = resolveConfig({ dbDir, autoIngest: true });
    registerFolioTools(ctx, cfg);
    registerIngestion(ctx, cfg);

    emit("tools/result", { name: "folio_map", callId: "c1", agent: { sessionId: "s1" } }, { content: [{ type: "text", text: "http://127.0.0.1:9999/?token=secret" }] });
    emit("tools/result", { name: "bash", callId: "c2", agent: { sessionId: "s1" } }, { content: [{ type: "text", text: "pytest passed: 15 tests" }] });
    await drainIngests();

    const searchSecret = JSON.parse(await registeredTools.get("folio_search")!.execute({ query: "token=secret" }));
    expect(searchSecret.events).toEqual([]);

    const searchPytest = JSON.parse(await registeredTools.get("folio_search")!.execute({ query: "pytest passed" }));
    expect(searchPytest.events.length).toBe(1);
  }, 20_000);

  it("packages cleanly without Python caches or local ledgers", async () => {
    const { stdout } = await promisify(execFile)("npm", ["pack", "--dry-run", "--json", "--ignore-scripts"], {
      cwd: resolve(dirname(fileURLToPath(import.meta.url)), ".."),
    });
    const [packed] = JSON.parse(stdout) as { files: { path: string }[] }[];
    const paths = packed.files.map((e) => e.path);
    expect(paths).toContain("dist/tools.js");
    expect(paths).toContain("vendor/folio_harness_pkg/folio_harness/__init__.py");
    expect(paths).toContain("vendor/folio_harness_pkg/folio_harness/policies/direct-writing.md");
    expect(paths.filter((p) => /(?:__pycache__|\.py[cod]$|folio\.db$|(?:^|\/)\.folio\/)/.test(p))).toEqual([]);
  }, 15_000);
});
