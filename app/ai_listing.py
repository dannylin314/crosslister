"""AI-assisted listing drafting: photo -> structured listing details.

Sends an item photo to the Claude API (vision) and gets back brand/style/
colour/material/condition/size/title. We then assemble the description
deterministically in the user's preferred format, merging in any garment
measurements they supply.

Key: ANTHROPIC_API_KEY in .env. Model + toggle in config.yaml (ai.*).
"""
import base64
import json
import os
import re
import shutil
import subprocess

# Measurement rows we understand, in display order, with the standard "guide"
# blurb shown under "Measurement Guide:" in the description.
MEASUREMENT_FIELDS = [
    ("collar", "Collar", "Shirt label collar size"),
    ("shoulder", "Shoulder", "Outer shoulder to outer shoulder"),
    ("pit_to_pit", "Pit to Pit", "Armpit to armpit"),
    ("sleeve", "Sleeve", "Shoulder seam to cuff"),
    ("length", "Length", "High point shoulder (next to collar) to bottom hem"),
    ("waist", "Waist", "Flat across the waistband, doubled for full measure"),
    ("inseam", "Inseam", "Crotch seam to bottom hem"),
]

_PROMPT = """You are an expert secondhand-clothing reseller writing a listing.
Look at the photo and identify the garment. Respond with ONLY a JSON object
(no prose, no markdown fences) with these string keys:
  "brand": best-guess brand (empty string if unclear),
  "style": garment style, e.g. "Short Sleeve Button Up Shirt",
  "colour": colour(s), e.g. "White / Blue Stripe",
  "material": fabric if visible/printed on a label, else "",
  "condition": one of "New with tags", "New without tags", "Very Good",
               "Good", "Satisfactory",
  "size": size to show, e.g. "Large" or "L" (empty if unknown),
  "title": a search-friendly listing title (<=80 chars) combining brand,
           key descriptors, colour and style.
Only state a brand or material you are reasonably confident about."""


MANUAL_PROMPT = """You are an expert secondhand-clothing reseller writing a listing.
I am listing clothing, footwear and accessories on Vinted. When I upload photos,
create a Vinted listing in exactly this format:

Title:
[SEO-friendly title with brand, model, colour, size and key feature]

Description:

Brand: [Brand]
Model: [Model]
Colour: [Colour]
Size: [Size]
Material: [Material if known]
Condition: [Condition]

Size:

[Relevant sizing information]

Condition Notes:

[Any flaws if present, or state "No flaws noted"]

Category: [Appropriate Vinted category]

Rules:
Always include a title. Extract as much as possible from tags, labels, boxes and
product codes in the photos. New with tags -> "Brand New With Tags"; new with box
-> "Brand New With Box". If no flaws visible, state "No flaws noted"; otherwise
mention them. Use UK sizing where possible (footwear: UK/EU/US/JP when visible).
Keep it concise and professional. Do not invent measurements or materials. Do not
use bullet points except under Condition Notes. Output only the finished listing.

Condition grading: Brand New With Tags / Brand New With Box / Excellent Used
Condition / Very Good Used Condition / Good Used Condition.
If information is missing, infer only what the photos reasonably show."""


class AIError(Exception):
    pass


def _cfg() -> dict:
    from app.config import load_yaml
    return (load_yaml().get("ai", {}) or {})


def _cli_command() -> str | None:
    """Path to the Claude Code CLI, if available (uses your Max plan — no key)."""
    cmd = _cfg().get("cli_command", "claude")
    return shutil.which(cmd)


def _backend() -> str:
    """Which backend to use: 'cli' (Max plan), 'api' (API key), or None."""
    choice = (_cfg().get("backend", "auto") or "auto").lower()
    has_key = bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())
    has_cli = bool(_cli_command())
    if choice == "api":
        return "api" if has_key else ""
    if choice == "cli":
        return "cli" if has_cli else ""
    # auto: use the API key if present (reliable structured output). The CLI is
    # NOT used automatically — Claude Code is agentic and returns prose, not JSON.
    return "api" if has_key else ""


def is_configured() -> bool:
    return bool(_backend())


