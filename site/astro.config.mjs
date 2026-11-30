// @ts-check
import { defineConfig } from "astro/config";
import { unified } from "@astrojs/markdown-remark";
import sitemap from "@astrojs/sitemap";
import pagefind from "astro-pagefind";
import rehypeSlug from "rehype-slug";
import rehypeAutolinkHeadings from "rehype-autolink-headings";
import { rehypeLinkRewrite } from "./src/lib/rehype/link-rewrite.ts";
import { rehypeImageResolve } from "./src/lib/rehype/image-resolve.ts";
import { remarkEditOnGithub } from "./src/lib/remark/edit-on-github.ts";
import { copyDocImages } from "./integrations/copy-doc-images.ts";
import { copyPublicAssets } from "./integrations/copy-public-assets.ts";

export default defineConfig({
  site: "https://hippobrain.org",
  output: "static",
  trailingSlash: "ignore",
  integrations: [
    sitemap(),
    pagefind(),
    copyDocImages(),
    copyPublicAssets(),
  ],
  markdown: {
    syntaxHighlight: "shiki",
    shikiConfig: {
      theme: "css-variables",
      wrap: false,
    },
    processor: unified({
      remarkPlugins: [remarkEditOnGithub],
      rehypePlugins: [
        [rehypeLinkRewrite, {}],
        [rehypeImageResolve, {}],
        rehypeSlug,
        [
          rehypeAutolinkHeadings,
          {
            behavior: "append",
            properties: { className: ["anchor"], "aria-hidden": "true", tabIndex: -1 },
            content: { type: "text", value: "" },
          },
        ],
      ],
    }),
  },
  vite: {
    server: {
      fs: { allow: [".."] },
      watch: {
        ignored: ["!../docs/**", "!../README.md", "!../CONTRIBUTING.md"],
      },
    },
  },
});
