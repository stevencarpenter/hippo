import { execFileSync } from "node:child_process";
import path from "node:path";

let batchCache: Map<string, string> | null = null;

function loadBatchCache(): Map<string, string> {
  if (batchCache) return batchCache;
  const repoRoot = path.resolve(process.cwd(), "..");
  batchCache = new Map();
  try {
    const out = execFileSync(
      "git",
      ["log", "--name-only", "--format=COMMIT %ci"],
      { cwd: repoRoot, encoding: "utf8", maxBuffer: 50 * 1024 * 1024 },
    );
    let currentDate = "";
    for (const line of out.split("\n")) {
      if (line.startsWith("COMMIT ")) {
        currentDate = line.slice(7, 17);
      } else if (line.trim() && !batchCache.has(line)) {
        batchCache.set(line, currentDate);
      }
    }
  } catch {}
  return batchCache;
}

export function gitLastUpdated(repoRelPath: string): string {
  return loadBatchCache().get(repoRelPath) ?? "";
}
