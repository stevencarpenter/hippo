import type { Plugin } from "unified";
import type { Element, Root } from "hast";
import { visit } from "unist-util-visit";
import path from "node:path";
import { resolveSourcePath } from "../source-path.ts";

export const rehypeImageResolve: Plugin<[], Root> = () => {
  return (tree, file) => {
    const sourcePath = resolveSourcePath(file);
    if (!sourcePath) return;
    const sourceDir = path.posix.dirname(sourcePath);
    visit(tree, "element", (node: Element) => {
      if (node.tagName !== "img") return;
      const props = node.properties ?? {};
      const src = typeof props.src === "string" ? props.src : "";
      if (!src) return;
      if (/^https?:\/\//.test(src)) return;
      if (src.startsWith("/")) return;
      const resolved = path.posix.normalize(path.posix.join(sourceDir, src));
      if (!resolved.startsWith("docs/diagrams/")) return;
      const subpath = resolved.slice("docs/diagrams/".length);
      props.src = `/docs-images/${subpath}`;
      props.loading = "lazy";
      props.decoding = "async";
    });
  };
};
