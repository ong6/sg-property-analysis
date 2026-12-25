import json
import re
import time
import logging
import random
import hashlib
from copy import deepcopy
from patchright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeout

from config import (
    PROPERTYGURU_BASE_URL,
    PAGE_LOAD_TIMEOUT,
    NEXT_DATA_WAIT_TIMEOUT,
    DOM_CONTENT_WAIT_TIMEOUT,
    CLOUDFLARE_WAIT_TIMEOUT,
    NEXT_DATA_SELECTOR,
    LISTING_CARD_SELECTORS,
    REQUEST_DELAY_SECONDS,
    REQUEST_DELAY_JITTER,
    MAX_RETRIES,
    RETRY_BACKOFF_SECONDS,
    LISTINGS_PER_PAGE,
    MAX_PAGES_LIMIT,
    DETAIL_PAGE_DELAY,
)
from models import SearchParams, Listing, ScrapedPage, ScrapeStats
from scrapers.browser import wait_for_cloudflare
from utils.geo import normalize_district

logger = logging.getLogger("property-finder")


class CloudflareBlockedError(Exception):
    """Raised when Cloudflare challenge cannot be bypassed."""


class PageParseError(Exception):
    """Raised when the page content cannot be parsed."""


class ProjectPageNeedsNameFallback(Exception):
    """Raised when a pasted URL is a project/condo page rather than a listing
    or results page. Carries the extracted project name so the caller can
    delegate to the condo-name search flow."""

    def __init__(self, project_name: str | None):
        super().__init__(project_name or "")
        self.project_name = project_name


class PGListing(Listing):
    """Listing + extraction provenance. `extraction_strategy` records which of
    the 4 fallback strategies produced the row (__NEXT_DATA__ / script_json /
    intercepted_api / dom). The strategies disagree on price semantics for
    range-priced listings — DOM grabs the range minimum, JSON the midpoint —
    so the DB layer must not treat a cross-strategy price delta as a real
    price-history event."""

    extraction_strategy: str | None = None

    def to_dict(self) -> dict:
        d = super().to_dict()
        if self.extraction_strategy:
            d["extraction_strategy"] = self.extraction_strategy
        return d


# --- Facilities / amenities extraction (detail-page enrichment) -------------
# PropertyGuru's detail JSON has carried facilities under several shapes (a flat
# list of strings, a list of {name}/{label} objects, a nested project.facilities,
# or comma-joined text). We probe the known shapes first, then fall back to a
# bounded recursive scan for any key matching facilit*/amenit*, so the extractor
# keeps working when PG renames or moves the field. Absent -> [] (kept neutral,
# never guessed — the same missing-data-is-neutral rule the scorers use).
_FACILITY_KEY_RE = re.compile(r"facilit|amenit", re.IGNORECASE)
_FACILITY_NAME_KEYS = ("name", "label", "title", "text", "value", "displayName")
_FACILITY_SPLIT_RE = re.compile(r"\s*[,;|/\n•·]\s*")
_MAX_FACILITIES = 60


def _facility_strings(value, _depth=0):
    """Normalize an arbitrary facilities value into a list of name strings."""
    out = []
    if value is None or _depth > 4:
        return out
    if isinstance(value, str):
        out.extend(p.strip() for p in _FACILITY_SPLIT_RE.split(value) if p.strip())
    elif isinstance(value, dict):
        named = next((value[k] for k in _FACILITY_NAME_KEYS
                      if isinstance(value.get(k), str) and value[k].strip()), None)
        if named:
            out.append(named.strip())
        else:  # a category/group wrapper — recurse into its collections
            for v in value.values():
                if isinstance(v, (list, dict)):
                    out.extend(_facility_strings(v, _depth + 1))
    elif isinstance(value, (list, tuple)):
        for item in value:
            out.extend(_facility_strings(item, _depth + 1))
    return out


def _scan_for_facilities(node, _depth=0):
    """Recursively collect values under any key matching facilit*/amenit*."""
    found = []
    if _depth > 5:
        return found
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(k, str) and _FACILITY_KEY_RE.search(k):
                found.extend(_facility_strings(v))
            elif isinstance(v, (dict, list)):
                found.extend(_scan_for_facilities(v, _depth + 1))
    elif isinstance(node, (list, tuple)):
        for item in node:
            found.extend(_scan_for_facilities(item, _depth + 1))
    return found


def extract_facilities(listing_data):
    """Pull a normalized, deduped facilities list from detail-page JSON.

    Tries known PropertyGuru paths first, then a bounded recursive scan for any
    facilit*/amenit* key. Deduped case-insensitively (first-seen order kept),
    capped at _MAX_FACILITIES. Returns [] when nothing is found.
    """
    if not isinstance(listing_data, dict):
        return []
    names = []
    for path in (("facilities",), ("amenities",), ("facilityList",),
                 ("project", "facilities"), ("project", "amenities"),
                 ("propertyOverview", "facilities"), ("details", "facilities")):
        node = listing_data
        for seg in path:
            node = node.get(seg) if isinstance(node, dict) else None
            if node is None:
                break
        if node is not None:
            names.extend(_facility_strings(node))
    if not names:  # known paths empty — let the recursive scan find a renamed key
        names.extend(_scan_for_facilities(listing_data))
    seen, deduped = set(), []
    for n in names:
        key = n.lower()
        if key and key not in seen and len(n) <= 60:
            seen.add(key)
            deduped.append(n)
        if len(deduped) >= _MAX_FACILITIES:
            break
    return deduped


# --- Detail-page enrichment -------------------------------------------------
# A listing detail page still ships `script#__NEXT_DATA__`, but the enrichment
# fields moved: they are NOT under `props.pageProps.listingData` any more (that
# key does not exist at all), they live under
#   props.pageProps.pageData.data.{listingDetail,listingLocationData,detailsData}
# Reading the old path silently returned {} on every page, which is how
# floor_level / facing / latitude sat at 0% coverage across 9k listings while
# the poller cheerfully reported "0 enriched / 0 failed".
#
# The extractor is therefore layered, cheapest-and-most-structured first, and
# every layer only fills fields the earlier ones left blank:
#   1. __NEXT_DATA__ structured objects   (listingDetail.unitDetails, project meta)
#   2. __NEXT_DATA__ detailsData metatable — the same facts as rendered strings,
#      so a rename under listingDetail doesn't take the page down with it
#   3. ld+json @graph                     (geo coordinates, furnishing)
#   4. plain page text                    (label→value phrases, markup-agnostic)

# PG's floor-level filter vocabulary (searchFilterData.filterValues.floorLevel).
# Values are stored as the human phrase, not the code, because every downstream
# consumer (config.normalize_floor_tier, ui clustering) reads prose.
_FLOOR_LEVEL_BY_CODE = {
    "GND": "Ground Floor",
    "LOW": "Low Floor",
    "MID": "Middle Floor",
    "HIGH": "High Floor",
    "PENT": "Penthouse",
}
_FLOOR_LEVEL_BY_WORD = {
    "ground": "Ground Floor",
    "low": "Low Floor",
    "mid": "Middle Floor",
    "middle": "Middle Floor",
    "high": "High Floor",
    "top": "High Floor",
    "penthouse": "Penthouse",
}

# Rendered "Property details" rows, e.g. "Middle floor level",
# "Developed by Far East Organization", "580 total units", "Partially furnished".
_META_FLOOR_RE = re.compile(
    r"^(ground|low|mid|middle|high|top)\s+floor(?:\s+level)?$|^(penthouse)(?:\s+level)?$",
    re.IGNORECASE)
_META_DEVELOPER_RE = re.compile(r"^developed\s+by\s+(.+)$", re.IGNORECASE)
_META_TOTAL_UNITS_RE = re.compile(r"^([\d,]+)\s+total\s+units?$", re.IGNORECASE)
_META_FURNISHING_RE = re.compile(r"^((?:fully|partially|un)\s*furnished)$", re.IGNORECASE)
_META_FACING_RE = re.compile(
    r"^facing[:\s]+(.+?)$|^(.+?)[\s-]+facing$", re.IGNORECASE)
_DETAIL_ENRICH_FIELDS = ("latitude", "longitude", "facing", "floor_level",
                         "furnishing", "total_units", "developer", "facilities")


def _dig(node, *path):
    """Walk a dict path, returning None the moment a segment is missing."""
    for seg in path:
        if not isinstance(node, dict):
            return None
        node = node.get(seg)
    return node


def _fill_blanks(target: dict, extra: dict) -> dict:
    """Merge `extra` into `target`, never overwriting an already-found value."""
    for key, value in (extra or {}).items():
        if value not in (None, "", []) and target.get(key) in (None, "", []):
            target[key] = value
    return target


def _coded_text(value, code_map: dict | None = None) -> str | None:
    """Unwrap PropertyGuru's {code, description} value objects to a string.

    PG wraps most enumerated unit attributes as `{"code": "MID", "description":
    "Middle Floor"}`. Prefer the human description; fall back to mapping the
    code ourselves so a page that ships the code alone still yields prose.
    """
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        for key in ("description", "text", "label", "name", "value"):
            v = value.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
        code = value.get("code")
        if isinstance(code, str) and code.strip():
            if code_map:
                return code_map.get(code.strip().upper()) or code.strip()
            return code.strip()
    return None


def _canonical_floor_level(raw) -> str | None:
    """Normalize any floor descriptor to PG's own phrase ('Middle Floor')."""
    text = _coded_text(raw, _FLOOR_LEVEL_BY_CODE)
    if not text:
        return None
    m = _META_FLOOR_RE.match(text.strip())
    if m:
        word = (m.group(1) or m.group(2) or "").lower()
        return _FLOOR_LEVEL_BY_WORD.get(word, text.strip())
    return text.strip()


def parse_detail_spec_lines(lines) -> dict:
    """Parse rendered 'Property details' rows into enrichment fields.

    Works on both the JSON metatable values and raw page text, so the same
    matchers back the __NEXT_DATA__ fallback and the DOM last resort. Rows are
    matched whole (anchored) — a stray sentence mentioning "floor level" in a
    listing blurb can't masquerade as a spec row.
    """
    fields: dict = {}
    for raw in lines or []:
        if not isinstance(raw, str):
            continue
        line = raw.strip().strip("·•").strip()
        if not line or len(line) > 120:
            continue
        if "floor_level" not in fields:
            m = _META_FLOOR_RE.match(line)
            if m:
                word = (m.group(1) or m.group(2) or "").lower()
                fields["floor_level"] = _FLOOR_LEVEL_BY_WORD.get(word)
                continue
        if "developer" not in fields:
            m = _META_DEVELOPER_RE.match(line)
            if m:
                fields["developer"] = m.group(1).strip()
                continue
        if "total_units" not in fields:
            m = _META_TOTAL_UNITS_RE.match(line)
            if m:
                fields["total_units"] = _safe_int(m.group(1).replace(",", ""))
                continue
        if "furnishing" not in fields:
            m = _META_FURNISHING_RE.match(line)
            if m:
                fields["furnishing"] = m.group(1).strip().capitalize()
                continue
        if "facing" not in fields:
            m = _META_FACING_RE.match(line)
            if m:
                facing = (m.group(1) or m.group(2) or "").strip()
                # Only trust compass words — "South facing" yes, "Sea facing" no.
                if re.fullmatch(r"(north|south|east|west)(\s*[-/ ]?\s*(north|south|east|west))?",
                                facing, re.IGNORECASE):
                    fields["facing"] = facing
                    continue
    return {k: v for k, v in fields.items() if v not in (None, "", [])}


