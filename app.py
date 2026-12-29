"""clinic-face-ai — FastAPI backend for face diagnosis (step 1).

Serves the dark studio UI from static/ and exposes the analysis API.
POST /api/analyze calls the vision model through the gateway when it is
configured, else it returns DEMO data. POST /api/simulate builds the real
after-photo with the image model — enabled since the face-preservation
test passed 3/3 (2 on Gisoo, 1 on Hormouz, 2026-11-26).

Gateway: Hormouz (primary, 2026-11-26) — Iranian gateway, rial payment,
OpenAI-compatible chat API at https://api.hormouz.net/v1. Both the vision
model and the image model run through /chat/completions there: the edited
image comes back as a data URI on choices[0].message.images[0].image_url.url.
The /v1/predictions route does NOT accept a data-URL input image, so it is
not used for edits. Gisoo still works for /api/analyze (same chat API) but
its image models need /images/generations, which this code does not call.

Red line: the API returns visual intensity only (mild / moderate /
noticeable). It never returns a dosage in units or a medical diagnosis.
The doctor sets the exact amount.
"""

import asyncio
import base64
import hmac
import json
import os
import time
from collections import defaultdict, deque

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

app = FastAPI(title="clinic-face-ai")

# Paths are absolute from this file, not from the working directory: the app
# used to crash at import (StaticFiles "directory 'static' does not exist")
# whenever uvicorn was started from anywhere but the project folder.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")


def _clean_env(name: str, default: str = "") -> str:
    """Read an env var, stripping the junk Windows .env loaders leave behind.

    run.bat's `for /f` loader keeps surrounding quotes and spaces, so a key
    pasted as "hsurr:..." (with quotes) would reach the gateway with the
    quotes still on and fail with 401. A real key/URL never starts or ends
    with a quote or a space, so stripping both is safe.
    """
    return os.environ.get(name, default).strip().strip('"').strip("'").strip()

# Real gateway config — all from environment, never hard-code a key here.
# Hormouz (primary): AI_GATEWAY_BASE_URL=https://api.hormouz.net/v1
#   AI_VISION_MODEL=google/gemini-3.1-flash-lite  (vision, $0.25 in / $1.50 out per 1M)
#   AI_IMAGE_MODEL=google/gemini-3-pro-image  (Nano Banana Pro, ~$0.13-0.25/image)
# One analysis on Hormouz costs ~$0.0028 (two runs averaged, see _merge_analyses);
# one after-photo ~$0.13-0.25 (Pro). Pro replaced Lite as default 2026-11-28:
# one Pro test (photo1, 6 treatments محسوس) showed clearly visible changes
# (lips clearly fuller) with no color drift, where Lite did almost nothing.
# Gisoo (backup for analysis only): AI_GATEWAY_BASE_URL=https://ir.gisoo.pro/api/v1
#   with AI_VISION_MODEL=gemini-3.1-flash-lite (no google/ prefix there).
GATEWAY_BASE_URL = _clean_env("AI_GATEWAY_BASE_URL", "https://api.hormouz.net/v1")
GATEWAY_API_KEY = _clean_env("AI_GATEWAY_API_KEY")
VISION_MODEL = _clean_env("AI_VISION_MODEL", "google/gemini-3.1-flash-lite")
IMAGE_MODEL = _clean_env("AI_IMAGE_MODEL", "google/gemini-3-pro-image")

# What one real after-photo costs with the current image model — shown in
# the UI so the text never lies after a model switch (Pro $0.13-0.25, 2.1
# ~$0.05). Prices are list prices; the gateway dashboard is the truth.
IMAGE_COST_NOTES = {
    "google/gemini-3-pro-image": "هر عکس واقعی «بعد» با مدل پرو حدود ۰٫۱۳ تا ۰٫۲۵ دلار هزینه دارد.",
    "google/gemini-nano-banana-2.1": "هر عکس واقعی «بعد» با مدل نانو بنانا ۲٫۱ حدود ۰٫۰۵ دلار هزینه دارد.",
    "google/gemini-3.1-flash-lite-image": "هر عکس واقعی «بعد» با مدل لایت حدود ۰٫۰۳ دلار هزینه دارد.",
}
IMAGE_COST_NOTE = IMAGE_COST_NOTES.get(
    IMAGE_MODEL, "هزینه‌ی هر عکس واقعی «بعد» را در داشبورد درگاه ببینید."
)

# Access lock for the paid endpoints. The analyze/simulate calls spend
# real gateway credit, so a public URL without a lock lets anyone burn
# the balance. Set APP_ACCESS_TOKEN in .env and the frontend asks the
# doctor for it once (kept in the phone's localStorage, sent as the
# X-Access-Token header). Unset = open, for local/LAN use only.
APP_ACCESS_TOKEN = _clean_env("APP_ACCESS_TOKEN")


def _authorized(request: Request) -> bool:
    if not APP_ACCESS_TOKEN:
        return True
    given = request.headers.get("x-access-token", "")
    return hmac.compare_digest(given, APP_ACCESS_TOKEN)


UNAUTHORIZED = {
    "error": "unauthorized",
    "message": "برای استفاده از برنامه رمز دسترسی لازم است.",
}

# Per-IP hourly caps on the paid endpoints — a second line of defence
# behind the token, so a leaked link cannot drain the gateway in a
# loop. In-memory only: counts reset on restart, and behind a proxy
# every visitor shares the proxy's IP unless the proxy forwards the
# real one (uvicorn --proxy-headers).
RATE_LIMITS = {
    "analyze": int(_clean_env("RATE_LIMIT_ANALYZE_PER_HOUR", "60") or 60),
    "simulate": int(_clean_env("RATE_LIMIT_SIMULATE_PER_HOUR", "30") or 30),
}
_rate_hits = defaultdict(deque)


def _rate_limited(kind: str, request: Request) -> bool:
    limit = RATE_LIMITS.get(kind, 0)
    if limit <= 0:
        return False
    ip = request.client.host if request.client else "unknown"
    now = time.time()
    hits = _rate_hits[(kind, ip)]
    while hits and hits[0] <= now - 3600:
        hits.popleft()
    if len(hits) >= limit:
        return True
    hits.append(now)
    return False


