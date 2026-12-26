"""
Universal property search — find and extract property data from any listing URL
or plain address using Firecrawl's REST API.

Replaces the old realtor.ca-only MLS scraper. Works with any real estate site:
Zillow, Redfin, realtor.ca, VRBO, Twiddy, Homes.com, etc.

Flow:
  1. search_for_property(address) — Firecrawl search to find listing URLs
  2. scrape_listing_url(url)      — Firecrawl scrape with JSON schema extraction
  3. search_hero_image(address)   — last-resort photo search

All functions return a normalized dict matching the old MLS scraper's output
shape, or None on failure.
"""

from __future__ import annotations

import asyncio
import re
import sys
import unicodedata
from typing import Optional

import httpx

import config
import kit


# ── JSON schema for Firecrawl extraction ─────────────────────────────

PROPERTY_SCHEMA = {
    "type": "object",
    "properties": {
        "address":        {"type": "string",  "description": "Full street address of the property"},
        "title":          {"type": "string",  "description": "Listing title or property name"},
        "bedrooms":       {"type": "integer", "description": "Number of bedrooms"},
        "bathrooms":      {"type": "number",  "description": "Number of bathrooms (supports half baths like 2.5)"},
        "sqft":           {"type": "integer", "description": "Square footage of the property"},
        "max_guests":     {"type": "integer", "description": "Maximum guest capacity (if listed, e.g. vacation rentals)"},
        "property_type":  {"type": "string",  "description": "Property type: House, Condo, Townhouse, Cabin, Villa, etc."},
        "description":    {"type": "string",  "description": "Listing description text"},
        "hero_image_url": {"type": "string",  "description": "URL of the main/hero property photo"},
        "market":         {"type": "string",  "description": "City or town name where the property is located"},
        "price":          {"type": "number",  "description": "Listing price or estimated value in local currency"},
        "features":       {"type": "array", "items": {"type": "string"},
                           "description": ("Every feature or amenity the property HAS, copied from the "
                                           "listing's features, amenities and details sections (e.g. "
                                           "'Screened-in porch', 'Hot tub', 'Community pool'). Omit "
                                           "anything the listing marks as none or not included.")},
    },
}


# ── Locality agreement ───────────────────────────────────────────────
#
# Firecrawl's search returns whatever the web gives it. Ranking hits purely on
# extraction richness happily picks a 5BR lodge in the next town over rather
# than the thin-but-correct listing for the address that was actually asked
# for, and nothing downstream notices: the AirROI pull, the comp scorer and
# the Phase A/B gates all only check internal consistency. So the query's own
# city has to be a first-class ranking term, and a hard reject.

_STREET_SUFFIXES = {
    "rd", "road", "st", "street", "ave", "av", "avenue", "dr", "drive",
    "ln", "lane", "blvd", "boulevard", "ct", "court", "way", "pl", "place",
    "ter", "terr", "terrace", "trl", "trail", "hwy", "highway", "cir",
    "circle", "pkwy", "parkway", "loop", "run", "path", "row", "sq",
    "square", "cres", "crescent", "close", "gate", "mews", "walk",
    "unit", "apt", "suite", "ste", "no", "#",
}

_COUNTRY_WORDS = {
    "usa", "us", "u.s.", "u.s.a.", "united states", "united states of america",
    "canada", "ca",
}

# Region tokens that trail a city name. Two-letter abbreviations plus the
# spelled-out forms, since Firecrawl returns both.
_REGION_ABBR = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID",
    "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS",
    "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC",
    "AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT",
}

_REGION_NAMES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "new hampshire", "new jersey",
    "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina",
    "south dakota", "tennessee", "texas", "utah", "vermont", "virginia",
    "washington", "west virginia", "wisconsin", "wyoming",
    "district of columbia",
    "alberta", "british columbia", "manitoba", "new brunswick",
    "newfoundland and labrador", "nova scotia", "northwest territories",
    "nunavut", "ontario", "prince edward island", "quebec", "saskatchewan",
    "yukon",
}


def _fold(text: str) -> str:
    """Drop accents ("Québec" -> "Quebec") so they are not read as separators."""
    return "".join(c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c))


def _norm(text: str) -> str:
    """Lowercase, fold accents, strip punctuation, collapse whitespace."""
    return re.sub(r"[^a-z0-9]+", " ", _fold(text).lower()).strip()


