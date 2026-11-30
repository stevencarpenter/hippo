import type { SearchEngine } from "./types";

export const DEFAULT_ALLOWLIST: string[] = [
  "github.com",
  "github.io",
  "gitlab.com",
  "bitbucket.org",
  "crates.io",
  "npmjs.com",
  "pypi.org",
  "mvnrepository.com",
  "pkg.go.dev",
  "rubygems.org",
  "docs.rs",
  "doc.rust-lang.org",
  "rust-lang.org",
  "docs.python.org",
  "python.org",
  "swift.org",
  "developer.mozilla.org",
  "docs.astral.sh",
  "typescriptlang.org",
  "learn.microsoft.com",
  "kubernetes.io",
  "go.dev",
  "nodejs.org",
  "ziglang.org",
  "anthropic.com",
  "openai.com",
  "huggingface.co",
  "arxiv.org",
  "lmstudio.ai",
  "omlx.ai",
  "man7.org",
  "wiki.archlinux.org",
  "sqlite.org",
  "postgresql.org",
  "redis.io",
  "docker.com",
  "stackoverflow.com",
  "stackexchange.com",
  "reddit.com",
  "news.ycombinator.com",
  "lobste.rs",
  "medium.com",
  "dev.to",
  "hackernoon.com",
  "substack.com",
];

export const MIN_DWELL_MS = 3000;

export const MAX_TEXT_BYTES = 50 * 1024;

/** Native messaging host name (must match the NM manifest "name" field). */
export const NATIVE_HOST = "hippo_daemon";

export const SEARCH_ENGINES: SearchEngine[] = [
  { domain: "google.com", param: "q" },
  { domain: "duckduckgo.com", param: "q" },
  { domain: "bing.com", param: "q" },
  { domain: "github.com", param: "q", pathPrefix: "/search" },
];
