"""
lead_scraper.py — Area-accurate business lead scraper using direct Google
Maps browser automation (Playwright).

IMPORTANT — read before using at scale:
  Automating scraping of Google Maps directly is against Google's Terms of
  Service. This is provided for personal/testing use as requested. Expect:
    - Possible IP-level rate limiting or temporary blocks from Google if run
      too frequently or at high volume.
    - Breakage whenever Google changes their page structure (selectors below
      will need updating periodically).
  Do not present this as a client deliverable without being upfront with
  them about this risk.

Strict area accuracy:
  1. Geocode the area via Nominatim -> real boundary polygon.
  2. Grid-search tiles ONLY within that area's bounding box.
  3. For each tile, search Google Maps directly via a real browser.
  4. Visit each result to extract phone/website/rating/address/coordinates.
  5. Keep ONLY results whose coordinates fall inside the real polygon
     (boundary_geom.covers(...)) — hard filter, guarantees no other-area
     results leak in. If Nominatim can't return a polygon, we refuse to
     silently fall back to a loose bounding box — see STRICT_MODE below.
  6. Dedupe by place URL, sort by distance, trim to target count.

Category vs keyword:
  category = high-level type used to build the Google Maps search query
             (e.g. "hospital")
  keyword  = optional refinement/specialty appended to the category
             (e.g. "gynecologist", "orthopedic") — comma-separated for
             multiple. Leave blank to search the category alone.

  Multiple keywords are OR'd together, not AND'd: a listing only needs to
  match ONE of the given keywords/specialties to be kept, not all of them
  at once. Requiring all of them simultaneously would (and did) produce
  zero results for any real search.

Category/keyword post-filtering:
  Google Maps' own on-page "category" text (e.g. "Multispeciality hospital")
  is scraped from a CSS selector that changes whenever Google tweaks its
  page. When that selector fails, the field comes back empty — and an
  earlier version of this file treated an empty category field as "this is
  the wrong type of business" and silently rejected EVERY result, which is
  why category="restaurant" (and multi-keyword hospital searches) returned
  blank sheets. This version no longer hard-rejects on that field: we trust
  the Google Maps search term itself to have already filtered by business
  type, and only use scraped text as an optional soft signal, never as a
  reason to throw a result away outright.

Install once:
    pip install playwright requests shapely
    playwright install chromium
"""

import re
import json
import time
import asyncio
import zipfile
from datetime import datetime
from html import escape, unescape
from pathlib import Path
from urllib.parse import urljoin, urlparse
import requests
from math import cos, radians
from shapely.geometry import shape, Point
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError


NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_USER_AGENT = "leadgen-app (prathamupadhyay9727@gmail.com)"  # replace with a real contact
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.openstreetmap.ru/api/interpreter",
]
MAX_CONCURRENT_DETAIL_TABS = 6
MAX_TILE_WORKERS = 2
MAX_URLS_PER_TILE = 90
DETAIL_PAGE_TIMEOUT_MS = 15000
DETAIL_SELECTOR_TIMEOUT_MS = 2500
DEFAULT_GRID_TILE_KM = 2.5
MIN_GRID_SIZE = 3
MAX_GRID_SIZE = 6

# Domains used to detect social media links on a business's own website.
# Each entry: (column name in the Excel output, list of domain substrings
# that identify that platform).
SOCIAL_PLATFORMS = [
    ("facebook", ["facebook.com", "fb.com"]),
    ("instagram", ["instagram.com"]),
    ("twitter_x", ["twitter.com", "x.com"]),
    ("linkedin", ["linkedin.com"]),
    ("youtube", ["youtube.com", "youtu.be"]),
    ("whatsapp", ["wa.me", "api.whatsapp.com", "whatsapp.com/send"]),
]
SOCIAL_PAGE_TIMEOUT_MS = 12000
MAX_CONCURRENT_SOCIAL_TABS = 6

# Email domains that show up in a page's HTML/JS but are never the
# business's own contact address (analytics/CDN/placeholder services,
# plus common template placeholder addresses) — filtered out so they
# don't get picked as "the" email over a real one, or at all if it's
# the only match found.
EMAIL_DOMAIN_BLOCKLIST = {
    "example.com", "sentry.io", "wixpress.com", "godaddy.com",
    "cloudflare.com", "schema.org", "w3.org", "google.com",
    "googleapis.com", "gstatic.com", "yourdomain.com",
}

CACHE_DIR = Path(".cache")
PLACE_DETAIL_CACHE_FILE = CACHE_DIR / "place_details.json"
WEBSITE_SOCIAL_CACHE_FILE = CACHE_DIR / "website_socials.json"
QUERY_CACHE_FILE = CACHE_DIR / "query_results.json"
_PLACE_DETAIL_CACHE = {}
_WEBSITE_SOCIAL_CACHE = {}
_QUERY_CACHE = {}
_cache_loaded = False

QUERY_CACHE_TTL = 60 * 60
PLACE_DETAIL_CACHE_TTL = 24 * 60 * 60
WEBSITE_SOCIAL_CACHE_TTL = 7 * 24 * 60 * 60

# If True: refuse to proceed when NEITHER Nominatim NOR Overpass can return a
# real boundary polygon for the area. Set False to accept an approximate
# bounding-box as a last resort.
STRICT_MODE = False

# Radius (meters) to search around the area's Nominatim centroid when
# looking up its real boundary shape via Overpass.
OVERPASS_SEARCH_RADIUS_M = 6000

# Half-width (in degrees) of the fallback square drawn around the area's
# center point, used ONLY if BOTH Nominatim and Overpass fail to return a
# real polygon. ~0.02 deg is roughly 2.2km, so the box is ~4.4km x 4.4km —
# wide enough to cover a typical Ahmedabad locality without missing real
# results near the edges (a true polygon would still be more accurate).
FALLBACK_BOX_PAD_DEG = 0.02


def _normalize_cache_key(url):
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    parsed = urlparse(url.strip().lower())
    normalized = parsed._replace(query="", fragment="").geturl()
    return normalized


def _normalize_query_key(category, keyword, area, city, state, country, target_count, grid_size=None):
    parts = [category, keyword, area, city, state, country, str(target_count), str(grid_size or "")]
    normalized = "|".join(re.sub(r"\s+", " ", str(p or "").strip().lower()) for p in parts)
    return normalized


def _load_cache():
    global _PLACE_DETAIL_CACHE, _WEBSITE_SOCIAL_CACHE, _QUERY_CACHE, _cache_loaded
    CACHE_DIR.mkdir(exist_ok=True)
    if PLACE_DETAIL_CACHE_FILE.exists():
        try:
            with PLACE_DETAIL_CACHE_FILE.open("r", encoding="utf-8") as f:
                _PLACE_DETAIL_CACHE = json.load(f)
        except Exception:
            _PLACE_DETAIL_CACHE = {}
    if WEBSITE_SOCIAL_CACHE_FILE.exists():
        try:
            with WEBSITE_SOCIAL_CACHE_FILE.open("r", encoding="utf-8") as f:
                _WEBSITE_SOCIAL_CACHE = json.load(f)
        except Exception:
            _WEBSITE_SOCIAL_CACHE = {}
    if QUERY_CACHE_FILE.exists():
        try:
            with QUERY_CACHE_FILE.open("r", encoding="utf-8") as f:
                _QUERY_CACHE = json.load(f)
        except Exception:
            _QUERY_CACHE = {}
    _cache_loaded = True


