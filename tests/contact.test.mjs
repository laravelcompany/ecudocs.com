import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { handleContact, validate, looksLikeBot, buildRawEmail, MIN_FILL_MS, RATE_LIMIT } from "../src/contact.js";

const NOW = Date.UTC(2026, 10, 30, 12, 0, 0);
const good = { name: "Sam", email: "sam@example.com", message: "Need a pinout for EDC17", service: "mapping", website: "", started: String(NOW - 10_000) };

function kv() {
  const m = new Map();
  return { m, get: async (k) => m.get(k) ?? null, put: async (k, v) => { m.set(k, v); } };
}
function deps(over = {}) {
  const sent = [];
  const env = { BLOG_KV: kv(), CONTACT_EMAIL: { send: async (msg) => { sent.push(msg); } }, ...over };
  return { sent, env, makeMessage: (from, to, raw) => ({ from, to, raw }) };
}
const req = (body, headers = {}) => new Request("https://ecudocs.com/api/contact", {
  method: "POST",
  headers: { "content-type": "application/json", origin: "https://ecudocs.com", "cf-connecting-ip": "1.2.3.4", ...headers },
  body: JSON.stringify(body),
});

test("valid submission is emailed to Stefan with reply-to and stored", async () => {
  const d = deps();
  const res = await handleContact(req(good), d, NOW);
  assert.equal(res.status, 200);
  assert.deepEqual(await res.json(), { ok: true });
  assert.equal(d.sent.length, 1);
  assert.equal(d.sent[0].to, "stefan@izdrail.com");
  assert.equal(d.sent[0].from, "contact@ecudocs.com");
  assert.match(d.sent[0].raw, /Reply-To: sam@example\.com/);
  assert.match(d.sent[0].raw, /Need a pinout for EDC17/);
  assert.ok([...d.env.BLOG_KV.m.keys()].some((k) => k.startsWith("contact:")));
});

test("honeypot, too-fast and missing-timestamp submissions get a quiet success and send nothing", async () => {
  for (const bad of [{ ...good, website: "http://spam" }, { ...good, started: String(NOW - (MIN_FILL_MS - 1)) }, { ...good, started: undefined }]) {
    const d = deps();
    const res = await handleContact(req(bad), d, NOW);
    assert.equal(res.status, 200);
    assert.equal(d.sent.length, 0);
  }
});

test("invalid fields are rejected", async () => {
  for (const bad of [{ ...good, name: "" }, { ...good, email: "nope" }, { ...good, message: "" }, { ...good, message: "x".repeat(5001) }, { ...good, service: "weird" }]) {
    const d = deps();
    const res = await handleContact(req(bad), d, NOW);
    assert.equal(res.status, 400);
    assert.equal(d.sent.length, 0);
  }
});

test("cross-origin posts and non-POST methods are refused", async () => {
  const d = deps();
  assert.equal((await handleContact(req(good, { origin: "https://evil.test" }), d, NOW)).status, 403);
  const get = new Request("https://ecudocs.com/api/contact", { method: "GET" });
  assert.equal((await handleContact(get, d, NOW)).status, 405);
  assert.equal(d.sent.length, 0);
});

test("per-IP rate limit stops the sixth message in the window", async () => {
  const d = deps();
  for (let i = 0; i < RATE_LIMIT.max; i++) assert.equal((await handleContact(req(good), d, NOW)).status, 200);
  assert.equal((await handleContact(req(good), d, NOW)).status, 429);
  assert.equal(d.sent.length, RATE_LIMIT.max);
});

test("a send failure returns 502, not a fake success", async () => {
  const d = deps({ CONTACT_EMAIL: { send: async () => { throw new Error("boom"); } } });
  assert.equal((await handleContact(req(good), d, NOW)).status, 502);
});

test("header injection in name or email cannot add headers", () => {
  const v = validate({ ...good, name: "Sam\r\nBcc: x@y.z", email: "sam@example.com" }, NOW).value;
  const raw = buildRawEmail(v, { id: "t", date: new Date(NOW) });
  assert.ok(!/^Bcc:/mi.test(raw.split("\r\n\r\n")[0]));
  assert.equal(validate({ ...good, email: "a@b.co\r\nBcc: x@y.z" }, NOW).error ? true : false, true);
});

test("form posts to /api/contact and the worker routes it", () => {
  const page = readFileSync("src/pages/contact.astro", "utf8");
  assert.ok(page.includes('action="/api/contact"') && page.includes('name="website"') && page.includes('name="started"'));
  assert.ok(readFileSync("src/worker.js", "utf8").includes('"/api/contact"'));
  assert.ok(readFileSync("wrangler.worker.jsonc", "utf8").includes('"CONTACT_EMAIL"'));
});