def _detail_facilities(node: dict, project_meta: dict) -> list:
    """Facilities from the detail blob, preferring the rendered list."""
    names = _facility_strings(_dig(node, "facilitiesData", "data"))
    if not names:
        names = [f.get("description") for f in (project_meta.get("facilities") or [])
                 if isinstance(f, dict) and isinstance(f.get("description"), str)]
    if not names:
        names = extract_facilities(node)
    seen, deduped = set(), []
    for n in names:
        n = (n or "").strip()
        key = n.lower()
        if key and key not in seen and len(n) <= 60:
            seen.add(key)
            deduped.append(n)
        if len(deduped) >= _MAX_FACILITIES:
            break
    return deduped


def detail_data_node(next_data) -> dict:
    """Locate the detail page's data blob inside a `__NEXT_DATA__` document.

    Current shape is props.pageProps.pageData.data; older builds put the same
    blob directly on pageProps. Returns {} when neither is present.
    """
    if not isinstance(next_data, dict):
        return {}
    props = _dig(next_data, "props", "pageProps")
    if not isinstance(props, dict):
        return next_data if "listingDetail" in next_data else {}
    for candidate in (_dig(props, "pageData", "data"), props.get("data"), props):
        if isinstance(candidate, dict) and (
            "listingDetail" in candidate or "listingData" in candidate
            or "detailsData" in candidate
        ):
            return candidate
    return {}


def extract_detail_fields(node) -> dict:
    """Pull enrichment fields from a PropertyGuru detail-page data blob.

    Accepts either the modern `props.pageProps.pageData.data` node or a legacy
    flat `listingData` dict, and returns only the fields it actually found —
    missing stays missing, never guessed. Field sources (current markup):

      floor_level  listingDetail.unitDetails.floorLevel.description
      facing       listingDetail.unitDetails.direction
      furnishing   listingDetail.unitDetails.furnishing.description
      total_units  listingDetail.project.metaByType.verified.totalUnits
      developer    listingDetail.project.metaByType.verified.developer
      lat/lng      listingLocationData.data.center.{lat,lng}
      facilities   facilitiesData.data[].text
    """
    if not isinstance(node, dict):
        return {}
    fields: dict = {}

    detail = _dig(node, "listingDetail") or {}
    unit = _dig(detail, "unitDetails") or {}
    project_meta = _dig(detail, "project", "metaByType", "verified") or {}

    floor_level = _canonical_floor_level(unit.get("floorLevel"))
    if floor_level:
        fields["floor_level"] = floor_level
    facing = _coded_text(unit.get("direction"))
    if facing:
        fields["facing"] = facing
    furnishing = _coded_text(unit.get("furnishing"))
    if furnishing:
        fields["furnishing"] = furnishing

    total_units = _safe_int(project_meta.get("totalUnits"))
    if total_units:
        fields["total_units"] = total_units
    developer = project_meta.get("developer") or _dig(node, "listingData", "developer")
    if isinstance(developer, str) and developer.strip():
        fields["developer"] = developer.strip()

    lat = _safe_float(_dig(node, "listingLocationData", "data", "center", "lat"))
    lng = _safe_float(_dig(node, "listingLocationData", "data", "center", "lng"))
    if lat is None or lng is None:
        point = _dig(detail, "location", "point") or {}
        lat = lat if lat is not None else _safe_float(point.get("lat"))
        lng = lng if lng is not None else _safe_float(point.get("lon") or point.get("lng"))
    if lat is not None and lng is not None:
        fields["latitude"], fields["longitude"] = lat, lng

    # Layer 2 — the same facts as rendered strings, filling whatever the
    # structured objects didn't carry (or lost to a key rename).
    meta_items = _dig(node, "detailsData", "metatable", "items") or []
    spec = parse_detail_spec_lines(
        [it.get("value") for it in meta_items if isinstance(it, dict)])
    for key, value in spec.items():
        fields.setdefault(key, value)

    facilities = _detail_facilities(node, project_meta)
    if facilities:
        fields["facilities"] = facilities

    # Legacy flat-listingData shape (kept so an older/cached payload still works).
    legacy = {
        "facing": node.get("facing") or node.get("unitFacing"),
        "floor_level": _canonical_floor_level(node.get("floorLevel")),
        "furnishing": _coded_text(node.get("furnishing")),
        "total_units": _safe_int(node.get("totalUnits")
                                 or _dig(node, "project", "totalUnits")),
        "developer": node.get("developerName")
                     or _dig(node, "developer", "name")
                     or _dig(node, "project", "developerName"),
    }
    for key, value in legacy.items():
        if value not in (None, "", []) and key not in fields:
            fields[key] = value
    if "latitude" not in fields:
        lat = _safe_float(node.get("latitude"))
        lng = _safe_float(node.get("longitude"))
        if lat is not None and lng is not None:
            fields["latitude"], fields["longitude"] = lat, lng

    return fields


def extract_ld_json_fields(ld_json) -> dict:
    """Pull geo (and furnishing) from a listing's ld+json.

    PG now emits ONE ld+json document whose payload is an `@graph` array — the
    old top-level `d['@type'] == 'Product' || d.geo` probe matched nothing on
    it, so this path was dead too. Accepts a single document or a list.
    """
    docs = ld_json if isinstance(ld_json, list) else [ld_json]
    nodes: list = []
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        graph = doc.get("@graph")
        if isinstance(graph, list):
            nodes.extend(g for g in graph if isinstance(g, dict))
        else:
            nodes.append(doc)

    fields: dict = {}
    for g in nodes:
        geo = g.get("geo")
        if isinstance(geo, dict) and "latitude" not in fields:
            lat = _safe_float(geo.get("latitude"))
            lng = _safe_float(geo.get("longitude"))
            if lat is not None and lng is not None:
                fields["latitude"], fields["longitude"] = lat, lng
        for prop in (g.get("additionalProperty") or []):
            if not isinstance(prop, dict):
                continue
            name = str(prop.get("name") or "").strip().lower()
            value = prop.get("value")
            if not isinstance(value, str) or not value.strip():
                continue
            if name == "furnishing":
                fields.setdefault("furnishing", value.strip())
            elif name in ("floor level", "floor"):
                fields.setdefault("floor_level", _canonical_floor_level(value))
            elif name in ("facing", "direction"):
                fields.setdefault("facing", value.strip())
    return {k: v for k, v in fields.items() if v not in (None, "", [])}


_META_SQFT_RE = re.compile(
    r"^([\d,]+(?:\.\d+)?)\s*sqft(?:\s+floor\s+area|\s+area)?$", re.IGNORECASE)
_META_PSF_RE = re.compile(
    r"^S\$\s*([\d,]+(?:\.\d+)?)\s*psf\b", re.IGNORECASE)
_META_TOP_YEAR_RE = re.compile(
    r"^(?:TOP|Built|Completed)\s+in\s+(?:[A-Za-z]+\s+)?(\d{4})$", re.IGNORECASE)
_META_PROP_TYPE_RE = re.compile(
    r"^([A-Za-z][A-Za-z\s/-]+?)\s+for\s+sale$", re.IGNORECASE)
_META_LISTED_RE = re.compile(r"^Listed\s+on\s+(.+)$", re.IGNORECASE)
_META_LISTING_ID_RE = re.compile(r"^Listing\s+ID\s*[-:]\s*(\d+)$", re.IGNORECASE)
_META_TENURE_RE = re.compile(
    r"^(Freehold|\d+\s*-?\s*year\s+lease(?:hold)?)$", re.IGNORECASE)
_SGD_PRICE_RE = re.compile(r"S\$\s*([\d,]+(?:\.\d+)?)")
_SGD_LINE_PRICE_RE = re.compile(r"^S\$\s*([\d,]+)$")


def _extract_price_int(value) -> int:
    """Parse an asking price from a number, string, or PG price dict."""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(round(value)) if value > 0 else 0
    if isinstance(value, str):
        m = _SGD_PRICE_RE.search(value)
        raw = m.group(1) if m else value
        num = _safe_float(raw.replace(",", ""))
        return int(round(num)) if num and num > 0 else 0
    if isinstance(value, dict):
        for key in ("value", "amount", "price", "numericValue"):
            parsed = _extract_price_int(value.get(key))
            if parsed > 0:
                return parsed
        p_min = _extract_price_int(value.get("min"))
        p_max = _extract_price_int(value.get("max"))
        if p_min and p_max:
            return int(round((p_min + p_max) / 2))
        if p_min or p_max:
            return p_min or p_max
        for key in ("pretty", "text", "label", "localeStringValue", "formatted"):
            parsed = _extract_price_int(value.get(key))
            if parsed > 0:
                return parsed
    return 0


def _localized_text(value) -> str | None:
    """Extract text from a string, {en: ...}, or coded text dict."""
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        en = value.get("en")
        if isinstance(en, str) and en.strip():
            return en.strip()
        return _coded_text(value)
    return None


def _parse_detail_metatable_extras(lines) -> dict:
    """Parse listing attributes (sqft, psf, built_year, type, tenure, date, id)
    from PropertyGuru's detail metatable or plain page lines."""
    out: dict = {}
    for raw in lines or []:
        if not isinstance(raw, str):
            continue
        line = raw.strip().strip("·•").strip()
        if not line or len(line) > 120:
            continue
        if "sqft" not in out:
            m = _META_SQFT_RE.match(line)
            if m:
                val = _safe_float(m.group(1).replace(",", ""))
                if val and val > 0:
                    out["sqft"] = val
                continue
        if "psf" not in out:
            m = _META_PSF_RE.match(line)
            if m:
                val = _safe_float(m.group(1).replace(",", ""))
                if val and val > 0:
                    out["psf"] = val
                continue
        if "built_year" not in out:
            m = _META_TOP_YEAR_RE.match(line)
            if m:
                out["built_year"] = int(m.group(1))
                continue
        if "property_type" not in out:
            m = _META_PROP_TYPE_RE.match(line)
            if m:
                out["property_type"] = m.group(1).strip()
                continue
        if "listing_date" not in out:
            m = _META_LISTED_RE.match(line)
            if m:
                out["listing_date"] = m.group(1).strip()
                continue
        if "id" not in out:
            m = _META_LISTING_ID_RE.match(line)
            if m:
                out["id"] = m.group(1)
                continue
        if "tenure" not in out:
            m = _META_TENURE_RE.match(line)
            if m:
                out["tenure"] = m.group(1).strip()
                continue
        if "price" not in out:
            m = _SGD_LINE_PRICE_RE.match(line)
            if m:
                p = _safe_int(m.group(1).replace(",", ""))
                if p and p >= 50_000:
                    out["price"] = p
    return out


