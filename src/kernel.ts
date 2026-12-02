/** Python sidecar bridge to the bundled Folio kernel (`folio_harness`). */
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdir } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));

function kernelRootCandidates(): string[] {
  return [
    resolve(HERE, "..", "vendor", "folio_harness_pkg"),
    resolve(HERE, "..", "vendor", "noname-harness"),
    resolve(HERE, "vendor", "folio_harness_pkg"),
    resolve(HERE, "vendor", "noname-harness"),
  ];
}

export function resolveKernelRoot(): string | null {
  for (const c of kernelRootCandidates()) {
    if (existsSync(join(c, "folio_harness", "__init__.py"))) {
      return c;
    }
  }
  return null;
}

export interface FolioRunOptions {
  dbPath?: string;
  dbDir: string;
  root?: string;
  pythonPath?: string;
  signal?: AbortSignal;
  timeoutMs?: number;
  raw?: boolean;
  acceptExitCodes?: number[];
  env?: Record<string, string>;
}

export class FolioBridgeError extends Error {
  constructor(
    message: string,
    readonly code:
      | "spawn_failed"
      | "kernel_missing"
      | "nonzero_exit"
      | "bad_json"
      | "timeout"
      | "aborted",
    readonly stderr: string = "",
    readonly exitCode: number | null = null,
  ) {
    super(message);
    this.name = "FolioBridgeError";
  }
}

export function dbFile(opts: FolioRunOptions): string {
  return opts.dbPath ?? join(opts.dbDir, "folio.db");
}

/**
 * Build full CLI args, placing `--db`, `--workspace`, and `--json` BEFORE any `--`
 * positional separator so leading-dash user strings never get parsed as CLI flags.
 */
function buildCliArgs(args: string[], opts: FolioRunOptions): string[] {
  const extra: string[] = [`--db=${dbFile(opts)}`];
  if (opts.root) extra.push(`--workspace=${opts.root}`);
  if (!opts.raw && !args.includes("--json")) extra.push("--json");

  const sepIdx = args.indexOf("--");
  if (sepIdx >= 0) {
    return ["-B", "-m", "folio_harness", ...args.slice(0, sepIdx), ...extra, ...args.slice(sepIdx)];
  }
  return ["-B", "-m", "folio_harness", ...args, ...extra];
}

/** Run `python -m folio_harness <args>` and parse JSON (unless opts.raw is true). */
export async function runFolio<T = unknown>(
  args: string[],
  opts: FolioRunOptions,
): Promise<T> {
  const python = opts.pythonPath ?? "python3";
  const timeoutMs = opts.timeoutMs ?? 30_000;
  const kernelRoot = resolveKernelRoot();
  if (!kernelRoot) {
    throw new FolioBridgeError(
      `Folio kernel package not found next to ${HERE}: expected vendor/folio_harness_pkg/folio_harness/__init__.py`,
      "kernel_missing",
    );
  }
  const fullArgs = buildCliArgs(args, opts);

  await mkdir(opts.dbDir, { recursive: true });

  return new Promise<T>((resolvePromise, rejectPromise) => {
    if (opts.signal?.aborted) {
      rejectPromise(new FolioBridgeError("folio call aborted", "aborted"));
      return;
    }
    let child;
    try {
      child = spawn(python, fullArgs, {
        cwd: kernelRoot,
        env: { ...process.env, ...opts.env, PYTHONPATH: kernelRoot, PYTHONDONTWRITEBYTECODE: "1" },
        stdio: ["ignore", "pipe", "pipe"],
      });
    } catch (err) {
      rejectPromise(
        new FolioBridgeError(`failed to spawn ${python}: ${(err as Error).message}`, "spawn_failed"),
      );
      return;
    }

    let stdout = "";
    let stderr = "";
    let settled = false;

    const timer = setTimeout(() => {
      if (!settled) {
        settled = true;
        child.kill("SIGKILL");
        rejectPromise(new FolioBridgeError(`folio call timed out after ${timeoutMs}ms`, "timeout", stderr));
      }
    }, timeoutMs);

    const onAbort = () => {
      if (!settled) {
        settled = true;
        clearTimeout(timer);
        child.kill("SIGTERM");
        rejectPromise(new FolioBridgeError("folio call aborted", "aborted", stderr));
      }
    };
    opts.signal?.addEventListener("abort", onAbort, { once: true });

    child.stdout?.on("data", (d) => (stdout += d.toString()));
    child.stderr?.on("data", (d) => (stderr += d.toString()));

    child.on("error", (err) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      opts.signal?.removeEventListener("abort", onAbort);
      rejectPromise(
        new FolioBridgeError(
          `spawn error: ${err.message} [python=${python} cwd=${kernelRoot}]`,
          "spawn_failed",
          stderr,
        ),
      );
    });

    child.on("close", (code) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      opts.signal?.removeEventListener("abort", onAbort);
      const tolerated = opts.acceptExitCodes?.includes(code ?? -1) ?? false;
      if (code !== 0 && !tolerated) {
        rejectPromise(
          new FolioBridgeError(
            `folio exited ${code}: ${stderr.trim() || stdout.trim()}`.slice(0, 500),
            "nonzero_exit",
            stderr,
            code,
          ),
        );
        return;
      }
      const text = stdout.trim();
      if (opts.raw) {
        resolvePromise(text as unknown as T);
        return;
      }
      try {
        resolvePromise(JSON.parse(text) as T);
      } catch {
        rejectPromise(new FolioBridgeError(`non-JSON stdout: ${text.slice(0, 300)}`, "bad_json", stderr));
      }
    });
  });
}

const initializedDbs = new Set<string>();

export async function ensureFolioInit(
  opts: FolioRunOptions & { name?: string },
): Promise<{ created: boolean }> {
  const targetDb = resolve(dbFile(opts));
  if (initializedDbs.has(targetDb) && existsSync(targetDb)) {
    return { created: false };
  }
  const created = !existsSync(targetDb);
  const args = ["init"];
  if (opts.name) args.push(`--name=${opts.name}`);
  await runFolio(args, opts);
  initializedDbs.add(targetDb);
  return { created };
}

export async function pingKernel(opts: FolioRunOptions): Promise<boolean> {
  try {
    await ensureFolioInit(opts);
    const result = await runFolio<{ ok?: boolean }>(["verify"], {
      ...opts,
      acceptExitCodes: [1],
    });
    return typeof result.ok === "boolean";
  } catch {
    return false;
  }
}