RATE_LIMITED = {
    "error": "rate_limited",
    "message": "تعداد درخواست‌ها در این ساعت زیاد شده است — کمی بعد دوباره امتحان کنید.",
}

ANALYZE_SYSTEM_PROMPT = (
    "You are an experienced aesthetic dermatologist with 15 years of clinical "
    "practice in facial aesthetics. You are examining a patient's front-facing "
    "photo exactly as you would at the start of a consultation: first an overall "
    "clinical impression, then a systematic zone-by-zone examination of the WHOLE "
    "face, then a prioritized treatment plan. "
    "Examine every zone below. Do not skip any. For each zone report only what "
    "you can actually see on this photo: exact location, depth/severity (mild / "
    "moderate / severe), symmetry (symmetric, or which side is worse), and what "
    "it means for treatment. Be specific and clinical — never vague. If a zone "
    "shows no visible problem, say so plainly (score near 100) instead of "
    "inventing one. "
    "ZONES — always list all 10, in this order: "
    "1 forehead — horizontal lines; "
    "2 frown lines — vertical lines between the eyebrows; "
    "3 around eyes — crow's feet and fine lines at the outer corners; "
    "4 under eyes — darkness, puffiness, hollowing (tear trough); "
    "5 nasolabial folds — smile lines from the nose to the mouth corners; "
    "6 marionette lines — lines running down from the mouth corners; "
    "7 lips — volume, shape, symmetry, definition; "
    "8 cheeks — volume, lift, sagging; "
    "9 jawline — definition, jowls, contour; "
    "10 chin — shape, projection, dimpling. "
    "OVERALL — also assess: facial symmetry, skin texture, pigmentation and "
    "spots, pores, redness, and hydration (appearance estimate only — hydration "
    "cannot be measured from a photo). "
    "TREATMENT PLAN — prioritized, in the order a doctor would do them: what "
    "first (biggest visible improvement), what next, what can wait. For each "
    "treatment give: zone, treatment type (Botox / filler / skin treatment such "
    "as mesotherapy, microneedling or laser — the TYPE only), and visual "
    "intensity: mild / moderate / noticeable. Default intensity is noticeable "
    "(محسوس) — the patient must see a clear difference. Also list what NOT to "
    "touch: areas to leave alone to preserve natural symmetry and expression. "
    "RULES — Visual intensity only. NEVER give a dosage in units, a volume in "
    "cc or ml, or a medical diagnosis. The final amount and decision are always "
    "the treating doctor's. Score only what you can actually see; do not guess "
    "what the camera cannot show. Scales are anchored: 0 = problem severe and "
    "clearly visible, 50 = moderate and visible at normal distance, 100 = not "
    "visible at all. Use the exact Persian label 'آبرسانی (تخمین ظاهری)' for "
    "hydration. Give one short Persian evidence sentence per metric and per "
    "zone: what is visible, where, how severe, and which side if asymmetric. "
    "Return ONLY valid JSON with this exact shape: "
    '{"glow_score": 0-100, '
    '"overall_impression": "<one Persian sentence: overall clinical impression>", '
    '"metrics": [{"key": "hydration"|"wrinkles"|"spots"|"pores"|"redness"|"undereye"|"symmetry", '
    '"label": "<Persian label>", "value": 0-100, '
    '"evidence": "<one short Persian sentence>"}], '
    '"zones": [{"id": 1-10, "name": "<Persian zone>", "value": 0-100, '
    '"note": "<one short Persian sentence>"}], '
    '"treatments": [{"id": "forehead-botox"|"frown-botox"|"eyes-botox"|"undereye-filler"|'
    '"nasolabial-filler"|"marionette-filler"|"lip-filler"|"cheek-filler"|"jawline-filler"|'
    '"chin-filler"|"skin-treatment", "name": "<Persian name>", "zone": "<Persian zone>", '
    '"priority": 1-3, "intensity": "خفیف"|"ملایم"|"محسوس"}], '
    '"do_not_touch": ["<Persian: area to leave alone and why>"], '
    '"photo_quality": {"ok": true/false, '
    '"note": "<one short Persian sentence: front-facing, lighting, makeup/filter>"}} '
    "Always list all 10 zones and all 7 metrics. List the treatments this face "
    "needs, in priority order. Do not list treatments for zones with no visible problem."
)

HYDRATION_NOTE = (
    "آبرسانی از روی عکس فقط تخمین ظاهری است؛ عدد دقیق را دستگاه کلینیک می‌دهد."
)

