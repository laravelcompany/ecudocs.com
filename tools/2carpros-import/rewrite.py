#!/usr/bin/env python3
"""Rewrite extracted 2CarPros articles as original EcuDocs guides for
non-technical readers, via the llm.izdrail.com gateway (OpenAI-compatible).

Originality posture: the model is instructed to write from the facts in its own
structure and words, never reusing sentences, and a difflib similarity guard
rejects outputs too close to the source text. No images are imported. Every
output carries a plain-text "Source: 2CarPros" credit in frontmatter (no link).

Resumable: existing src/content/articles/<slug>.md files are skipped.
Stdlib only.

Usage:
  LLM_IZDRAIL_KEY=... python3 rewrite.py [--limit N] [--only slug,slug] \
      [--model glm-5.3-flash] [--key-file PATH]
"""
import argparse, difflib, json, os, re, sys, time, urllib.request, urllib.error
from pathlib import Path
from common import load_json, save_json, DATA, REPO

API = "https://llm.izdrail.com/v1/chat/completions"
OUT_DIR = REPO / "src/content/articles"
SIMILARITY_LIMIT = 0.45  # whole-text ratio vs source; above this we retry once, then skip

PROMPT = """You are writing for EcuDocs, an automotive documentation site. Rewrite the repair information below as an ORIGINAL guide for non-technical readers (people with no mechanical training).

Hard rules:
- Use your own structure and your own sentences throughout. Do not reuse, lightly edit, or closely paraphrase any sentence from the source. Shared technical terms are fine; shared phrasing is not.
- Keep every safety warning from the source, rephrased, and never invent new procedures, torque values, or specifications.
- Plain English: explain any jargon the first time it appears (for example, say "the engine's computer (ECU)").
- 300-450 words of body, markdown, with two to four "##" section headings. No images, no links, no "Source:" line in the body.
- No prices or cost figures anywhere: strip every dollar amount, price range, and repair-cost estimate. If cost matters, describe it in words ("cheap", "one of the more expensive repairs") without numbers.
- The title must name the actual system or part the guide covers. Ambiguous titles like "Your Car's Air Filter" are wrong when the guide is about the cabin filter; say "Cabin Air Filter".
- Also produce a clear plain-English title (not copied from the source title) and a one-sentence description (max 160 characters).

Return your answer in exactly this plain-text format (no JSON, no code fences):
TITLE: <plain-English title>
DESCRIPTION: <one sentence, max 160 characters>
BODY:
<the markdown guide>

SOURCE TITLE: @@TITLE@@

SOURCE TEXT:
@@BODY@@"""


def norm(text):
    return re.sub(r"\s+", " ", text.lower())


def similarity(a, b):
    return difflib.SequenceMatcher(None, norm(a), norm(b)).ratio()


PRICE_RE = re.compile(r"(\$\s?\d|USD|\b\d+\s?(dollars|bucks)\b)", re.I)


def strip_price_sentences(body):
    """Drop any sentence containing a price figure; flag what was removed."""
    removed = []
    out = []
    for para in body.split("\n"):
        kept = []
        for sent in re.split(r"(?<=[.!?])\s+", para):
            if PRICE_RE.search(sent):
                removed.append(sent.strip())
            else:
                kept.append(sent)
        if kept:
            out.append(" ".join(kept))
    return "\n".join(out), removed


STOP = {"how", "to", "a", "an", "the", "and", "or", "of", "in", "on", "your",
        "guide", "fix", "fixing", "repair", "replace", "replacing", "check",
        "checking", "symptoms", "signs", "bad", "top", "common", "what", "why",
        "car", "automotive", "engine", "service", "problem", "problems"}


