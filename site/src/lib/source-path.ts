import path from "node:path";
import type { VFile } from "vfile";
import { isAstroVFile } from "./remark/types.ts";

export function resolveSourcePath(file: VFile): string | undefined {
  if (isAstroVFile(file)) {
    const fromFrontmatter = file.data.astro.frontmatter.sourcePath;
    if (typeof fromFrontmatter === "string" && fromFrontmatter.length > 0) {
      return fromFrontmatter;
    }
  }
  if (file.path) {
    const abs = path.resolve(file.path);
    const repoRoot = path.resolve(process.cwd(), "..");
    if (abs.startsWith(repoRoot + path.sep)) {
      return abs.slice(repoRoot.length + 1).split(path.sep).join("/");
    }
  }
  return undefined;
}
