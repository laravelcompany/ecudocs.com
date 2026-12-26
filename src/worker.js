import { staleOfferResponse } from './deals-freshness.js';
import { legacyRedirectResponse } from './legacy-redirects.js';
import { blogBatchKey } from "./blog-kv-hash.js";
import { EmailMessage } from "cloudflare:email";
import { handleContact } from "./contact.js";
import { filterExpiredRecommendations } from "./lib/article-affiliate.js";

// ecudocs.com front door.
// - /blog/<id>-<slug> post pages are served from KV (batched, written at
//   deploy time by scripts/extract-blog-posts.mjs) because the ~10k post
//   files exceed the Pages per-deploy file limit.
// - Everything else (including /blog and numbered pagination) falls through
//   to the static assets binding (the Astro build output).
export default {
  async fetch(request, env) {
    const stale = staleOfferResponse(request); if (stale) return stale;
    const legacy = legacyRedirectResponse(request); if (legacy) return legacy;
    const url = new URL(request.url);
    if (url.pathname === "/api/contact") {
      return handleContact(request, { env, makeMessage: (from, to, raw) => new EmailMessage(from, to, raw) });
    }
    const m = url.pathname.match(/^\/blog\/([^\/.]+)\/?(?:index\.html)?$/);
    if (m && !/^\d+$/.test(m[1])) {
      const slug = m[1];
      try {
        const batch = await env.BLOG_KV.get(blogBatchKey(slug), "json");
        const html = batch && batch[slug];
        if (html) {
          return filterExpiredRecommendations(new Response(html, {
            status: 200,
            headers: {
              "content-type": "text/html; charset=utf-8",
              "cache-control": "public, max-age=3600",
            },
          }));
        }
        return new Response("Not found", { status: 404 });
      } catch (err) {
        return new Response("Blog temporarily unavailable", { status: 502 });
      }
    }
    const response = await env.STATIC.fetch(request);
    const guide = url.pathname.match(/^\/how-to\/([^/.]+)\/?(?:index\.html)?$/);
    if (guide && !/^\d+$/.test(guide[1])) {
      return filterExpiredRecommendations(response);
    }
    return response;
  },
};