def _save_cache():
    try:
        CACHE_DIR.mkdir(exist_ok=True)
        with PLACE_DETAIL_CACHE_FILE.open("w", encoding="utf-8") as f:
            json.dump(_PLACE_DETAIL_CACHE, f)
        with WEBSITE_SOCIAL_CACHE_FILE.open("w", encoding="utf-8") as f:
            json.dump(_WEBSITE_SOCIAL_CACHE, f)
        with QUERY_CACHE_FILE.open("w", encoding="utf-8") as f:
            json.dump(_QUERY_CACHE, f)
    except Exception:
        pass


def _ensure_cache_loaded():
    global _cache_loaded
    if not _cache_loaded:
        _load_cache()


def _is_cache_fresh(timestamp, ttl):
    if not timestamp:
        return False
    try:
        return (time.time() - float(timestamp)) <= ttl
    except Exception:
        return False


def _cache_entry(value):
    return {"data": value, "ts": time.time()}


def _unpack_cache_entry(entry, ttl):
    if isinstance(entry, dict) and "data" in entry and "ts" in entry:
        return entry["data"], _is_cache_fresh(entry.get("ts"), ttl)
    return entry, True


class AreaNotFoundError(Exception):
    pass


class NoPolygonForAreaError(Exception):
    pass


# ---------------- Geocoding / boundary ----------------

def _post_overpass(query, timeout):
    last_error = None
    for url in OVERPASS_URLS:
        try:
            resp = requests.post(
                url,
                data={"data": query},
                headers={"User-Agent": NOMINATIM_USER_AGENT},
                timeout=timeout,
            )
            resp.raise_for_status()
            return resp
        except Exception as e:
            last_error = e
    if last_error:
        raise last_error
    raise RuntimeError("No Overpass endpoints configured")


def _fetch_boundary_via_overpass(area_name, centroid_lat, centroid_lng,
                                   radius_m=OVERPASS_SEARCH_RADIUS_M):
    """
    Looks up a real boundary polygon for a locality via the Overpass API —
    a richer OSM data source than Nominatim's search endpoint, which often
    has boundaries for small localities (like Nikol) that Nominatim's
    search misses. Returns a shapely Polygon/MultiPolygon, or None if
    nothing usable was found.
    """
    query = f"""
    [out:json][timeout:25];
    (
      way["name"="{area_name}"](around:{radius_m},{centroid_lat},{centroid_lng});
      relation["name"="{area_name}"]["boundary"](around:{radius_m},{centroid_lat},{centroid_lng});
      relation["name"="{area_name}"]["place"](around:{radius_m},{centroid_lat},{centroid_lng});
      way["name"="{area_name}"]["place"](around:{radius_m},{centroid_lat},{centroid_lng});
    );
    out body geom;
    """
    try:
        resp = _post_overpass(query, timeout=40)
        resp.raise_for_status()
        elements = resp.json().get("elements", [])
    except Exception:
        return None

    if not elements:
        return None

    from shapely.geometry import Polygon, LineString
    from shapely.ops import linemerge, polygonize

    lines = []
    direct_polygons = []

    for el in elements:
        if el.get("type") == "way" and el.get("geometry"):
            coords = [(pt["lon"], pt["lat"]) for pt in el["geometry"]]
            if len(coords) >= 4 and coords[0] == coords[-1]:
                try:
                    direct_polygons.append(Polygon(coords))
                except Exception:
                    pass
            elif len(coords) >= 2:
                lines.append(LineString(coords))

        elif el.get("type") == "relation" and el.get("members"):
            for member in el["members"]:
                if member.get("role") == "outer" and member.get("geometry"):
                    coords = [(pt["lon"], pt["lat"]) for pt in member["geometry"]]
                    if len(coords) >= 4 and coords[0] == coords[-1]:
                        try:
                            direct_polygons.append(Polygon(coords))
                        except Exception:
                            pass
                    elif len(coords) >= 2:
                        lines.append(LineString(coords))

    candidate_polygons = list(direct_polygons)
    if lines:
        try:
            merged = linemerge(lines)
            candidate_polygons += list(polygonize(merged))
        except Exception:
            pass

    if not candidate_polygons:
        return None

    best = max(candidate_polygons, key=lambda p: p.area)
    if best.area <= 0:
        return None
    return best


def geocode_area(area, city, state, country):
    query_parts = [p for p in [area, city, state, country] if p]
    query = ", ".join(query_parts)

    resp = requests.get(
        NOMINATIM_URL,
        params={"q": query, "format": "json", "polygon_geojson": 1, "limit": 5},
        headers={"User-Agent": NOMINATIM_USER_AGENT},
        timeout=30,
    )
    resp.raise_for_status()
    results = resp.json()

    if not results:
        raise AreaNotFoundError(f"Could not geocode area: '{query}'")

    result = _best_area_result(results, area)
    lat, lng = float(result["lat"]), float(result["lon"])
    geojson = result.get("geojson")

    boundary_geom = None
    source = None

    if geojson and geojson.get("type") in ("Polygon", "MultiPolygon"):
        boundary_geom = shape(geojson)
        source = "Nominatim"

    if boundary_geom is None:
        print(f"  Nominatim had no polygon for '{query}' — checking Overpass API...")
        overpass_geom = _fetch_boundary_via_overpass(area, lat, lng)
        if overpass_geom is not None and overpass_geom.area > 0:
            boundary_geom = overpass_geom
            source = "Overpass"
            print(f"  Found a real boundary via Overpass for '{area}'.")

    if boundary_geom is not None:
        min_lng, min_lat, max_lng, max_lat = boundary_geom.bounds
        bbox = (min_lat, min_lng, max_lat, max_lng)
        if _bbox_span_km(bbox) < 2.0:
            print(f"  Boundary from {source} looks too small for '{area}', using wider locality box.")
            pad_deg = FALLBACK_BOX_PAD_DEG
            bbox = (lat - pad_deg, lng - pad_deg, lat + pad_deg, lng + pad_deg)
            from shapely.geometry import box as _shapely_box
            min_lat, min_lng, max_lat, max_lng = bbox
            boundary_geom = _shapely_box(min_lng, min_lat, max_lng, max_lat)
        else:
            print(f"  Using boundary source: {source}.")
    else:
        if STRICT_MODE:
            raise NoPolygonForAreaError(
                f"Neither Nominatim nor Overpass returned a real boundary polygon "
                f"for '{query}'. Try a more specific area name, or set "
                f"STRICT_MODE = False to accept an approximate bounding-box "
                f"fallback (less accurate)."
            )
        pad_deg = FALLBACK_BOX_PAD_DEG
        bbox = (lat - pad_deg, lng - pad_deg, lat + pad_deg, lng + pad_deg)
        from shapely.geometry import box as _shapely_box
        min_lat, min_lng, max_lat, max_lng = bbox
        boundary_geom = _shapely_box(min_lng, min_lat, max_lng, max_lat)
        print(f"  NOTE: no real polygon found anywhere for '{query}' — using an "
              f"approximate ~{FALLBACK_BOX_PAD_DEG * 2 * 111:.1f}km box around "
              f"its center instead. This is a last resort and less accurate "
              f"than a real boundary.")

    return boundary_geom, lat, lng, bbox


