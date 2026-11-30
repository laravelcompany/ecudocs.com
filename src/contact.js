// POST /api/contact handler for ecudocs.com (runs in the front-door Worker).
// Delivery: Cloudflare Email Routing `send_email` binding (CONTACT_EMAIL) to the
// verified destination in wrangler.worker.jsonc. Every accepted submission is also
// stored in KV for 90 days as a backup. No third-party service, no secret.
// Spam protection: honeypot field, minimum fill time, per-IP rate limit, strict
// validation and length caps, same-origin check, header-injection stripping.

export const LIMITS = { name: 100, email: 200, service: 40, message: 5000 };
export const MIN_FILL_MS = 3000;
export const MAX_AGE_MS = 24 * 3600 * 1000;
export const RATE_LIMIT = { max: 5, windowSeconds: 3600 };
export const FROM_ADDRESS = "contact@ecudocs.com";
export const TO_ADDRESS = "stefan@izdrail.com";
const SERVICES = new Set(["", "cloning", "mapping", "immo", "other"]);
const EMAIL_RE = /^[^\s@<>()\[\],;:"]+@[^\s@<>()\[\],;:"]+\.[^\s@<>()\[\],;:"]{2,}$/;

const json = (status, body) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", "cache-control": "no-store" } });

const oneLine = (s) => String(s ?? "").replace(/[\r\n\t]+/g, " ").trim();

export function validate(input, now = Date.now()) {
  const name = oneLine(input.name);
  const email = oneLine(input.email);
  const service = oneLine(input.service);
  const message = String(input.message ?? "").replace(/\r\n/g, "\n").trim();
  if (!name || name.length > LIMITS.name) return { error: "Please enter your name." };
  if (!EMAIL_RE.test(email) || email.length > LIMITS.email) return { error: "Please enter a valid email address." };
  if (!message || message.length > LIMITS.message) return { error: "Please enter a message (up to 5000 characters)." };
  if (!SERVICES.has(service)) return { error: "Unknown service." };
  return { value: { name, email, service, message } };
}

// Returns true when the submission looks automated. The response to bots is
// still a quiet success so they get no signal.
export function looksLikeBot(input, now = Date.now()) {
  if (String(input.website ?? "").trim() !== "") return true; // honeypot
  const started = Number(input.started);
  if (!Number.isFinite(started)) return true;
  const age = now - started;
  return age < MIN_FILL_MS || age > MAX_AGE_MS;
}

export function buildRawEmail({ name, email, service, message }, { id, date }) {
  const subjectName = oneLine(name).replace(/[^\x20-\x7E]/g, "?").slice(0, 60);
  const lines = [
    `From: EcuDocs contact form <${FROM_ADDRESS}>`,
    `To: ${TO_ADDRESS}`,
    `Reply-To: ${email}`,
    `Subject: EcuDocs contact: ${subjectName}${service ? ` (${service})` : ""}`,
    `Date: ${date.toUTCString()}`,
    `Message-ID: <${id}@ecudocs.com>`,
    "MIME-Version: 1.0",
    "Content-Type: text/plain; charset=UTF-8",
    "Content-Transfer-Encoding: 8bit",
    "",
    `Name: ${name}`,
    `Email: ${email}`,
    `Service: ${service || "(none)"}`,
    "",
    message,
    "",
    "-- Sent from the ecudocs.com contact form",
  ];
  return lines.join("\r\n");
}

async function readInput(request) {
  const type = request.headers.get("content-type") || "";
  if (type.includes("application/json")) return await request.json();
  const form = await request.formData();
  return Object.fromEntries(form.entries());
}

// deps: { env: {CONTACT_EMAIL, BLOG_KV}, makeMessage(from, to, raw) }
export async function handleContact(request, deps, now = Date.now()) {
  const { env, makeMessage } = deps;
  if (request.method !== "POST") return json(405, { ok: false, error: "Method not allowed." });
  const origin = request.headers.get("origin");
  const host = new URL(request.url).host;
  if (origin && new URL(origin).host !== host) return json(403, { ok: false, error: "Forbidden." });

  let input;
  try { input = await readInput(request); } catch { return json(400, { ok: false, error: "Invalid request." }); }
  if (looksLikeBot(input, now)) return json(200, { ok: true });

  const checked = validate(input, now);
  if (checked.error) return json(400, { ok: false, error: checked.error });

  const ip = request.headers.get("cf-connecting-ip") || "unknown";
  const rateKey = `contact-rate:${ip}`;
  if (env.BLOG_KV) {
    const used = Number(await env.BLOG_KV.get(rateKey)) || 0;
    if (used >= RATE_LIMIT.max) return json(429, { ok: false, error: "Too many messages from this connection. Please try again later." });
    await env.BLOG_KV.put(rateKey, String(used + 1), { expirationTtl: RATE_LIMIT.windowSeconds });
  }

  const id = `${now.toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
  const record = { id, at: new Date(now).toISOString(), ...checked.value };
  if (env.BLOG_KV) await env.BLOG_KV.put(`contact:${id}`, JSON.stringify(record), { expirationTtl: 90 * 24 * 3600 });

  try {
    const raw = buildRawEmail(checked.value, { id, date: new Date(now) });
    await env.CONTACT_EMAIL.send(makeMessage(FROM_ADDRESS, TO_ADDRESS, raw));
  } catch (err) {
    return json(502, { ok: false, error: "We could not send your message right now. Please email info@ecudocs.com." });
  }
  return json(200, { ok: true });
}
