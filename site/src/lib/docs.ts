import type { CollectionEntry } from "astro:content";

export type MotifId =
  | "cornu-ammonis"
  | "sectio-coronalis"
  | "trisynaptic-circuit"
  | "marginalia"
  | "plate-frame"
  | "fasciculus";

export interface SidebarEntry {
  slug: string;
  title: string;
  url: string;
}

export interface SidebarSection {
  id: string;
  label: string;
  caption?: string;
  url?: string;
  entries: SidebarEntry[];
}

export function gitHubSourcePath(slug: string): string {
  if (slug === "getting-started") return "README.md";
  if (slug === "contributing") return "CONTRIBUTING.md";
  if (slug.startsWith("reference/")) {
    const inside = slug.slice("reference/".length);
    return `docs/${inside}.md`;
  }
  return `docs/${slug}.md`;
}

export function sourcePathToSlug(repoRelPath: string): string | null {
  if (repoRelPath === "README.md") return "getting-started";
  if (repoRelPath === "CONTRIBUTING.md") return "contributing";
  if (!repoRelPath.startsWith("docs/")) return null;
  if (
    repoRelPath.startsWith("docs/archive/") ||
    repoRelPath.startsWith("docs/superpowers/")
  ) {
    return null;
  }
  const inside = repoRelPath.slice("docs/".length);
  if (!inside.endsWith(".md")) return null;
  const noExt = inside.slice(0, -".md".length);
  if (!noExt.includes("/")) return `reference/${noExt}`;
  if (noExt.endsWith("/README")) return noExt.slice(0, -"/README".length);
  return noExt;
}

export function motifForSlug(slug: string): MotifId {
  if (slug === "getting-started") return "cornu-ammonis";
  if (slug === "contributing") return "marginalia";
  if (slug.startsWith("capture/")) return "cornu-ammonis";
  if (slug === "reference/redaction") return "fasciculus";
  if (slug === "reference/lifecycle" || slug === "reference/schema") {
    return "trisynaptic-circuit";
  }
  if (slug.startsWith("reference/")) return "sectio-coronalis";
  return "sectio-coronalis";
}

export function defaultTitleForSlug(slug: string): string {
  if (slug === "getting-started") return "Getting started";
  if (slug === "contributing") return "Contributing";
  const last = slug.split("/").pop() ?? slug;
  return last.replace(/[-_]/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}

export function firstMarkdownH1(body: string | undefined): string | undefined {
  if (!body) return undefined;
  for (const line of body.split(/\r?\n/)) {
    const m = line.match(/^#\s+(.+?)\s*$/);
    if (m) return m[1];
  }
  return undefined;
}

function resolveTitle(
  data: Record<string, unknown> | undefined,
  body: string | undefined,
  slug: string,
): string {
  const frontmatterTitle = data?.title as string | undefined;
  if (frontmatterTitle) return frontmatterTitle;
  const h1 = firstMarkdownH1(body);
  if (h1) return h1;
  return defaultTitleForSlug(slug);
}

export function routeSlugForDocsEntry(entryId: string): string {
  const slug = entryId.replace(/\.md$/, "");
  const segments = slug.split("/");
  const last = segments[segments.length - 1];
  if (segments.length === 1) return `reference/${slug}`;
  if (last === "README" || last === "readme") return segments.slice(0, -1).join("/");
  return slug;
}

export function buildRoutableDocsSlugs(
  docsEntries: CollectionEntry<"docs">[],
  rootEntries: CollectionEntry<"rootDocs">[],
  contribEntries: CollectionEntry<"contributing">[],
): Set<string> {
  const slugs = new Set<string>();
  for (const entry of docsEntries) {
    if (
      entry.id.startsWith("archive/") ||
      entry.id.startsWith("superpowers/") ||
      entry.id.startsWith("initial-research/")
    ) continue;
    slugs.add(routeSlugForDocsEntry(entry.id));
  }
  for (const entry of rootEntries) slugs.add(entry.id);
  for (const entry of contribEntries) slugs.add(entry.id);
  return slugs;
}

export function buildSidebar(
  docsEntries: CollectionEntry<"docs">[],
  rootEntries: CollectionEntry<"rootDocs">[],
  contribEntries: CollectionEntry<"contributing">[],
): SidebarSection[] {
  const capture: SidebarEntry[] = [];
  const reference: SidebarEntry[] = [];
  const research: SidebarEntry[] = [];
  const sectionUrls: Record<string, string> = {};

  for (const entry of docsEntries) {
    const slug = entry.id.replace(/\.md$/, "");
    if (
      slug.startsWith("archive/") ||
      slug.startsWith("superpowers/") ||
      slug.startsWith("initial-research/")
    ) continue;
    const routeSlug = routeSlugForDocsEntry(entry.id);
    const isSectionIndex = /\/(README|readme)$/.test(slug);
    if (isSectionIndex) {
      sectionUrls[routeSlug] = `/docs/${routeSlug}`;
      continue;
    }
    const title = resolveTitle(
      entry.data as Record<string, unknown>,
      (entry as unknown as { body?: string }).body,
      routeSlug,
    );
    const sidebarEntry: SidebarEntry = {
      slug: routeSlug,
      title,
      url: `/docs/${routeSlug}`,
    };
    if (routeSlug.startsWith("capture/") || routeSlug === "capture") {
      capture.push(sidebarEntry);
    } else if (routeSlug.startsWith("research/") || routeSlug.startsWith("baselines/")) {
      research.push(sidebarEntry);
    } else {
      reference.push(sidebarEntry);
    }
  }

  capture.sort((a, b) => a.title.localeCompare(b.title));
  reference.sort((a, b) => a.title.localeCompare(b.title));
  research.sort((a, b) => a.title.localeCompare(b.title));

  const sections: SidebarSection[] = [];

  if (rootEntries.length > 0) {
    sections.push({
      id: "getting-started",
      label: "Getting started",
      caption: "principia",
      entries: rootEntries.map((e) => ({
        slug: e.id,
        title: resolveTitle(
          e.data as Record<string, unknown>,
          (e as unknown as { body?: string }).body,
          e.id,
        ),
        url: `/docs/${e.id}`,
      })),
    });
  }

  if (capture.length > 0) {
    sections.push({
      id: "capture",
      label: "Capture",
      caption: "cornu Ammonis",
      url: sectionUrls["capture"],
      entries: capture,
    });
  }

  if (reference.length > 0) {
    sections.push({
      id: "reference",
      label: "Reference",
      caption: "sectio coronalis",
      entries: reference,
    });
  }

  if (research.length > 0) {
    sections.push({ id: "research", label: "Research and evaluations", entries: research });
  }

  if (contribEntries.length > 0) {
    sections.push({
      id: "contributing",
      label: "Contributing",
      caption: "marginalia",
      entries: contribEntries.map((e) => ({
        slug: e.id,
        title: resolveTitle(
          e.data as Record<string, unknown>,
          (e as unknown as { body?: string }).body,
          e.id,
        ),
        url: `/docs/${e.id}`,
      })),
    });
  }

  return sections;
}