def _best_area_result(results, area):
    preferred_types = {
        "neighbourhood", "suburb", "quarter", "residential",
        "village", "town", "city_district", "administrative",
    }
    area_norm = _normalize_text(area)

    def score(result):
        display_name = _normalize_text(result.get("display_name", ""))
        result_type = result.get("type", "")
        result_class = result.get("class", "")
        geojson_type = (result.get("geojson") or {}).get("type")
        has_polygon = int(geojson_type in ("Polygon", "MultiPolygon"))
        name_starts_area = int(display_name.startswith(area_norm))
        type_score = int(result_type in preferred_types)
        political_penalty = int(result_type == "political" or result_class == "boundary") * -2
        return (name_starts_area, has_polygon, type_score, political_penalty)

    return max(results, key=score)


def build_grid(bbox, grid_size):
    min_lat, min_lng, max_lat, max_lng = bbox
    lat_step = (max_lat - min_lat) / grid_size
    lng_step = (max_lng - min_lng) / grid_size
    tiles = []
    for i in range(grid_size):
        for j in range(grid_size):
            tiles.append((
                min_lat + (i + 0.5) * lat_step,
                min_lng + (j + 0.5) * lng_step,
            ))
    return tiles


def _normalize_text(value):
    return re.sub(r"\s+", " ", str(value or "").lower()).strip()


def _clean_text(value):
    text = re.sub(r"[\ue000-\uf8ff]", "", str(value or ""))
    return re.sub(r"\s+", " ", text).strip()


def _bbox_span_km(bbox):
    min_lat, min_lng, max_lat, max_lng = bbox
    mid_lat = (min_lat + max_lat) / 2
    height_km = (max_lat - min_lat) * 111.0
    width_km = (max_lng - min_lng) * 111.0 * cos(radians(mid_lat))
    return max(height_km, width_km)


def _haversine(lat1, lng1, lat2, lng2):
    from math import radians as rad, sin, atan2, sqrt
    R = 6371
    dlat = rad(lat2 - lat1)
    dlng = rad(lng2 - lng1)
    a = sin(dlat / 2) ** 2 + cos(rad(lat1)) * cos(rad(lat2)) * sin(dlng / 2) ** 2
    return round(R * 2 * atan2(sqrt(a), sqrt(1 - a)), 2)


def _build_search_terms(category, keyword):
    category = (category or "").strip()
    keyword = (keyword or "").strip()

    if not keyword:
        return _expanded_category_terms(category)

    keyword_list = [k.strip() for k in keyword.split(",") if k.strip()]
    if not keyword_list:
        return _expanded_category_terms(category)

    terms = []
    for kw in keyword_list:
        if kw.lower() == category.lower() or kw.lower() in category.lower():
            terms.extend(_expanded_category_terms(category))
        else:
            terms.append(f"{kw} {category}".strip())

    seen_terms = set()
    deduped = []
    for t in terms:
        key = t.lower()
        if key not in seen_terms:
            seen_terms.add(key)
            deduped.append(t)
    return deduped


def _expanded_category_terms(category):
    category_norm = _normalize_text(category)
    if category_norm in {"hospital", "hospitals"}:
        return [
            "hospital",
            "hospitals",
            "multispeciality hospital",
            "multi speciality hospital",
            "general hospital",
            "private hospital",
            "children hospital",
            "maternity hospital",
            "icu hospital",
            "medical hospital",
        ]
    return [category]


def _search_term_stages(search_terms):
    if len(search_terms) <= 3:
        return [search_terms]
    return [search_terms[:3], search_terms[3:]]


def _keyword_terms(keyword):
    return [_normalize_text(k) for k in (keyword or "").split(",") if k.strip()]


def _looks_like_requested_business(place, category, keyword):
    """
    Soft sanity filter — no longer a hard AND/blank-text trap.

    - Never rejects on an empty scraped category field (Google's selector
      is fragile and frequently returns nothing; treating "empty" as
      "wrong business" wiped out entire categories, e.g. restaurants).
    - If keywords are given, a listing only needs to match ONE of them
      (OR), not all simultaneously (the old AND logic guaranteed zero
      results whenever more than one keyword was supplied).
    - Only rejects a result outright if the title itself failed to scrape
      (a genuinely broken/empty listing), since that's not usable data
      regardless of category.
    """
    title = _normalize_text(place.get("title"))
    if not title:
        return False

    keyword_terms = _keyword_terms(keyword)
    if keyword_terms:
        text = _normalize_text(" ".join([
            place.get("title", ""),
            place.get("category", ""),
            place.get("address", ""),
        ]))
        if not any(term in text for term in keyword_terms):
            return False

    return True


def _dedupe_key_from_place(place):
    title = _normalize_text(place.get("title") or place.get("name"))
    address = _normalize_text(place.get("address"))
    if title and address:
        return f"{title}|{address[:60]}"
    if title:
        return title
    return place.get("placeId") or place.get("url") or ""


