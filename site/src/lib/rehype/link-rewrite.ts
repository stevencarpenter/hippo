import type { Root, Element } from "hast";
import { visit } from "unist-util-visit";
import path from "node:path";
import { resolveSourcePath } from "../source-path.ts";

export function repoPathToSitePath(repoRelPath: string): string | null {
  const p = repoRelPath.replace(/\\/g, "/").replace(/^\.\//, "");
  if (p === "README.md") return "/docs/getting-started";
  if (p === "CONTRIBUTING.md") return "/docs/contributing";
  if (!p.startsWith("docs/")) return null;
  if (p.startsWith("docs/archive/") || p.startsWith("docs/superpowers/")) return null;
  if (p.startsWith("docs/initial-research/")) return null;
  const inside = p.slice("docs/".length);
  if (!inside.endsWith(".md")) return null;
  const noExt = inside.slice(0, -".md".length);
  if (!noExt.includes("/")) return `/docs/reference/${noExt}`;
  if (noExt.endsWith("/README")) return `/docs/${noExt.slice(0, -"/README".length)}`;
  return `/docs/${noExt}`;
}

const GITHUB_REPO = "stevencarpenter/hippo";
const GITHUB_BLOB_RE =
  /^https?:\/\/github\.com\/(?:stevencarpenter|sjcarpenter)\/hippo\/blob\/[^/]+\/(.+?)(#.*)?$/;

function ghBlob(repoPath: string, fragment = ""): string {
  return `https://github.com/${GITHUB_REPO}/blob/main/${repoPath}${fragment}`;
}
function ghTree(repoPath: string, fragment = ""): string {
  const clean = repoPath.replace(/\/$/, "");
  return `https://github.com/${GITHUB_REPO}/tree/main/${clean}${fragment}`;
}

function appendArrow(node: Element): void {
  const visibleChildren = node.children.filter(
    (c) => !(c.type === "text" && /^\s*$/.test(c.value)),
  );
  const onlyChild = visibleChildren.length === 1 ? visibleChildren[0] : null;
  if (onlyChild && onlyChild.type === "element" && onlyChild.tagName === "img") {
    return;
  }
  const last = node.children[node.children.length - 1];
  const wantsArrow = !(last && last.type === "text" && last.value.endsWith("↗"));
  if (wantsArrow) {
    node.children.push({ type: "text", value: " ↗" });
  }
}

export function rehypeLinkRewrite(): (tree: Root, file: import("vfile").VFile) => void {
  return (tree, file) => {
    const sourcePath = resolveSourcePath(file);

    visit(tree, "element", (node: Element) => {
      if (node.tagName !== "a") return;
      const props = node.properties ?? {};
      const href = typeof props.href === "string" ? props.href : "";
      if (!href) return;

      if (href.startsWith("#")) return;
      if (href.startsWith("/")) return;
      if (href.startsWith("mailto:") || href.startsWith("tel:")) return;

      const ghMatch = GITHUB_BLOB_RE.exec(href);
      if (ghMatch) {
        const repoPath = ghMatch[1];
        const fragment = ghMatch[2] ?? "";
        const site = repoPathToSitePath(repoPath);
        if (site) {
          props.href = `${site}${fragment}`;
          return;
        }
      }

      if (/^https?:\/\//.test(href)) {
        props.target = "_blank";
        props.rel = ["noopener"];
        appendArrow(node);
        return;
      }

      if (!sourcePath) return;

      if (href.startsWith("?")) return;

      const hashIdx = href.indexOf("#");
      const linkPath = hashIdx >= 0 ? href.slice(0, hashIdx) : href;
      const fragment = hashIdx >= 0 ? href.slice(hashIdx) : "";
      if (!linkPath) return;

      const sourceDir = path.posix.dirname(sourcePath);
      const resolved = path.posix.normalize(path.posix.join(sourceDir, linkPath));

      const isMdLink = linkPath.endsWith(".md");
      const isDirLink = linkPath.endsWith("/");

      if (isMdLink) {
        const site = repoPathToSitePath(resolved);
        if (site) {
          props.href = `${site}${fragment}`;
          return;
        }
        props.href = ghBlob(resolved, fragment);
        props.target = "_blank";
        props.rel = ["noopener"];
        appendArrow(node);
        return;
      }

      if (isDirLink) {
        const dirNoSlash = resolved.replace(/\/$/, "");
        const readmePath = `${dirNoSlash}/README.md`;
        const site = repoPathToSitePath(readmePath);
        if (site) {
          props.href = `${site}${fragment}`;
          return;
        }
        props.href = ghTree(dirNoSlash, fragment);
        props.target = "_blank";
        props.rel = ["noopener"];
        return;
      }

      props.href = ghBlob(resolved, fragment);
      props.target = "_blank";
      props.rel = ["noopener"];
      appendArrow(node);
    });
  };
}
