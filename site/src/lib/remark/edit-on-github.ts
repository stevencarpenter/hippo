import type { Plugin } from "unified";
import type { Root } from "mdast";
import { isAstroVFile } from "./types.ts";
import { gitLastUpdated } from "./git-timestamp.ts";
import { resolveSourcePath } from "../source-path.ts";

export const remarkEditOnGithub: Plugin<[], Root> = () => {
  return (_tree, file) => {
    if (!isAstroVFile(file)) return;
    const sourcePath = resolveSourcePath(file);
    if (!sourcePath) return;
    const fm = file.data.astro.frontmatter;
    if (!fm.lastUpdated) {
      const updated = gitLastUpdated(sourcePath);
      if (updated) fm.lastUpdated = updated;
    }
    if (!fm.editPath) {
      fm.editPath = `https://github.com/stevencarpenter/hippo/blob/main/${sourcePath}`;
    }
  };
};