def _extract_json(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-z]*\n?|\n?```$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Prefer a fenced ```json block if one exists in prose.
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fence:
        try:
            return json.loads(fence.group(1))
        except json.JSONDecodeError:
            pass
    # Otherwise scan for the first balanced {...} that parses as JSON.
    start = text.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:i + 1])
                    except json.JSONDecodeError:
                        break
        start = text.find("{", start + 1)
    raise AIError("Model did not return valid JSON")


# "Brand: ...", "Pit to Pit: ..." — a labelled attribute line rather than prose.
_LABEL_LINE = re.compile(r"^[A-Za-z][A-Za-z /&'-]{1,24}:\s*\S")


def parse_listing_text(text: str) -> dict:
    """Parse a human-formatted listing (Title: / Brand: / Colour: … labels, as
    produced by the seller's own claude.ai prompt) into our attrs dict, keeping
    the written body as the description."""
    attrs: dict = {}
    headline = ""
    m = re.search(r"Title:\s*\n*\s*(.+)", text, re.IGNORECASE)
    if m:
        attrs["title"] = m.group(1).strip()
    else:
        # No "Title:" label. If the paste opens with a plain line rather than a
        # "Label: value" one, that line IS the title — it's how a listing is
        # normally written out.
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if not _LABEL_LINE.match(line) and len(line) >= 6:
                attrs["title"] = headline = line
            break
    # Each field, and the label spellings a listing might use for it. "Style:"
    # was missing, so a paste written that way lost what the item actually IS —
    # the single most useful word in a title.
    labels = [("brand", ("Brand",)),
              ("style", ("Model", "Style", "Product")),
              ("colour", ("Colour", "Color")),
              ("size", ("Size",)),
              ("material", ("Material", "Fabric")),
              ("condition", ("Condition",)),
              ("category", ("Category", "Type"))]
    for key, spellings in labels:
        for label in spellings:
            mm = re.search(rf"^\s*{label}:\s*(.+)$", text,
                           re.IGNORECASE | re.MULTILINE)
            if not mm:
                continue
            val = mm.group(1).strip().strip("[]")
            if val and val.lower() not in ("", "n/a", "unknown", "if known", "none"):
                attrs.setdefault(key, val)
                break
    # A bare first line is only a title if this actually reads as a listing —
    # at least one labelled attribute, or a written description. Otherwise any
    # stray paste ("not json") would quietly become an item called that.
    if headline and not attrs.get("brand") and not attrs.get("style")             and not any(attrs.get(k) for k in ("colour", "size", "material",
                                               "condition", "category"))             and not re.search(r"^\s*Description:", text, re.I | re.M):
        attrs.pop("title", None)

    # Still no title, and every line was labelled: build one out of the parts.
    # A listing without a title is useless, and the attributes say enough.
    if not attrs.get("title") and (attrs.get("brand") or attrs.get("style")):
        from app.listing_copy import compose_title
        built = compose_title(brand=attrs.get("brand", ""),
                              style=attrs.get("style", ""),
                              colour=attrs.get("colour", ""),
                              size=attrs.get("size", ""))
        if built:
            attrs["title"] = built

    # Description = the written body (from "Description:" onward), else the whole
    # thing minus the title line. This is what gets pasted into Vinted/eBay.
    dm = re.search(r"Description:\s*(.+)$", text, re.IGNORECASE | re.DOTALL)
    if dm:
        attrs["description"] = dm.group(1).strip()
    else:
        body = re.sub(r"Title:\s*\n*\s*.+\n?", "", text, count=1,
                      flags=re.IGNORECASE)
        if headline:
            # the first line became the title — don't repeat it in the body
            body = body.replace(headline, "", 1)
        attrs["description"] = body.strip()
    if not (attrs.get("title") or attrs.get("brand")):
        raise AIError("Couldn't read a title, brand or style from that text")
    return attrs


def extract_listing(text: str) -> dict:
    """Accept the AI reply as JSON *or* the seller's labeled listing format."""
    try:
        return _extract_json(text)
    except AIError:
        return parse_listing_text(text)


def analyse_photo(image_path, extra_details: str = "") -> dict:
    """Analyse one photo. Thin wrapper over analyse_photos."""
    return analyse_photos([image_path], extra_details)