# Simulate prompt v2 (ported 2026-12-03 from the eval loop): pure, precise
# English. Each intensity level is stated ONCE and the edits are grouped
# under it — v1 repeated the intensity phrase once per treatment (6x in our
# test case). The brow-lift clause appears once (v1 had it in two edits).
# The lip edit no longer hardcodes "0.5 to 1cc" — the AMOUNT now comes from
# the doctor's per-zone input (TREATMENT_UNITS), never from the AI.
SIMULATE_LEVELS = {
    "خفیف": "SUBTLE — just perceptible, like a small 0.5cc touch",
    "ملایم": "MODERATE — clearly visible, like a standard 1cc treatment",
    "محسوس": "DRAMATIC — obvious from a distance, like a full treatment result",
    "متعادل": "MODERATE — clearly visible, like a standard 1cc treatment",
}
SIMULATE_EDITS = {
    "forehead-botox": "forehead smooth with no horizontal lines; eyebrows lifted and arched",
    "frown-botox": "no vertical frown lines between the eyebrows",
    "eyes-botox": "no fine lines at the outer eye corners; eyebrows lifted and arched",
    "undereye-filler": "under-eye hollows filled, dark circles gone",
    "nasolabial-filler": "nasolabial folds filled and softened",
    "marionette-filler": "marionette lines filled and softened",
    "lip-filler": "lips fuller and more defined, natural shape kept",
    "cheek-filler": "cheeks lifted and fuller, youthful contour",
    "jawline-filler": "jawline sharply defined and stronger",
    "chin-filler": "chin better projected, dimpling smoothed",
    "skin-treatment": "skin smoother and more even, same color and tone",
}
# The unit the DOCTOR records per treatment (the UI shows it next to the
# amount input). The AI never suggests the amount — it only renders the
# amount the doctor entered. Botox is units, fillers are cc, skin has none.
TREATMENT_UNITS = {
    "forehead-botox": "units", "frown-botox": "units", "eyes-botox": "units",
    "undereye-filler": "cc", "nasolabial-filler": "cc", "marionette-filler": "cc",
    "lip-filler": "cc", "cheek-filler": "cc", "jawline-filler": "cc",
    "chin-filler": "cc", "skin-treatment": "",
}
# Few-shot reference examples (v3). Files live in examples/ on the server —
# gitignored, never committed: they are other clinics' patient photos,
# in-prompt reference only. When the folder is absent the prompt runs
# text-only (v2). The lip has two pairs: real 0.5cc for خفیف/ملایم, silver
# (our own Pro render) for محسوس.
EXAMPLES_DIR = os.path.join(BASE_DIR, "examples")
EXAMPLE_PREAMBLE = (
    "REFERENCE EXAMPLES — real before/after photos from other patients, "
    "NOT the patient in the target photo below. Study how much the treated "
    "area changes at each level, then apply the same kind of change to the "
    "target photo. Copy ONLY the change in the treated area — never copy "
    "the example person's face, framing, lighting, makeup, or headscarf. "
    "The example photos may differ in framing or lighting; ignore that."
)
EXAMPLES_MANIFEST = {
    # treatment -> (before, after, level, kind, detail, amount)
    # amount: the example's known dose ("0.5cc", "") or "" when
    # unknown. The caption compares AMOUNTS when both sides have one
    # (2026-12-05 fix: a 0.5cc request was told "STRONGER than the 0.5cc
    # example" because only levels were compared).
    "forehead-botox": ("forehead-botox_real_before.jpg",
                       "forehead-botox_real_after.jpg", "محسوس", "real",
                       "forehead Botox: horizontal lines smoothed away", ""),
    "frown-botox": ("frown-botox_real_before.jpg",
                    "frown-botox_real_after.jpg", "محسوس", "real",
                    "frown-line Botox: deep vertical 11-lines between the brows erased",
                    ""),
    "eyes-botox": ("eyes-botox_real_before.jpg",
                   "eyes-botox_real_after.jpg", "ملایم", "real",
                   "crow's-feet Botox: lines at the outer eye corner smoothed, brow slightly lifted",
                   ""),
    "undereye-filler": ("undereye-filler_real_before.jpg",
                        "undereye-filler_real_after.jpg", "ملایم", "real",
                        "under-eye filler: hollows and bags smoothed", ""),
    "nasolabial-filler": ("nasolabial-filler_real_before.jpg",
                          "nasolabial-filler_real_after.jpg", "ملایم", "real",
                          "nasolabial filler: deep smile lines softened", ""),
    "marionette-filler": ("marionette-filler_real_before.jpg",
                          "marionette-filler_real_after.jpg", "ملایم", "real",
                          "marionette and nasolabial filler: creases around the mouth softened", ""),
    "cheek-filler": ("cheek-filler_real_before.jpg",
                     "cheek-filler_real_after.jpg", "ملایم", "real",
                     "cheek filler: cheeks fuller and lifted, nasolabial folds softened",
                     ""),
    "jawline-filler": ("jawline-filler_real_before.jpg",
                       "jawline-filler_real_after.jpg", "ملایم", "real",
                       "jawline filler: jaw angle more defined, jawline more continuous", ""),
    "chin-filler": ("chin-filler_real_before.jpg",
                    "chin-filler_real_after.jpg", "ملایم", "real",
                    "chin filler: chin more projected in profile", ""),
    "skin-treatment": ("skin-treatment_real_before.jpg",
                       "skin-treatment_real_after.jpg", "ملایم", "real",
                       "mesogel skin rejuvenation: skin brighter, smoother and more hydrated",
                       ""),
}
_LIP_REAL = ("lip_real05_before.jpg", "lip_real05_after.jpg", "محسوس", "real",
             "lip filler: lips clearly fuller, shown immediately after injection", "")
_LIP_SILVER = ("lip_before.jpg", "lip_after.jpg", "محسوس", "silver",
               "lip filler: lips clearly fuller", "")
_LEVEL_ORDER = {"خفیف": 0, "ملایم": 1, "محسوس": 2}
_LEVEL_EN = {"خفیف": "SUBTLE", "ملایم": "MODERATE", "محسوس": "DRAMATIC"}


