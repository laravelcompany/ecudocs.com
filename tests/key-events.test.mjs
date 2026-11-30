import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const src = readFileSync("public/js/key-events.js", "utf8");

function run(links, path = "/deals") {
  let handler;
  const window = { dataLayer: [] };
  const ctx = {
    window,
    location: { pathname: path, href: `https://ecudocs.com${path}` },
    document: { addEventListener: (_t, f) => { handler = f; } },
    URL,
  };
  vm.runInNewContext(src, ctx);
  for (const [href, cls] of links) {
    const a = { getAttribute: () => href, href: new URL(href, ctx.location.href).href, classList: { contains: (c) => c === cls } };
    handler({ target: { closest: () => a } });
  }
  return window.dataLayer.map((x) => Array.from(x));
}

test("eBay affiliate link and deals button send ebay_outbound_click", () => {
  const out = run([["https://www.ebay.co.uk/itm/1?campid=x", ""], ["/somewhere", "deals-button"]]);
  assert.equal(out.length, 2);
  assert.equal(out[0][1], "ebay_outbound_click");
  assert.equal(out[0][2].link_domain, "www.ebay.co.uk");
  assert.equal(out[1][1], "ebay_outbound_click");
});

test("contact CTA sends cta_click with the service", () => {
  const out = run([["/contact?service=cloning", ""]], "/marketplace");
  assert.deepEqual(out[0].slice(0, 2), ["event", "cta_click"]);
  assert.equal(out[0][2].service, "cloning");
});

test("ordinary internal links send nothing", () => {
  assert.equal(run([["/ecu/abc", ""], ["/contactless", ""]]).length, 0);
});

test("BaseHead loads the script and the file is served from public/js", () => {
  const head = readFileSync("src/components/BaseHead.astro", "utf8");
  assert.ok(head.includes('src="/js/key-events.js"'));
});