def _extract_ld_json_listing(ld_json) -> dict:
    """Extract full listing fields (price, url, sqft, beds, tenure, geo) from ld+json."""
    out = extract_ld_json_fields(ld_json)
    docs = ld_json if isinstance(ld_json, list) else [ld_json]
    nodes: list = []
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        graph = doc.get("@graph")
        if isinstance(graph, list):
            nodes.extend(g for g in graph if isinstance(g, dict))
        else:
            nodes.append(doc)

    for g in nodes:
        gtype = g.get("@type")
        types = {gtype} if isinstance(gtype, str) else set(gtype or [])
        if types & {"RealEstateListing", "WebPage", "Apartment", "Residence", "Product"}:
            if isinstance(g.get("url"), str) and g["url"].strip():
                out.setdefault("url", g["url"].strip())
        if types & {"RealEstateListing", "Apartment", "Residence"}:
            if isinstance(g.get("name"), str) and g["name"].strip():
                out.setdefault("title", g["name"].strip())
        if "price" not in out:
            offers = g.get("offers")
            if isinstance(offers, dict):
                p = _extract_price_int(offers.get("price"))
                if p > 0:
                    out["price"] = p
        if "price" not in out and isinstance(g.get("name"), str):
            m = re.search(r"\bat\s+S\$\s*([\d,]+)", g["name"], re.IGNORECASE)
            if m:
                p = _safe_int(m.group(1).replace(",", ""))
                if p and p >= 50_000:
                    out["price"] = p
        if "sqft" not in out and isinstance(g.get("floorSize"), dict):
            fs = g["floorSize"]
            val = _safe_float(fs.get("value"))
            if val and val > 0:
                unit = str(fs.get("unitText") or fs.get("unitCode") or "").lower()
                if "sqm" in unit or "mtk" in unit or "m2" in unit:
                    val = round(val * 10.7639, 1)
                out["sqft"] = val
        if "beds" not in out and g.get("numberOfBedrooms") is not None:
            beds = _safe_int(g.get("numberOfBedrooms"))
            if beds is not None:
                out["beds"] = beds
        if "baths" not in out and g.get("numberOfBathroomsTotal") is not None:
            baths = _safe_int(g.get("numberOfBathroomsTotal"))
            if baths is not None:
                out["baths"] = baths
        for prop in (g.get("additionalProperty") or []):
            if not isinstance(prop, dict):
                continue
            name = str(prop.get("name") or "").strip().lower()
            value = prop.get("value")
            if name == "tenure" and isinstance(value, str) and value.strip():
                out.setdefault("tenure", value.strip())
    return out


def _is_complete_detail_listing(listing: Listing | None) -> bool:
    """True when a parsed detail listing carries real listing data, not an empty stub."""
    if not listing:
        return False
    has_identity = bool((listing.title or "").strip() or (listing.project_name or "").strip())
    has_numbers = bool((listing.price and listing.price > 0) or (listing.sqft and listing.sqft > 0))
    return has_identity and has_numbers


def parse_detail_listing(
    next_data=None,
    ld_json=None,
    url: str = "",
    page_text: str = "",
) -> PGListing | None:
    """Build a complete PGListing from a modern PropertyGuru detail page.

    Modern PG detail pages reduced `props.pageProps.pageData.data.listingData`
    to a 5-key stub (`{listingId, propertyName, developer, districtCode, tenure}`)
    and moved title, beds, baths, address, geo, metatable specs, and project meta
    into `listingDetail` + `detailsData`, while asking price and canonical URL
    also appear in `ld+json` and page text. This merges all layers and refuses to
    emit an empty stub.
    """
    node = detail_data_node(next_data)
    detail = _dig(node, "listingDetail") or {}
    stub = _dig(node, "listingData") or {}
    if not isinstance(detail, dict):
        detail = {}
    if not isinstance(stub, dict):
        stub = {}
    project_meta = _dig(detail, "project", "metaByType", "verified") or {}
    if not isinstance(project_meta, dict):
        project_meta = {}

    enrich = extract_detail_fields(node)
    meta_items = _dig(node, "detailsData", "metatable", "items") or []
    meta_lines = [it.get("value") for it in meta_items if isinstance(it, dict)]
    meta = _parse_detail_metatable_extras(meta_lines)
    ld_info = _extract_ld_json_listing(ld_json)

    text_lines = page_text.splitlines() if page_text else []
    text_spec = parse_detail_spec_lines(text_lines) if text_lines else {}
    text_meta = _parse_detail_metatable_extras(text_lines) if text_lines else {}

    _fill_blanks(enrich, {k: v for k, v in ld_info.items() if k in _DETAIL_ENRICH_FIELDS})
    _fill_blanks(enrich, text_spec)
    _fill_blanks(meta, text_meta)

    resolved_url = (url or "").strip() or ld_info.get("url") or ""
    if not resolved_url and isinstance(next_data, dict):
        slug = _dig(next_data, "query", "slug")
        if isinstance(slug, list) and slug and isinstance(slug[0], str):
            resolved_url = f"{PROPERTYGURU_BASE_URL}/listing/{slug[0]}"
        elif isinstance(slug, str) and slug.strip():
            resolved_url = f"{PROPERTYGURU_BASE_URL}/listing/{slug.strip()}"
    if resolved_url and not resolved_url.startswith("http"):
        resolved_url = f"{PROPERTYGURU_BASE_URL}{resolved_url}"

    listing_id = str(
        detail.get("id")
        or stub.get("listingId")
        or stub.get("id")
        or meta.get("id")
        or ""
    ).strip()
    if not listing_id and resolved_url:
        m = re.search(r"(\d{6,})", resolved_url)
        if m:
            listing_id = m.group(1)

    title = (
        _localized_text(detail.get("title"))
        or _localized_text(stub.get("localizedTitle"))
        or _localized_text(stub.get("title"))
        or _localized_text(stub.get("propertyName"))
        or _localized_text(project_meta.get("name"))
        or ld_info.get("title")
        or ""
    )
    project_name = (
        _localized_text(project_meta.get("name"))
        or _localized_text(stub.get("propertyName"))
        or _localized_text(detail.get("propertyName"))
        or (title or None)
    )

    sqft = (
        _safe_float(detail.get("floorArea"))
        or _safe_float(_dig(detail, "unitDetails", "floorArea"))
        or _safe_float(stub.get("floorArea"))
        or meta.get("sqft")
        or ld_info.get("sqft")
    )
    psf = (
        _safe_float(detail.get("psf") or detail.get("pricePerSqft"))
        or _safe_float(stub.get("psf") or stub.get("pricePerSqft"))
        or meta.get("psf")
    )

    price = 0
    for cand in (
        detail.get("price"),
        _dig(node, "priceData"),
        _dig(node, "priceOverview", "price"),
        _dig(node, "priceOverview"),
        _dig(node, "priceSummary"),
        stub.get("price"),
        ld_info.get("price"),
        meta.get("price"),
    ):
        price = _extract_price_int(cand)
        if price > 0:
            break
    if price == 0 and sqft and sqft > 0 and psf and psf > 0:
        price = int(round(sqft * psf))
    if psf is None and price > 0 and sqft and sqft > 0:
        psf = round(price / sqft, 2)

    config_node = _dig(detail, "unitDetails", "configuration") or {}
    beds = _safe_int(_dig(config_node, "bedrooms", "value"))
    if beds is None:
        beds = _safe_int(_first_present(stub, "bedrooms", "beds"))
    if beds is None:
        beds = ld_info.get("beds")

    baths = _safe_int(_dig(config_node, "bathrooms", "value"))
    if baths is None:
        baths = _safe_int(_first_present(stub, "bathrooms", "baths"))
    if baths is None:
        baths = ld_info.get("baths")

    address = (
        _dig(detail, "location", "address", "formatted")
        or _dig(detail, "location", "address", "streetAddress")
        or stub.get("fullAddress")
        or None
    )
    district_raw = (
        stub.get("districtCode")
        or _dig(detail, "location", "district", "code")
        or _dig(detail, "location", "districtCode")
        or _dig(stub, "additionalData", "districtCode")
        or ""
    )
    district = normalize_district(district_raw) or (district_raw or None)

    tenure = (
        _coded_text(project_meta.get("tenure"))
        or ld_info.get("tenure")
        or meta.get("tenure")
        or _coded_text(stub.get("tenure"))
    )
    built_year = _safe_int(project_meta.get("completionYear")) or meta.get("built_year")
    property_type = _coded_text(detail.get("propertyType")) or meta.get("property_type")
    listing_date = meta.get("listing_date")

    if not listing_id and not title:
        return None
    if not listing_id:
        listing_id = _stable_listing_id(url=resolved_url, title=title,
                                        address=address or "", sqft=sqft or 0)

    listing = PGListing(
        id=listing_id,
        title=title,
        price=int(price),
        url=resolved_url,
        address=address,
        district=district,
        beds=beds,
        baths=baths,
        sqft=sqft,
        psf=psf,
        property_type=property_type,
        tenure=tenure,
        floor_level=enrich.get("floor_level"),
        furnishing=enrich.get("furnishing"),
        facing=enrich.get("facing"),
        built_year=built_year,
        latitude=enrich.get("latitude"),
        longitude=enrich.get("longitude"),
        project_name=project_name,
        developer=enrich.get("developer"),
        total_units=enrich.get("total_units"),
        facilities=enrich.get("facilities") or [],
        listing_date=listing_date,
    )
    listing.extraction_strategy = "detail_json"
    return listing if _is_complete_detail_listing(listing) else None


def classify_pg_url(url: str) -> tuple[str, str | None]:
    """Classify a PropertyGuru URL.

    Returns (kind, project_name) where kind is one of:
      - "rent"    : a RENT url (results or detail) — refused upstream; rent
                    asks must never enter the SALE listings DB
      - "detail"  : a single listing detail page  (/listing/...)
      - "results" : a search/results/list page    (.../property-for-sale?...)
      - "project" : a project/condo directory page (best-effort name fallback)
    """
    from urllib.parse import urlparse, parse_qs

    parsed = urlparse(url)
    path = parsed.path.lower()
    query = parse_qs(parsed.query)
    qkeys = {k.lower() for k in query}

    # 0. Rent urls win over everything: "-for-rent" results pages used to
    # classify as scrapeable "results" and feed monthly-rent figures into the
    # sale DB as prices. Checked before "detail" so /listing/for-rent-... is
    # caught too.
    qvals = {v.lower() for vs in query.values() for v in vs}
    if any(m in path for m in ("-for-rent", "/for-rent", "/property-for-rent")) or (
            {"listingtype", "listing_type"} & qkeys and "rent" in qvals):
        return "rent", None

    # 1. Single listing detail page wins first.
    if "/listing/" in path:
        return "detail", None

    # 2. Project / condo-directory page -> condo-name fallback.
    if any(seg in path for seg in ("/project/", "/new-project/", "/condo-directory/")):
        return "project", _project_name_from_url(url)

    # 3. Results / search page.
    results_markers = (
        "-for-sale", "/property-for-sale",
        "/property-search", "/listing/",
    )
    search_qkeys = {
        "freetext", "districtcode", "listingtype", "propertytypegroup",
        "propertytypecode", "minprice", "maxprice", "beds", "bedrooms", "search",
    }
    if any(m in path for m in results_markers) or (search_qkeys & qkeys):
        return "results", None

    # 4. Unknown -> safest is a best-effort condo-name search from the slug.
    return "project", _project_name_from_url(url)


def _project_name_from_url(url: str) -> str | None:
    """Extract a human-readable project name from a PG URL slug.

    e.g. '/project/the-continuum-98765' -> 'the continuum'
    """
    from urllib.parse import urlparse

    path = urlparse(url).path.rstrip("/")
    if not path:
        return None
    slug = path.split("/")[-1]
    slug = re.sub(r"-?\d{4,}$", "", slug)           # strip trailing numeric id
    name = slug.replace("-", " ").strip()
    return name or None


def _with_page_segment(url: str, page_num: int) -> str:
    """Insert PropertyGuru's '/{n}' pagination segment before the query string.

    e.g. '/property-for-sale?foo=bar' + page 2 -> '/property-for-sale/2?foo=bar'.
    If a trailing '/{n}' segment already exists, it is replaced.
    """
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    path = re.sub(r"/\d+$", "", parts.path.rstrip("/"))
    new_path = f"{path}/{page_num}"
    return urlunsplit((parts.scheme, parts.netloc, new_path, parts.query, parts.fragment))