def _fetch_overpass_pois(category, keyword, boundary_geom, bbox, centroid_lat, centroid_lng):
    category_norm = _normalize_text(category)
    if category_norm not in {"hospital", "hospitals"}:
        return []

    min_lat, min_lng, max_lat, max_lng = bbox
    query = f"""
    [out:json][timeout:40];
    (
      node["amenity"="hospital"]({min_lat},{min_lng},{max_lat},{max_lng});
      way["amenity"="hospital"]({min_lat},{min_lng},{max_lat},{max_lng});
      relation["amenity"="hospital"]({min_lat},{min_lng},{max_lat},{max_lng});
      node["healthcare"="hospital"]({min_lat},{min_lng},{max_lat},{max_lng});
      way["healthcare"="hospital"]({min_lat},{min_lng},{max_lat},{max_lng});
      relation["healthcare"="hospital"]({min_lat},{min_lng},{max_lat},{max_lng});
    );
    out center tags;
    """
    try:
        resp = _post_overpass(query, timeout=60)
        resp.raise_for_status()
        elements = resp.json().get("elements", [])
    except Exception as e:
        print(f"  Overpass POI search failed, continuing with Google Maps only: {e}")
        return []

    leads = []
    for element in elements:
        tags = element.get("tags") or {}
        lat = element.get("lat") or (element.get("center") or {}).get("lat")
        lng = element.get("lon") or (element.get("center") or {}).get("lon")
        if lat is None or lng is None:
            continue

        lat = float(lat)
        lng = float(lng)
        if boundary_geom is not None and not boundary_geom.covers(Point(lng, lat)):
            continue

        address_parts = [
            tags.get("addr:housenumber"),
            tags.get("addr:street"),
            tags.get("addr:suburb"),
            tags.get("addr:city"),
            tags.get("addr:postcode"),
        ]
        address = ", ".join(part for part in address_parts if part)
        lead = {
            "title": tags.get("name") or tags.get("operator") or "Unnamed hospital",
            "address": address,
            "phone": tags.get("phone") or tags.get("contact:phone") or "",
            "website": tags.get("website") or tags.get("contact:website") or "",
            "category": tags.get("amenity") or tags.get("healthcare") or "hospital",
            "rating_text": "",
            "lat": lat,
            "lng": lng,
            "url": f"https://www.openstreetmap.org/{element.get('type')}/{element.get('id')}",
            "placeId": f"osm:{element.get('type')}:{element.get('id')}",
            "source": "OpenStreetMap",
            "_distance_from_centroid_km": _haversine(centroid_lat, centroid_lng, lat, lng),
        }
        lead.update(_empty_social_links())
        lead["lead_score"] = _compute_lead_score(lead)
        if _looks_like_requested_business(lead, category, keyword):
            leads.append(lead)

    return leads


def _empty_social_links():
    result = {name: "" for name, _domains in SOCIAL_PLATFORMS}
    result["email"] = ""
    return result


def _classify_social_url(href):
    href_lower = href.lower()
    for name, domains in SOCIAL_PLATFORMS:
        if any(domain in href_lower for domain in domains):
            return name
    return None


# Path fragments that mean a matched URL is a tracking pixel, share
# button, or embed widget rather than a link to the business's own
# profile — e.g. Meta Pixel's "facebook.com/tr?id=..." analytics beacon,
# which a raw-HTML regex scan for "facebook.com" would otherwise happily
# report back as if it were the business's Facebook page.
_SOCIAL_URL_JUNK_PATH_MARKERS = (
    "/tr?", "/tr/", "/plugins/", "/sharer", "/dialog/", "/badge",
    "/embed", "widget.js", "sdk.js",
)


def _clean_scraped_social_url(url):
    """
    Regex scans of raw HTML/JS occasionally grab a URL with trailing
    escape-artifact characters still attached (e.g. a JS string literal's
    closing backslash-quote), and sometimes grab tracker/widget endpoints
    that merely mention a social domain rather than link to the actual
    business profile. Returns "" to discard the match entirely, otherwise
    the trimmed URL.
    """
    cleaned = unescape(url).rstrip("\\\"').,;")
    lowered = cleaned.lower()
    if any(marker in lowered for marker in _SOCIAL_URL_JUNK_PATH_MARKERS):
        return ""
    return cleaned


