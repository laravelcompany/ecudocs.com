// Helpers for the how-to guides section. The forum export has UTF-8 text that
// was decoded as Latin-1 somewhere (e.g. "â\u0080\u0094" for an em dash). Repair
// those runs at build time; clean text is left untouched.
export function fixText(s = "") {
  return String(s).replace(/[\u00c2-\u00f4][\u0080-\u00bf]+/g, (run) => {
    const fixed = Buffer.from(run, "latin1").toString("utf8");
    return fixed.includes("\ufffd") ? run : fixed;
  });
}

// Titles carry the forum topic marker, e.g. "... [topic_id:6947]".
export function cleanTitle(t = "") {
  return fixText(t).replace(/\s*\[topic_id:\d+\]\s*$/i, "").trim();
}