# ---------------------------------------------------------------------------
# JavaScript to extract listing data from the rendered DOM
# ---------------------------------------------------------------------------
DOM_EXTRACT_JS = """
() => {
    const results = [];

    // PropertyGuru 2024+ uses listing-card-v2 with da-id attributes
    let cards = document.querySelectorAll('.listing-card-v2.card');

    // Fallback: try legacy selectors
    if (!cards.length) {
        cards = document.querySelectorAll('[data-listing-id]');
    }
    if (!cards.length) {
        const selectors = [
            'div[class*="listing-card"]',
            'div[class*="ListingCard"]',
            'article[class*="listing"]',
        ];
        for (const sel of selectors) {
            cards = document.querySelectorAll(sel);
            if (cards.length) break;
        }
    }

    for (const card of cards) {
        try {
            const listing = {};

            // URL — extract from gallery link or any listing link
            const linkEl = card.querySelector('a[href*="/listing/"]');
            listing.url = linkEl?.href || '';

            // ID — extract from URL (e.g., "for-sale-cairnhill-nine-500023705" -> "500023705")
            if (listing.url) {
                const idMatch = listing.url.match(/(\\d{6,})$/);
                listing.id = idMatch ? idMatch[1] : '';
            } else {
                listing.id = card.getAttribute('data-listing-id') || '';
            }

            // Title — property name from da-id selector
            const titleEl = card.querySelector('[da-id="listing-card-v2-title"]');
            listing.title = titleEl?.textContent?.trim() || '';

            // Headline/description
            const headlineEl = card.querySelector('[da-id="listing-card-v2-headline"]');
            listing.headline = headlineEl?.textContent?.trim() || '';

            // Price
            const priceEl = card.querySelector('[da-id="listing-card-v2-price"]');
            const priceText = priceEl?.textContent?.trim() || '';
            // Handle "$1.23M" / "$950K" abbreviations — the old integer-only
            // match read "$1.23M" as 1.
            const priceMatch = priceText.replace(/,/g, '').match(/(\\d+(?:\\.\\d+)?)\\s*([mMkK])?/);
            let priceVal = 0;
            if (priceMatch) {
                priceVal = parseFloat(priceMatch[1]);
                const suffix = (priceMatch[2] || '').toLowerCase();
                if (suffix === 'm') priceVal *= 1000000;
                else if (suffix === 'k') priceVal *= 1000;
            }
            listing.price = Math.round(priceVal);
            listing.price_text = priceText;

            // PSF
            const psfEl = card.querySelector('[da-id="listing-card-v2-psf"]');
            listing.psf_text = psfEl?.textContent?.trim() || '';

            // Address — prefer da-id selector, fallback to class
            const addrEl = card.querySelector('[da-id="listing-card-v2-address"]')
                || card.querySelector('[class*="address"]');
            listing.address = addrEl?.textContent?.trim() || '';

            // Project name (same as title for DOM extraction)
            listing.project_name = listing.title;

            // District — try extracting from URL query params
            try {
                const urlParams = new URLSearchParams(window.location.search);
                const dc = urlParams.getAll('districtCode');
                if (dc.length === 1) listing.district = dc[0];
            } catch(e) {}

            // Lat/lng from data attributes on card or nested elements
            const latAttr = card.getAttribute('data-lat') || card.querySelector('[data-lat]')?.getAttribute('data-lat');
            const lngAttr = card.getAttribute('data-lng') || card.querySelector('[data-lng]')?.getAttribute('data-lng');
            if (latAttr) listing.latitude = parseFloat(latAttr);
            if (lngAttr) listing.longitude = parseFloat(lngAttr);

            // Beds
            const bedsEl = card.querySelector('[da-id="listing-card-v2-bedrooms"]');
            if (bedsEl) {
                const m = bedsEl.textContent.match(/(\\d+)/);
                if (m) listing.beds = parseInt(m[1]);
            }

            // Baths
            const bathsEl = card.querySelector('[da-id="listing-card-v2-bathrooms"]');
            if (bathsEl) {
                const m = bathsEl.textContent.match(/(\\d+)/);
                if (m) listing.baths = parseInt(m[1]);
            }

            // Floor area (sqft)
            const areaEl = card.querySelector('[da-id="listing-card-v2-area"]');
            if (areaEl) {
                const m = areaEl.textContent.replace(/,/g, '').match(/(\\d+)/);
                if (m) listing.sqft = parseInt(m[1]);
            }

            // Property type
            const typeEl = card.querySelector('[da-id="listing-card-v2-unit-type"]');
            listing.property_type = typeEl?.textContent?.trim() || null;

            // Tenure
            const tenureEl = card.querySelector('[da-id="listing-card-v2-tenure"]');
            listing.tenure = tenureEl?.textContent?.trim() || null;

            // Built year
            const builtEl = card.querySelector('[da-id="listing-card-v2-build-year"]');
            if (builtEl) {
                const m = builtEl.textContent.match(/(\\d{4})/);
                if (m) listing.built_year = parseInt(m[1]);
            }

            // MRT info
            const mrtEl = card.querySelector('[da-id="listing-card-v2-mrt"]');
            listing.mrt_info = mrtEl?.textContent?.trim() || null;

            // Agent name
            const agentEl = card.querySelector('[da-id="listing-card-v2-agent-name"]');
            listing.listing_agent = agentEl?.textContent?.trim() || null;

            // Listing date/recency
            const recencyEl = card.querySelector('[da-id="listing-card-v2-recency"]');
            listing.listing_date = recencyEl?.textContent?.trim() || null;

            // Image — first image in gallery
            const imgEl = card.querySelector('.gallery img[src*="pgimgs"], img[src*="listing"]');
            listing.image_url = imgEl?.src || null;

            // Floor level — check for badge text like "High Floor", "Low Floor"
            const allBadges = card.querySelectorAll('[class*="badge"], [class*="Badge"], [class*="tag"], [class*="Tag"]');
            for (const badge of allBadges) {
                const bt = badge.textContent.trim().toLowerCase();
                if (bt.includes('high floor') || bt.includes('mid floor') || bt.includes('low floor')
                    || bt.includes('penthouse') || bt.includes('ground')) {
                    listing.floor_level = badge.textContent.trim();
                    break;
                }
            }

            // Collect tags from badges
            const tags = [];
            if (listing.property_type) tags.push(listing.property_type);
            if (listing.tenure) tags.push(listing.tenure);
            if (builtEl) tags.push(builtEl.textContent.trim());
            listing.tags = tags;

            // Only add if we have an ID and title (property name)
            if (listing.id && listing.title) {
                results.push(listing);
            }
        } catch(e) {
            // skip this card
        }
    }
    return results;
}
"""

# JavaScript to extract pagination info from the DOM
PAGINATION_EXTRACT_JS = """
() => {
    // Try to find total result count
    let totalResults = 0;
    let totalPages = 1;

    // Look for result count text like "1,234 Properties"
    const countEls = document.querySelectorAll('[class*="result-count"], [class*="ResultCount"], [class*="total"], h1, [class*="search-title"]');
    for (const el of countEls) {
        const text = el.textContent.replace(/,/g, '');
        const m = text.match(/(\\d+)\\s*(?:propert|listing|result|home|condo)/i);
        if (m) {
            totalResults = parseInt(m[1]);
            break;
        }
    }

    // Look for pagination
    const paginationLinks = document.querySelectorAll('[class*="pagination"] a, nav[aria-label*="pagination"] a, [class*="Pagination"] a');
    for (const link of paginationLinks) {
        const text = link.textContent.trim();
        const num = parseInt(text);
        if (!isNaN(num) && num > totalPages) {
            totalPages = num;
        }
    }

    // Fallback: if we found total results, estimate pages
    if (totalResults > 0 && totalPages <= 1) {
        totalPages = Math.ceil(totalResults / 20);
    }

    return { totalResults, totalPages };
}
"""

# JavaScript to find JSON data in any script tag
SCRIPT_JSON_EXTRACT_JS = """
() => {
    const results = [];
    const scripts = document.querySelectorAll('script[type="application/json"], script[type="application/ld+json"], script#__NEXT_DATA__');
    for (const script of scripts) {
        try {
            const data = JSON.parse(script.textContent);
            results.push({ type: script.type || script.id, data });
        } catch(e) {}
    }

    // Also look for window.__NEXT_DATA__ or similar global variables
    const globals = ['__NEXT_DATA__', '__INITIAL_STATE__', '__PRELOADED_STATE__', '__APP_DATA__'];
    for (const name of globals) {
        try {
            const data = window[name];
            if (data && typeof data === 'object') {
                results.push({ type: 'window.' + name, data });
            }
        } catch(e) {}
    }

    return results;
}
"""