async def _extract_social_links_from_website(page, website_url):
    """
    Visits a business's own website and scans it for known social media
    links using THREE methods (most sites only expose links via 1-2 of
    these, so combining all three catches far more real matches):
      1. JSON-LD structured data (many sites embed a "sameAs": [...] array
         listing their official social profiles — very reliable when present).
      2. All <a href> elements on the page (the obvious/common case).
      3. A regex scan of the raw page HTML for social domain URLs — this
         catches links embedded in onclick handlers, data-attributes, or
         JS-rendered widgets that aren't plain <a href> tags, which is a
         common reason links get missed on the anchor-only approach.
    Returns a dict like {"facebook": "...", "instagram": "", ...}.
    """
    result = _empty_social_links()
    if not website_url:
        return result, False

    if not website_url.startswith(("http://", "https://")):
        website_url = "https://" + website_url

    try:
        await page.goto(website_url, wait_until="domcontentloaded", timeout=SOCIAL_PAGE_TIMEOUT_MS)
        # Give JS-rendered sites (React/Wix/Squarespace, etc.) a moment to
        # finish injecting header/footer content before we scan it.
        try:
            await page.wait_for_load_state("networkidle", timeout=4000)
        except Exception:
            pass
        # Social icons/emails often live in the footer, which many page
        # builders (Wix/Squarespace/WordPress theme builders) only render
        # once it scrolls into view. Scroll to the bottom to force it in.
        try:
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        except Exception:
            pass
        await asyncio.sleep(0.8)

        found_urls = set()
        found_emails = set()

        # Method 1: JSON-LD "sameAs" arrays and embedded email values
        try:
            ld_scripts = await page.locator('script[type="application/ld+json"]').all_inner_texts()
            for raw in ld_scripts:
                for match in re.findall(r'"sameAs"\s*:\s*\[([^\]]*)\]', raw):
                    for url_match in re.findall(r'"(https?://[^"]+)"', match):
                        found_urls.add(url_match)
                for email_match in re.findall(r'"email"\s*:\s*"([^"]+)"', raw):
                    found_emails.add(email_match)
        except Exception:
            pass

        # Method 2: anchor hrefs
        try:
            anchors = await page.locator("a[href]").all()
            for a in anchors[:400]:
                try:
                    href = await a.get_attribute("href", timeout=300)
                    if href:
                        found_urls.add(href)
                        if href.startswith("mailto:"):
                            found_emails.add(href[len("mailto:"):].split("?")[0])
                except Exception:
                    continue
        except Exception:
            pass

        # Method 3: raw HTML regex scan (catches JS/data-attribute links,
        # and protocol-relative "//domain.com/..." links some themes emit)
        try:
            html = await page.content()
            for name, domains in SOCIAL_PLATFORMS:
                for domain in domains:
                    for m in re.findall(
                        r'https?://[^\s"\'<>]*' + re.escape(domain) + r'[^\s"\'<>]*',
                        html,
                    ):
                        found_urls.add(m)
                    for m in re.findall(
                        r'(?<!:)//[^\s"\'<>]*' + re.escape(domain) + r'[^\s"\'<>]*',
                        html,
                    ):
                        found_urls.add("https:" + m)

            # Plain-text emails printed directly on the page (very common
            # on small-business sites that skip mailto: links entirely).
            for email_match in re.findall(
                r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', html
            ):
                found_emails.add(email_match)
        except Exception:
            pass

        # Method 4: follow common contact page links if no email is found yet
        if not found_emails:
            contact_paths = ["contact", "contact-us", "contactus", "about", "about-us"]
            try:
                anchors = await page.locator("a[href]").all()
                for a in anchors[:200]:
                    try:
                        href = await a.get_attribute("href", timeout=300)
                        if not href:
                            continue
                        href_lower = href.lower()
                        if any(path in href_lower for path in contact_paths):
                            contact_url = href
                            if not contact_url.startswith(("http://", "https://")):
                                contact_url = urljoin(website_url, contact_url)
                            await page.goto(contact_url, wait_until="domcontentloaded", timeout=SOCIAL_PAGE_TIMEOUT_MS)
                            try:
                                await page.wait_for_load_state("networkidle", timeout=2000)
                            except Exception:
                                pass
                            html_contact = await page.content()
                            for email_match in re.findall(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', html_contact):
                                found_emails.add(email_match)
                            for name, domains in SOCIAL_PLATFORMS:
                                for domain in domains:
                                    for m in re.findall(
                                        r'https?://[^\s"\'<>]*' + re.escape(domain) + r'[^\s"\'<>]*',
                                        html_contact,
                                    ):
                                        found_urls.add(m)
                            if found_emails and any(_classify_social_url(u) for u in found_urls):
                                break
                    except Exception:
                        continue
            except Exception:
                pass

        for raw_href in found_urls:
            href = _clean_scraped_social_url(raw_href)
            if not href:
                continue
            platform = _classify_social_url(href)
            if platform and not result[platform]:
                result[platform] = href

        clean_emails = sorted(
            e for e in found_emails
            if e.split("@")[-1].lower() not in EMAIL_DOMAIN_BLOCKLIST
        )
        if clean_emails:
            result["email"] = clean_emails[0]
    except Exception:
        # Website unreachable/slow/blocked this attempt — leave fields
        # blank AND tell the caller this wasn't a confirmed "no socials"
        # result, so it isn't cached as if it were (the site may just be
        # having a temporary DNS/hosting hiccup and work fine on retry).
        return result, False

    return result, True


async def _extract_social_links_batch(context, leads_with_websites):
    """
    leads_with_websites: list of place dicts that have a non-empty 'website'.
    Mutates each place dict in place, adding social media fields.
    """
    if not leads_with_websites:
        return

    _ensure_cache_loaded()
    queue = asyncio.Queue()
    for place in leads_with_websites:
        queue.put_nowait(place)

    async def worker():
        page = await context.new_page()
        await page.route("**/*", _block_heavy_resources)
        try:
            while True:
                try:
                    place = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                website = place.get("website")
                cache_key = _normalize_cache_key(website)
                cached_entry = _WEBSITE_SOCIAL_CACHE.get(cache_key)
                socials, socials_fresh = _unpack_cache_entry(cached_entry, WEBSITE_SOCIAL_CACHE_TTL)
                if not socials or not socials_fresh:
                    latest_socials, confirmed = await _extract_social_links_from_website(page, website)
                    if latest_socials:
                        socials = latest_socials
                        if confirmed:
                            _WEBSITE_SOCIAL_CACHE[cache_key] = _cache_entry(socials)
                            _save_cache()
                if socials:
                    place.update(socials)
                queue.task_done()
        finally:
            await page.close()

    worker_count = min(MAX_CONCURRENT_SOCIAL_TABS, len(leads_with_websites))
    await asyncio.gather(*(worker() for _ in range(worker_count)))


BAD_WEBSITE_DOMAINS = {
    "google.com",
    "www.google.com",
    "googleusercontent.com",
    "gstatic.com",
    "csi.gstatic.com",
    "youtube.com",
    "www.youtube.com",
}


def _is_valid_website_url(url):
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    host = parsed.netloc.lower()
    if not host or host in BAD_WEBSITE_DOMAINS:
        return False
    if host.endswith(".google.com") or host.endswith(".gstatic.com"):
        return False
    if parsed.path.startswith("/csi") or parsed.path.startswith("/url"):
        return False
    if "/maps" in url or "/search" in url or "/local" in url:
        return False
    return True


def _normalize_website_url(raw_url):
    if not raw_url:
        return ""
    if raw_url.startswith("/url?"):
        parsed = urlparse(raw_url)
        for part in parsed.query.split("&"):
            if part.startswith("q="):
                candidate = part[2:]
                if candidate and _is_valid_website_url(candidate):
                    return candidate
            if part.startswith("url="):
                candidate = part[4:]
                if candidate and _is_valid_website_url(candidate):
                    return candidate
        return ""
    if raw_url.startswith(("http://", "https://")):
        if _is_valid_website_url(raw_url):
            return raw_url
        return ""
    return ""


def _extract_phone_from_text(text):
    if not text:
        return ""
    match = re.search(r"(\+?\d[\d\-\s().]{7,}\d)", text)
    if match:
        return match.group(1).strip()
    return ""


def _extract_website_from_text(text):
    if not text:
        return ""
    for match in re.findall(r"https?://[^\s\"'<>]+", text):
        candidate = match.rstrip(".,;")
        if _is_valid_website_url(candidate):
            return candidate
    return ""


def _parse_review_attributes(text):
    rating = None
    review_count = None
    if not text:
        return rating, review_count

    rating_match = re.search(r"\b([0-5](?:\.\d)?)\b(?:\s*(?:stars|star|ratings|rating))?", text, re.I)
    if rating_match:
        rating = rating_match.group(1)

    count_match = re.search(r"([\d,]+)\s*(?:review|rating)s?", text, re.I)
    if count_match:
        review_count = int(count_match.group(1).replace(",", ""))

    return rating, review_count


def _parse_json_ld_aggregate_rating(raw_json_ld):
    try:
        data = json.loads(raw_json_ld)
    except Exception:
        return None, None

    if isinstance(data, list):
        for item in data:
            rating, count = _parse_json_ld_aggregate_rating(json.dumps(item))
            if rating or count:
                return rating, count
        return None, None

    if not isinstance(data, dict):
        return None, None

    aggregate = data.get("aggregateRating") or data.get("aggregate_rating")
    if isinstance(aggregate, dict):
        rating = None
        review_count = None
        if "ratingValue" in aggregate:
            try:
                rating = str(float(aggregate["ratingValue"]))
            except Exception:
                rating = None
        if "reviewCount" in aggregate:
            try:
                review_count = int(str(aggregate["reviewCount"]).replace(",", ""))
            except Exception:
                review_count = None
        return rating, review_count

    if "@type" in data and data.get("@type") == "Restaurant":
        return _parse_json_ld_aggregate_rating(json.dumps(data.get("aggregateRating", {})))

    return None, None


def _parse_rating_value(rating_text):
    """
    Google's rating text usually looks like "4.3(238)" or "4.3 stars 238 Reviews"
    once cleaned. Pulls out the numeric rating (0.0-5.0) if present.
    """
    if not rating_text:
        return None
    match = re.search(r"([0-5](?:\.\d)?)", rating_text)
    if not match:
        return None
    try:
        value = float(match.group(1))
        if 0 <= value <= 5:
            return value
    except ValueError:
        pass
    return None


def _classify_lead(score):
    """
    Buckets a 0-100 lead_score into Hot/Warm/Cold outreach priority.

    Inverted from what the score name suggests: a LOW score means the
    business has little/no website, socials, or rating — i.e. it's a hot
    opportunity to pitch those services. A high score means it already has
    a strong online presence, so it's a cold prospect for that pitch.
      1-59   -> hot
      60-84  -> warm
      85-100 -> cold
    """
    score = score or 0
    if score >= 85:
        return "cold"
    if score >= 60:
        return "warm"
    return "hot"


def _compute_lead_score(lead):
    """
    Scores a lead 0-100 based on three signals your manager asked for:
      - Website presence        (up to 20 points)
      - Social media presence   (up to 30 points — more platforms = higher,
                                  capped so 3+ platforms already maxes it out)
      - Google rating           (up to 50 points, scaled from the 0-5 rating;
                                  leads with no rating get 0 here, not a
                                  free pass — no rating is itself weaker
                                  signal than a low rating)
    A lead with a website, 3 socials, and a 5.0 rating scores 100.
    A lead with none of these scores 0.
    """
    score = 0.0

    if lead.get("website"):
        score += 20

    social_count = sum(1 for name, _domains in SOCIAL_PLATFORMS if lead.get(name))
    score += min(30, social_count * 10)

    rating_value = _parse_rating_value(lead.get("rating_text"))
    if rating_value is not None:
        score += (rating_value / 5.0) * 50

    return round(score)


# ---------------- Playwright scraping ----------------

async def _block_heavy_resources(route):
    if route.request.resource_type in ("image", "media", "font", "stylesheet"):
        await route.abort()
    else:
        await route.continue_()


async def _scroll_and_collect_urls(page, search_term, lat, lng, zoom=15, max_urls=MAX_URLS_PER_TILE):
    url = f"https://www.google.com/maps/search/{search_term.replace(' ', '+')}/@{lat},{lng},{zoom}z"
    await page.goto(url, wait_until="domcontentloaded", timeout=20000)

    try:
        await page.wait_for_selector('div[role="feed"]', timeout=8000)
    except PlaywrightTimeoutError:
        single = await page.locator('a[href*="/maps/place/"]').all()
        return list({await el.get_attribute("href") for el in single if await el.get_attribute("href")})

    feed = page.locator('div[role="feed"]')
    previous_count = 0
    stagnant_rounds = 0
    scroll_rounds = 0

    while stagnant_rounds < 4 and previous_count < max_urls and scroll_rounds < 20:
        await feed.evaluate('node => node.scrollTo(0, node.scrollHeight)')
        await asyncio.sleep(0.9)
        current_count = await page.locator('a[href*="/maps/place/"]').count()
        feed_text = ""
        try:
            feed_text = await feed.inner_text(timeout=1000)
        except Exception:
            pass
        if current_count == previous_count:
            stagnant_rounds += 1
        else:
            stagnant_rounds = 0
        previous_count = current_count
        scroll_rounds += 1
        if "You've reached the end of the list" in feed_text:
            break

    elements = await page.locator('a[href*="/maps/place/"]').all()
    urls = set()
    for el in elements:
        href = await el.get_attribute("href")
        if href:
            urls.add(href)
    return list(urls)[:max_urls]


async def _extract_place_details_from_page(page, url, attempt=1, max_attempts=2):
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=DETAIL_PAGE_TIMEOUT_MS)
        await page.wait_for_selector("h1, [role='heading']", timeout=DETAIL_SELECTOR_TIMEOUT_MS * 2)

        async def get_text(selectors):
            for selector in selectors:
                try:
                    value = await page.locator(selector).first.inner_text(timeout=DETAIL_SELECTOR_TIMEOUT_MS)
                    if value := _clean_text(value):
                        return value
                except Exception:
                    pass
            return ""

        title = await get_text(["h1", "h1 span", "[role='heading']"])
        address = await get_text([
            'button[data-item-id="address"]',
            'button[jsaction*="address"]',
            "button:has-text('Address')",
            "div[data-item-id='address']",
            "div[aria-label*='Address']",
        ])
        phone = await get_text([
            'button[data-item-id*="phone:"]',
            'button[jsaction*="phone"]',
            "a[href^='tel:']",
            "button:has-text('Call')",
            "a[aria-label*='phone']",
        ])
        category_text = await get_text([
            'button[jsaction="pane.rating.category"]',
            'button[aria-label*="Category"]',
            'div[aria-label*="Category"]',
            "button:has-text('Category')",
            "span:has-text('Category')",
        ])
        rating_text = await get_text([
            "div.F7nice",
            "span[aria-label*='stars']",
            "div[aria-label*='stars']",
            "span[aria-label*=' rating']",
            "button[aria-label*='star rating']",
            "button:has-text('review')",
            "span:has-text('review')",
            "div:has-text('review')",
        ])

        website = ""
        for selector in [
            'a[data-item-id="authority"]',
            "a:has-text('Website')",
            "a[href*='http']",
        ]:
            try:
                href = await page.locator(selector).first.get_attribute("href", timeout=DETAIL_SELECTOR_TIMEOUT_MS)
                website = _normalize_website_url(href)
                if website:
                    break
            except Exception:
                pass
        if website and not _is_valid_website_url(website):
            website = ""

        page_text = ""
        json_ld_rating = None
        json_ld_review_count = None
        review_count = None
        try:
            page_text = await page.text_content("body") or ""
            ld_nodes = await page.locator('script[type="application/ld+json"]').all_inner_texts()
            for raw_ld in ld_nodes:
                parsed_rating, parsed_review_count = _parse_json_ld_aggregate_rating(raw_ld)
                if parsed_rating or parsed_review_count is not None:
                    json_ld_rating = parsed_rating or json_ld_rating
                    json_ld_review_count = parsed_review_count if parsed_review_count is not None else json_ld_review_count
                    if json_ld_rating and json_ld_review_count is not None:
                        break
        except Exception:
            page_text = page_text or ""

        if not phone:
            phone = _extract_phone_from_text(page_text)
        if not website:
            website = _extract_website_from_text(page_text)

        parsed_rating, parsed_review_count = _parse_review_attributes((rating_text or "") + "\n" + page_text)
        if not rating_text and parsed_rating:
            rating_text = parsed_rating
        if parsed_review_count is not None:
            review_count = parsed_review_count

        if json_ld_rating and not rating_text:
            rating_text = json_ld_rating
        if json_ld_review_count is not None:
            review_count = json_ld_review_count

        if not rating_text:
            rating_text = ""

        if review_count is None and rating_text:
            _, review_count = _parse_review_attributes(rating_text)

        lat, lng = None, None
        coords = re.search(r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)", url)
        if coords:
            lat, lng = float(coords.group(1)), float(coords.group(2))

        place_id_match = re.search(r"!1s([^!]+)", url)
        place_id = place_id_match.group(1) if place_id_match else url

        # An empty title means the detail pane never actually finished
        # rendering (page loaded but Google's async data fetch hadn't
        # populated it yet) — not a real "no data" business. Retry with a
        # fresh page load rather than returning a hollow/blank record.
        if not title and attempt < max_attempts:
            await asyncio.sleep(0.8)
            return await _extract_place_details_from_page(page, url, attempt=attempt + 1, max_attempts=max_attempts)

        return {
            "title": title,
            "address": address,
            "phone": phone,
            "website": website or "",
            "category": category_text,
            "rating_text": rating_text,
            "review_count": review_count,
            "lat": lat,
            "lng": lng,
            "url": url,
            "placeId": place_id,
            "source": "Google Maps",
        }
    except Exception:
        if attempt < max_attempts:
            await asyncio.sleep(0.8)
            return await _extract_place_details_from_page(page, url, attempt=attempt + 1, max_attempts=max_attempts)
        return None


