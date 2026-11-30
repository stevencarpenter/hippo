import { MIN_DWELL_MS, MAX_TEXT_BYTES } from "./config";
import type { PageVisitMessage } from "./types";

declare class Readability {
  constructor(doc: Document);
  parse(): { title: string; textContent: string; content: string } | null;
}

let visibleSince = performance.now();
let totalVisibleMs = 0;
let isVisible = !document.hidden;
let maxScrollDepth = 0;
let sent = false;

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    if (isVisible) {
      totalVisibleMs += performance.now() - visibleSince;
      isVisible = false;
    }
    maybeSend();
  } else {
    visibleSince = performance.now();
    isVisible = true;
  }
});

window.addEventListener(
  "scroll",
  () => {
    const docHeight = Math.max(
      document.body.scrollHeight,
      document.documentElement.scrollHeight,
      1,
    );
    const viewBottom = window.scrollY + window.innerHeight;
    const depth = Math.min(viewBottom / docHeight, 1.0);
    if (depth > maxScrollDepth) {
      maxScrollDepth = depth;
    }
  },
  { passive: true },
);

window.addEventListener("beforeunload", () => {
  maybeSend();
});

function maybeSend(): void {
  if (sent) return;

  let dwellMs = totalVisibleMs;
  if (isVisible) {
    dwellMs += performance.now() - visibleSince;
  }

  if (dwellMs < MIN_DWELL_MS) return;

  sent = true;

  let extractedText: string | null = null;
  try {
    if (typeof Readability !== "undefined") {
      const docClone = document.cloneNode(true) as Document;
      const article = new Readability(docClone).parse();
      if (article?.textContent) {
        extractedText = article.textContent.substring(0, MAX_TEXT_BYTES);
      }
    }
  } catch {
    extractedText = null;
  }

  const message: PageVisitMessage = {
    type: "page_visit",
    url: location.href,
    title: document.title || "",
    domain: location.hostname,
    dwell_ms: Math.round(dwellMs),
    scroll_depth: parseFloat(maxScrollDepth.toFixed(3)),
    extracted_text: extractedText,
    referrer: document.referrer || null,
    timestamp: Date.now(),
  };

  browser.runtime.sendMessage(message).catch(() => {});
}