def _clean_amount(value):
    """Sanitize the doctor's recorded amount: a short number + unit
    ("2cc", "20 units"). Anything else is dropped — never fails the call.
    Persian/Arabic digits are normalized to Latin first."""
    import re

    if not isinstance(value, str):
        return ""
    value = value.strip()[:16].translate(
        str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(cc|ml|units?|یونیت|واحد)?$", value)
    if not m:
        return ""
    num, unit = m.group(1), m.group(2) or ""
    return f"{num}{unit}" if unit else num


def _amount_number(value):
    """(number, unit) for a doctor/example amount, or None.

    Units are normalized: ml == cc for fillers (1.0 mL Voluma == 1cc).
    cc and units never compare — a Botox amount cannot be weighed
    against a filler amount, so the caller falls back to levels then.
    """
    import re

    cleaned = _clean_amount(value.lower()) if isinstance(value, str) else ""
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(cc|ml|units?)?$", cleaned)
    if not m:
        return None
    unit = m.group(2) or "cc"
    return (float(m.group(1)), "cc" if unit == "ml" else unit)


def _caption_note(ex_level, lvl, req_amount, ex_amount):
    """STRONGER / GENTLER / match note for one example caption.

    Amounts decide when BOTH sides have one in the same unit — the
    doctor's recorded amount is the precise instruction, the level is
    only the coarse category. Comparing levels alone contradicted the
    amount: a 0.5cc request at محسوس was told "STRONGER than the 0.5cc
    example" (2026-12-05 dose test). Levels decide only when an amount
    is missing on either side.
    """
    req = _amount_number(req_amount)
    ex = _amount_number(ex_amount)
    if req and ex and req[1] == ex[1]:
        if req[0] == ex[0]:
            return (f"The requested amount is the same as this example "
                    f"({ex_amount}) — match this amount of change.")
        direction = "STRONGER" if req[0] > ex[0] else "GENTLER"
        return (f"This example shows {ex_amount}; the requested amount is "
                f"{_clean_amount(req_amount)}, so make the change "
                f"{direction} than this example.")
    if ex_level == lvl:
        return "Match this amount of change."
    if _LEVEL_ORDER.get(lvl, 1) > _LEVEL_ORDER.get(ex_level, 1):
        return (f"This example shows {_LEVEL_EN[ex_level]}; the requested "
                f"level is {_LEVEL_EN[lvl]}, so make the change STRONGER "
                "than this example.")
    return (f"This example shows {_LEVEL_EN[ex_level]}; the requested "
            f"level is {_LEVEL_EN[lvl]}, so make the change GENTLER "
            "than this example.")


# v5 (2026-12-03, round 3 winner): concrete visual targets for the zones
# that stayed subtle even at محسوس. The generic "must be unmistakable"
# line (v4) did not move the model; a checkable target does. Each target
# applies ONLY when that zone is requested at محسوس — a خفیف/ملایم request
# must stay subtle, so the emphasis never overrides the doctor's level.
# The lip target uses the doctor's recorded amount when given.
EMPHASIS_TARGETS = {
    "cheek-filler": (
        "make the cheek change concrete — cheeks visibly rounder and higher, "
        "the mid-face looks lifted"
    ),
    "jawline-filler": (
        "Make the jawline a clean, visible edge from ear to chin"
    ),
    "lip-filler": "The lip change{amount} must be clearly visible too",
}


def _emphasis_line(treatments, preview="استاندارد"):
    """v5 emphasis: one concrete target per requested محسوس zone.

    Targets are emitted in a fixed order (cheek, jawline, lip) so the
    rendered line is deterministic and matches the v5 test wording.
    """
    found = {}
    for t in treatments:
        template = EMPHASIS_TARGETS.get(t.get("id", ""))
        if not template or t.get("id") in found:
            continue
        intensity = t.get("intensity", "ملایم")
        if preview == "ملایم":
            intensity = PREVIEW_DOWNGRADE.get(intensity, intensity)
        if intensity != "محسوس":
            continue
        if t.get("id") == "lip-filler":
            amount = _clean_amount(t.get("amount", ""))
            found[t["id"]] = template.format(amount=f" ({amount})" if amount else "")
        else:
            found[t["id"]] = template
    ordered = [found[k] for k in ("cheek-filler", "jawline-filler", "lip-filler") if k in found]
    if not ordered:
        return ""
    return "IMPORTANT: " + ". ".join(ordered) + "."


def build_simulate_prompt(treatments, preview="استاندارد"):
    """v2 text for gateway_simulate. treatments: [{"id","intensity","amount"?}].

    "amount" is the doctor's recorded value, rendered on the treatment's
    clause ("lips fuller ... (2cc)"). The AI never decides the amount.
    `preview` "ملایم" downgrades each intensity one step.
    """
    by_level = {}
    for t in treatments:
        base = SIMULATE_EDITS.get(t.get("id", ""))
        if not base:
            continue
        intensity = t.get("intensity", "ملایم")
        if preview == "ملایم":
            intensity = PREVIEW_DOWNGRADE.get(intensity, intensity)
        clauses = [c.strip() for c in base.split(";") if c.strip()]
        amount = _clean_amount(t.get("amount", ""))
        if amount and clauses:
            clauses[-1] = f"{clauses[-1]} ({amount})"
        # Doctor-added point (11, 12, ...): its place on the photo rides
        # along as x/y percentages, so the model knows WHERE on the face
        # this treatment belongs — without it a custom point was just a
        # second copy of a standard zone treatment.
        x, y = t.get("x"), t.get("y")
        if clauses and isinstance(x, (int, float)) and isinstance(y, (int, float)) \
                and 0 <= x <= 100 and 0 <= y <= 100:
            clauses[-1] = (
                f"{clauses[-1]} — at the doctor-marked point, about "
                f"{round(x)}% from the left and {round(y)}% from the top "
                "of the photo"
            )
        by_level.setdefault(intensity, []).extend(clauses)
    groups = []
    seen = set()
    for level, clauses in by_level.items():
        unique = []
        for c in clauses:
            if c not in seen:
                seen.add(c)
                unique.append(c)
        if unique:
            groups.append(f"{SIMULATE_LEVELS.get(level, level)}: " + "; ".join(unique))
    if not groups:
        raise ValueError("no treatment selected")
    emphasis = _emphasis_line(treatments, preview)
    prompt = (
        "Edit this photo to show the face after these aesthetic treatments "
        "have taken full effect, " + ". ".join(groups) + ". "
    )
    if emphasis:
        prompt += emphasis + " "
    return prompt + (
        "Change only the listed areas. Keep everything else exactly the same: "
        "identity, eyes, nose, expression, pose, framing, hair color and style, "
        "eye color, skin tone, background, lighting, clothing. "
        "Makeup may be slightly enhanced, as the patient could do that "
        "herself, but skin texture must stay exactly as in the original "
        "photo: same pores, same fine lines, same blemishes — no skin "
        "smoothing, no beauty filter, no airbrushing. Photorealistic."
    )


def _pick_example(treatment, intensity):
    if treatment == "lip-filler":
        return _LIP_REAL if _LEVEL_ORDER.get(intensity, 1) <= 1 else _LIP_SILVER
    return EXAMPLES_MANIFEST.get(treatment)


def _example_parts(treatments):
    """[(caption, before_path, after_path)] for up to 2 requested treatments.

    [] when the examples folder (or a pair's files) is absent — the prompt
    then runs text-only. The example photos are reference material for this
    server only; they are never committed to the repo.
    """
    if not os.path.isdir(EXAMPLES_DIR):
        return []
    parts = []
    for t in treatments:
        if len(parts) >= 2:
            break
        ex = _pick_example(t.get("id", ""), t.get("intensity", "ملایم"))
        if ex is None:
            continue
        before, after, ex_level, kind, detail, ex_amount = ex
        before_p = os.path.join(EXAMPLES_DIR, before)
        after_p = os.path.join(EXAMPLES_DIR, after)
        if not (os.path.isfile(before_p) and os.path.isfile(after_p)):
            continue
        lvl = t.get("intensity", "ملایم")
        note = _caption_note(ex_level, lvl, t.get("amount", ""), ex_amount)
        parts.append((
            f"EXAMPLE {len(parts) + 1} — {detail}, "
            f"{_LEVEL_EN[ex_level]} level ({kind} example): "
            f"left image = before, right image = after. {note}",
            before_p, after_p,
        ))
    return parts
DISCLAIMER = (
    "پیش‌نمایش تصویری است، نه تضمین نتیجه؛ تصمیم نهایی با پزشک است."
)


def _client():
    from openai import OpenAI

    # timeout=180: a hung gateway call must fail instead of blocking the
    # server forever (the UI gives up after 120s/180s anyway).
    return OpenAI(base_url=GATEWAY_BASE_URL, api_key=GATEWAY_API_KEY, timeout=180.0)


def _data_url(image_bytes: bytes) -> str:
    mime = "image/png" if image_bytes[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
    return f"data:{mime};base64," + base64.b64encode(image_bytes).decode()


def _image_dimensions(image_bytes: bytes):
    """Width/height from JPEG/PNG headers with stdlib only; None if unknown."""
    if image_bytes[:3] == b"\xff\xd8\xff":  # JPEG: scan markers for SOF0/1/2
        i = 2
        while i + 9 < len(image_bytes):
            if image_bytes[i] != 0xFF:
                i += 1
                continue
            marker = image_bytes[i + 1]
            if marker in (0xC0, 0xC1, 0xC2):
                h = int.from_bytes(image_bytes[i + 5 : i + 7], "big")
                w = int.from_bytes(image_bytes[i + 7 : i + 9], "big")
                return w, h
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            seg_len = int.from_bytes(image_bytes[i + 2 : i + 4], "big")
            i += 2 + seg_len
        return None
    if image_bytes[:8] == b"\x89PNG\r\n\x1a\n" and len(image_bytes) >= 24:
        w = int.from_bytes(image_bytes[16:20], "big")
        h = int.from_bytes(image_bytes[20:24], "big")
        return w, h
    return None


def _photo_gate_error(image_bytes: bytes):
    """Persian error when a real photo is too small/low-quality; None if OK.

    Returns 'not_an_image' for bytes that are not JPEG/PNG at all (the demo
    blob) so demo mode keeps working. The gate is the single biggest accuracy
    lever: a tiny, dark or filtered photo makes every score unreliable.
    """
    dims = _image_dimensions(image_bytes)
    if dims is None:
        return "not_an_image"
    w, h = dims
    if len(image_bytes) > 10_000_000:
        return "عکس خیلی بزرگ است — لطفاً عکس کوچک‌تر از ۱۰ مگابایت بفرستید."
    if len(image_bytes) < 12_000:
        return "عکس خیلی کم‌حجم است — لطفاً عکس بزرگ‌تر و بدون فشرده‌سازی زیاد بفرستید."
    if min(w, h) < 240 or max(w, h) < 480:
        return "عکس خیلی کوچک است — لطفاً عکس بزرگ‌تر و واضح‌تر بفرستید (حداقل ۴۸۰ پیکسل)."
    return None


def _clamp(v):
    return max(0, min(100, round(v)))


ZONE_NAMES = {
    1: "پیشانی", 2: "خط اخم", 3: "دور چشم", 4: "زیر چشم", 5: "خط خنده",
    6: "خط غم", 7: "لب", 8: "گونه", 9: "خط فک", 10: "چانه",
}


def _to_int(v, default=0):
    """Parse a model number that may arrive as a string ("85") or a float."""
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _normalize_analysis(d: dict) -> dict:
    """Guarantee every model field the frontend interpolates is a string,
    and every number the frontend sorts or counts on is really a number.

    The model sometimes returns zone `id` / `priority` / `value` as strings
    ("3", "1", "85"). That used to break two things at once: in
    _merge_analyses a string id never matched its int twin (same zone counted
    twice), and sorting mixed str/int priorities raised TypeError and failed
    the whole analysis. Coercing here fixes both, since every gateway result
    is normalized before it is merged. A missing text field becomes "" so the
    frontend can never render the literal word "undefined" again.
    """
    d["glow_score"] = _clamp(_to_int(d.get("glow_score"), 0))
    for z in d.get("zones") or []:
        z["id"] = _to_int(z.get("id"), 0)
        z["name"] = z.get("name") or ZONE_NAMES.get(z.get("id"), "")
        z["note"] = z.get("note") or ""
        z["value"] = _clamp(_to_int(z.get("value"), 0))
    for m in d.get("metrics") or []:
        m["label"] = m.get("label") or ""
        m["evidence"] = m.get("evidence") or ""
        m["value"] = _clamp(_to_int(m.get("value"), 0))
    for t in d.get("treatments") or []:
        t["name"] = t.get("name") or ""
        t["zone"] = t.get("zone") or ""
        t["priority"] = _to_int(t.get("priority"), 9)
        if t.get("intensity") not in ("خفیف", "ملایم", "محسوس", "متعادل"):
            t["intensity"] = "ملایم"
    d["overall_impression"] = d.get("overall_impression") or ""
    d["do_not_touch"] = [x for x in (d.get("do_not_touch") or []) if x]
    q = d.get("photo_quality") or {}
    q["ok"] = bool(q.get("ok", True))
    q["note"] = q.get("note") or ""
    d["photo_quality"] = q
    return d


def _merge_analyses(first: dict, second: dict) -> dict:
    """Average two runs of the same photo; flag disagreement.

    Gemini is non-deterministic — the same photo can score differently twice.
    Averaging two runs (still ~$0.0028, ~3x cheaper than the cheapest dedicated
    scan) makes the score repeatable enough for a clinic, and a spread over 15
    points tells the doctor not to trust that number yet.
    """
    merged = dict(first)
    spread = abs((first.get("glow_score") or 0) - (second.get("glow_score") or 0))
    merged["glow_score"] = _clamp(
        ((first.get("glow_score") or 0) + (second.get("glow_score") or 0)) / 2
    )
    for key in ("metrics", "zones"):
        by_id = {}
        for item in second.get(key) or []:
            by_id[item.get("key", item.get("id"))] = item
        out = []
        for item in first.get(key) or []:
            other = by_id.get(item.get("key", item.get("id")))
            if other is None:
                out.append(item)
                continue
            spread = max(spread, abs((item.get("value") or 0) - (other.get("value") or 0)))
            merged_item = dict(item)
            merged_item["value"] = _clamp(((item.get("value") or 0) + (other.get("value") or 0)) / 2)
            if key == "zones":
                # A note the first run omitted but the second wrote still counts.
                merged_item["note"] = item.get("note") or other.get("note") or ""
            else:
                merged_item["evidence"] = item.get("evidence") or other.get("evidence") or ""
            out.append(merged_item)
        # A zone/metric the first run skipped but the second found still counts.
        seen_keys = {i.get("key", i.get("id")) for i in out}
        for item in second.get(key) or []:
            if item.get("key", item.get("id")) not in seen_keys:
                out.append(item)
        merged[key] = out
    seen = {t.get("id") for t in first.get("treatments") or []}
    merged["treatments"] = list(first.get("treatments") or []) + [
        t for t in (second.get("treatments") or []) if t.get("id") not in seen
    ]
    merged["overall_impression"] = (
        first.get("overall_impression") or second.get("overall_impression") or ""
    )
    merged["do_not_touch"] = list(
        dict.fromkeys(
            (first.get("do_not_touch") or []) + (second.get("do_not_touch") or [])
        )
    )
    q1, q2 = first.get("photo_quality") or {}, second.get("photo_quality") or {}
    merged["photo_quality"] = {
        "ok": bool(q1.get("ok", True) and q2.get("ok", True)),
        "note": q1.get("note") or q2.get("note") or "",
    }
    merged["agreement"] = "low" if spread > 15 else "high"
    merged["runs"] = 2
    if spread > 15:
        merged["agreement_note"] = (
            "دو بار تحلیل نتیجه‌های متفاوتی داد (اختلاف بیش از ۱۵) — "
            "به این عددها با احتیاط نگاه کنید و عکس بهتری بگیرید."
        )
    merged = _normalize_analysis(merged)
    # Sort AFTER normalizing: ids/priorities are ints now, so the sort is
    # both safe and actually ordered. (Sorting before normalizing used to
    # leave a string "3" — sorted as 0 — sitting ahead of zone 1 once it
    # became the int 3.)
    merged["zones"] = sorted(
        merged.get("zones") or [],
        key=lambda z: z.get("id") if isinstance(z.get("id"), (int, float)) else 0,
    )
    merged["treatments"] = sorted(
        merged.get("treatments") or [],
        key=lambda t: t.get("priority") if isinstance(t.get("priority"), (int, float)) else 9,
    )
    return merged


def _call_vision(client, image_bytes: bytes):
    """Sync vision call. It runs in a thread (see gateway_analysis): the
    OpenAI SDK is synchronous, and calling it directly from an async
    function would block the server's event loop for the whole ~20s call —
    /api/health and every other request would hang meanwhile."""
    return client.chat.completions.create(
        model=VISION_MODEL,
        messages=[
            {"role": "system", "content": ANALYZE_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Analyze this face photo. Return only the JSON."},
                    {"type": "image_url", "image_url": {"url": _data_url(image_bytes)}},
                ],
            },
        ],
        response_format={"type": "json_object"},
        temperature=0,
    )


async def gateway_analysis(image_bytes: bytes):
    """Call the vision model through the gateway. Raises on failure.

    temperature=0: the clinic needs the same photo to score the same twice.
    """
    client = _client()
    resp = await asyncio.to_thread(_call_vision, client, image_bytes)
    result = json.loads(resp.choices[0].message.content)
    result["demo"] = False
    result["disclaimer"] = (
        "نتیجه پیش‌نمایش است، نه تضمین نتیجه؛ مقدار دقیق (واحد / حجم) را فقط پزشک تعیین می‌کند."
    )
    result["hydration_note"] = HYDRATION_NOTE
    result["image_cost_note"] = IMAGE_COST_NOTE
    return _normalize_analysis(result)


async def gateway_analysis_twice(image_bytes: bytes):
    """Two runs, averaged — see _merge_analyses. A run that fails does not
    fail the analysis: keep the successful runs (up to 2 attempts) and use
    one alone with a note if only one succeeded. Only if both fail does the
    error reach the endpoint. (The first run used to be unprotected, so one
    transient gateway error failed the whole analysis.)"""
    # Both runs at once, not one after the other: they are independent
    # calls on the same photo, so sequential runs only doubled the wait.
    outcomes = await asyncio.gather(
        gateway_analysis(image_bytes),
        gateway_analysis(image_bytes),
        return_exceptions=True,
    )
    results = [o for o in outcomes if not isinstance(o, Exception)]
    last_exc = next((o for o in outcomes if isinstance(o, Exception)), None)
    if len(results) == 2:
        return _merge_analyses(results[0], results[1])
    if len(results) == 1:
        only = results[0]
        only["runs"] = 1
        only["agreement"] = "single"
        only["agreement_note"] = "تحلیل دوم انجام نشد — فقط یک بار تحلیل شد."
        return only
    raise last_exc


# One step gentler: the "ملایم" preview level downgrades every chosen intensity,
# so the patient sees the subtle end of the range first — a preview is a
# direction, not a promise, and the doctor can step it up from there.
PREVIEW_DOWNGRADE = {"محسوس": "ملایم", "ملایم": "خفیف", "خفیف": "خفیف", "متعادل": "خفیف"}


async def gateway_simulate(image_bytes: bytes, treatments: list, preview: str = "استاندارد"):
    """Build the real after-photo with the image model. Raises on failure.

    `treatments` is a list of {"id": ..., "intensity": "خفیف"|"ملایم"|"محسوس",
    "amount": "2cc"|"20 units" (optional)} — "amount" is the DOCTOR's
    recorded value; the AI never decides it.
    `preview` "ملایم" downgrades each intensity one step (see PREVIEW_DOWNGRADE).
    On Hormouz the image model is a chat model: the edited photo comes back
    as a data URI on message.images, so the raw response dict is read
    (the OpenAI SDK does not expose the non-standard `images` field).

    The prompt is the v2 English text (build_simulate_prompt); when the
    server has an examples/ folder, up to 2 reference pairs are sent first
    (few-shot, v3). Full re-render by design (2026-12-03): local compositing
    was tested and dropped — real treatments have knock-on effects (a brow
    lift changes the eye expression), so the photo is rebuilt whole, with
    the prompt hammering which zones must change and which must stay
    identical. Color discipline: the prompt forbids ANY change outside the
    treated zones — no hair color/style, eye color, skin tone, background,
    lighting or clothing change.
    """
    prompt = build_simulate_prompt(treatments, preview)
    parts = _example_parts(treatments)
    content = []
    if parts:
        content.append({"type": "text", "text": EXAMPLE_PREAMBLE})
        for caption, before_p, after_p in parts:
            content.append({"type": "text", "text": caption})
            for p in (before_p, after_p):
                with open(p, "rb") as f:
                    content.append({"type": "image_url",
                                    "image_url": {"url": _data_url(f.read())}})
    content.append({"type": "text", "text":
                    ("NOW APPLY THE SAME KIND OF CHANGE TO THIS PHOTO:\n" + prompt
                     if parts else prompt)})
    content.append({"type": "image_url",
                    "image_url": {"url": _data_url(image_bytes)}})
    client = _client()
    resp = await asyncio.to_thread(_call_image_content, client, content)
    raw = resp.model_dump()
    images = raw["choices"][0]["message"].get("images") or []
    if not images:
        raise RuntimeError("image model returned no image")
    return {
        "image": images[0]["image_url"]["url"],
        "demo": False,
        "preview_level": preview,
        "disclaimer": DISCLAIMER
        + " پیش‌نمایش جهت تغییر را نشان می‌دهد، نه نتیجه‌ی دقیق بعد از تزریق.",
    }


def _call_image_content(client, content):
    """Sync image call — runs in a thread, same reason as _call_vision."""
    return client.chat.completions.create(
        model=IMAGE_MODEL,
        messages=[{"role": "user", "content": content}],
    )


def demo_analysis():
    """Demo result — same shape the real gateway will return later."""
    return {
        "glow_score": 76,
        "overall_impression": "چهره‌ی کلی سالم با خطوط متوسط پیشانی و خط اخم؛ اولویت با پیشانی و خط اخم است.",
        "metrics": [
            {"key": "hydration", "label": "آبرسانی (تخمین ظاهری)", "value": 72,
             "evidence": "پوست کمی خشک به نظر می‌رسد."},
            {"key": "wrinkles", "label": "چروک ریز", "value": 64,
             "evidence": "خطوط ریز روی پیشانی دیده می‌شود."},
            {"key": "spots", "label": "لک و یکنواختی", "value": 68,
             "evidence": "لک‌های پراکنده‌ی خفیف روی گونه."},
            {"key": "pores", "label": "منافذ", "value": 71,
             "evidence": "منافذ روی بینی و گونه قابل مشاهده است."},
            {"key": "redness", "label": "قرمزی", "value": 82,
             "evidence": "قرمزی محسوسی دیده نمی‌شود."},
            {"key": "undereye", "label": "تیرگی/پف زیر چشم", "value": 70,
             "evidence": "تیرگی خفیف زیر چشم دیده می‌شود."},
            {"key": "symmetry", "label": "تقارن", "value": 85,
             "evidence": "تقارن صورت در مجموع خوب است."},
        ],
        "zones": [
            {"id": 1, "name": "پیشانی", "value": 70, "note": "خطوط افقی خفیف تا متوسط"},
            {"id": 2, "name": "خط اخم", "value": 62, "note": "خط عمودی بین ابروها"},
            {"id": 3, "name": "دور چشم", "value": 68, "note": "خطوط ریز گوشه‌ی چشم"},
            {"id": 4, "name": "زیر چشم", "value": 70, "note": "تیرگی خفیف، گودی محسوس نیست"},
            {"id": 5, "name": "خط خنده", "value": 72, "note": "خط خنده‌ی خفیف تا متوسط"},
            {"id": 6, "name": "خط غم", "value": 78, "note": "خط غم خفیف"},
            {"id": 7, "name": "لب", "value": 80, "note": "حجم طبیعی، تقارن خوب"},
            {"id": 8, "name": "گونه", "value": 74, "note": "حجم متوسط، افت خفیف"},
            {"id": 9, "name": "خط فک", "value": 76, "note": "خط فک نسبتاً مشخص"},
            {"id": 10, "name": "چانه", "value": 82, "note": "فرم چانه مناسب"},
        ],
        "treatments": [
            {"id": "forehead-botox", "name": "بوتاکس پیشانی", "zone": "پیشانی", "priority": 1, "intensity": "محسوس"},
            {"id": "frown-botox", "name": "بوتاکس خط اخم", "zone": "خط اخم", "priority": 1, "intensity": "محسوس"},
            {"id": "eyes-botox", "name": "بوتاکس دور چشم", "zone": "دور چشم", "priority": 2, "intensity": "ملایم"},
            {"id": "undereye-filler", "name": "فیلر زیر چشم", "zone": "زیر چشم", "priority": 2, "intensity": "ملایم"},
            {"id": "nasolabial-filler", "name": "فیلر خط خنده", "zone": "خط خنده", "priority": 2, "intensity": "ملایم"},
            {"id": "lip-filler", "name": "فیلر لب", "zone": "لب", "priority": 3, "intensity": "خفیف"},
            {"id": "cheek-filler", "name": "فیلر گونه", "zone": "گونه", "priority": 3, "intensity": "ملایم"},
        ],
        "do_not_touch": [
            "لب را بیش‌ازحد پر نکنید — حجم طبیعی آن خوب است و تقارن را خراب می‌کند.",
            "تقارن طبیعی ابروها را حفظ کنید.",
        ],
        "demo": True,
        "photo_quality": {"ok": True, "note": "عکس نمایشی — کیفیت واقعی بررسی نشده است."},
        "agreement": "high",
        "runs": 2,
        "hydration_note": HYDRATION_NOTE,
        "image_cost_note": IMAGE_COST_NOTE,
        "disclaimer": "نتیجه نمایشی است، نه تضمین نتیجه؛ مقدار دقیق (واحد / حجم) را فقط پزشک تعیین می‌کند.",
    }


@app.get("/")
async def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/manifest.json")
async def manifest():
    # PWA manifest at the root so start_url/scope "/" install cleanly
    # on iPhone (Add to Home Screen) and Android (install prompt).
    return FileResponse(
        os.path.join(STATIC_DIR, "manifest.json"),
        media_type="application/manifest+json",
    )


@app.get("/sw.js")
async def service_worker():
    # A service worker can only control pages under its own path, so it
    # must be served from "/" — not from /static/ — to cover the app.
    return FileResponse(
        os.path.join(STATIC_DIR, "sw.js"),
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/"},
    )


@app.get("/api/health")
async def health():
    return {"ok": True, "gateway": bool(GATEWAY_BASE_URL and GATEWAY_API_KEY)}


@app.post("/api/analyze")
async def analyze(request: Request, file: UploadFile = File(...)):
    if not _authorized(request):
        return UNAUTHORIZED
    if _rate_limited("analyze", request):
        return RATE_LIMITED
    image_bytes = await file.read()
    gate = _photo_gate_error(image_bytes)
    if gate not in (None, "not_an_image"):
        return {"error": gate}
    if GATEWAY_BASE_URL and GATEWAY_API_KEY:
        if gate == "not_an_image":
            return {"error": "لطفاً یک عکس واقعی (JPG یا PNG) انتخاب کنید."}
        try:
            return await gateway_analysis_twice(image_bytes)
        except Exception as exc:  # gateway down / bad key: fail loudly, no fake data
            # The raw gateway error stays in the server log; the patient
            # sees a plain sentence, not provider internals.
            print(f"analyze gateway failed: {exc}", flush=True)
            return {"error": "تحلیل انجام نشد — اتصال به درگاه برقرار نشد؛ کمی بعد دوباره امتحان کنید."}
    return _normalize_analysis(demo_analysis())


@app.post("/api/simulate")
async def simulate(
    request: Request,
    file: UploadFile = File(...),
    treatments: str = Form(default="[]"),
    preview: str = Form(default="استاندارد"),
):
    """Real after-photo via the image model (Hormouz chat route).

    `treatments` is a JSON string: [{"id": "forehead-botox", "intensity": "ملایم",
    "amount": "2cc"}] — "amount" is the doctor's recorded value per zone
    (cc for fillers, units for Botox), optional; the AI never decides it.
    `preview` "ملایم" shows the subtle end of the range (each intensity one
    step gentler); "استاندارد" uses the chosen intensities as-is.
    Without a gateway key the endpoint refuses — it never fakes the photo.
    """
    if not _authorized(request):
        return UNAUTHORIZED
    if _rate_limited("simulate", request):
        return RATE_LIMITED
    image_bytes = await file.read()
    gate = _photo_gate_error(image_bytes)
    if gate not in (None, "not_an_image"):
        return {"error": gate}
    if gate == "not_an_image":
        return {"error": "لطفاً یک عکس واقعی (JPG یا PNG) انتخاب کنید."}
    if not (GATEWAY_BASE_URL and GATEWAY_API_KEY):
        return {
            "error": "not_ready",
            "message": (
                "عکس واقعی «بعد» نیاز به کلید درگاه دارد — AI_GATEWAY_API_KEY را در .env بگذارید. "
                f"مدل تصویری: {IMAGE_MODEL}."
            ),
        }
    try:
        selected = json.loads(treatments)
    except json.JSONDecodeError:
        return {"error": "bad_treatments", "message": "treatments باید JSON معتبر باشد."}
    if not isinstance(selected, list):
        return {"error": "bad_treatments", "message": "treatments باید یک لیست باشد."}
    try:
        return await gateway_simulate(image_bytes, selected, preview)
    except Exception as exc:
        print(f"simulate gateway failed: {exc}", flush=True)
        return {
            "error": "gateway_failed",
            "message": "ساخت عکس انجام نشد — اتصال به درگاه برقرار نشد؛ کمی بعد دوباره امتحان کنید.",
        }


@app.post("/api/local-edit")
async def local_edit_endpoint(
    request: Request,
    file: UploadFile = File(...),
    zone: str = Form(default="lips"),
    effect: str = Form(default="warp"),
    intensity: int = Form(default=5),
):
    """Token-free local edit: MediaPipe landmarks + OpenCV. No gateway call.

    zone: lips | forehead. effect: warp (lip volume) | smooth (skin).
    intensity 1-10. Returns the edited JPEG; headers carry ms + pixels
    changed. Additive only — the analyze/simulate flow is untouched, and
    the import is lazy so a missing model can never break the app.
    """
    if not _authorized(request):
        return UNAUTHORIZED
    image_bytes = await file.read()
    gate = _photo_gate_error(image_bytes)
    if gate not in (None, "not_an_image"):
        return {"error": gate}
    if gate == "not_an_image":
        return {"error": "لطفاً یک عکس واقعی (JPG یا PNG) انتخاب کنید."}
    intensity = max(1, min(10, int(intensity)))
    try:
        import local_edit

        jpeg, stats = await asyncio.to_thread(
            local_edit.local_edit, image_bytes, zone, effect, intensity
        )
    except ImportError:
        # local_edit.py (MediaPipe + OpenCV) is not in the repo yet, so
        # on a fresh clone this endpoint cannot work. Say so plainly
        # instead of crashing with a module error.
        return {
            "error": "not_available",
            "message": "ویرایش محلی روی این سرور نصب نیست.",
        }
    except ValueError as exc:
        return {"error": str(exc)}
    except Exception as exc:
        print(f"local-edit failed: {exc}", flush=True)
        return {"error": "ویرایش محلی انجام نشد."}
    return Response(
        content=jpeg,
        media_type="image/jpeg",
        headers={
            "X-Local-Edit-Ms": str(stats["ms"]),
            "X-Pixels-Changed": str(stats["pixels_changed"]),
            "X-Zone": zone,
            "X-Effect": effect,
        },
    )


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