async def _extract_place_details_batch(context, urls):
    if not urls:
        return []

    _ensure_cache_loaded()
    queue = asyncio.Queue()
    for url in urls:
        queue.put_nowait(url)

    _ensure_cache_loaded()
    results = []
    result_lock = asyncio.Lock()

    async def worker():
        page = await context.new_page()
        await page.route("**/*", _block_heavy_resources)
        try:
            while True:
                try:
                    url = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                cache_key = _normalize_cache_key(url)
                cached_entry = _PLACE_DETAIL_CACHE.get(cache_key)
                place, place_fresh = _unpack_cache_entry(cached_entry, PLACE_DETAIL_CACHE_TTL)
                if place is None or not place_fresh:
                    latest_place = await _extract_place_details_from_page(page, url)
                    if latest_place:
                        place = latest_place
                        _PLACE_DETAIL_CACHE[cache_key] = _cache_entry(place)
                        _save_cache()
                if place:
                    async with result_lock:
                        results.append(place)
                queue.task_done()
        finally:
            await page.close()

    worker_count = min(MAX_CONCURRENT_DETAIL_TABS, len(urls))
    await asyncio.gather(*(worker() for _ in range(worker_count)))
    return results


def _canonical_place_key_from_url(url):
    if not url:
        return ""
    place_id_match = re.search(r"!1s([^!]+)", url)
    if place_id_match:
        return place_id_match.group(1)
    place_path = re.search(r"/maps/place/([^/@?]+)", url)
    if place_path:
        return place_path.group(1)
    return url.split("?")[0]