class PropertyGuruScraper:
    def __init__(self, context: BrowserContext):
        self._context = context
        self._page: Page | None = None
        self._intercepted_data: list[dict] = []
        self._seen_ids: set[str] = set()
        self._stats = ScrapeStats()
        self._interception_page: Page | None = None

    @property
    def stats(self) -> ScrapeStats:
        return self._stats

    def scrape(self, params: SearchParams, max_pages: int = 5,
               allow_extend: bool = False, scope_label: str | None = None) -> list[Listing]:
        """Scrape listings for given params with dedup, and record reach.

        `max_pages` is a HARD cap. It used to be a floor: after page 1 the
        scraper read total_pages and auto-extended to min(total_pages,
        MAX_PAGES_LIMIT=15), so a caller asking for 5 pages could silently get
        15. That is why the 2026-07-28 scan pulled 2,462 listings from 18 scopes
        against a documented ceiling of 5 x 20 x 18 = 1,800 — the poll cost
        three times its budget, and weekly.POLL_MAX_PAGES did not mean what it
        said. Pass allow_extend=True to opt back in deliberately (the rotating
        deep-verification crawl wants exactly that).

        Records per-scope coverage into stats either way, so the caller can tell
        how much of the scope it actually saw — and, critically, whether the
        scope ended at a known last page or just went dark.
        """
        all_listings: list[Listing] = []
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()

        # Set up API response interception
        self._setup_interception()

        effective_max = max_pages
        scope = scope_label or self._scope_label(params)
        cov = {"total_results": None, "total_pages": None, "pages_fetched": 0,
               "listings_seen": 0, "truncated": False, "capped": False}
        self._stats.scope_coverage[scope] = cov

        for page_num in range(1, MAX_PAGES_LIMIT + 1):
            if page_num > effective_max:
                # Out of budget, not out of inventory: the scope is only partly
                # seen and anything deeper stays invisible to the staleness
                # sweep's recency-window rule.
                if (cov["total_pages"] or 0) > effective_max:
                    cov["capped"] = True
                break

            logger.info("Scraping page %d / %d", page_num, effective_max)

            scraped = self._scrape_single_page(params, page_num)
            if not scraped or not scraped.listings:
                # An empty page is ambiguous: genuinely the end, or a page-3
                # Cloudflare block / parse regression. Only the first is
                # consistent with the totals we were told on page 1, so say
                # which one this was instead of logging "stopping" either way.
                if (cov["total_pages"] or 0) > page_num:
                    cov["truncated"] = True
                    logger.warning(
                        "Scope %s went dark on page %d of %s — treating as "
                        "TRUNCATED, not end of inventory", scope, page_num,
                        cov["total_pages"])
                else:
                    logger.info("No listings on page %d, stopping", page_num)
                break

            self._stats.pages_fetched += 1
            cov["pages_fetched"] += 1
            cov["listings_seen"] += len(scraped.listings)
            if cov["total_results"] is None:
                cov["total_results"] = scraped.total_results
                cov["total_pages"] = scraped.total_pages

            # Dedup against seen IDs
            new_listings = []
            for listing in scraped.listings:
                if listing.id in self._seen_ids:
                    self._stats.duplicates_skipped += 1
                    continue
                self._seen_ids.add(listing.id)
                new_listings.append(listing)

            if not new_listings:
                logger.info("Page %d: 0 new listings after dedup, stopping", page_num)
                break

            all_listings.extend(new_listings)
            logger.info(
                "Page %d: %d new listings (%d dupes skipped, total: %d / %d)",
                page_num, len(new_listings),
                len(scraped.listings) - len(new_listings),
                len(all_listings), scraped.total_results,
            )

            # Opt-in only. Left on by default this quietly tripled the request
            # budget of every scan that asked for 5 pages.
            if allow_extend and page_num == 1 and scraped.total_pages > effective_max:
                old_max = effective_max
                effective_max = min(scraped.total_pages, MAX_PAGES_LIMIT)
                logger.info(
                    "Deep crawl: %d total pages detected, extending %d -> %d",
                    scraped.total_pages, old_max, effective_max,
                )

            # Stop if fewer than a full page (definitive last page)
            if len(scraped.listings) < LISTINGS_PER_PAGE:
                logger.info("Partial page (%d < %d), reached last page",
                            len(scraped.listings), LISTINGS_PER_PAGE)
                break

            # Stop if we've reached the last page
            if page_num >= scraped.total_pages:
                if scraped.total_pages <= 1 and len(scraped.listings) >= LISTINGS_PER_PAGE:
                    logger.info("Got full page (%d listings) but total_pages=%d, continuing",
                                len(scraped.listings), scraped.total_pages)
                else:
                    logger.info("Reached last page (%d)", scraped.total_pages)
                    break

            if page_num < effective_max:
                _sleep_with_jitter(REQUEST_DELAY_SECONDS, REQUEST_DELAY_JITTER)

        self._propagate_coordinates(all_listings)
        logger.info("Scraping complete: %d listings collected", len(all_listings))
        return all_listings

    # Canary thresholds. Deliberately module-local, NOT in config.py: config.py
    # is sha-hashed into score_version, so a constant added there would restamp
    # the vintage of all 9,029 scored listings and restart the forward-
    # calibration clock — for a scraper knob that has nothing to do with scoring.
    CANARY_MIN_LISTINGS = 15          # a healthy page-1 returns ~20
    CANARY_MIN_SANE_SHARE = 0.95      # stricter than the upsert gate's 0.90

    def canary(self, params: SearchParams) -> dict:
        """Fetch ONE page and report whether the extractor still works.

        A full scan is ~123 page loads across 18 scopes. Discovering a layout
        change on page 60 means an aborted scan, a poisoned batch, or — worst
        and what actually happened — a silent fallback that reports success
        while the JSON path has moved. One page up front is the cheapest
        possible way to find out, and it costs less than a single scope.

        Never raises: a canary that explodes must not be worse than no canary.
        """
        import listings_db

        report: dict = {"ok": False, "scope": self._scope_label(params),
                        "checks": {}, "reason": None}
        try:
            if getattr(self, "_page", None) is None and getattr(self, "_context", None) is not None:
                self._page = (self._context.pages[0] if self._context.pages
                              else self._context.new_page())
                self._setup_interception()
            page = self._scrape_single_page(params, 1)
        except Exception as e:  # noqa: BLE001 — diagnostic, never fatal
            report["reason"] = f"page 1 raised {type(e).__name__}: {e}"
            return report

        if not page or not page.listings:
            report["reason"] = "page 1 returned no listings at all"
            return report

        rows = [l.to_dict() if hasattr(l, "to_dict") else dict(l) for l in page.listings]
        _, sanity = listings_db.check_batch_sanity(rows)
        strategy = getattr(page.listings[0], "extraction_strategy", None)
        share = sanity.get("pass_share")

        checks = {
            "primary_strategy": strategy == self.PRIMARY_STRATEGY,
            "listing_count": len(page.listings) >= self.CANARY_MIN_LISTINGS,
            "sane_share": share is None or share >= self.CANARY_MIN_SANE_SHARE,
            "pagination_parsed": (page.total_pages or 0) >= 1
                                 and (page.total_results or 0) > 0,
        }
        report.update(
            checks=checks, strategy=strategy, listings=len(page.listings),
            pass_share=share, total_results=page.total_results,
            total_pages=page.total_pages,
            ok=all(checks.values()),
        )
        if not report["ok"]:
            report["reason"] = "failed: " + ", ".join(k for k, v in checks.items() if not v)
            logger.warning("Canary %s — %s (strategy=%s, listings=%d, sane=%s)",
                           report["scope"], report["reason"], strategy,
                           len(page.listings), share)
        return report

    def _scope_label(self, params: SearchParams) -> str:
        """Stable name for one (districts, beds) search scope, for coverage
        bookkeeping. Matches how the poller thinks about scopes."""
        d = ",".join(f"D{x:02d}" for x in (params.districts or [])) or "all"
        b = ",".join(str(x) for x in (params.beds or [])) or "any"
        return f"{d}|{b}BR"

    def scrape_multi_district(
        self, params: SearchParams, max_pages: int = 5, allow_extend: bool = False
    ) -> tuple[list[Listing], ScrapeStats]:
        """Scrape each district independently, then merge with dedup.

        Each district gets its own page quota. Returns combined listings
        and aggregated stats.
        """
        districts = params.districts or []
        if len(districts) <= 1:
            # Single district or none — just use regular scrape
            listings = self.scrape(params, max_pages=max_pages,
                                   allow_extend=allow_extend)
            if districts:
                self._stats.per_district_counts[districts[0]] = len(listings)
            return listings, self._stats

        all_listings: list[Listing] = []
        combined_stats = ScrapeStats()
        # One dedup set across the whole run — PropertyGuru can return the same
        # listing in adjacent districts' results; resetting per district let
        # those duplicates through to scoring.
        self._seen_ids = set()

        for i, district in enumerate(districts):
            logger.info(
                "=== District D%02d (%d/%d) ===", district, i + 1, len(districts)
            )

            # Create per-district params
            district_params = deepcopy(params)
            district_params.districts = [district]

            # Reset per-district stats (the dedup set persists across districts)
            self._stats = ScrapeStats()

            district_listings = self.scrape(district_params, max_pages=max_pages,
                                            allow_extend=allow_extend)
            self._stats.per_district_counts[district] = len(district_listings)

            all_listings.extend(district_listings)
            combined_stats.merge(self._stats)

            logger.info(
                "District D%02d: %d listings (running total: %d)",
                district, len(district_listings), len(all_listings),
            )

            # Delay between districts (not after the last one)
            if i < len(districts) - 1:
                _sleep_with_jitter(REQUEST_DELAY_SECONDS, REQUEST_DELAY_JITTER)

        self._stats = combined_stats
        logger.info(
            "Multi-district scraping complete: %d total listings, %d duplicates skipped",
            len(all_listings), combined_stats.duplicates_skipped,
        )
        return all_listings, combined_stats

    def scrape_from_url(self, url: str, max_pages: int = 5,
                        allow_extend: bool = False) -> list[Listing]:
        """Scrape listings from an arbitrary PropertyGuru URL.

        Classifies the URL and routes:
          - detail  -> parse the single listing into ONE Listing
          - results -> page through using the given URL as page 1
          - project -> raise ProjectPageNeedsNameFallback(name) so the caller
                       can delegate to the condo-name search.
        """
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
        self._setup_interception()

        kind, project_name = classify_pg_url(url)
        logger.info("URL classified as '%s': %s", kind, url)

        if kind == "rent":
            raise ValueError(
                "This is a PropertyGuru RENT url — the listings DB stores SALE "
                "listings only (rent asks would poison price/psf history and "
                "comps). Paste the for-sale equivalent instead.")

        if kind == "project":
            raise ProjectPageNeedsNameFallback(project_name)

        if kind == "detail":
            listing = self._scrape_detail_as_listing(url)
            if listing:
                self._propagate_coordinates([listing])
                return [listing]
            # Detail extraction failed — fall back to treating it as a results page.
            logger.warning("Detail extraction failed; retrying as a results page")

        # results (or detail fallback): page through, reusing scrape()'s loop body.
        all_listings: list[Listing] = []
        effective_max = max_pages

        for page_num in range(1, MAX_PAGES_LIMIT + 1):
            if page_num > effective_max:
                break

            page_url = url if page_num == 1 else _with_page_segment(url, page_num)
            scraped = self._scrape_url_page(page_url, page_num)
            if not scraped or not scraped.listings:
                break

            self._stats.pages_fetched += 1

            new_listings = []
            for listing in scraped.listings:
                if listing.id in self._seen_ids:
                    self._stats.duplicates_skipped += 1
                    continue
                self._seen_ids.add(listing.id)
                new_listings.append(listing)

            if not new_listings:
                logger.info("Page %d: 0 new listings after dedup, stopping", page_num)
                break

            all_listings.extend(new_listings)

            if allow_extend and page_num == 1 and scraped.total_pages > effective_max:
                effective_max = min(scraped.total_pages, MAX_PAGES_LIMIT)

            if len(scraped.listings) < LISTINGS_PER_PAGE:
                break
            if page_num >= scraped.total_pages and scraped.total_pages >= 1:
                if not (scraped.total_pages <= 1 and len(scraped.listings) >= LISTINGS_PER_PAGE):
                    break

            if page_num < effective_max:
                _sleep_with_jitter(REQUEST_DELAY_SECONDS, REQUEST_DELAY_JITTER)

        self._propagate_coordinates(all_listings)
        logger.info("URL scrape complete: %d listings collected", len(all_listings))
        return all_listings

    def _scrape_url_page(self, url: str, page_num: int) -> ScrapedPage | None:
        """Navigate to a concrete URL and extract listings (mirrors
        _scrape_single_page but takes a ready-made URL)."""
        self._intercepted_data = []

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                self._page.goto(url, timeout=PAGE_LOAD_TIMEOUT, wait_until="domcontentloaded")

                cf_resolved = wait_for_cloudflare(self._page, timeout_ms=CLOUDFLARE_WAIT_TIMEOUT)
                if not cf_resolved:
                    if attempt < MAX_RETRIES:
                        time.sleep(RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)])
                        continue
                    raise CloudflareBlockedError(
                        f"Cloudflare challenge unresolved after {MAX_RETRIES} attempts"
                    )

                result = self._extract_page_data(page_num)
                if result and result.listings:
                    return result

                logger.warning("No listings extracted on attempt %d/%d", attempt, MAX_RETRIES)
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)])

            except PlaywrightTimeout:
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)])
                else:
                    raise CloudflareBlockedError(f"Could not load {url} after {MAX_RETRIES} attempts")
            except json.JSONDecodeError as e:
                raise PageParseError(f"Failed to parse JSON: {e}")

        return None

    def _scrape_detail_as_listing(self, url: str) -> Listing | None:
        """Navigate to a single listing detail page and parse it into one Listing."""
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                self._page.goto(url, timeout=PAGE_LOAD_TIMEOUT, wait_until="domcontentloaded")
                if not wait_for_cloudflare(self._page, timeout_ms=CLOUDFLARE_WAIT_TIMEOUT):
                    if attempt < MAX_RETRIES:
                        time.sleep(RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)])
                        continue
                    return None
                break
            except PlaywrightTimeout:
                if attempt >= MAX_RETRIES:
                    return None
                time.sleep(RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)])

        raw = None
        try:
            raw = self._page.evaluate("""
                () => {
                    const el = document.querySelector('script#__NEXT_DATA__');
                    if (el) return JSON.parse(el.textContent);
                    if (window.__NEXT_DATA__) return window.__NEXT_DATA__;
                    return null;
                }
            """)
        except Exception as e:
            logger.debug("Detail __NEXT_DATA__ read failed: %s", e)

        ld_json = None
        try:
            ld_json = self._page.evaluate("""
                () => {
                    const out = [];
                    for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
                        try { out.push(JSON.parse(s.textContent)); } catch(e) {}
                    }
                    return out;
                }
            """)
        except Exception as e:
            logger.debug("Detail ld+json read failed: %s", e)

        node = detail_data_node(raw)
        has_modern_detail = isinstance(node.get("listingDetail"), dict) and bool(node.get("listingDetail"))

        # Legacy full-listingData pages (no modern listingDetail node) keep full
        # _parse_single_listing fidelity (mrt, badges, agent, etc.) while still
        # refusing bare 5-key stubs.
        if isinstance(raw, dict) and not has_modern_detail:
            props = raw.get("props", {}).get("pageProps", {})
            page_data = props.get("pageData", props)
            candidate = (
                (page_data.get("data", {}) or {}).get("listingData")
                or props.get("listingData")
                or props.get("data")
            )
            if isinstance(candidate, dict) and isinstance(candidate.get("listingData"), dict):
                candidate = candidate["listingData"]
            if isinstance(candidate, dict):
                legacy = self._parse_single_listing(candidate)
                if _is_complete_detail_listing(legacy):
                    if not legacy.url and url:
                        legacy.url = url
                    self._apply_enrichment(legacy, extract_detail_fields(node))
                    legacy.extraction_strategy = "detail_json"
                    return legacy

        # Modern detail-page parser (`listingDetail` + `detailsData` + `ld+json`).
        listing = parse_detail_listing(raw, ld_json=ld_json, url=url)
        if not listing or listing.price <= 0:
            page_text = ""
            try:
                page_text = self._page.evaluate("() => document.body.innerText") or ""
            except Exception as e:
                logger.debug("Detail DOM text read failed: %s", e)
            if page_text:
                listing = parse_detail_listing(raw, ld_json=ld_json, url=url,
                                               page_text=page_text) or listing
        if _is_complete_detail_listing(listing):
            return listing

        if isinstance(raw, dict):
            # Fallback: recursively hunt for a listing object anywhere in the blob.
            sp = self._search_for_listings(raw, page_num=1)
            if sp and sp.listings and _is_complete_detail_listing(sp.listings[0]):
                if not sp.listings[0].url and url:
                    sp.listings[0].url = url
                sp.listings[0].extraction_strategy = "detail_json"
                return sp.listings[0]

        # Last resort: run the full multi-strategy page extraction.
        result = self._extract_page_data(1)
        if result and result.listings and _is_complete_detail_listing(result.listings[0]):
            return result.listings[0]
        return None

    def enrich_listings(self, listings: list[Listing], top_n: int = 10) -> int:
        """Visit detail pages for top listings to fill missing fields.

        Enriches lat/lng, facing, floor_level, furnishing, total_units, developer.
        Returns count of successfully enriched listings.
        """
        if top_n <= 0:
            return 0

        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
        enriched = 0

        # Only enrich listings missing key fields
        candidates = [
            l for l in listings[:top_n]
            if not l.latitude or not l.facing or not l.total_units
        ]
        if not candidates:
            logger.info("No listings need enrichment")
            return 0

        logger.info("Enriching %d listings from detail pages...", len(candidates))

        for i, listing in enumerate(candidates):
            if not listing.url:
                continue

            url = listing.url
            if not url.startswith("http"):
                url = f"{PROPERTYGURU_BASE_URL}{url}"

            logger.info("  Enriching %d/%d: %s", i + 1, len(candidates), listing.title[:40])

            try:
                self._page.goto(url, timeout=PAGE_LOAD_TIMEOUT, wait_until="domcontentloaded")
                wait_for_cloudflare(self._page, timeout_ms=CLOUDFLARE_WAIT_TIMEOUT)

                detail_data = self._extract_detail_page()
                if detail_data:
                    changed = self._apply_enrichment(listing, detail_data)
                    if changed:
                        enriched += 1
                        logger.debug("  Enriched: %s", ", ".join(changed))

            except (PlaywrightTimeout, Exception) as e:
                logger.warning("  Failed to enrich %s: %s", listing.id, e)

            if i < len(candidates) - 1:
                _sleep_with_jitter(DETAIL_PAGE_DELAY, REQUEST_DELAY_JITTER)

        self._stats.enriched_count = enriched
        logger.info("Enrichment complete: %d/%d listings enriched", enriched, len(candidates))
        return enriched

    def _extract_detail_page(self) -> dict | None:
        """Extract enrichment data from a listing detail page.

        Layered so a single markup change can't zero the whole thing again:
        __NEXT_DATA__ structured objects → the same page's rendered spec rows →
        ld+json @graph → plain page text. Each layer only fills what the ones
        before it left blank. Returns None when nothing at all was found, which
        is what the poller counts as a failed enrichment.
        """
        data: dict = {}

        # Layers 1 & 2 — __NEXT_DATA__ (structured objects, then the metatable).
        try:
            raw = self._page.evaluate("""
                () => {
                    const el = document.querySelector('script#__NEXT_DATA__');
                    if (el) return JSON.parse(el.textContent);
                    if (window.__NEXT_DATA__) return window.__NEXT_DATA__;
                    return null;
                }
            """)
            if isinstance(raw, dict):
                _fill_blanks(data, self._extract_detail_fields(detail_data_node(raw)))
        except Exception as e:
            logger.debug("Detail __NEXT_DATA__ failed: %s", e)

        # Layer 3 — ld+json structured data (geo; the only lat/lng source left
        # if PG ever drops the location blob).
        try:
            ld_json = self._page.evaluate("""
                () => {
                    const out = [];
                    for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
                        try { out.push(JSON.parse(s.textContent)); } catch(e) {}
                    }
                    return out;
                }
            """)
            if ld_json:
                _fill_blanks(data, extract_ld_json_fields(ld_json))
        except Exception as e:
            logger.debug("Detail ld+json failed: %s", e)

        # Layer 4 — plain page text. Markup-agnostic last resort: only pay for
        # it when a spec field is still missing after the JSON layers.
        if not all(data.get(f) for f in ("floor_level", "furnishing",
                                         "developer", "total_units")):
            try:
                text = self._page.evaluate("() => document.body.innerText") or ""
                _fill_blanks(data, parse_detail_spec_lines(text.splitlines()))
            except Exception as e:
                logger.debug("Detail DOM text failed: %s", e)

        return data or None

    def _extract_detail_fields(self, data: dict) -> dict:
        """Pull enrichment fields from detail page JSON (see extract_detail_fields)."""
        return extract_detail_fields(data)

    def _apply_enrichment(self, listing: Listing, data: dict) -> list[str]:
        """Apply enrichment data to a listing. Returns list of changed field names."""
        changed = []
        for field_name in ["latitude", "longitude", "facing", "floor_level",
                           "furnishing", "total_units", "developer", "facilities"]:
            new_val = data.get(field_name)
            if new_val is not None and not getattr(listing, field_name, None):
                setattr(listing, field_name, new_val)
                changed.append(field_name)
        return changed

    def _setup_interception(self):
        """Intercept API responses that may contain listing data."""
        self._intercepted_data = []

        if not self._page:
            return

        # Avoid stacking multiple handlers on the same page
        if self._interception_page is self._page:
            return

        def handle_response(response):
            try:
                url = response.url
                # Look for API responses that likely contain listing data
                if any(kw in url for kw in ["listing", "search", "property", "api"]):
                    if "application/json" in (response.headers.get("content-type") or ""):
                        body = response.json()
                        if isinstance(body, dict):
                            self._intercepted_data.append({
                                "url": url,
                                "data": body,
                            })
                            logger.debug("Intercepted API response: %s", url[:100])
            except Exception as e:  # noqa: BLE001 — a bad response must not kill the page
                # Counted rather than swallowed. This handler runs for every
                # response on the page, so a broken one is invisible without a
                # tally; `pass` here meant interception could be failing 100% of
                # the time and look identical to "nothing to intercept".
                self._interception_errors = getattr(self, "_interception_errors", 0) + 1
                logger.debug("Interception handler failed on %s: %s", url[:80], e)

        try:
            self._page.on("response", handle_response)
            self._interception_page = self._page
        except Exception as e:
            logger.debug("Could not set up response interception: %s", e)

    def _build_url(self, params: SearchParams, page: int) -> str:
        path = params.to_url_path(page)
        qs = params.to_query_string(page)
        url = f"{PROPERTYGURU_BASE_URL}{path}"
        if qs:
            url += f"?{qs}"
        return url

    def _scrape_single_page(self, params: SearchParams, page_num: int) -> ScrapedPage | None:
        url = self._build_url(params, page_num)
        logger.debug("URL: %s", url)

        # Clear intercepted data for this page
        self._intercepted_data = []

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                self._page.goto(url, timeout=PAGE_LOAD_TIMEOUT, wait_until="domcontentloaded")

                # Handle Cloudflare
                cf_resolved = wait_for_cloudflare(self._page, timeout_ms=CLOUDFLARE_WAIT_TIMEOUT)
                if not cf_resolved:
                    logger.warning("Cloudflare challenge unresolved (attempt %d/%d)", attempt, MAX_RETRIES)
                    if attempt < MAX_RETRIES:
                        backoff = RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
                        logger.info("Retrying in %ds...", backoff)
                        time.sleep(backoff)
                        continue
                    raise CloudflareBlockedError(
                        f"Cloudflare challenge unresolved after {MAX_RETRIES} attempts on page {page_num}"
                    )

                # Multi-strategy extraction
                result = self._extract_page_data(page_num)
                if result and result.listings:
                    return result

                # If no listings found, might be a timeout/loading issue
                logger.warning("No listings extracted on attempt %d/%d", attempt, MAX_RETRIES)
                if attempt < MAX_RETRIES:
                    backoff = RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
                    logger.info("Retrying in %ds...", backoff)
                    time.sleep(backoff)

            except PlaywrightTimeout:
                backoff = RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
                if attempt < MAX_RETRIES:
                    logger.warning(
                        "Timeout on page %d (attempt %d/%d), retrying in %ds",
                        page_num, attempt, MAX_RETRIES, backoff,
                    )
                    time.sleep(backoff)
                else:
                    logger.error("Failed to load page %d after %d attempts", page_num, MAX_RETRIES)
                    raise CloudflareBlockedError(
                        f"Could not load page after {MAX_RETRIES} attempts on page {page_num}"
                    )

            except json.JSONDecodeError as e:
                raise PageParseError(f"Failed to parse JSON: {e}")

        return None

    def _extract_page_data(self, page_num: int) -> ScrapedPage | None:
        """Try multiple strategies to extract listing data from the page."""

        # Strategy 1: __NEXT_DATA__ (legacy, fast check)
        result = self._try_next_data(page_num)
        if result and result.listings:
            logger.info("Extracted %d listings via __NEXT_DATA__", len(result.listings))
            self._record_page_stats(result, "__NEXT_DATA__")
            return result

        # Strategy 2: JSON in script tags or window globals
        result = self._try_script_json(page_num)
        if result and result.listings:
            logger.info("Extracted %d listings via script JSON", len(result.listings))
            self._record_page_stats(result, "script_json")
            return result

        # Strategy 3: Intercepted API responses
        result = self._try_intercepted_api(page_num)
        if result and result.listings:
            logger.info("Extracted %d listings via intercepted API", len(result.listings))
            self._record_page_stats(result, "intercepted_api")
            return result

        # Strategy 4: DOM extraction (wait for cards to render)
        result = self._try_dom_extraction(page_num)
        if result and result.listings:
            logger.info("Extracted %d listings via DOM", len(result.listings))
            self._record_page_stats(result, "dom")
            return result

        return None

    # The extraction cascade's healthy state. Everything in the DB that carries
    # provenance was extracted this way; the fallbacks exist for emergencies and
    # have DIFFERENT price semantics (DOM reads a range's minimum, JSON reads its
    # midpoint), so a silent switch shows up later as phantom price moves.
    PRIMARY_STRATEGY = "__NEXT_DATA__"

    def _record_page_stats(self, result: ScrapedPage, strategy: str):
        """Record per-page stats from a successful extraction."""
        n = len(result.listings)
        self._stats.total_cards += n
        self._stats.parsed_ok += n
        self._stats.strategy_counts[strategy] = self._stats.strategy_counts.get(strategy, 0) + 1
        if strategy != self.PRIMARY_STRATEGY:
            # A fallback winning is the signature of a PropertyGuru layout
            # change. It used to be logged at info level and read as success —
            # the JSON path moved once already (props.pageProps.listingData ->
            # props.pageProps.pageData.data) and cost months of enrichment while
            # reporting fine.
            logger.warning(
                "Extraction fell back to %r on page %d — %s parsing is broken; "
                "price semantics differ between strategies",
                strategy, result.page_number, self.PRIMARY_STRATEGY)
        # Per-listing provenance — the DB uses this to suppress phantom price
        # changes when the winning strategy flips between sightings.
        for listing in result.listings:
            listing.extraction_strategy = strategy
        # Track missing fields
        key_fields = ["district", "latitude", "longitude", "facing", "tenure",
                       "built_year", "psf", "sqft"]
        for listing in result.listings:
            for fname in key_fields:
                if getattr(listing, fname, None) is None:
                    self._stats.fields_missing[fname] += 1

    def _try_next_data(self, page_num: int) -> ScrapedPage | None:
        """Strategy 1: Extract from __NEXT_DATA__ script tag."""
        try:
            # Script tags are hidden elements — use state="attached" not "visible"
            self._page.wait_for_selector(NEXT_DATA_SELECTOR, state="attached", timeout=NEXT_DATA_WAIT_TIMEOUT)
            raw = self._page.locator(NEXT_DATA_SELECTOR).text_content()
            next_data = json.loads(raw)

            return self._parse_next_data(next_data, page_num)
        except (PlaywrightTimeout, json.JSONDecodeError, Exception) as e:
            logger.debug("__NEXT_DATA__ not available: %s", e)
            return None

    def _try_script_json(self, page_num: int) -> ScrapedPage | None:
        """Strategy 2: Look for listing data in script tags or window globals."""
        try:
            script_data = self._page.evaluate(SCRIPT_JSON_EXTRACT_JS)
            if not script_data:
                return None

            for entry in script_data:
                data = entry.get("data", {})

                # Try parsing as __NEXT_DATA__ format
                if isinstance(data, dict) and "props" in data:
                    result = self._parse_next_data(data, page_num)
                    if result and result.listings:
                        return result

                # Try finding listing arrays in the data
                result = self._search_for_listings(data, page_num)
                if result and result.listings:
                    return result

        except Exception as e:
            logger.debug("Script JSON extraction failed: %s", e)
        return None

    def _try_intercepted_api(self, page_num: int) -> ScrapedPage | None:
        """Strategy 3: Use intercepted API responses."""
        # Wait a bit for any pending API calls to complete
        time.sleep(2)

        for entry in self._intercepted_data:
            data = entry.get("data", {})

            result = self._search_for_listings(data, page_num)
            if result and result.listings:
                return result

        return None

    def _try_dom_extraction(self, page_num: int) -> ScrapedPage | None:
        """Strategy 4: Extract listing data from rendered DOM elements."""
        # Wait for listing cards to appear
        card_found = False
        for selector in LISTING_CARD_SELECTORS:
            try:
                self._page.wait_for_selector(selector, timeout=DOM_CONTENT_WAIT_TIMEOUT)
                count = self._page.locator(selector).count()
                if count > 0:
                    logger.debug("Found %d elements matching '%s'", count, selector)
                    card_found = True
                    break
            except PlaywrightTimeout:
                continue

        if not card_found:
            # Last resort: wait for page to settle and try anyway
            logger.debug("No known listing card selectors matched, trying DOM extract anyway")
            time.sleep(3)

        try:
            dom_listings = self._page.evaluate(DOM_EXTRACT_JS)
            if not dom_listings:
                logger.debug("DOM extraction returned empty results")
                return None

            # Get pagination info from DOM
            try:
                pagination = self._page.evaluate(PAGINATION_EXTRACT_JS)
            except Exception:
                pagination = {"totalResults": 0, "totalPages": 1}

            listings = []
            for item in dom_listings:
                listing = self._parse_dom_listing(item)
                if listing:
                    listings.append(listing)
                else:
                    self._stats.parse_failures += 1

            if listings:
                return ScrapedPage(
                    page_number=page_num,
                    total_results=pagination.get("totalResults", len(listings)),
                    total_pages=pagination.get("totalPages", 1),
                    listings=listings,
                )

        except Exception as e:
            logger.warning("DOM extraction failed: %s", e)

        return None

    def _search_for_listings(self, data: dict, page_num: int, _depth: int = 0) -> ScrapedPage | None:
        """Recursively search a JSON structure for listing arrays."""
        if not isinstance(data, dict) or _depth > 8:
            return None

        # Look for common listing data keys
        for key in ["listingsData", "listings", "results", "data", "searchResults",
                     "properties", "items", "hits"]:
            val = data.get(key)
            if isinstance(val, list) and len(val) > 0:
                # Check if items look like listings (have id/title/price)
                sample = val[0]
                if isinstance(sample, dict) and any(
                    k in sample for k in ["id", "title", "price", "url", "listingId"]
                ):
                    logger.debug("Found listing array in key '%s' (%d items)", key, len(val))

                    # Look for pagination in same dict
                    pagination = data.get("pagination", {})
                    total_results = (
                        pagination.get("totalResultCount")
                        or pagination.get("total")
                        or data.get("totalResults")
                        or data.get("total")
                        or len(val)
                    )
                    total_pages = (
                        pagination.get("totalPages")
                        or data.get("totalPages")
                        or 1
                    )

                    listings = []
                    for item in val:
                        listing = self._parse_single_listing(item)
                        if listing:
                            listings.append(listing)
                        else:
                            self._stats.parse_failures += 1

                    if listings:
                        return ScrapedPage(
                            page_number=page_num,
                            total_results=total_results,
                            total_pages=total_pages,
                            listings=listings,
                        )

            # Recurse into nested dicts
            if isinstance(val, dict):
                result = self._search_for_listings(val, page_num, _depth + 1)
                if result and result.listings:
                    return result
            elif isinstance(val, list):
                for item in val:
                    if isinstance(item, dict):
                        result = self._search_for_listings(item, page_num, _depth + 1)
                        if result and result.listings:
                            return result

        return None

    # -----------------------------------------------------------------------
    # Parsing helpers
    # -----------------------------------------------------------------------

    def _parse_next_data(self, data: dict, page_num: int) -> ScrapedPage:
        try:
            props = data["props"]["pageProps"]
            page_data = props.get("pageData", props)
            inner_data = page_data.get("data", {})

            listings_data = (
                inner_data.get("listingsData", [])
                or page_data.get("listingsData", [])
            )

            # New format: pagination is at paginationData
            pagination = (
                inner_data.get("paginationData", {})
                or inner_data.get("pagination", {})
                or page_data.get("pagination", {})
            )

            total_results = (
                page_data.get("resultCount")
                or pagination.get("totalResultCount")
                or 0
            )
            total_pages = pagination.get("totalPages", 1)

        except (KeyError, TypeError) as e:
            raise PageParseError(f"Unexpected __NEXT_DATA__ structure: {e}")

        listings = []
        for item in listings_data:
            # New format: listing data is nested under listingData key
            inner = item.get("listingData", item) if isinstance(item, dict) else item
            listing = self._parse_single_listing(inner)
            if listing:
                listings.append(listing)
            else:
                self._stats.parse_failures += 1

        return ScrapedPage(
            page_number=page_num,
            total_results=total_results,
            total_pages=total_pages,
            listings=listings,
        )

    def _parse_dom_listing(self, item: dict) -> Listing | None:
        """Parse a listing extracted from DOM elements."""
        try:
            listing_id = str(item.get("id", ""))
            title = item.get("title", "")
            if not listing_id and not title:
                return None

            # Generate ID from URL if missing
            if not listing_id and item.get("url"):
                m = re.search(r'(\d{6,})', item["url"])
                if m:
                    listing_id = m.group(1)

            if not listing_id:
                listing_id = _stable_listing_id(
                    url=item.get("url", ""),
                    title=title,
                    address=item.get("address", ""),
                    sqft=item.get("sqft", 0),
                )

            # Parse PSF from text like "S$ 1,769 psf" or "S$ 2,489.91 psf"
            psf = None
            psf_text = item.get("psf_text", "")
            if psf_text:
                m = re.search(r'[\d]+\.?\d*', psf_text.replace(",", ""))
                if m:
                    psf = _safe_float(m.group(0))

            # Parse tags for tenure/property type
            tags = list(item.get("tags", []) or [])

            # Replicate the JSON path's sqm guard: PG sometimes reports area
            # in sqm. The DOM has no paired sqm field to corroborate against,
            # so an area far below the plausible floor for the bed count is
            # treated as sqm-suspect — converted AND flagged via tags (never
            # silently stored as a ~10.8x-deflated sqft).
            beds = _safe_int(item.get("beds"))
            sqft = _safe_float(item.get("sqft"))
            floor_area_sqm = None
            if sqft and sqft > 0:
                threshold = (_MIN_SQFT_BY_BEDS[beds] * 0.45
                             if beds in _MIN_SQFT_BY_BEDS else 280.0)
                if sqft < threshold:
                    tags.append("area_unit_suspect_sqm")
                    floor_area_sqm = sqft
                    sqft = round(sqft * 10.7639, 1)

            # Use headline as description if available
            description = item.get("headline")

            # Parse listing date from recency text like "Listed on Feb 05, 2026 (1m ago)"
            listing_date = item.get("listing_date")
            if listing_date and "Listed on" in listing_date:
                # Extract just the date part
                m = re.search(r'Listed on ([A-Za-z]+ \d+, \d+)', listing_date)
                if m:
                    listing_date = m.group(1)

            return PGListing(
                id=listing_id,
                title=title,
                price=item.get("price", 0),
                url=item.get("url", ""),
                address=item.get("address"),
                district=normalize_district(item.get("district", "")) or item.get("district"),
                beds=beds,
                baths=_safe_int(item.get("baths")),
                sqft=sqft,
                psf=psf,
                property_type=item.get("property_type"),
                tenure=item.get("tenure"),
                floor_level=item.get("floor_level"),
                built_year=_safe_int(item.get("built_year")),
                latitude=_safe_float(item.get("latitude")),
                longitude=_safe_float(item.get("longitude")),
                project_name=item.get("project_name"),
                mrt_info=item.get("mrt_info"),
                description=description,
                listing_date=listing_date,
                listing_agent=item.get("listing_agent"),
                image_url=item.get("image_url"),
                floor_area_sqm=floor_area_sqm,
                tags=tags if tags else [],
            )
        except Exception as e:
            logger.warning("Failed to parse DOM listing: %s", e)
            return None

    def _parse_single_listing(self, item: dict) -> Listing | None:
        """Parse a listing from JSON data (API or __NEXT_DATA__)."""
        try:
            listing_id = str(item.get("id") or item.get("listingId") or "")
            title = item.get("localizedTitle") or item.get("title") or item.get("name") or ""
            if not listing_id and not title:
                logger.debug("Skipping listing with missing id/title: %s", item.get("id"))
                return None

            # Price — new format has {value, pretty, currency}. For range-only
            # prices use the midpoint: taking max biased range listings up
            # (while the DOM fallback grabbed the first/min figure — the two
            # strategies disagreed on the same listing).
            price_raw = item.get("price", {})
            if isinstance(price_raw, dict):
                price = price_raw.get("value") or price_raw.get("amount")
                if not price:
                    p_min, p_max = price_raw.get("min"), price_raw.get("max")
                    if p_min and p_max:
                        price = (p_min + p_max) / 2
                    else:
                        price = p_min or p_max or 0
            else:
                price = price_raw or 0

            # URL — new format already has full URL
            url = item.get("url") or item.get("listingUrl") or ""
            if url and not url.startswith("http"):
                url = f"{PROPERTYGURU_BASE_URL}{url}"

            # Address — new format uses fullAddress + additionalData
            address = item.get("fullAddress") or ""
            additional = item.get("additionalData", {}) or {}

            # Legacy address format fallback
            if not address:
                address_raw = item.get("address", {})
                if isinstance(address_raw, dict):
                    address = address_raw.get("streetAddress") or address_raw.get("full") or address_raw.get("street", "")
                elif isinstance(address_raw, str):
                    address = address_raw

            # District info from additionalData (new format)
            district = additional.get("districtCode") or ""
            district_name = additional.get("districtText") or ""
            region = additional.get("regionText") or ""

            # Legacy district fallback
            if not district:
                address_raw = item.get("address", {})
                if isinstance(address_raw, dict):
                    district = address_raw.get("district") or address_raw.get("districtCode", "")
                    district_name = district_name or address_raw.get("districtName") or address_raw.get("areaName", "")
                    region = region or address_raw.get("region") or address_raw.get("regionName", "")

            # Lat/lng
            latitude = _safe_float(item.get("latitude") or item.get("lat"))
            longitude = _safe_float(item.get("longitude") or item.get("lng"))

            # Rooms — new format has bedrooms/bathrooms at top level.
            # Explicit None checks: `or` swallowed a falsy 0, so a studio
            # (bedrooms=0) fell through to the next key / None.
            beds = _safe_int(_first_present(item, "bedrooms", "beds", "bedroom"))
            baths = _safe_int(_first_present(item, "bathrooms", "baths", "bathroom"))

            # Area — new format has floorArea as number, area.localeStringValue as string.
            # NOTE: landArea is NOT a fallback for strata floor area — it inflated
            # area (understating PSF) for any listing that hit that path.
            sqft = _safe_float(item.get("floorArea") or item.get("size"))
            floor_area_sqm = _safe_float(item.get("floorAreaSqm") or item.get("floorAreaMetric"))
            land_area_sqft = _safe_float(item.get("landAreaSqft"))

            # Unit sanity: if floorArea was actually delivered in sqm (ratio to
            # the sqm field ~1 instead of ~10.76), convert — a silent sqm/sqft
            # mixup overstates PSF ~10.8x.
            if sqft and floor_area_sqm and floor_area_sqm > 0:
                if sqft / floor_area_sqm < 2.0:
                    sqft = floor_area_sqm * 10.7639
            elif not sqft and floor_area_sqm:
                sqft = floor_area_sqm * 10.7639

            # PSF — new format has pricePerArea.localeStringValue as string
            psf = _safe_float(item.get("psf") or item.get("pricePerSqft"))
            if psf is None:
                psf_text = item.get("psfText") or ""
                if not psf_text:
                    ppa = item.get("pricePerArea", {})
                    if isinstance(ppa, dict):
                        psf_text = ppa.get("localeStringValue", "")
                if psf_text:
                    m = re.search(r'[\d,]+\.?\d*', psf_text.replace(",", ""))
                    if m:
                        psf = _safe_float(m.group(0))

            # Project name — new format uses localizedTitle
            project_name = item.get("localizedTitle") or item.get("projectName")
            project = item.get("project", {})
            if isinstance(project, dict):
                project_name = project_name or project.get("name")

            # Developer — only use if it's actually a developer listing
            developer = None
            if item.get("isDeveloperListing"):
                developer_raw = item.get("developer")
                if isinstance(developer_raw, dict):
                    developer = developer_raw.get("name") or developer_raw.get("developerName")
                elif isinstance(developer_raw, str):
                    developer = developer_raw
            if not developer:
                developer = item.get("developerName")

            total_units = _safe_int(item.get("totalUnits"))
            if isinstance(project, dict):
                total_units = total_units or _safe_int(project.get("totalUnits"))

            # Dates — new format has postedOn.text / postedOn.unix
            posted = item.get("postedOn", {})
            if isinstance(posted, dict):
                listing_date = posted.get("text") or item.get("listingDate")
            else:
                listing_date = item.get("listingDate") or item.get("postedDate") or item.get("datePosted")

            # MRT info — new format has mrt.nearbyText
            mrt_info = _extract_mrt_info(item)

            # Description
            description = item.get("description") or item.get("shortDescription")
            if description and len(description) > 500:
                description = description[:500] + "..."

            # Facing
            facing = item.get("facing") or item.get("unitFacing")

            # Tenure — prefer human-readable from badges, fallback to additionalData code
            tenure = item.get("tenure") or item.get("tenureType")

            # Property type and built year from badges/listingFeatures
            property_type = item.get("propertyType") or item.get("propertyTypeName")
            built_year = _safe_int(item.get("builtYear") or item.get("completionYear"))

            # Parse badges for tenure/type/built_year (new format)
            tags = []
            badges = item.get("badges", [])
            if isinstance(badges, list):
                for badge in badges:
                    if isinstance(badge, dict):
                        text = badge.get("text", "")
                        name = badge.get("name", "")
                        if text:
                            tags.append(text)
                        if name == "tenure" and text and not tenure:
                            tenure = text
                        elif name == "unit_type" and text and not property_type:
                            property_type = text
                        elif name == "launch" and text and not built_year:
                            m = re.search(r'\d{4}', text)
                            if m:
                                built_year = int(m.group(0))
                    elif isinstance(badge, str):
                        tags.append(badge)

            # Fallback tenure from additionalData code
            if not tenure:
                tenure = additional.get("tenure")

            # Also check listingFeatures for data
            features = item.get("listingFeatures", [])
            if isinstance(features, list):
                for feat in features:
                    if isinstance(feat, dict):
                        text = feat.get("text", "")
                        auto_id = feat.get("dataAutomationId", "")
                        if "tenure" in auto_id and text and not tenure:
                            tenure = text
                        elif "unit-type" in auto_id and text and not property_type:
                            property_type = text
                        elif "build-year" in auto_id and text and not built_year:
                            m = re.search(r'\d{4}', text)
                            if m:
                                built_year = int(m.group(0))

            # Image — new format uses thumbnail
            image_url = item.get("thumbnail") or None
            if not image_url:
                images = item.get("images", []) or item.get("medias", []) or item.get("photos", [])
                if images and isinstance(images, list):
                    first = images[0]
                    if isinstance(first, dict):
                        image_url = first.get("url") or first.get("src")
                    elif isinstance(first, str):
                        image_url = first

            # Agent
            agent_name = _extract_agent_name(item)
            agent_phone = _extract_agent_phone(item)

            return PGListing(
                id=listing_id,
                title=title,
                price=int(price),
                url=url,
                address=address or None,
                district=normalize_district(district or "") or (district or None),
                district_name=district_name or None,
                region=region or None,
                beds=beds,
                baths=baths,
                sqft=sqft,
                psf=psf,
                property_type=property_type,
                tenure=tenure,
                floor_level=item.get("floorLevel"),
                furnishing=item.get("furnishing"),
                facing=facing,
                built_year=built_year,
                top_year=_safe_int(item.get("topYear")),
                latitude=latitude,
                longitude=longitude,
                project_name=project_name,
                developer=developer,
                total_units=total_units,
                listing_date=listing_date,
                mrt_info=mrt_info,
                description=description,
                listing_agent=agent_name,
                agent_phone=agent_phone,
                image_url=image_url,
                floor_area_sqm=floor_area_sqm,
                land_area_sqft=land_area_sqft,
                tags=tags,
            )

        except Exception as e:
            logger.warning("Failed to parse listing: %s", e)
            return None

    def _propagate_coordinates(self, listings: list[Listing]) -> None:
        """Fill missing lat/lng using other listings from the same project."""
        by_project: dict[str, tuple[float, float]] = {}

        for listing in listings:
            key = (listing.project_name or listing.title or "").strip().lower()
            if not key:
                continue
            if listing.latitude is not None and listing.longitude is not None:
                by_project[key] = (listing.latitude, listing.longitude)

        if not by_project:
            return

        for listing in listings:
            if listing.latitude is not None and listing.longitude is not None:
                continue
            key = (listing.project_name or listing.title or "").strip().lower()
            if not key:
                continue
            coords = by_project.get(key)
            if coords:
                listing.latitude, listing.longitude = coords