def _is_region_token(token: str) -> bool:
    t = (token or "").strip().strip(".,").strip()
    if not t:
        return False
    if t.upper() in _REGION_ABBR and len(t) == 2:
        return True
    return _fold(t).lower() in _REGION_NAMES


def query_locality(address: str) -> str:
    """Best-effort city/town name out of a free-form query address.

    Handles the shapes users actually pass:
      "812 Ski Mountain Rd, Gatlinburg TN"      -> "Gatlinburg"
      "1234 Fake St, Gatlinburg, TN 37738"      -> "Gatlinburg"
      "5005 Valley Drive Unit 13, Sun Peaks BC" -> "Sun Peaks"
      "Gatlinburg, Tennessee"                   -> "Gatlinburg"
      "812 Ski Mountain Rd Gatlinburg TN"       -> "Gatlinburg"
    Returns "" when no locality can be identified — callers must treat that
    as "no opinion", never as a mismatch.
    """
    if not address:
        return ""

    # Drop postal codes so they cannot be mistaken for a segment.
    text = re.sub(r"\b[A-Z]\d[A-Z]\s*\d[A-Z]\d\b", " ", address, flags=re.I)
    text = re.sub(r"\b\d{5}(?:-\d{4})?\b", " ", text)

    parts = [p.strip() for p in text.split(",") if p.strip()]
    # Drop trailing country segments.
    while parts and _norm(parts[-1]) in {_norm(c) for c in _COUNTRY_WORDS}:
        parts.pop()
    if not parts:
        return ""

    tokens = parts[-1].split()
    while tokens and _is_region_token(tokens[-1]):
        tokens.pop()

    if not tokens:
        # The last segment was only the region — the city is the segment before.
        if len(parts) >= 2:
            tokens = parts[-2].split()
        else:
            return ""

    # Single-segment input ("812 Ski Mountain Rd Gatlinburg"): the city is
    # whatever follows the last street-suffix token.
    lowered = [t.lower().strip(".,") for t in tokens]
    suffix_idx = -1
    for i, t in enumerate(lowered):
        if t in _STREET_SUFFIXES:
            suffix_idx = i
    if suffix_idx >= 0:
        tokens = tokens[suffix_idx + 1:]

    # Strip leading house/unit numbers.
    while tokens and re.fullmatch(r"[#\d][\d\-/]*", tokens[0]):
        tokens.pop(0)

    return " ".join(tokens).strip(" ,.-")


# A word right before the city that makes it a different place: "West Kelowna"
# is not Kelowna, "Mount Vernon" is not Vernon. Deliberately shorter than
# airbnb.py's _PLACE_PREFIXES: "st", "la", "grand" also end street names.
_LOCALITY_PREFIXES = {
    "west", "east", "north", "south", "mount", "mt", "new", "old", "upper",
    "lower", "fort", "ft", "port",
}


def _mentions_locality(city: str, *texts: str) -> bool:
    """True when `city` appears as a whole phrase in any of `texts`, and is not
    just the tail of a longer place name. Checked per comma segment so a street
    direction ("Lakeshore Dr North, Kelowna") is not read as part of the city."""
    needle = _norm(city)
    if not needle:
        return False
    pattern = re.compile(r"\b" + re.escape(needle) + r"\b")
    for text in texts:
        for segment in re.split(r"[,;|\n]", text or ""):
            seg = _norm(segment)
            for m in pattern.finditer(seg):
                before = seg[:m.start()].split()
                if not before or before[-1] not in _LOCALITY_PREFIXES:
                    return True
    return False


def _locality_score(city: str, *texts: str) -> int:
    """+6 when the result agrees with the requested city, -6 when it names a
    different one, 0 when the result says nothing about where it is."""
    if not city:
        return 0
    if _mentions_locality(city, *texts):
        return 6
    if any((t or "").strip() for t in texts):
        return -6
    return 0


def locality_agrees(city: str, result: dict) -> bool:
    """Reject gate. A result only fails when it names a locality AND that
    locality is not the one that was asked for."""
    if not city or not result:
        return True
    address = result.get("raw_address") or ""
    market = result.get("market") or ""
    title = result.get("title") or ""
    if not (address.strip() or market.strip()):
        return True   # nothing to contradict — let the caller decide on merit
    return _mentions_locality(city, address, market, title)