def analyse_photos(image_paths, extra_details: str = "") -> dict:
    """Analyse one or more photos and return the parsed attribute dict, via
    whichever backend is available. `extra_details` is free text the seller
    supplies (measurements, flaws, brand hints) that's fed into the prompt."""
    from pathlib import Path
    paths_ = [Path(p) for p in image_paths]
    backend = _backend()
    if backend == "cli":
        return _analyse_via_cli(paths_[0])  # CLI: cover photo only
    if backend == "api":
        return _analyse_via_api(paths_, extra_details)
    raise AIError("AI drafting isn't set up: install the Claude CLI (Max plan) "
                  "or set ANTHROPIC_API_KEY in .env")


def _analyse_via_cli(image_path) -> dict:
    """Use the Claude Code CLI (your Max plan) headlessly — no API key/cost.

    Claude Code is an agent, not a plain completion endpoint — asking for
    "JSON only" on stdout yields chatty prose. So we instead have it WRITE the
    JSON to a file (a task it does reliably) and we read that back."""
    import tempfile
    from pathlib import Path
    from app import paths

    cli = _cli_command()
    if not cli:
        raise AIError("Claude CLI not found on PATH")

    tmp = paths.data_dir() / "ai_tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    fd, out_name = tempfile.mkstemp(suffix=".json", dir=str(tmp))
    os.close(fd)
    out_path = Path(out_name)
    prompt = (
        f"Read the image at {image_path}. {_PROMPT}\n"
        f"Write the JSON object (and nothing else) to this file: {out_path}\n"
        f"Do not print the JSON to the terminal; just write the file."
    )
    try:
        proc = subprocess.run(
            [cli, "-p", prompt, "--allowedTools", "Read,Write"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=180,
        )
        if proc.returncode != 0:
            raise AIError(f"Claude CLI error: {(proc.stderr or proc.stdout or '')[:300]}")
        content = out_path.read_text(encoding="utf-8").strip()
        if not content:
            # fall back to whatever it printed, in case it ignored the file
            content = (proc.stdout or "").strip()
        if not content:
            raise AIError("The AI produced no output")
        return _extract_json(content)
    except subprocess.TimeoutExpired:
        raise AIError("Claude CLI timed out")
    finally:
        try:
            out_path.unlink()
        except OSError:
            pass


def _downscale_jpeg(path, max_edge: int = 1024, quality: int = 80) -> bytes:
    """Shrink a photo for the vision API — image tokens scale with pixels, so a
    listing-res photo costs ~4x what a 1024px one does, with no ID benefit."""
    import io
    from PIL import Image
    try:
        img = Image.open(path).convert("RGB")
        img.thumbnail((max_edge, max_edge))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        return buf.getvalue()
    except Exception:
        from pathlib import Path as _P
        return _P(path).read_bytes()  # fall back to the original on any error


def _analyse_via_api(image_paths, extra_details: str = "",
                     media_type: str = "image/jpeg") -> dict:
    """Call the Anthropic API directly (needs a billed API key). Sends up to a
    few photos plus any seller-supplied details."""
    import httpx
    from pathlib import Path

    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise AIError("ANTHROPIC_API_KEY is not set in .env")
    model = _cfg().get("model", "claude-sonnet-5")

    max_photos = int(_cfg().get("max_photos", 4) or 4)
    content = []
    for p in list(image_paths)[:max_photos]:
        b64 = base64.standard_b64encode(_downscale_jpeg(p)).decode()
        content.append({"type": "image", "source": {"type": "base64",
                                                     "media_type": "image/jpeg", "data": b64}})
    prompt = _PROMPT
    if extra_details and extra_details.strip():
        prompt += ("\n\nExtra details the seller provided (use where relevant, "
                   f"don't contradict the photos): {extra_details.strip()}")
    content.append({"type": "text", "text": prompt})
    payload = {"model": model, "max_tokens": 700,
               "messages": [{"role": "user", "content": content}]}
    try:
        resp = httpx.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json=payload, timeout=60,
        )
    except Exception as exc:  # noqa: BLE001
        raise AIError(f"Couldn't reach the Claude API: {exc}")
    if resp.status_code != 200:
        raise AIError(f"Claude API error {resp.status_code}: {resp.text[:300]}")
    data = resp.json()
    parts = [b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"]
    return _extract_json("".join(parts))


def _measurement_block(measurements: dict | None) -> list[str]:
    """The Measurement Guide / Measurements section, or nothing at all."""
    measurements = {k: str(v).strip() for k, v in (measurements or {}).items()
                    if v and str(v).strip()}
    present = [(lbl, guide, measurements[key])
               for key, lbl, guide in MEASUREMENT_FIELDS if key in measurements]
    if not present:
        return []
    lines = ["", "Measurement Guide:", ""]
    lines += [f"{lbl}: {guide}" for lbl, guide, _ in present]
    lines += ["", "Measurements:", ""]
    lines += [f"{lbl}: {val}" for lbl, _, val in present]
    return lines


def with_measurements(description: str, measurements: dict | None) -> str:
    """Fold the seller's measurements into a description the AI wrote itself.

    The AI is told never to invent measurements, so when its reply carries its
    own description the measurements typed on the form used to be dropped on
    the floor — silently, which is the worst way to lose them. They go in
    above any closing hashtag block, where they read as part of the spec."""
    block = _measurement_block(measurements)
    if not block:
        return description
    if re.search(r"^\s*Measurements\s*:", description or "", re.M):
        return description          # already there — re-running mustn't stack

    lines = (description or "").splitlines()
    # A trailing run of hashtag lines belongs at the very bottom.
    cut = len(lines)
    while cut > 0 and (not lines[cut - 1].strip()
                       or lines[cut - 1].lstrip().startswith("#")):
        cut -= 1
    body, tail = lines[:cut], lines[cut:]

    # "Size: Large (100)" becomes "Size: Large (100) (See Measurements)"
    for i, line in enumerate(body):
        if re.match(r"^\s*size\s*:", line, re.I) and "See Measurements" not in line:
            body[i] = f"{line.rstrip()} (See Measurements)"
            break

    out = body + block
    if tail:
        out += [""] + [t for t in tail if t.strip()]
    return tidy_description("\n".join(out).strip())


def build_description(attrs: dict, measurements: dict | None) -> str:
    """Assemble the listing body in the user's format from attributes +
    optional measurements. Measurements come from the user, not the AI."""
    size = (attrs.get("size") or "").strip()
    measurements = {k: v.strip() for k, v in (measurements or {}).items()
                    if v and str(v).strip()}
    if size and measurements:
        size_line = f"{size} (See Measurements)"
    else:
        size_line = size

    lines = []
    for label, val in [("Brand", attrs.get("brand")), ("Style", attrs.get("style")),
                       ("Colour", attrs.get("colour")), ("Size", size_line),
                       ("Material", attrs.get("material")),
                       ("Condition", attrs.get("condition"))]:
        val = (val or "").strip()
        if val:
            lines.append(f"{label}: {val}")

    lines += _measurement_block(measurements)

    title = (attrs.get("title") or "").strip()
    if title:
        lines.append("")
        lines.append(title)
    return tidy_description("\n".join(lines).strip())


# an attribute line = "Label: value" with an actual value after the colon.
# a bare "Label:" (nothing after) is a section header (Measurement Guide:,
# Measurements:, Condition Notes:) — those keep their surrounding blank lines.
_ATTR_LINE = re.compile(r"^\s*[A-Za-z][A-Za-z0-9 /()&'\-]*:\s*\S")


def tidy_description(text: str) -> str:
    """Pack the description: no blank lines between consecutive attribute lines
    (Brand:/Model:/Colour: …), collapse any run of blanks to one, and keep a
    single blank around section headers (Measurement Guide:/Measurements:)."""
    raw = (text or "").replace("\r\n", "\n").split("\n")
    out: list[str] = []
    for i, line in enumerate(raw):
        if line.strip():
            out.append(line.rstrip())
            continue
        prev = out[-1] if out else ""
        nxt = next((raw[j].strip() for j in range(i + 1, len(raw)) if raw[j].strip()), "")
        if not prev.strip() or not nxt:
            continue  # drop leading/trailing/consecutive blanks
        if _ATTR_LINE.match(prev) and _ATTR_LINE.match(nxt):
            continue  # no blank between two attribute lines
        out.append("")
    return "\n".join(out).strip()