async def _search_tiles_async(search_terms, tiles, boundary_geom,
                                centroid_lat, centroid_lng, target_count,
                                category, keyword, headless=True):
    seen = {}
    seen_url_keys = set()
    rejected_outside_area = 0
    rejected_wrong_category = 0
    detail_pages_opened = 0
    total_urls_found = 0

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=headless)
        context = await browser.new_context(viewport={"width": 1280, "height": 900})

        term_stages = _search_term_stages(search_terms)
        for stage_idx, stage_terms in enumerate(term_stages, start=1):
            print(f"  Search pass {stage_idx}/{len(term_stages)} using: {stage_terms}")

            tile_queue = asyncio.Queue()
            for idx, tile in enumerate(tiles, start=1):
                tile_queue.put_nowait((idx, tile))

            seen_lock = asyncio.Lock()

            async def tile_worker():
                nonlocal total_urls_found, detail_pages_opened, rejected_outside_area, rejected_wrong_category
                while True:
                    if len(seen) >= target_count:
                        return
                    try:
                        idx, (tlat, tlng) = tile_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return

                    print(f"  Tile {idx}/{len(tiles)} @ ({tlat:.5f}, {tlng:.5f})...")
                    feed_page = await context.new_page()
                    await feed_page.route("**/*", _block_heavy_resources)
                    all_urls = set()
                    remaining_needed = max(target_count - len(seen), 1)
                    url_cap = min(MAX_URLS_PER_TILE, max(remaining_needed * 2, 12))
                    for term in stage_terms:
                        if len(seen) >= target_count:
                            break
                        try:
                            urls = await _scroll_and_collect_urls(
                                feed_page, term, tlat, tlng, max_urls=url_cap
                            )
                            all_urls.update(urls)
                        except Exception as e:
                            print(f"    Search '{term}' failed on this tile: {e}")
                    await feed_page.close()
                    total_urls_found += len(all_urls)

                    new_urls = []
                    async with seen_lock:
                        for url in all_urls:
                            url_key = _canonical_place_key_from_url(url)
                            if url_key and url_key not in seen_url_keys and url_key not in seen:
                                seen_url_keys.add(url_key)
                                new_urls.append(url)

                    new_urls = new_urls[:url_cap]
                    if new_urls:
                        details = await _extract_place_details_batch(context, new_urls)
                        detail_pages_opened += len(new_urls)
                        newly_kept = []
                        for place in details:
                            if not place or place["lat"] is None or place["lng"] is None:
                                continue

                            if boundary_geom is not None:
                                if not boundary_geom.covers(Point(place["lng"], place["lat"])):
                                    rejected_outside_area += 1
                                    continue

                            if not _looks_like_requested_business(place, category, keyword):
                                rejected_wrong_category += 1
                                continue

                            place["_distance_from_centroid_km"] = _haversine(
                                centroid_lat, centroid_lng, place["lat"], place["lng"]
                            )
                            place.update(_empty_social_links())
                            async with seen_lock:
                                if place["placeId"] not in seen:
                                    seen[place["placeId"]] = place
                                    newly_kept.append(place)

                        leads_with_websites = [p for p in newly_kept if p.get("website")]
                        if leads_with_websites:
                            await _extract_social_links_batch(context, leads_with_websites)

                        for place in newly_kept:
                            place["lead_score"] = _compute_lead_score(place)

                    print(f"    Kept {len(seen)}/{target_count} leads so far "
                          f"(URLs found so far: {total_urls_found}, "
                          f"opened {detail_pages_opened} details, "
                          f"rejected {rejected_outside_area} outside area, "
                          f"{rejected_wrong_category} wrong category).")

                    if len(seen) >= target_count:
                        return

            worker_count = min(MAX_TILE_WORKERS, len(tiles))
            await asyncio.gather(*(tile_worker() for _ in range(worker_count)))

            if len(seen) >= target_count:
                print("  Target reached; skipping slower extra search phrases.")
                break

        await browser.close()

    if total_urls_found == 0:
        print("\n  WARNING: Google Maps returned zero result URLs for every search "
              "term/tile. This usually means Google changed its page structure "
              "(the feed/link selectors need updating), or the browser got "
              "blocked/rate-limited. Try running with headless=False to watch "
              "what the browser actually sees.")
    elif len(seen) == 0 and rejected_wrong_category > 0:
        print(f"\n  WARNING: {rejected_wrong_category} result(s) were found but all "
              f"rejected as not matching your keyword(s). Try loosening or "
              f"removing the keyword.")

    return seen, rejected_outside_area, rejected_wrong_category