# ── Street number + unit ─────────────────────────────────────────────
#
# Ranking used to look only at extraction richness and the town. Asked for
# "5005 Valley Drive Unit 13, Sun Peaks BC", it returned the better-documented
# "Stones Throw #12" (12-5005 Valley Drive) as the subject, AirROI was queried
# with Unit 12's address, and nothing said so (2026-09-28). The street number
# is now a hard gate like the town, and a unit that still disagrees stops the
# run before AirROI so the user can confirm it.

_UNIT_WORD = re.compile(
    r"\b(?:UNIT|APT|APARTMENT|SUITE|STE)\b\.?\s*(?:NO\.?\s*|#\s*)?([A-Z]?\d+[A-Z]?)\b"
    r"|#\s*([A-Z]?\d+[A-Z]?)\b"
)
# Canadian style "12-5005 Valley Drive": unit, dash, street number, street name.
_UNIT_DASH_STREET = re.compile(r"(?:^|[\s,])([A-Z]?\d+[A-Z]?)\s*-\s*(\d+[A-Z]?)\s+[A-Z0-9]")
# Hawaiian style "78-261 Manukai St" is one hyphenated house number.
_STREET_NUMBER = re.compile(r"(?:^|,)\s*(\d+(?:-\d+)?[A-Z]?)\s+[A-Z0-9]")


def _clean_unit(u: str) -> str:
    u = (u or "").upper()
    return u.lstrip("0") or u   # "013" and "13" are the same unit


def street_and_unit(text: str) -> tuple[str, str]:
    """(street number, unit) out of an address or listing title; "" when absent.

      "5005 Valley Drive Unit 13, Sun Peaks BC" -> ("5005", "13")
      "12-5005 Valley Drive, Sun Peaks, B.C."   -> ("5005", "12")
      "Unit 13, 5005 Valley Drive"              -> ("5005", "13")
      "Stones Throw #12"                        -> ("", "12")
    """
    s = (text or "").upper()
    dash = _UNIT_DASH_STREET.search(s)
    word = _UNIT_WORD.search(s)
    # An explicit unit elsewhere ("78-261 Manukai St Unit 2305") means the dash
    # is a house number, not unit-street; "Unit 12-5005 Valley Drive" is both.
    if dash and not (word and not word.start() <= dash.start(1) < word.end()):
        return dash.group(2), _clean_unit(dash.group(1))
    unit = ""
    m = word
    if m:
        unit = _clean_unit(m.group(1) or m.group(2))
        s = s[:m.start()] + "," + s[m.end():]
    m = _STREET_NUMBER.search(s)
    return (m.group(1) if m else ""), unit


def _result_street_and_unit(result: dict) -> tuple[str, str]:
    """A parsed result's street number and unit: the address first, then the
    title for the unit ("Stones Throw #12" names it; its address may not)."""
    street, unit = street_and_unit(result.get("raw_address") or result.get("address") or "")
    if not unit:
        unit = street_and_unit(result.get("title") or "")[1]
    return street, unit


def street_conflicts(address: str, result: dict) -> bool:
    """Reject gate: both name a street number and they differ (another building)."""
    want, _ = street_and_unit(address)
    got, _ = _result_street_and_unit(result)
    return bool(want and got and want != got)


def unit_mismatch(address: str, result: dict) -> str:
    """Why the result may be a different unit than the one asked for, or ""."""
    _, want = street_and_unit(address)
    if not want:
        return ""
    _, got = _result_street_and_unit(result)
    if got == want:
        return ""
    if got:
        return f"Asked for Unit {want}, but the best listing found is Unit {got} at the same street address."
    return f"Asked for Unit {want}, but the listing found does not say which unit it is."


# ── Result parser ────────────────────────────────────────────────────

_GUESTS_STATED = re.compile(
    r"(?:sleeps|accommodates|up to|max(?:imum)?(?: of)?)\s*(\d{1,2})\b"
    r"|\b(\d{1,2})\s*(?:guests|people|persons)\b", re.I)