def stem(w):
    for suf in ("ing", "ed", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[: -len(suf)]
    return w


def title_topic_ok(slug, title):
    """Two tiers. Hard fail: the title shares no content word with the
    slug (fully off topic). Warn: some slug words are unrepresented
    (synonyms, possessives, dropped disambiguators) - logged for the
    mandatory human title review instead of silently accepted."""
    words = [w for w in re.split(r"[-\s]+", slug.lower()) if w not in STOP and len(w) > 2]
    t = " " + re.sub(r"[^a-z0-9 ]", " ", title.lower().replace("'s", "")) + " "
    stems = {stem(w) for w in t.split()}
    missing = [w for w in words if stem(w) not in stems]
    hard_fail = bool(words) and len(missing) == len(words)
    return hard_fail, missing


def call_llm(key, model, prompt, retries=3):
    payload = json.dumps({
        "model": model, "temperature": 0.7, "max_tokens": 1400,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(API, data=payload, headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                data = json.load(r)
            return data["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(2 ** attempt * 5)
                continue
            raise RuntimeError(f"LLM HTTP {e.code}: {e.read()[:300]!r}")
        except urllib.error.URLError:
            if attempt < retries - 1:
                time.sleep(2 ** attempt * 5)
                continue
            raise


def parse_answer(text):
    """Parse the TITLE/DESCRIPTION/BODY contract. Robust to markdown fences."""
    t = re.sub(r"^```[a-z]*\s*|\s*```$", "", text.strip(), flags=re.M)
    m = re.match(r"(?is)\s*TITLE:\s*(.+?)\s*DESCRIPTION:\s*(.+?)\s*BODY:\s*(.+)$", t)
    if not m:
        raise ValueError("answer does not match TITLE/DESCRIPTION/BODY contract")
    title, description, body = (m.group(i).strip() for i in (1, 2, 3))
    if not title or not description or not body:
        raise ValueError("empty field in answer")
    if len(body.split()) < 120:
        raise ValueError("body too short")
    return {"title": title.strip('"'), "description": description.strip('"'), "body": body}


def frontmatter(rec):
    def esc(s):
        return s.replace('"', "'")
    return "\n".join([
        "---",
        f'title: "{esc(rec["title"])}"',
        f'description: "{esc(rec["description"])}"',
        f'pubDate: {rec["pubDate"]}',
        f'source: "{rec["source"]}"',
        f'sourceTopic: "{esc(rec["sourceTopic"])}"',
        "---", ""])


def existing_titles():
    titles = {}
    manuals = REPO / "src/content/manuals"
    if manuals.exists():
        for f in manuals.glob("*.md*"):
            m = re.search(r'title:\s*"(.+?)"', f.read_text(errors="ignore"))
            if m:
                titles[f.stem] = m.group(1)
    return titles


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", default="")
    ap.add_argument("--model", default="deepseek-v4-flash")
    ap.add_argument("--key-file", default="")
    a = ap.parse_args(argv)

    key = os.environ.get("LLM_IZDRAIL_KEY") or (Path(a.key_file).read_text().strip() if a.key_file else "")
    if not key:
        print("ERROR: set LLM_IZDRAIL_KEY or --key-file", file=sys.stderr)
        return 2

    raws = sorted((DATA / "raw").glob("*.json"))
    if a.only:
        wanted = set(a.only.split(","))
        raws = [p for p in raws if p.stem in wanted]
    raws = [p for p in raws if not (OUT_DIR / f"{p.stem}.md").exists()]
    if a.limit:
        raws = raws[: a.limit]
    print(f"{len(raws)} articles to rewrite with {a.model}")

    titles = existing_titles()
    log = load_json(DATA / "rewrite-log.json", {"entries": []})
    done = skipped = 0
    for i, path in enumerate(raws):
        raw = json.loads(path.read_text())
        slug = raw["slug"]
        near = [t for t in titles.values() if similarity(t, raw["title"]) > 0.8]
        if near:
            print(f"[{i+1}/{len(raws)}] {slug}: SKIP - near-duplicate of existing manual {near[0]!r}")
            log["entries"].append({"slug": slug, "status": "skipped_duplicate", "near": near[0]})
            skipped += 1
            continue
        prompt = PROMPT.replace("@@TITLE@@", raw["title"]).replace("@@BODY@@", raw["body"])
        try:
            answer = None
            for attempt in range(2):
                answer = parse_answer(call_llm(key, a.model, prompt))
                sim = similarity(raw["body"], answer["body"])
                if sim <= SIMILARITY_LIMIT:
                    break
                print(f"  {slug}: similarity {sim:.2f} too high, retrying")
            if sim > SIMILARITY_LIMIT:
                log["entries"].append({"slug": slug, "status": "skipped_similarity", "similarity": round(sim, 3)})
                print(f"[{i+1}/{len(raws)}] {slug}: SKIP - rewrite stayed too close ({sim:.2f})")
                skipped += 1
                continue
        except Exception as e:
            log["entries"].append({"slug": slug, "status": "error", "error": str(e)[:200]})
            print(f"[{i+1}/{len(raws)}] {slug}: ERROR {str(e)[:120]}", file=sys.stderr)
            continue

        body, removed_prices = strip_price_sentences(answer["body"])
        if removed_prices:
            print(f"  {slug}: stripped {len(removed_prices)} price sentence(s)")
        hard_fail, missing_words = title_topic_ok(slug, answer["title"])
        if hard_fail:
            log["entries"].append({"slug": slug, "status": "skipped_title_off_topic",
                                   "title": answer["title"], "missing": missing_words})
            print(f"[{i+1}/{len(raws)}] {slug}: SKIP - title {answer['title']!r} off topic; needs human review")
            skipped += 1
            continue
        if missing_words:
            print(f"  {slug}: title review note - drops {missing_words}")
        if len(body.split()) < 120:
            log["entries"].append({"slug": slug, "status": "skipped_too_short_after_price_strip"})
            print(f"[{i+1}/{len(raws)}] {slug}: SKIP - body too short after price strip")
            skipped += 1
            continue

        rec = {"title": answer["title"], "description": answer["description"],
               "pubDate": raw["fetched_at"][:10], "source": "2CarPros", "sourceTopic": raw["title"]}
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        (OUT_DIR / f"{slug}.md").write_text(frontmatter(rec) + body + "\n")
        log["entries"].append({"slug": slug, "status": "written", "model": a.model,
                               "similarity": round(sim, 3), "source_url": raw["url"],
                               "title": answer["title"],
                               "prices_stripped": len(removed_prices), "title_missing": missing_words})
        done += 1
        print(f"[{i+1}/{len(raws)}] {slug}: written ({len(answer['body'].split())} words, sim {sim:.2f})")
        time.sleep(1)

    save_json(DATA / "rewrite-log.json", log)
    print(f"done: {done} written, {skipped} skipped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
