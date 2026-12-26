"""Editorial matching rules, not marketplace claims.

Separate article cues from listing requirements: an exact topic hint cannot make
an unrelated marketplace listing eligible. All queries are fixed editorial text.
"""
import re
import unicodedata
from dataclasses import dataclass


def normalize(value):
    value = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(re.findall(r"[a-z0-9]+", value))


def matches(pattern, text):
    return bool(re.search(r"\b(?:" + pattern + r")\b", text))


@dataclass(frozen=True)
class Slot:
    key: str
    query: str
    required: str
    reason: str
    benefit: str
    exclude: str = ""
    article_cue: str = ""
    new_only: bool = False


@dataclass(frozen=True)
class Topic:
    primary: str
    support: str
    slots: tuple
    exclude_title: str = ""
    exclude_primary_heading: str = ""
    primary_heading_only: bool = False


TOPICS = (
    Topic(r"(?:car |lead acid |flooded )?batter(?:y|ies).{0,36}(?:gas(?:es|sing)?|ventilation|overcharg\w*)|(?:hydrogen|gas(?:es|sing)?|overcharg\w*).{0,36}(?:car |lead acid |flooded )?batter(?:y|ies)",
          r"lead acid|electrolyte|hydrogen|sulf(?:ur|ide|ation)|ventilation", (
        Slot("hydrogen-detector", "hydrogen H2 gas leak detector", r"(?:hydrogen|h2) (?:gas )?(?:leak )?(?:gas )?(?:detector|monitor|alarm)|(?:detector|monitor) (?:for )?(?:hydrogen|h2)(?: gas)?", "A detector explicitly listed for hydrogen (H2) is relevant to the gas discussed in the article.", "Check the manufacturer's gas, range and installation rating. A detector is not a substitute for ventilation.", r"hydrogen sulfide|hydrogen sulphide|h2s|generator|module|sensor board|replacement|medical|water|forming gas|tracer|mixture", new_only=True),
        Slot("splash-goggles", "chemical splash goggles indirect vent", r"(?:chemical|liquid) splash.{0,25}(?:goggles|goggle)|(?:goggles|goggle).{0,30}(?:chemical|liquid) splash", "Chemical-splash goggles are relevant when inspecting flooded batteries and handling electrolyte.", "Look for manufacturer-confirmed splash protection and fit; goggles do not protect against gas.", new_only=True),
        Slot("battery-hydrometer", "lead acid battery electrolyte hydrometer", r"batter(?:y|ies).{0,28}hydrometer|hydrometer.{0,28}(?:batter(?:y|ies)|electrolyte|lead acid)", "A battery hydrometer is used to compare electrolyte specific gravity between accessible flooded cells.", "May help identify an outlying cell. Do not open sealed batteries.", r"antifreeze|brewing|wine|beer|aquarium|refractometer"),
        Slot("terminal-brush", "car battery terminal post cleaning brush", r"(?:battery )?terminals?.{0,24}(?:clean(?:ing|er)? )?brush|brush.{0,24}(?:battery )?terminals?", "A terminal cleaning brush is relevant to the corrosion and residue discussed in the article.", "Helps clean disconnected terminals during maintenance. It does not address gassing.", article_cue=r"corro(?:sion|ded)|residues?|terminals?"),
        Slot("battery-vent", "car battery vent hose tube lead acid", r"battery.{0,18}vent(?:ilation)? (?:hose|tube)|vent(?:ilation)? (?:hose|tube).{0,22}battery", "A vehicle-specific battery vent tube is relevant when replacing missing or damaged original vent hardware.", "Confirm the battery and vehicle fit before buying. It does not replace ventilation of a charging area.", r"fuel|breather valve|universal kit|cable|hose clip|used", article_cue=r"vents?|ventilation|ventilated"),
    )),
    Topic(r"(?:tires?|tyres?) pressure|underinflat\w*|overinflat\w*|tpms", r"psi|inflation|gauge|tires?|tyres?", (
        Slot("tyre-gauge", "car tyre pressure gauge", r"(?:tyre|tire)(?:s)? pressure (?:tester|gauge)|pressure (?:tester|gauge).{0,16}(?:tyre|tire)", "A tyre pressure gauge is useful for checking cold inflation against the vehicle's specification.", "Provides a separate pressure reading.", r"tpms|sensor|sticker|bicycle|motorcycle only|valve cap"),
        Slot("tyre-inflator", "12v car tyre inflator compressor", r"(?:tyre|tire)(?:s)? inflator|(?:tyre|tire)(?:s)?.{0,18}compressor|compressor.{0,18}(?:tyre|tire)", "A car tyre inflator lets you adjust pressure when it is below the vehicle's recommended setting.", "Check power requirements and pressure range before buying.", r"hose only|repair kit only|nozzle|inflator adapter|bicycle only"),
        Slot("tyre-leak-fluid", "tyre puncture leak detector fluid spray", r"(?:tyre|tire).{0,30}leak (?:detector|detecting|detection).{0,16}(?:spray|fluid|solution)|leak (?:detector|detecting|detection).{0,22}(?:spray|fluid|solution).{0,30}(?:tyre|tire)", "A purpose-made tyre leak-check fluid can help locate some slow leaks around a tyre or valve.", "Use it according to the label; it does not repair a leak.", r"gas only|plumbing|sealant|repair plug", article_cue=r"leak\w*|punctur\w*|pressure loss"),
    )),
    Topic(r"brakes?.{0,18}bleed\w*|bleed\w*.{0,16}brakes?", r"bleed|fluid|caliper|air in|pedal", (
        Slot("bleeder-kit", "automotive brake bleeding hand vacuum kit", r"brake.{0,20}bleed\w*.{0,13}(?:kit|pump)|(?:kit|pump).{0,18}brake.{0,10}bleed\w*", "A brake bleeding kit is relevant to removing trapped air when the vehicle's procedure calls for it.", "Match the kit and method to the vehicle's service instructions.", r"bleed screw only|replacement cap|bleeding hose only|bike|bicycle|mineral oil"),
        Slot("flare-wrench", "metric brake line flare nut spanner set", r"flare nut.{0,16}(?:wrench|spanner)|(?:wrench|spanner).{0,16}flare nut", "A flare-nut spanner may help where the service procedure requires loosening a brake pipe fitting.", "Check the specific fitting size; it is not the tool for every bleed screw.", article_cue=r"brake (?:line|pipe) (?:fitting|nut)|flare nut"),
        Slot("bleed-bottle", "brake bleeding catch bottle hose", r"brake.{0,24}bleed\w*.{0,19}(?:catch )?bottle|bottle.{0,28}brake.{0,16}bleed\w*", "A dedicated catch bottle can collect old fluid during the vehicle's bleeding procedure.", "Helps contain discharged fluid for disposal.", r"bicycle|bike|reservoir cap"),
    )),
    Topic(r"obd(?: ii| 2|ii|2)?|diagnostic (?:trouble )?codes?|engine (?:fault )?code reader|(?:read\w*|retriev\w*|clear\w*|reset\w*|diagnos\w*) .{0,18}dtcs?|(?:read|reset|clear) dtcs?", r"scanner|diagnostic|trouble codes?|fault codes?|check engine|codes?|live data", (
        Slot("obd-reader", "standalone OBD2 EOBD code reader scanner", r"(?:obd ?(?:2|ii)|eobd).{0,25}(?:code reader|scanner)|(?:code reader|scanner).{0,25}(?:obd ?(?:2|ii)|eobd)", "A compatible code reader is relevant for retrieving the diagnostic codes discussed in the article.", "Check the car, model year and modules it supports. A code is not a diagnosis.", r"immobilis\w*|key programm\w*|ecu programm\w*|remap\w*|tuning|cable only|extension|adapter only|software only"),
    ), exclude_title=r"(?:can not|cannot|won t|will not|fails? to).{0,12}(?:detect|connect|reset|read)|not detect|no communication",
       exclude_primary_heading=r"deactivat\w*|disabl\w*|delet\w*|dtcs? off|suppress\w*|bypass\w*", primary_heading_only=True),
    Topic(r"(?:engine |motor )?oil chang\w*|chang\w*.{0,24}engine oil|drain.{0,14}engine oil", r"oil filter|drain plug|sump|oil pan|used oil", (
        Slot("oil-drain-pan", "car engine oil drain pan container", r"oil drain (?:pan|tray|container)|drain (?:pan|tray|container).{0,12}oil", "A drain pan is relevant for catching used oil during an oil change.", "Choose a capacity above the vehicle's oil fill volume.", r"sump plug|replacement plug|transmission pan|gasket"),
        Slot("oil-filter-wrench", "car oil filter wrench tool", r"oil filter.{0,16}(?:wrench|spanner|pliers)|(?:wrench|spanner|pliers).{0,16}oil filter", "A filter wrench can help remove a serviceable oil filter or housing.", "Check the filter diameter and design before buying.", r"filter only|drain plug"),
        Slot("oil-funnel", "engine oil filling funnel car", r"(?:engine oil|oil fill\w*).{0,14}funnel|funnel.{0,16}(?:engine oil|oil fill\w*)", "A filling funnel is useful when refilling through the oil filler opening.", "Helps limit spills; verify fit if the funnel threads into the filler.", r"transmission|fuel|brake fluid|coolant"),
    )),
)