def _stated_guests(raw: dict) -> Optional[int]:
    """The extracted guest count, only when the page's own text states it.

    Firecrawl's extractor fills every schema field it can. A for-sale Zillow
    listing says nothing about guests, and it returned "11" for 393 Essex St
    anyway (2026-09-30). A number the listing does not state is a guess, and
    guesses become the comp filter; without one the run asks the user."""
    n = _coerce_int(raw.get("max_guests"))
    if not n:
        return None
    text = " ".join(str(raw.get(k) or "") for k in ("title", "description"))
    stated = {int(a or b) for a, b in _GUESTS_STATED.findall(text)}
    return n if n in stated else None


def _coerce_int(v) -> Optional[int]:
    if v is None:
        return None
    try:
        return int(float(str(v).replace(",", "")))
    except (TypeError, ValueError):
        return None


def _coerce_float(v) -> Optional[float]:
    if v is None:
        return None
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


# ── Hero photo selection ─────────────────────────────────────────────
#
# Firecrawl's LLM extraction is asked for "the main property photo" and is not
# deterministic: the same Zillow listing gave a Google Static Maps tile on one
# run and a 576px living-room shot on another (1131 Tanrac Trl, 2026-09-25).
# The page's og:image is deterministic, and on the big listing portals it IS
# the listing's primary photo. It comes back in the metadata of the same
# Firecrawl response, so preferring it costs nothing.

# Portals whose og:image is the listing's primary photo. Zillow and
# Realtor.com verified live 2026-09-25; Redfin and realtor.ca are the other
# portals the sanity gate already trusts. On agent and brokerage sites
# og:image is often a site-wide banner (seen: sierrastatic "hero_caspian"),
# so theirs is never used.
_PORTAL_PHOTO_HOSTS = (
    "photos.zillowstatic.com",
    "rdcpix.com",
    "cdn-redfin.com",
    "cdn.realtor.ca",
)

# Anything matching these is not a photo of the property.
_NOT_A_PHOTO = (
    "/maps/api/staticmap", "maps.gstatic.com", "api.mapbox.com",
    "/static/images/", "logo", "favicon", "/icons/", "share_thumbnail",
    "sprite", "placeholder", "no-photo", "nophoto", "thmb_",
)
_NOT_A_PHOTO_EXT = (".svg", ".gif", ".ico")

_STREET_VIEW = "/maps/api/streetview"

# Zillow serves every gallery photo at several sizes under one hash.
# cc_ft_1536 is the size Zillow itself uses for og:image.
_ZILLOW_PHOTO = re.compile(
    r"^(https://photos\.zillowstatic\.com/fp/[0-9a-f]+)-[A-Za-z0-9_]+\.(?:jpe?g|webp)$"
)


def _host(url: str) -> str:
    return url.split("://", 1)[-1].split("/", 1)[0].lower()


def _is_photo_url(url: str) -> bool:
    if not url.startswith(("https://", "http://")):
        return False
    low = url.lower()
    path = low.split("?", 1)[0]
    if path.endswith(_NOT_A_PHOTO_EXT):
        return False
    return not any(marker in low for marker in _NOT_A_PHOTO)


# Realtor.com encodes the size in the name: ...od-w640_h480.jpg. w1536_h1152
# resolved on the Gatlinburg listing (w640 through w2048 all did).
_RDC_PHOTO = re.compile(
    r"^(https://[a-z0-9.]*rdcpix\.com/.+?)-w\d+_h\d+\.(?:jpe?g|webp)$"
)


def full_size_photo(url: str) -> str:
    """A 1536px-wide variant of a Zillow or Realtor.com photo; other URLs
    unchanged. Callers confirm the variant resolves (confirm_hero_variant)."""
    m = _ZILLOW_PHOTO.match(url)
    if m:
        return f"{m.group(1)}-cc_ft_1536.jpg"
    m = _RDC_PHOTO.match(url)
    if m:
        return f"{m.group(1)}-w1536_h1152.jpg"
    return url


def pick_hero_image(extracted: Optional[str], metadata: Optional[dict] = None) -> str:
    """Choose the subject's hero photo, or "" when nothing is a real photo.

    Order: a listing portal's own og:image, then the LLM-extracted URL, then
    Street View as a last resort (a real photo of the house, just a poor one).
    Maps, logos and site-wide images are never returned. Zillow photos are
    requested at full size.
    """
    return full_size_photo(_pick_hero_source(extracted, metadata))