def _safe_int(val) -> int | None:
    if val is None:
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def _first_present(item: dict, *keys):
    """First key whose value is not None — unlike `or`-chaining, a falsy 0
    (studio bedrooms) is a real value, not a miss."""
    for k in keys:
        val = item.get(k)
        if val is not None:
            return val
    return None


# Plausible minimum strata sqft per bed count (the lower bounds of
# FullScorer._BEDROOM_SQFT_RANGES) — used by the DOM-path sqm guard.
_MIN_SQFT_BY_BEDS = {1: 400, 2: 600, 3: 850, 4: 1200, 5: 1600}


def _safe_float(val) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _extract_agent_name(item: dict) -> str | None:
    agent = item.get("agent") or item.get("agentInfo") or {}
    if isinstance(agent, dict):
        return agent.get("name") or agent.get("agentName")
    return None


def _extract_agent_phone(item: dict) -> str | None:
    agent = item.get("agent") or item.get("agentInfo") or {}
    if isinstance(agent, dict):
        return agent.get("phone") or agent.get("mobile") or agent.get("contactNumber")
    return None


def _extract_mrt_info(item: dict) -> str | None:
    """Extract MRT proximity info from various possible field locations."""
    mrt = item.get("mrt") or item.get("nearestMrt")
    if mrt:
        if isinstance(mrt, dict):
            # New format: mrt.nearbyText = "6 min (540 m) from EW7 Eunos MRT Station"
            nearby = mrt.get("nearbyText")
            if nearby:
                return nearby
            # Legacy format
            name = mrt.get("name") or mrt.get("stationName", "")
            dist = mrt.get("distance") or mrt.get("distanceInMeters", "")
            walking = mrt.get("walkingTime") or mrt.get("walkingTimeInMins", "")
            parts = [name]
            if dist:
                parts.append(f"{dist}m")
            if walking:
                parts.append(f"{walking} min walk")
            return " - ".join(p for p in parts if p)
        return str(mrt)

    transport = item.get("transportInfo") or item.get("nearbyTransport", [])
    if isinstance(transport, list) and transport:
        first = transport[0]
        if isinstance(first, dict):
            return first.get("description") or first.get("name")
        return str(first)

    return None


def _stable_listing_id(url: str, title: str, address: str, sqft: float) -> str:
    """Generate a stable hash ID when listing id is missing.

    PRICE is deliberately excluded: with price in the hash, the same unit at a
    new ask became a brand-new record by construction — orphaning its price
    history and making every reprice look like fresh inventory (#3b).
    """
    raw = f"{url}|{title}|{address}|{sqft}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:12]


def _sleep_with_jitter(base_seconds: float, jitter: float = 0.3) -> None:
    if base_seconds <= 0:
        return
    jitter = max(0.0, min(0.9, jitter))
    factor = random.uniform(1 - jitter, 1 + jitter)
    time.sleep(base_seconds * factor)