SLOTS = {slot.key: slot for topic in TOPICS for slot in topic.slots}


def analyze(article):
    """Require primary title/heading evidence AND corroboration in the article body."""
    content = article.get("content") or ""
    title = normalize(article.get("title") or "")
    heading_pairs = re.findall(r"^[ \t]{0,3}#{1,6}[ \t]+(.+)$|<h[1-6][^>]*>(.*?)</h[1-6]>", content, re.M | re.I)
    headings = [normalize(markdown or html) for markdown, html in heading_pairs[:24]]
    primary_heading = headings[0] if headings else ""
    body = normalize(re.sub(r"<[^>]+>", " ", content))
    ranked = []
    for priority, topic in enumerate(TOPICS):
        title_hit = matches(topic.primary, title)
        # Later scan-tool references are often incidental to programming,
        # sourcing or authenticity. Require primary intent for OBD tools only.
        allowed_headings = headings[:1] if topic.primary_heading_only else headings
        score = 3 * title_hit + sum(matches(topic.primary, h) for h in allowed_headings)
        if not score or not matches(topic.support, body):
            continue
        if topic.exclude_title and matches(topic.exclude_title, title):
            continue
        if topic.exclude_primary_heading and (
            matches(topic.exclude_primary_heading, title) or matches(topic.exclude_primary_heading, primary_heading)
        ):
            continue
        ranked.append((-score, priority, topic))
    if not ranked:
        return ()
    # Do not dilute an article's primary task with incidental matches.
    topic = min(ranked)[2]
    return tuple(slot.key for slot in topic.slots if not slot.article_cue or matches(slot.article_cue, body))