def _pick_hero_source(extracted: Optional[str], metadata: Optional[dict] = None) -> str:
    """pick_hero_image before the size upgrade."""
    meta = metadata or {}
    og = (meta.get("ogImage") or meta.get("og:image") or "").strip()
    extracted = (extracted or "").strip()

    ordered: list[str] = []
    if og and any(h in _host(og) for h in _PORTAL_PHOTO_HOSTS):
        ordered.append(og)
    ordered.append(extracted)

    photos = [u for u in ordered if u and _is_photo_url(u)]
    photos.sort(key=lambda u: _STREET_VIEW in u.lower())  # stable: Street View last
    return photos[0] if photos else ""


async def _image_resolves(url: str) -> bool:
    """True when the URL answers 200 with an image content type."""
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            resp = await client.head(url)
    except httpx.HTTPError:
        return False
    return (resp.status_code == 200
            and resp.headers.get("content-type", "").startswith("image/"))


async def confirm_hero_variant(chosen: str, original: str) -> str:
    """Keep an upsized variant only if it actually resolves.

    The upsize is inferred from Zillow's URL scheme (verified on one listing,
    five sizes). If a listing lacks that size, Phase A's liveness check would
    block the whole report over a cosmetic upgrade; fall back instead.
    """
    if not chosen or chosen == original:
        return chosen
    return chosen if await _image_resolves(chosen) else original


async def resolved_hero(extracted: Optional[str], metadata: Optional[dict] = None) -> str:
    """pick_hero_image, keeping the size upgrade only when it resolves."""
    source = _pick_hero_source(extracted, metadata)
    return await confirm_hero_variant(full_size_photo(source), source)


# A features list sometimes carries the listing's own "none" answers
# ("Pool: None", "Spa: Not listed"). Read as text they say "pool" and "spa",
# which would make the subject REQUIRE the very feature it lacks.
_NONE_FEATURE = re.compile(r"\b(?:none|not\s+(?:listed|included|available)|n/?a|no)\b", re.I)


def _clean_features(raw) -> list[str]:
    """Scraped feature strings the property actually has."""
    out: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        text = str(item or "").strip()
        if text and not _NONE_FEATURE.search(text):
            out.append(text)
    return out


# A portal's page title ends the address at " - 10394991 | REALTOR.ca",
# " | MLS #123 | Zillow" and the like.
_TITLE_TAIL = re.compile(r"\s+[-|–—]\s+")


def complete_address(address: str, market: str = "", metadata: Optional[dict] = None) -> str:
    """The extracted address with its town, so AirROI can find it.

    Firecrawl's extraction sometimes returns only the street: realtor.ca gave
    "5050 VALLEY Drive Unit# 2" on one run and the full address on the next
    (2026-10-22), and AirROI answers a bare street with "No results found".
    The page title carries the whole address on realtor.ca, Zillow and Redfin
    ("For sale: 5050 VALLEY Drive Unit# 2, Sun Peaks, British Columbia V0E5N0
    - 10394991 | REALTOR.ca"), so take it from there; failing that, add the
    extracted town. An address that already has a comma is left alone.
    """
    address = (address or "").strip()
    if not address or "," in address:
        return address
    for key in ("ogTitle", "og:title", "title"):
        title = (metadata or {}).get(key)
        if isinstance(title, list):
            title = title[0] if title else ""
        if not isinstance(title, str):
            continue
        start = title.lower().find(address.lower())
        if start < 0:
            continue
        found = _TITLE_TAIL.split(title[start:], maxsplit=1)[0].strip(" ,.")
        if "," in found:
            return found
    market = (market or "").strip()
    if market and _norm(market) not in _norm(address):
        return f"{address}, {market}"
    return address


def _parse_firecrawl_result(
    raw: dict, source_url: str, metadata: Optional[dict] = None,
) -> dict:
    """Normalize a Firecrawl JSON extraction result into the standard
    property dict shape that agent.py expects (same keys as old MLS scraper).

    `metadata` is the page metadata from the same Firecrawl response; its
    og:image outranks the extracted hero on listing portals, and its title
    completes an address extracted without its town.
    """
    return {
        "hero_image_url": pick_hero_image(raw.get("hero_image_url"), metadata),
        "bedrooms":       _coerce_int(raw.get("bedrooms")),
        "bathrooms":      _coerce_float(raw.get("bathrooms")),
        "sqft":           _coerce_int(raw.get("sqft")),
        "max_guests":     _stated_guests(raw),
        "property_type":  raw.get("property_type") or "Property",
        "listing_url":    source_url,
        "raw_address":    complete_address(raw.get("address"), raw.get("market"), metadata),
        "title":          raw.get("title") or "",
        "description":    raw.get("description") or "",
        "market":         raw.get("market") or "",
        "price":          _coerce_float(raw.get("price")),
        "features":       _clean_features(raw.get("features")),
    }