# ---------------- Excel export ----------------

def _safe_filename(value):
    clean = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "").strip())
    return re.sub(r"_+", "_", clean).strip("_") or "leads"


def _excel_cell(value, row_num, col_num):
    col_name = ""
    n = col_num
    while n:
        n, rem = divmod(n - 1, 26)
        col_name = chr(65 + rem) + col_name
    cell_ref = f"{col_name}{row_num}"
    if value is None:
        value = ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f'<c r="{cell_ref}"><v>{value}</v></c>'
    return f'<c r="{cell_ref}" t="inlineStr"><is><t>{escape(str(value))}</t></is></c>'


def _dated_export_dir(base_dir="exports"):
    now = datetime.now()
    dated_dir = (
        Path(base_dir)
        / now.strftime("%Y")
        / now.strftime("%m-%B")
        / now.strftime("%d")
    )
    dated_dir.mkdir(parents=True, exist_ok=True)
    return dated_dir


def export_leads_to_excel(leads, category, keyword, area, city, base_dir="exports"):
    output_path = _dated_export_dir(base_dir)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")

    name_parts = [category]
    if keyword:
        name_parts.append(keyword)
    name_parts += [area, city, timestamp]

    filename = "_".join(_safe_filename(p) for p in name_parts) + ".xlsx"
    file_path = output_path / filename

    # Group rows Hot -> Warm -> Cold (per lead_class), lowest score first
    # within each group, so the sheet reads as one priority-ordered list.
    class_order = {"hot": 0, "warm": 1, "cold": 2}
    ordered_leads = sorted(
        leads,
        key=lambda l: (class_order[_classify_lead(l.get("lead_score"))], l.get("lead_score") or 0),
    )

    headers = ["Title", "Phone", "Website", "Email", "Address", "Category", "Rating", "Reviews", "Lead Score",
               "Lead Class", "Source",
               "Facebook", "Instagram", "Twitter/X", "LinkedIn", "YouTube", "WhatsApp",
               "Latitude", "Longitude", "Distance From Area Center (km)", "Google Maps URL"]
    rows = [headers]
    for lead in ordered_leads:
        rows.append([
            lead.get("title"), lead.get("phone"), lead.get("website"), lead.get("email"),
            lead.get("address"), lead.get("category"), lead.get("rating_text"),
            lead.get("review_count"), lead.get("lead_score"),
            _classify_lead(lead.get("lead_score")).capitalize(),
            lead.get("source") or "Google Maps",
            lead.get("facebook"), lead.get("instagram"), lead.get("twitter_x"),
            lead.get("linkedin"), lead.get("youtube"), lead.get("whatsapp"),
            lead.get("lat"), lead.get("lng"),
            lead.get("_distance_from_centroid_km"), lead.get("url"),
        ])

    sheet_rows = []
    for row_num, row in enumerate(rows, start=1):
        cells = "".join(_excel_cell(v, row_num, c) for c, v in enumerate(row, start=1))
        sheet_rows.append(f'<row r="{row_num}">{cells}</row>')

    worksheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(sheet_rows)}</sheetData></worksheet>'
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Leads" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '</Relationships>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '</Types>'
    )

    with zipfile.ZipFile(file_path, "w", zipfile.ZIP_DEFLATED) as xlsx:
        xlsx.writestr("[Content_Types].xml", content_types)
        xlsx.writestr("_rels/.rels", rels)
        xlsx.writestr("xl/workbook.xml", workbook)
        xlsx.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        xlsx.writestr("xl/worksheets/sheet1.xml", worksheet)

    return file_path


# ---------------- Core search function ----------------

def search_leads(category, keyword, area, city, state, country="India",
                  target_count=50, grid_size=None, headless=True):
    """
    category: broad business type, e.g. "hospital"
    keyword:  optional specialty/refinement, e.g. "gynecologist" or
              "gynecologist, orthopedic" (comma-separated for multiple —
              matched with OR logic, not AND)
    area:     the specific locality/neighbourhood — results are strictly
              filtered to fall inside this area's real boundary polygon
    """
    _ensure_cache_loaded()
    query_key = _normalize_query_key(
        category, keyword, area, city, state, country,
        target_count, grid_size
    )
    cached_entry = _QUERY_CACHE.get(query_key)
    cached_leads = None
    if isinstance(cached_entry, dict):
        cached_leads = cached_entry.get("leads")
        if _is_cache_fresh(cached_entry.get("ts"), QUERY_CACHE_TTL):
            print("Using cached results for this exact query.")
            return cached_leads or []

    boundary_geom, centroid_lat, centroid_lng, bbox = geocode_area(area, city, state, country)

    if grid_size is None:
        min_lat, min_lng, max_lat, max_lng = bbox
        span_km = max(
            (max_lat - min_lat) * 111.0,
            (max_lng - min_lng) * 111.0 * cos(radians(centroid_lat)),
        )
        max_grid_size = MAX_GRID_SIZE if target_count > 25 else min(MAX_GRID_SIZE, 4)
        grid_size = max(MIN_GRID_SIZE, min(max_grid_size, round(span_km / DEFAULT_GRID_TILE_KM)))

    tiles = build_grid(bbox, grid_size)
    search_terms = _build_search_terms(category, keyword)
    osm_leads = _fetch_overpass_pois(category, keyword, boundary_geom, bbox, centroid_lat, centroid_lng)

    print(f"Searching {len(tiles)} tiles strictly within '{area}' boundary "
          f"(this will take a while)...")
    print(f"Search terms: {search_terms}")
    if osm_leads:
        print(f"OpenStreetMap found {len(osm_leads)} hospital lead(s) inside '{area}' before Google scan.")

    seen, rejected_outside_area, rejected_wrong_category = asyncio.run(_search_tiles_async(
        search_terms, tiles, boundary_geom, centroid_lat, centroid_lng,
        target_count=target_count, category=category, keyword=keyword, headless=headless
    ))

    print(f"\nBoundary filter rejected {rejected_outside_area} result(s) that were "
          f"outside '{area}' (e.g. from neighboring areas) — these were NOT included.")

    print(f"Keyword filter rejected {rejected_wrong_category} result(s) that did not "
          f"match any given keyword.")

    combined = {}
    for lead in osm_leads + list(seen.values()):
        combined[_dedupe_key_from_place(lead)] = lead

    ordered = sorted(
        combined.values(),
        key=lambda p: (-p.get("lead_score", 0), p["_distance_from_centroid_km"])
    )
    if len(ordered) < target_count:
        print(f"\nOnly {len(ordered)} matching '{category}' lead(s) were found inside "
              f"'{area}' after scanning all tiles/search phrases.")

    if ordered:
        _QUERY_CACHE[query_key] = {"ts": time.time(), "leads": ordered[:target_count]}
        _save_cache()
    elif cached_leads:
        print("Warning: fresh search returned no leads, falling back to previously cached results.")
        return cached_leads

    return ordered[:target_count]