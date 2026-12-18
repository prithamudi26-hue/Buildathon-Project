"""services/clash.py - DETERMINISTIC medicine safety checks. No AI decides anything here.

check_medicines(new_meds, allergies, active_meds) -> list of warning dicts.
  new_meds    [{"id": "...", "name": "Amoxicillin 250mg"}]   medicines on the new prescription
  allergies   ["Penicillin", "Peanuts"]                      the patient's recorded allergy names
  active_meds [{"name": "Aspirin 75mg"}]                     medicines the patient is taking now

Every warning: id, type, severity ('high'|'medium'|'info'), severity_raw ('high'|'medium'|'low'),
medicineName, relatedTo, medicine_a, medicine_b_or_allergy, message_en, message_hi, message_bn.
Wording rule: warnings say "may clash" and end with "please consult your doctor". Never "safe",
never "do not take". An unknown medicine is reported as "could not check", never as "no clash".
"""
import json
import re
from pathlib import Path

_DATA = json.loads((Path(__file__).parent.parent / "data" / "clash_data.json").read_text(encoding="utf-8"))
GENERICS, BRANDS = _DATA["generics"], _DATA["brands"]
CRITICAL_GENERICS = set(_DATA["critical_generics"])
_UI_SEVERITY = {"high": "high", "medium": "medium", "low": "info"}

UNKNOWN_MSG = {
    "en": "We could not check this medicine. Please ask your doctor or pharmacist.",
    "hi": "हम इस दवा की जाँच नहीं कर सके। कृपया अपने डॉक्टर या फार्मासिस्ट से पूछें।",
    "bn": "আমরা এই ওষুধটি যাচাই করতে পারিনি। অনুগ্রহ করে আপনার ডাক্তার বা ফার্মাসিস্টকে জিজ্ঞাসা করুন।",
}


def resolve(name: str) -> list[str]:
    """Medicine name -> list of generic names we know (empty list = unknown medicine)."""
    low = (name or "").lower()
    tokens = re.findall(r"[a-z][a-z\-]*", low)
    found: list[str] = []
    for t in tokens:
        for g in BRANDS.get(t, [t] if t in GENERICS else []):
            if g not in found:
                found.append(g)
    if "alcohol" in tokens and "alcohol-syrup" not in found:
        found.append("alcohol-syrup")
    return found


def _tags(generics):
    return set(generics) | {"class:" + GENERICS[g] for g in generics if g in GENERICS}


def _pretty(g):
    return "alcohol-containing syrup" if g == "alcohol-syrup" else g


def _w(wid, typ, sev_raw, a, b, en, hi, bn):
    return {"id": wid, "type": typ, "severity": _UI_SEVERITY[sev_raw], "severity_raw": sev_raw,
            "medicineName": a, "relatedTo": b, "medicine_a": a, "medicine_b_or_allergy": b,
            "message_en": en, "message_hi": hi, "message_bn": bn}


def _allergy_hits(generics, allergy_name):
    """Return the strongest severity if this allergy may clash with any of these generics, else None."""
    a = (allergy_name or "").lower()
    classes = {GENERICS[g] for g in generics if g in GENERICS}
    rank = {"high": 2, "medium": 1}
    best = None

    def bump(sev):
        nonlocal best
        if best is None or rank[sev] > rank[best]:
            best = sev

    for g in generics:                                    # allergy is named after the drug itself
        if g in a:
            bump("high")
    for brand, gens in BRANDS.items():                    # ...or after a brand
        if re.search(rf"\b{re.escape(brand)}\b", a) and set(gens) & set(generics):
            bump("high")
    for c in classes:                                     # ...or after its class ("macrolide")
        if c.replace("_", " ") in a:
            bump("high")
    for link in _DATA["allergy_links"]:                   # known cross-reactions from the table
        if any(k in a for k in link["keywords"]) and classes & set(link["classes"]):
            bump(link["severity"])
    return best


def check_medicines(new_meds, allergies, active_meds):
    out, seen = [], set()
    new = [{"id": m.get("id") or f"m{i}", "name": m["name"], "g": resolve(m["name"])}
           for i, m in enumerate(new_meds) if (m.get("name") or "").strip()]
    old = [{"name": m["name"], "g": resolve(m["name"])} for m in active_meds]

    for ni, n in enumerate(new):
        if not n["g"]:
            out.append(_w(f"warn-unk-{n['id']}", "unknown_medicine", "low", n["name"], "",
                          UNKNOWN_MSG["en"], UNKNOWN_MSG["hi"], UNKNOWN_MSG["bn"]))
            continue
        # 1) allergies
        for i, al in enumerate(allergies):
            sev = _allergy_hits(n["g"], al)
            if sev:
                out.append(_w(f"warn-alg-{n['id']}-{i}", "allergy_clash", sev, n["name"], al,
                              f"{n['name']} belongs to a group of medicines that may clash with your {al} allergy, please consult your doctor.",
                              f"{n['name']} ऐसी दवाओं के समूह की है जो आपकी {al} एलर्जी से टकरा सकती है, कृपया अपने डॉक्टर से सलाह लें।",
                              f"{n['name']} এমন ওষুধের দলের, যা আপনার {al} অ্যালার্জির সাথে সমস্যা করতে পারে, অনুগ্রহ করে আপনার ডাক্তারের পরামর্শ নিন।"))
        # 2) against medicines already being taken, and against the other new medicines
        others = [(o["name"], o["g"], f"old{j}") for j, o in enumerate(old)]
        others += [(o["name"], o["g"], f"new{o['id']}") for o in new[ni + 1:] if o["g"]]  # each pair only once
        for oname, og, okey in others:
            for rule in _DATA["interactions"]:
                ta, tb = _tags(n["g"]), _tags(og)
                if (rule["a"] in ta and rule["b"] in tb) or (rule["b"] in ta and rule["a"] in tb):
                    key = ("med", n["id"], okey, rule["a"], rule["b"])
                    if key in seen:
                        continue
                    seen.add(key)
                    r = rule["reason"]
                    out.append(_w(f"warn-med-{n['id']}-{okey}", "medicine_clash", rule["severity"], n["name"], oname,
                                  f"{n['name']} may clash with {oname}: {r['en']}, please consult your doctor.",
                                  f"{n['name']} और {oname} आपस में टकरा सकती हैं: {r['hi']}, कृपया अपने डॉक्टर से सलाह लें।",
                                  f"{n['name']} এবং {oname} একসাথে সমস্যা করতে পারে: {r['bn']}, অনুগ্রহ করে আপনার ডাক্তারের পরামর্শ নিন।"))
            shared = [g for g in n["g"] if g in og and g in GENERICS]
            if shared:
                g = _pretty(shared[0])
                out.append(_w(f"warn-dup-{n['id']}-{okey}", "duplicate_therapy", "medium", n["name"], oname,
                              f"{n['name']} may clash with {oname}: both contain {g}, so taking both may double the same medicine, please consult your doctor.",
                              f"{n['name']} और {oname} आपस में टकरा सकती हैं: दोनों में {g} है, इसलिए दोनों लेने पर एक ही दवा दोगुनी हो सकती है, कृपया अपने डॉक्टर से सलाह लें।",
                              f"{n['name']} এবং {oname} একসাথে সমস্যা করতে পারে: দুটিতেই {g} আছে, তাই দুটো নিলে একই ওষুধ দ্বিগুণ হতে পারে, অনুগ্রহ করে আপনার ডাক্তারের পরামর্শ নিন।"))
    return out