# Firecrawl retries: 429/5xx and connect failures, twice. A read timeout is not
# retried: Firecrawl was still working, so a second call burns 180s and credits.
_ATTEMPTS = 3
_RETRY_DELAY = 2.0         # seconds; doubles each attempt
_RETRY_AFTER_MAX = 10.0
_RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})

# Each fallback attempt is a full Firecrawl scrape (up to 180s), so the
# locality-aware retry loop is capped rather than walking all 8 hits.
_MAX_FALLBACK_SCRAPES = 3


# ── Firecrawl HTTP helpers ───────────────────────────────────────────

async def _firecrawl_post(endpoint: str, body: dict) -> dict:
    """POST to Firecrawl REST API with auth."""
    config.ensure_firecrawl_configured()
    url = config.FIRECRAWL_BASE_URL.rstrip("/") + endpoint
    headers = {
        "Authorization": f"Bearer {config.FIRECRAWL_API_KEY}",
        "Content-Type": "application/json",
    }
    for attempt in range(_ATTEMPTS):
        last = attempt == _ATTEMPTS - 1
        try:
            async with httpx.AsyncClient(timeout=180) as client:
                resp = await client.post(url, json=body, headers=headers)
        except httpx.ReadTimeout:
            print(f"[firecrawl] {endpoint} timed out after 180s", file=sys.stderr)
            return {}
        except httpx.HTTPError as e:
            if not last:
                await asyncio.sleep(_RETRY_DELAY * 2 ** attempt)
                continue
            print(f"[firecrawl] {endpoint} HTTP error: {e}", file=sys.stderr)
            return {}
        if resp.status_code in _RETRY_STATUSES and not last:
            try:
                delay = min(float(resp.headers["Retry-After"]), _RETRY_AFTER_MAX)
            except (KeyError, ValueError):
                delay = _RETRY_DELAY * 2 ** attempt
            await asyncio.sleep(delay)
            continue
        if resp.status_code >= 400:
            kit.check_key_status("Firecrawl", resp.status_code)   # before the body is printed
            body = kit.redact(resp.text, config.FIRECRAWL_API_KEY)[:300]   # redact, then cut
            print(f"[firecrawl] {endpoint} returned {resp.status_code}: {body}", file=sys.stderr)
            return {}
        try:
            data = resp.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}
    return {}


def _result_rows(data: dict) -> list[dict]:
    """The dict rows of a v2 /search response (data.web); anything else is dropped."""
    payload = data.get("data")
    rows = payload.get("web") if isinstance(payload, dict) else payload
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


# ── Public: scrape any listing URL ───────────────────────────────────

