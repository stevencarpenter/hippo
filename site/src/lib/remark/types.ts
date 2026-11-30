import type { VFile } from "vfile";

export interface AstroVFileData {
  astro: {
    frontmatter: Record<string, unknown>;
  };
}

export type AstroVFile = VFile & { data: AstroVFileData };

export function isAstroVFile(file: VFile): file is AstroVFile {
  const data = file.data as Partial<AstroVFileData>;
  return !!data.astro && typeof data.astro === "object" && "frontmatter" in data.astro;
}
