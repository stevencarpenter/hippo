import type { Loader, LoaderContext, ParseDataOptions } from "astro/loaders";
import { glob as astroGlob } from "astro/loaders";
import path from "node:path";

export function withSourcePath(
  inner: Loader,
  computeSourcePath: (id: string) => string | null,
): Loader {
  return {
    name: `${inner.name}-with-sourcepath`,
    load: async (context) => {
      const wrapped: LoaderContext = {
        ...context,
        parseData: async <TData extends Record<string, unknown>>(
          args: ParseDataOptions<TData>,
        ): Promise<TData> => {
          const sourcePath = computeSourcePath(args.id);
          if (sourcePath == null) {
            return context.parseData(args);
          }
          return context.parseData({
            ...args,
            data: { ...args.data, sourcePath },
          });
        },
      };
      await inner.load(wrapped);
    },
  };
}

export const EXCLUDED_DOCS_PREFIXES = ["archive/", "superpowers/", "initial-research/"];

export function docsLoader(): Loader {
  const inner = astroGlob({
    pattern: "**/*.md",
    base: "../docs",
  });
  return withSourcePath(inner, (id) => {
    if (EXCLUDED_DOCS_PREFIXES.some((p) => id.startsWith(p))) return null;
    return `docs/${id}.md`;
  });
}

export function singleMarkdownLoader(opts: {
  filePath: string;
  id: string;
  sourcePath: string;
}): Loader {
  const baseRel = path.posix.dirname(opts.filePath) || ".";
  const filename = path.posix.basename(opts.filePath);
  const inner = astroGlob({
    pattern: filename,
    base: baseRel,
    generateId: () => opts.id,
  });
  return withSourcePath(inner, () => opts.sourcePath);
}