async def scrape_listing_url(url: str, expect_locality: str = "") -> Optional[dict]:
    """Scrape a property listing page and extract structured data.

    Works with any real estate site — Zillow, Redfin, realtor.ca, VRBO,
    Twiddy, Homes.com, etc. Uses Firecrawl's JSON extraction with an
    LLM prompt to pull property details regardless of site structure.

    Returns a normalized property dict or None on failure.
    """
    print(f"[Search] Scraping listing: {url[:80]}...")

    body = {
        "url": url,
        "formats": [{
            "type": "json",
            "prompt": (
                "Extract the property listing details from this real estate page. "
                "Find the street address, number of bedrooms, bathrooms, square footage, "
                "property type, description, the main/hero property photo URL, "
                "the city/town name, the listing price if shown, and every feature "
                "the property has from its features and details sections. "
                "For the hero image, find the largest/main property photo URL (not a logo or icon)."
            ),
            "schema": PROPERTY_SCHEMA,
        }],
        "waitFor": 5000,
    }

    data = await _firecrawl_post("/scrape", body)
    payload = data.get("data")
    if not isinstance(payload, dict):
        payload = {}
    json_data = payload.get("json")
    if not json_data or not isinstance(json_data, dict):
        print(f"[Search] No structured data extracted from {url[:60]}", file=sys.stderr)
        return None

    metadata = payload.get("metadata")
    result = _parse_firecrawl_result(json_data, url, metadata)
    result["hero_image_url"] = await resolved_hero(json_data.get("hero_image_url"), metadata)

    # Require at least a hero image or bedrooms to consider this a real result
    if not result["hero_image_url"] and not result["bedrooms"]:
        print(f"[Search] Extraction returned no usable data from {url[:60]}", file=sys.stderr)
        return None

    # When we got here from an address search, the page must be in the town
    # that was asked for. A rich extraction for the wrong city is worse than
    # no result: the whole report gets built for the wrong property.
    if expect_locality and not locality_agrees(expect_locality, result):
        print(f"[Search] Rejected {url[:60]} — extracted "
              f"{result['raw_address'] or result['market']!r}, expected "
              f"{expect_locality!r}", file=sys.stderr)
        return None

    print(f"[Search] Extracted: {result.get('title', '')[:50]} / "
          f"{result['bedrooms']}BR / {result['bathrooms']}BA / "
          f"Hero: {'yes' if result['hero_image_url'] else 'no'}")
    return result


# ── Public: search for a property by address ─────────────────────────

async def search_for_property(address: str) -> Optional[dict]:
    """Search the web for a property listing matching the address.

    Searches across real estate sites (Zillow, Redfin, realtor.ca, Homes.com,
    VRBO, etc.), finds the best listing URL, and scrapes it for property data.

    Returns a normalized property dict or None if no listing found.
    """
    print(f"[Search] Searching for: {address}")

    search_body = {
        "query": f"{address} property listing",
        "limit": 8,
        "scrapeOptions": {
            "formats": [{
                "type": "json",
                "prompt": (
                    "Extract the property listing details from this page. "
                    "Find the street address, bedrooms, bathrooms, square footage, "
                    "property type, description, the main property photo URL, "
                    "the city/town name, price, and every feature the property has "
                    "from its features and details sections."
                ),
                "schema": PROPERTY_SCHEMA,
            }],
        },
    }

    data = await _firecrawl_post("/search", search_body)
    results = _result_rows(data)

    if not results:
        print(f"[Search] No search results for: {address}", file=sys.stderr)
        return None

    # The town the caller actually asked about. Everything below treats this
    # as a first-class ranking term — extraction richness alone will happily
    # pick a better-documented property in the next town over.
    want_city = query_locality(address)
    if want_city:
        print(f"[Search] Requiring locality: {want_city}")

    # Score results: prefer ones that extracted property data (bedrooms, hero image)
    best: Optional[dict] = None
    best_score = -1

    for r in results:
        json_data = r.get("json")
        r_url = r.get("url") or ""
        if not json_data or not isinstance(json_data, dict):
            continue

        # Another building: never the subject, however rich the page.
        if street_conflicts(address, json_data):
            continue

        score = 0
        # The street number and unit asked for. The unit outweighs the whole
        # extraction-richness + domain budget below (12), so the right unit's
        # thin page beats a better-documented neighbour: a page with gaps asks
        # for --beds etc., a wrong unit silently prices someone else's condo.
        want_street, want_unit = street_and_unit(address)
        got_street, got_unit = _result_street_and_unit(json_data)
        if want_street and got_street == want_street:
            score += 4
        if want_unit and got_unit == want_unit:
            score += 13
        if json_data.get("bedrooms"):
            score += 3
        if pick_hero_image(json_data.get("hero_image_url"), r.get("metadata")):
            score += 3
        if json_data.get("bathrooms"):
            score += 2
        if json_data.get("sqft"):
            score += 1
        if json_data.get("description"):
            score += 1

        # Boost real estate domains
        real_estate_domains = [
            "zillow.com", "redfin.com", "realtor.ca", "realtor.com",
            "homes.com", "vrbo.com", "twiddy.com", "trulia.com",
            "coldwellbanker.com", "century21.com", "remax.com",
        ]
        if any(d in r_url.lower() for d in real_estate_domains):
            score += 2

        # Locality agreement. Weighted above the whole extraction-richness
        # budget so a correct-town result outranks a richer wrong-town one.
        score += _locality_score(
            want_city,
            json_data.get("address") or "",
            json_data.get("market") or "",
            json_data.get("title") or "",
        )

        if score > best_score:
            best_score = score
            best = {"json": json_data, "url": r_url, "metadata": r.get("metadata")}

    if best is not None and want_city:
        # Hard reject: never return a property from a town nobody asked about.
        candidate = _parse_firecrawl_result(best["json"], best["url"])
        if not locality_agrees(want_city, candidate):
            print(f"[Search] Best extraction is in "
                  f"{candidate['market'] or candidate['raw_address']!r}, not "
                  f"{want_city!r} — discarding.", file=sys.stderr)
            best = None
            best_score = -1

    if not best or best_score < 3:
        print(f"[Search] No quality listing found for: {address}", file=sys.stderr)

        # Fallback: scrape the top search result that is not already known to
        # be in the wrong town, and re-check the locality after scraping.
        # Capped — each attempt is a full Firecrawl scrape (up to 180s).
        attempts = 0
        for r in results:
            if attempts >= _MAX_FALLBACK_SCRAPES:
                break
            top_url = r.get("url") or ""
            if not top_url:
                continue
            jd = r.get("json") if isinstance(r.get("json"), dict) else {}
            if want_city and jd and not locality_agrees(
                want_city, _parse_firecrawl_result(jd, top_url)
            ):
                continue
            if jd and street_conflicts(address, jd):
                continue
            attempts += 1
            print(f"[Search] Trying top result as fallback: {top_url[:60]}")
            scraped = await scrape_listing_url(top_url, expect_locality=want_city)
            if scraped and street_conflicts(address, scraped):
                print(f"[Search] {top_url[:60]} is a different street number — discarding.",
                      file=sys.stderr)
                continue
            if scraped:
                scraped["unit_mismatch"] = unit_mismatch(address, scraped)
                return scraped
        return None

    result = _parse_firecrawl_result(best["json"], best["url"], best["metadata"])
    result["hero_image_url"] = await resolved_hero(
        best["json"].get("hero_image_url"), best["metadata"])
    result["unit_mismatch"] = unit_mismatch(address, result)

    print(f"[Search] Best match: {best['url'][:60]}")
    print(f"         {result.get('title', '')[:50]} / "
          f"{result['bedrooms']}BR / {result['bathrooms']}BA / "
          f"Hero: {'yes' if result['hero_image_url'] else 'no'}")
    return result


