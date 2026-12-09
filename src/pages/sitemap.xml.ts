// Convenience alias: validators and tools commonly probe /sitemap.xml.
// The real sitemap lives at /sitemap-index.xml (@astrojs/sitemap output).
export const prerender = true;

export function GET() {
  return new Response(null, {
    status: 301,
    headers: { Location: "https://ecudocs.com/sitemap-index.xml" },
  });
}