# ── Public: search for hero image only ───────────────────────────────

async def search_hero_image(address: str, accept=None) -> Optional[str]:
    """Last-resort search for just a property photo when no listing was found.

    Searches for the address + 'property photo' and returns the first
    relevant image URL found. `accept(url)` filters candidates, so a caller
    can insist on a photo the report's trusted-host gate will take.
    """
    print(f"[Search] Searching for hero image: {address}")

    body = {
        "query": f"{address} property photo exterior",
        "limit": 5,
        "scrapeOptions": {
            "formats": [{
                "type": "json",
                "prompt": "Find the main property/house photo URL from this page. Return the largest exterior photo of the property.",
                "schema": {
                    "type": "object",
                    "properties": {
                        "hero_image_url": {"type": "string", "description": "URL of the main property photo"},
                    },
                },
            }],
        },
    }

    data = await _firecrawl_post("/search", body)
    for r in _result_rows(data):
        json_data = r.get("json") if isinstance(r.get("json"), dict) else {}
        img = await resolved_hero(json_data.get("hero_image_url"), r.get("metadata"))
        if img and accept is not None and not accept(img):
            continue
        if img:
            print(f"[Search] Found hero image: {img[:80]}")
            return img

    print(f"[Search] No hero image found for: {address}", file=sys.stderr)
    return None


# ── CLI smoke test ───────────────────────────────────────────────────

async def _smoke_test():
    """Manual smoke test: `python -m scrapers.property_search`."""

    print("[smoke] Search for property by address...")
    result = await search_for_property("102 Duck Landing Ln, Duck NC 27949")
    if result:
        for k, v in result.items():
            if isinstance(v, str) and len(v) > 80:
                v = v[:80] + "..."
            print(f"  {k}: {v}")
    else:
        print("  No result found.")


if __name__ == "__main__":
    import asyncio
    asyncio.run(_smoke_test())
