"""FastAPI routes for the WalmartAPI page.

Self-contained: nothing here imports ``WalmartSheet`` (protected files) and
nothing in ``main.py`` references this package. ``python -m WalmartAPI`` serves
these two routes on their own port (see ``__main__.py``); wiring them into the
main app is deliberately deferred.

    GET  /walmart-api                  the page
    POST /api/walmart-api/lookup       {"upc": "656605531151"} -> lookup result
    POST /api/walmart-api/wysi-pull    cached WYSIWYG SKU + Discogs -> form fields
    POST /api/walmart-api/discogs-search  {"text": "..."} -> form fields

The WysiPull/Search buttons on the create screen read the same Discogs API the
main app uses: ``walmart_context_cache.json`` supplies the SKU the Walmart
Exporter last generated (or the main app's cache route when that file is not
local), and the cached ``discogsUrl`` is resolved to a release, mapped onto the
create form. Search does the same with whatever text is typed in the SKU box
(URL, release ID, barcode, or artist/title).

Two Walmart calls per lookup, both read-only:

1. ``GET /v3/items/walmart/search`` -- the whole Walmart catalog (is this item
   already sold on Walmart by anyone?).
2. ``GET /v3/items/{upc}?productIdType=UPC`` -- *our* catalog (do we already
   have an offer for it, and is it live?).

The second one 400s on a bad check digit and 4xx on "not ours", so it is
wrapped -- a failed seller lookup is information, not an error.
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import sys
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Body
from fastapi.responses import FileResponse, JSONResponse

from .walmart_api import WalmartAPI, WalmartAPIError, load_env

router = APIRouter()

_client: Optional[WalmartAPI] = None
_client_lock = threading.Lock()


def _get_client() -> WalmartAPI:
    """One client per process so the 15-minute token is reused across scans."""
    global _client
    with _client_lock:
        if _client is None:
            _client = WalmartAPI(timeout=25.0)
        return _client


def resource_path(relative_path: str) -> str:
    """Same resolution order used by WalmartSheet/walmart.py (dev + PyInstaller)."""
    if getattr(sys, "frozen", False):
        base_local = os.path.dirname(sys.executable)
        try:
            base_bundled = sys._MEIPASS  # pyright: ignore[reportAttributeAccessIssue]
        except Exception:
            base_bundled = os.path.abspath(".")
        local_path = os.path.join(base_local, relative_path)
        bundled_path = os.path.join(base_bundled, relative_path)
        if os.path.exists(local_path):
            return local_path
        return bundled_path
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), relative_path)


@router.get("/walmart-api")
async def serve_walmart_api_page():
    return FileResponse(resource_path(os.path.join("WalmartAPI", "walmart_api.html")))


# --------------------------------------------------------------- lookup core --

def _candidate_queries(digits: str) -> List[Dict[str, str]]:
    """Identifier variants, most-likely first.

    A 12-digit UPC and its 13-digit EAN and 14-digit GTIN are the same barcode.
    Walmart treats them as different query params, so try the shapes we have not
    tried yet until one returns a hit.
    """
    if len(digits) == 12:
        return [{"upc": digits}, {"ean": "0" + digits}, {"gtin": "00" + digits}]
    if len(digits) == 13:
        return [{"ean": digits}, {"upc": digits[1:]}, {"gtin": "0" + digits}]
    if len(digits) == 14:
        return [{"gtin": digits}, {"upc": digits[2:]}, {"ean": digits[1:]}]
    if len(digits) == 8:  # EAN-8
        return [{"upc": digits}, {"ean": digits}]
    return [{"upc": digits}]


def _catalog_items(payload: Any) -> List[Dict[str, Any]]:
    if isinstance(payload, dict):
        items = payload.get("items")
        if isinstance(items, list):
            return items
    return []


def _text(value: Any, limit: Optional[int] = None) -> str:
    """Decode the HTML entities Walmart puts in its free text.

    The catalog/search payloads come back with ``Obituary&apos;s`` and
    ``&quot;senseless gurgles&quot;`` literally in the strings, so a page that
    escapes for HTML renders the entity itself. Decode once, here, and both the
    page and the raw JSON show real characters. The page still escapes on the way
    back into the DOM, so this is not an XSS hole.
    """
    out = html.unescape(str(value if value is not None else ""))
    return out[:limit] if limit else out


def _summarise_catalog_item(item: Dict[str, Any]) -> Dict[str, Any]:
    props = item.get("properties") or {}
    images = item.get("images") or []
    image = ""
    if images and isinstance(images[0], dict):
        image = images[0].get("url", "")
    price = item.get("price")
    amount = price.get("amount") if isinstance(price, dict) else price
    categories = props.get("categories") or []
    return {
        "itemId": item.get("itemId", ""),
        "title": _text(item.get("title")),
        "brand": _text(item.get("brand")),
        "productType": _text(item.get("productType")),
        "price": amount,
        "currency": (price or {}).get("currency") if isinstance(price, dict) else "USD",
        "isMarketPlaceItem": bool(item.get("isMarketPlaceItem")),
        "image": image,
        "categories": [_text(c) for c in categories],
        "description": _text(item.get("description"), 600),
    }


def _summarise_seller_item(payload: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return None
    rows = payload.get("ItemResponse")
    if isinstance(rows, list):
        row = rows[0] if rows else None
    elif isinstance(rows, dict):
        row = rows
    else:
        row = None
    if not row:
        return None

    price = row.get("price") or {}
    reasons = row.get("unpublishedReasons") or {}
    reason_list = reasons.get("reason") if isinstance(reasons, dict) else None
    if isinstance(reason_list, str):
        reason_list = [reason_list]

    return {
        "sku": row.get("sku", ""),
        "itemId": row.get("itemId", ""),
        "wpid": row.get("wpid", ""),
        "productName": _text(row.get("productName")),
        "price": price.get("amount"),
        "currency": price.get("currency", "USD"),
        "publishedStatus": row.get("publishedStatus", ""),
        "lifecycleStatus": row.get("lifecycleStatus", ""),
        "unpublishedReasons": [_text(r) for r in (reason_list or [])],
        "availability": row.get("availability", ""),
        "condition": _text(row.get("condition")),
        "productType": _text(row.get("productType")),
        "shelf": _text(row.get("shelf")),
        "upc": row.get("upc", ""),
        "gtin": row.get("gtin", ""),
    }


def _decide(catalog: List[Dict[str, Any]], seller: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """Turn the two lookups into one plain-English verdict."""
    if seller:
        if seller.get("publishedStatus") == "PUBLISHED":
            return {
                "code": "yours-live",
                "headline": "Already yours, and live",
                "detail": "Your offer is published. A second feed would overwrite the existing listing, not create one.",
            }
        if seller.get("publishedStatus"):
            return {
                "code": "yours-unpublished",
                "headline": "Already yours, but not live",
                "detail": "Your offer exists in the catalog but is UNPUBLISHED - fix the listed reason rather than re-listing it.",
            }
    if catalog:
        marketplace = [i for i in catalog if i.get("isMarketPlaceItem")]
        if marketplace:
            return {
                "code": "offer",
                "headline": "In Walmart's catalog - offer only (MP_ITEM_MATCH)",
                "detail": "Another seller already has this item. Add an offer against the existing catalog item; no full item setup needed.",
            }
        return {
            "code": "offer",
            "headline": "In Walmart's catalog - offer only (MP_ITEM_MATCH)",
            "detail": "Walmart (first-party) sells this item, so an offer can be matched against it instead of a full item setup.",
        }
    return {
        "code": "new",
        "headline": "Not in Walmart - full item setup (MP_ITEM)",
        "detail": "No catalog match. This needs a complete MP_ITEM payload, not an offer.",
    }


@router.post("/api/walmart-api/lookup")
async def walmart_api_lookup(data: dict = Body(...)) -> Any:
    raw = str(data.get("upc") or data.get("gtin") or "")
    digits = re.sub(r"\D", "", raw)

    if not digits:
        return JSONResponse(status_code=400, content={"ok": False, "error": "No digits in that barcode."})
    if not 8 <= len(digits) <= 14:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": f"UPC/GTIN should be 8-14 digits, got {len(digits)}."},
        )

    warnings: List[str] = []
    catalog_items: List[Dict[str, Any]] = []
    used_query: Dict[str, str] = {}

    try:
        api = _get_client()
    except WalmartAPIError as exc:
        return JSONResponse(status_code=500, content={"ok": False, "error": str(exc)})

    # 1. Walmart-wide catalog search, trying identifier variants until one hits.
    for query in _candidate_queries(digits):
        try:
            payload = api.search_catalog(**query)
        except WalmartAPIError as exc:
            # A 400/404 on a derived variant (EAN for a UPC, etc.) is expected
            # noise -- only surface genuine failures.
            if exc.status not in (400, 404):
                warnings.append(f"catalog search {query}: {exc}")
            continue
        items = _catalog_items(payload)
        if items:
            catalog_items = [_summarise_catalog_item(i) for i in items]
            used_query = query
            break
        used_query = query

    # 2. Our own catalog. A 400 here is usually an invalid check digit.
    seller_item: Optional[Dict[str, Any]] = None
    check_digit_error = False
    try:
        seller_item = _summarise_seller_item(api.get_item(digits, id_type="UPC"))
    except WalmartAPIError as exc:
        if exc.status == 400:
            check_digit_error = "check digit" in str(exc.payload).lower()
            if check_digit_error:
                warnings.append("Barcode failed Walmart's check-digit validation - rescan or retype it.")
        elif exc.status != 404:
            warnings.append(f"seller lookup: {exc}")

    decision = _decide(catalog_items, seller_item)
    if decision["code"] == "new" and check_digit_error:
        decision = {
            "code": "invalid",
            "headline": "Barcode failed validation",
            "detail": "Walmart rejected this UPC's check digit, so 'not found' here means nothing. Rescan or retype the number.",
        }

    return {
        "ok": True,
        "upc": digits,
        "matched_query": used_query,
        "decision": decision,
        "catalog": {"found": bool(catalog_items), "items": catalog_items},
        "seller": {"found": bool(seller_item), "item": seller_item},
        "warnings": warnings,
    }


# ------------------------------------------------------------ pending list --

PENDING_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pending.json")
_pending_lock = threading.Lock()


def _gtin14(digits: str) -> str:
    return digits.zfill(14) if 0 < len(digits) <= 14 else digits


@router.get("/api/walmart-api/pending")
async def walmart_api_pending() -> Any:
    """The staged list, as it stands on disk."""
    with _pending_lock:
        rows = _read_pending()
    return {"ok": True, "pending": len(rows), "items": rows}


@router.post("/api/walmart-api/stage")
async def walmart_api_stage(data: Dict[str, Any] = Body(...)) -> Any:
    """Add a Walmart-catalog hit to the pending list.

    Deliberately local: this writes ``WalmartAPI/pending.json`` and nothing else.
    No catalog write, no feed, and nothing in ``WalmartSheet/`` is touched -- this
    is the input a later submit step would read.

    The card fields come from the page, which already has them from the lookup, so
    adding an item costs no extra Walmart API call.
    """
    digits = re.sub(r"\D", "", str(data.get("upc") or ""))
    if not digits:
        return JSONResponse(status_code=400, content={"ok": False, "error": "No barcode to add."})

    item = data.get("item") if isinstance(data.get("item"), dict) else {}
    record = {
        "upc": digits,
        "gtin": _gtin14(digits),
        "addedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "decision": str(data.get("decision") or ""),
        "title": str(item.get("title") or ""),
        "brand": str(item.get("brand") or ""),
        "productType": str(item.get("productType") or ""),
        "itemId": str(item.get("itemId") or ""),
        "price": item.get("price"),
        "currency": str(item.get("currency") or "USD"),
        "image": str(item.get("image") or ""),
        "isMarketPlaceItem": bool(item.get("isMarketPlaceItem")),
    }

    with _pending_lock:
        rows = _read_pending()
        existing = next((r for r in rows if r.get("upc") == digits), None)
        if existing:
            existing.update(record)
            added = False
        else:
            rows.append(record)
            added = True
        _write_pending(rows)

    return {
        "ok": True,
        "added": added,
        "pending": len(rows),
        "record": record,
        "file": os.path.relpath(PENDING_FILE, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    }


@router.post("/api/walmart-api/unstage")
async def walmart_api_unstage(data: Dict[str, Any] = Body(...)) -> Any:
    """Drop a staged item -- the Remove side of + Add. Local only, no Walmart call."""
    digits = re.sub(r"\D", "", str(data.get("upc") or ""))
    if not digits:
        return JSONResponse(status_code=400, content={"ok": False, "error": "No barcode to remove."})

    with _pending_lock:
        rows = _read_pending()
        kept = [r for r in rows if r.get("upc") != digits]
        removed = len(kept) != len(rows)
        if removed:
            _write_pending(kept)

    return {"ok": True, "removed": removed, "pending": len(kept), "record": None}


_LISTING_TEXT_LIMITS = {
    "productName": 200,
    "brand": 100,
    "manufacturerPartNumber": 60,
    "genre": 80,
    "sku": 60,
    "shortDescription": 4000,
}
_LISTING_CONDITIONS = ("New", "Refurbished", "Used")


_CREATE_TEXT_LIMITS = {
    "sku": 60,
    "productName": 200,
    "description": 4000,
    "keyFeature1": 200,
    "keyFeature2": 200,
    "keyFeature3": 200,
    "mainImageUrl": 1000,
    "productSubcategory": 120,
    "productType": 60,
    "manufacturerPartNumber": 60,
    "brand": 100,
    "shippingWeight": 20,
    "countryOfOrigin": 60,
    "netContent": 20,
    "netContentUnit": 20,
    "siteStartDate": 10,
}
_CREATE_REQUIRED = (
    ("sku", "SKU"),
    ("productName", "Product name"),
    ("description", "Site description"),
    ("brand", "Brand name"),
    ("mainImageUrl", "Main image URL"),
    ("productSubcategory", "Product subcategory"),
    ("manufacturerPartNumber", "MPN"),
)
_CREATE_FULFILLMENT = ("Seller Fulfilled", "Walmart Fulfilled")
_CREATE_MEDIA_FORMATS = (
    "Cassette Tape", "CD", "Vinyl", "DVD", "Blu-ray", "VHS",
    "8-Track Cartridge", "Reel-to-Reel Tape", "Mixed Media", "Other",
)


def _pick(value: Any, allowed: tuple, default: str) -> str:
    text = str(value or "").strip()
    return text if text in allowed else default


def _is_true(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "on", "yes")
    return bool(value)


# ------------------------------------------- wysiwyg + discogs field lookup --

_WYSIWYG_DEFAULT_URL = "http://127.0.0.1:8008"
_DISCOGS_API = "https://api.discogs.com"
_DISCOGS_LISTING_RE = re.compile(r"(?:sell|shop)/item/(\d+)", re.IGNORECASE)
_DISCOGS_RELEASE_RE = re.compile(r"release/(\d+)", re.IGNORECASE)
_DISCOGS_MASTER_RE = re.compile(r"master/(\d+)", re.IGNORECASE)

_COUNTRY_NAMES = {
    "US": "United States", "USA": "United States",
    "UK": "United Kingdom", "GB": "United Kingdom",
    "CA": "Canada", "AU": "Australia", "DE": "Germany",
    "FR": "France", "JP": "Japan", "NL": "Netherlands",
}
_WALMART_AUDIO_FORMATS = ("Cassette Tape", "CD", "Vinyl")
_WYSIWYG_CONDITION_NAMES = (
    "Factory New In Resealable Plastic Sleeve",
    "Factory New Not Sealed",
    "Factory Sealed",
    "Used Like New (NM-)",
    "Used Like New",
    "Used Very Good",
    "Used Good",
    "Sealed",
)


def _condition_from_comments(text: Any) -> tuple:
    """Seller comments start with the WYSIWYG condition phrase, e.g.
    "Used Very Good- 1988 USA Cassette ...". Return (condition, modifier)."""
    value = _clean_text(text)
    for name in _WYSIWYG_CONDITION_NAMES:
        match = re.match(
            rf"^{re.escape(name)}\s*([+-]{{1,2}})?(?=\s|$|,)", value, re.IGNORECASE
        )
        if match:
            return name, (match.group(1) or "")
    return "", ""
_SKU_IN_TEXT_RE = re.compile(
    r"\d{3,6}-[A-Za-z]{1,4}\d{4}-\d{4}(?:-[A-Za-z0-9]+){0,4}", re.IGNORECASE
)


class _LookupError(RuntimeError):
    pass


def _wysiwyg_base_url() -> str:
    return (os.environ.get("WYSIWYG_APP_URL") or _WYSIWYG_DEFAULT_URL).rstrip("/")


def _cached_wysiwyg_context() -> Dict[str, Any]:
    """The Walmart Exporter writes this cache; read the file directly when local."""
    try:
        with open(resource_path("walmart_context_cache.json"), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _wysiwyg_data_dirs() -> List[str]:
    dirs: List[str] = []
    env_dir = os.environ.get("WYSIWYG_DIR")
    if env_dir:
        dirs.append(env_dir)
    if getattr(sys, "frozen", False):
        dirs.append(os.path.dirname(sys.executable))
    dirs.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    dirs.append(r"C:\FYRTOOLS\WYSIWYG")
    unique: List[str] = []
    for folder in dirs:
        if folder and os.path.isdir(folder) and folder not in unique:
            unique.append(folder)
    return unique


def _latest_history_url() -> str:
    """Newest Discogs URL the main app scraped, across dev and installed dirs."""
    best_path = ""
    best_mtime = 0.0
    for folder in _wysiwyg_data_dirs():
        path = os.path.join(folder, "wysiwyg_history.json")
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if mtime > best_mtime:
            best_path, best_mtime = path, mtime
    if not best_path:
        return ""
    try:
        with open(best_path, "r", encoding="utf-8") as fh:
            rows = json.load(fh)
    except (OSError, ValueError):
        return ""
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get("url"):
            return str(row["url"])
    return ""


def _extract_sku(text: str) -> str:
    match = _SKU_IN_TEXT_RE.search(str(text or ""))
    return match.group(0).upper() if match else ""


def _clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", html.unescape(str(value if value is not None else ""))).strip()


def _discogs_headers() -> Dict[str, str]:
    token = os.environ.get("DISCOGS_TOKEN") or load_env().get("DISCOGS_TOKEN", "")
    if not token:
        raise _LookupError("DISCOGS_TOKEN is not set; add it to .env to use Discogs.")
    return {
        "User-Agent": "WYSIWYG-WalmartAPI/1.0",
        "Authorization": f"Discogs token={token}",
    }


async def _discogs_get(client: httpx.AsyncClient, path: str,
                       params: Optional[Dict[str, Any]] = None) -> Any:
    resp = await client.get(_DISCOGS_API + path, headers=_discogs_headers(), params=params)
    if resp.status_code == 401:
        raise _LookupError("Discogs rejected the token (401). Check DISCOGS_TOKEN in .env.")
    if resp.status_code == 404:
        raise _LookupError("Discogs has no record at that URL.")
    if resp.status_code == 429:
        raise _LookupError("Discogs rate limit hit (429). Wait a minute and try again.")
    if resp.status_code >= 400:
        raise _LookupError(f"Discogs API returned {resp.status_code}.")
    try:
        return resp.json()
    except ValueError:
        raise _LookupError("Discogs returned a non-JSON response.")


def _tag_parts(sku: str) -> List[str]:
    return [part for part in str(sku or "").upper().split("-") if part]


def _condition_from_sku(sku: str) -> str:
    parts = _tag_parts(sku)
    if "NEW" in parts:
        return "New"
    if "USED" in parts:
        return "Used"
    return ""


def _date_from_sku(sku: str) -> str:
    parts = _tag_parts(sku)
    if len(parts) < 3:
        return ""
    match = re.match(r"^[A-Z]{1,4}(\d{4})$", parts[1])
    if match:
        year = match.group(1)
    elif len(parts[1]) == 4 and parts[1].isdigit():
        year = parts[1]
    else:
        return ""
    if len(parts[2]) == 4 and parts[2].isdigit():
        month, day = int(parts[2][:2]), int(parts[2][2:])
        if 1 <= month <= 12 and 1 <= day <= 31:
            return f"{year}-{parts[2][:2]}-{parts[2][2:]}"
    return ""


def _format_summary(release: Dict[str, Any]) -> tuple:
    names: List[str] = []
    descriptions: List[str] = []
    qty = 1
    for fmt in release.get("formats") or []:
        if not isinstance(fmt, dict):
            continue
        names.append(_clean_text(fmt.get("name")))
        for desc in fmt.get("descriptions") or []:
            descriptions.append(_clean_text(desc))
        try:
            raw_qty = int(fmt.get("qty") or 0)
        except (TypeError, ValueError):
            raw_qty = 0
        if raw_qty > 0:
            qty = raw_qty

    raw = " ".join(names + descriptions).lower()
    if "box set" in raw or ("all media" in raw and len(names) > 1):
        media, display = "Mixed Media", "Box Set"
    elif "cassette" in raw:
        media, display = "Cassette Tape", "Cassette"
    elif "vinyl" in raw or "lp" in raw or '"' in raw:
        media, display = "Vinyl", "LP Vinyl"
    elif "dvd" in raw:
        media, display = "DVD", "DVD"
    elif "blu-ray" in raw or "blu ray" in raw:
        media, display = "Blu-ray", "Blu-ray"
    elif "vhs" in raw:
        media, display = "VHS", "VHS"
    elif "8-track" in raw:
        media, display = "8-Track Cartridge", "8-Track Cartridge"
    elif "reel" in raw:
        media, display = "Reel-to-Reel Tape", "Reel-to-Reel Tape"
    elif "cd" in raw:
        media, display = "CD", "CD"
    else:
        media, display = "Other", "Other"
    return media, display, qty


def _release_upc(release: Dict[str, Any]) -> str:
    """Barcode (Scanned) preferred, else the first usable Barcode, digits only."""
    fallback = ""
    for ident in release.get("identifiers") or []:
        if not isinstance(ident, dict) or str(ident.get("type", "")).lower() != "barcode":
            continue
        digits = re.sub(r"\D", "", str(ident.get("value") or ""))
        if not 8 <= len(digits) <= 14:
            continue
        if "scanned" in str(ident.get("description") or "").lower():
            return digits
        if not fallback:
            fallback = digits
    return fallback


def _wysiwyg_media_condition(grade: Any) -> str:
    text = _clean_text(grade).lower()
    if not text:
        return ""
    if text.startswith("mint"):
        return "Factory Sealed"
    if "near mint" in text:
        return "Used Like New"
    if "very good plus" in text:
        return "Used Very Good"
    if text.startswith("very good") or text.startswith("good"):
        return "Used Good"
    if text.startswith("fair") or text.startswith("poor"):
        return "Used Good"
    return ""


def _wysiwyg_sleeve_condition(grade: Any) -> str:
    text = _clean_text(grade).lower()
    if not text:
        return ""
    if "near mint" in text:
        return "Near Mint (NM-)" if "m-" in text else "Near Mint"
    if text.startswith("mint"):
        return "Near Mint"
    if "very good" in text:
        return "Very Good"
    if text.startswith("good"):
        return "Good"
    if text.startswith("fair") or text.startswith("poor"):
        return "Acceptable"
    if text.startswith("generic"):
        return "Very Good"
    return ""


def _walmart_condition(listing: Optional[Dict[str, Any]], media_condition: str) -> str:
    if media_condition in ("Factory Sealed", "Sealed", "Factory New Not Sealed",
                           "Factory New In Resealable Plastic Sleeve"):
        return "New"
    if not listing:
        return ""
    comments = _clean_text(listing.get("comments"))
    if re.search(r"\bsealed\b", comments, re.IGNORECASE):
        return "New"
    return "Used"


def _release_fields(release: Dict[str, Any], listing: Optional[Dict[str, Any]],
                    sku: str, context: Dict[str, Any],
                    strip_oop: bool = True) -> Dict[str, Any]:
    artists = []
    for artist in release.get("artists") or []:
        if not isinstance(artist, dict):
            continue
        name = re.sub(r"\s*\(\d+\)$", "", _clean_text(artist.get("anv") or artist.get("name"))).strip()
        if name:
            artists.append(name)
    artist_line = ", ".join(artists)

    title = _clean_text(release.get("title"))
    media, display, qty = _format_summary(release)
    media_desc = f"{qty}x{display}" if qty > 1 else display
    audio = "Audio " if media in _WALMART_AUDIO_FORMATS else ""

    labels = [label for label in release.get("labels") or [] if isinstance(label, dict)]
    label_names: List[str] = []
    catno = ""
    for entry in labels:
        name = re.sub(r"\s*\(\d+\)$", "", _clean_text(entry.get("name"))).strip()
        if name and name not in label_names:
            label_names.append(name)
    if labels:
        catno = _clean_text(labels[0].get("catno"))
        if catno.lower() in ("none", "n/a", "-"):
            catno = ""
    if not catno:
        for ident in release.get("identifiers") or []:
            if isinstance(ident, dict) and str(ident.get("type", "")).lower() == "barcode":
                barcode = re.sub(r"\D", "", str(ident.get("value") or ""))
                if 8 <= len(barcode) <= 14:
                    catno = barcode
                    break

    label = " / ".join(label_names)
    country = _clean_text(release.get("country"))
    country_label = _COUNTRY_NAMES.get(country.upper(), country)

    upc = _release_upc(release)
    listing_comments = (listing or {}).get("comments") or ""
    comment_condition, media_modifier = _condition_from_comments(listing_comments)
    media_condition = comment_condition or _wysiwyg_media_condition((listing or {}).get("condition"))
    sleeve_condition = _wysiwyg_sleeve_condition((listing or {}).get("sleeve_condition"))

    description = _clean_text(context.get("generatedDescription"))
    if not description and listing:
        description = _clean_text(listing.get("comments"))
    if not description:
        description = _clean_text(release.get("notes"))
    if strip_oop:
        description = description.replace("is Out-of-Print", "").replace("Out-of-Print", "")
    description = re.sub(r"\s+", " ", description).strip(" -")
    tail = f"{label} - {catno}" if label and catno else (label or catno)
    if description and tail and tail.lower() not in description.lower():
        description = f"{description} - {tail}"
    elif not description:
        description = tail

    fields: Dict[str, Any] = {
        "productName": (
            f"{artist_line} - {title} - {audio}{media_desc}" if artist_line and title else title
        ),
        "description": description[:4000],
        "brand": label_names[0] if label_names else "",
        "manufacturerPartNumber": catno,
        "mediaFormat": media,
        "countryOfOrigin": country_label,
        "artist": artist_line,
        "title": title,
        "upc": upc,
        "mediaCondition": media_condition,
        "mediaModifier": media_modifier,
        "sleeveCondition": sleeve_condition,
    }

    if listing:
        condition = _walmart_condition(listing, media_condition)
        if condition:
            fields["condition"] = condition
        price = listing.get("price")
        if isinstance(price, dict):
            price = price.get("value")
        try:
            fields["price"] = f"{float(price):.2f}" if price not in (None, "") else ""
        except (TypeError, ValueError):
            fields["price"] = ""
        if not sku:
            sku = _clean_text(listing.get("location"))
    if sku:
        fields["sku"] = sku
    return {key: value for key, value in fields.items() if value}


async def _resolve_discogs(client: httpx.AsyncClient, text: str) -> tuple:
    value = text.strip()
    listing = None
    release_id = ""

    match = _DISCOGS_LISTING_RE.search(value)
    if match:
        listing = await _discogs_get(client, f"/marketplace/listings/{match.group(1)}")
        release_id = str((listing.get("release") or {}).get("id") or "")
        if not release_id:
            raise _LookupError("That Discogs listing has no linked release.")
    else:
        match = _DISCOGS_RELEASE_RE.search(value)
        if match:
            release_id = match.group(1)
        else:
            match = _DISCOGS_MASTER_RE.search(value)
            if match:
                master = await _discogs_get(client, f"/masters/{match.group(1)}")
                release_id = str(master.get("main_release") or "")
                if not release_id:
                    raise _LookupError("That Discogs master has no main release.")

    if not release_id:
        params: Dict[str, Any] = {"type": "release", "per_page": 5}
        if value.isdigit() and 8 <= len(value) <= 14:
            params["barcode"] = value
        else:
            params["q"] = value
        found = await _discogs_get(client, "/database/search", params)
        results = [row for row in found.get("results") or [] if isinstance(row, dict)]
        if not results:
            raise _LookupError(f"Discogs has no match for '{value[:80]}'.")
        release_id = str(results[0].get("id") or "")
        if not release_id:
            raise _LookupError("Discogs returned a match without a release id.")

    release = await _discogs_get(client, f"/releases/{release_id}")
    return release, listing


async def _gather_discogs_fields(text: str,
                                 context: Optional[Dict[str, Any]] = None,
                                 description: str = "") -> Dict[str, Any]:
    context = context if isinstance(context, dict) else {}
    sku = _clean_text(context.get("sku"))
    fields: Dict[str, Any] = {}
    warnings: List[str] = []
    match: Dict[str, Any] = {}

    if text:
        async with httpx.AsyncClient(timeout=20.0) as client:
            release, listing = await _resolve_discogs(client, text)
        fields.update(_release_fields(release, listing, sku, context))
        match = {
            "releaseId": release.get("id"),
            "title": _clean_text(release.get("title")),
            "url": release.get("uri") or "",
            "listing": bool(listing),
        }
    else:
        warnings.append(
            "WYSIWYG has no Discogs URL cached; only the SKU and its encoded fields were filled."
        )

    if description:
        # WYSIWYG's generated description wins over the Discogs notes.
        fields["description"] = _clean_text(description)[:4000]

    if sku:
        fields.setdefault("sku", sku)
    if not fields.get("condition"):
        condition = _condition_from_sku(sku)
        if condition:
            fields["condition"] = condition
    if not fields.get("siteStartDate"):
        site_start = _date_from_sku(sku)
        if site_start:
            fields["siteStartDate"] = site_start

    return {"fields": fields, "warnings": warnings, "match": match,
            "sku": fields.get("sku", "")}


@router.post("/api/walmart-api/wysi-pull")
async def walmart_api_wysi_pull(data: Optional[Dict[str, Any]] = Body(None)) -> Any:
    """Pull the SKU the WYSIWYG Walmart Exporter cached, then read Discogs.

    ``text`` is the clipboard the page sends: WYSIWYG's Copy SKU button puts the
    location tag there (sometimes with the description on the next line).
    """
    clip = _clean_text((data or {}).get("text"))
    # Walmart Adds sends the Discogs page currently open in the main window.
    explicit_url = _clean_text((data or {}).get("discogsUrl"))
    if explicit_url and not explicit_url.lower().startswith(("http://", "https://")):
        explicit_url = ""
    explicit_description = _clean_text((data or {}).get("description"))
    base = _wysiwyg_base_url()
    context: Dict[str, Any] = {}

    # Prefer the running app -- its cache is the freshest. Older builds only
    # served the page, so fall back to the cache file next.
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(base + "/api/walmart/cache-context")
        if resp.status_code == 200:
            try:
                fetched = resp.json()
            except ValueError:
                fetched = {}
            if isinstance(fetched, dict):
                context = fetched
    except httpx.HTTPError:
        pass

    if not context:
        context = _cached_wysiwyg_context()

    clip_sku = _extract_sku(clip)
    cached_sku = _clean_text(context.get("sku"))
    cached_url = _clean_text(context.get("discogsUrl"))
    sku = clip_sku or cached_sku

    clip_url = clip if (
        _DISCOGS_LISTING_RE.search(clip)
        or _DISCOGS_RELEASE_RE.search(clip)
        or _DISCOGS_MASTER_RE.search(clip)
    ) else ""

    target = explicit_url or clip_url
    if not target and cached_url and (
        not clip_sku or not cached_sku or clip_sku == cached_sku
    ):
        target = cached_url
    if not target:
        target = _latest_history_url()
    if not target:
        target = cached_url

    if not sku and not target:
        return JSONResponse(status_code=404, content={
            "ok": False,
            "error": ("No SKU found in the clipboard and no cached SKU from WYSIWYG. "
                      "Click Copy SKU in WYSIWYG, or generate one in the Walmart Exporter."),
        })

    lookup_context: Dict[str, Any] = {}
    if context and (not clip_sku or not cached_sku or clip_sku == cached_sku):
        lookup_context = dict(context)
    if sku:
        lookup_context["sku"] = sku

    try:
        result = await _gather_discogs_fields(target, lookup_context, explicit_description)
    except httpx.HTTPError:
        return JSONResponse(status_code=502, content={
            "ok": False, "error": "Could not reach the Discogs API.",
        })
    except _LookupError as exc:
        # The SKU is still worth putting in the box even when Discogs fails.
        fields: Dict[str, Any] = {"sku": sku} if sku else {}
        condition = _condition_from_sku(sku)
        if condition:
            fields["condition"] = condition
        site_start = _date_from_sku(sku)
        if site_start:
            fields["siteStartDate"] = site_start
        return {"ok": True, "sku": sku, "fields": fields, "match": {},
                "warnings": [str(exc)]}

    if sku:
        result["fields"]["sku"] = sku
        result["sku"] = sku
    return {"ok": True, **result}


@router.post("/api/walmart-api/listing-info")
async def walmart_api_listing_info(data: Dict[str, Any] = Body(...)) -> Any:
    """Structured fields for a Discogs listing, used by the Chrome extension.

    Returns price, UPC, public comments, SKU (location) and the media/sleeve
    condition labels the WYSIWYG form uses, so "Send to Amazon Add" can fill
    that form without re-scraping the page.
    """
    url = _clean_text(data.get("url"))
    if not url.lower().startswith(("http://", "https://")):
        return JSONResponse(status_code=400, content={
            "ok": False, "error": "A Discogs URL is required.",
        })

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            release, listing = await _resolve_discogs(client, url)
    except httpx.HTTPError:
        return JSONResponse(status_code=502, content={
            "ok": False, "error": "Could not reach the Discogs API.",
        })
    except _LookupError as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})

    fields = _release_fields(release, listing, "", {}, strip_oop=False)
    return {"ok": True, "fields": fields}


@router.post("/api/walmart-api/discogs-search")
async def walmart_api_discogs_search(data: Dict[str, Any] = Body(...)) -> Any:
    """Search Discogs with the text typed in the SKU box and return form fields."""
    text = _clean_text(data.get("text"))
    if not text:
        return JSONResponse(status_code=400, content={
            "ok": False,
            "error": "Type a Discogs URL, release ID, barcode or artist/title first.",
        })

    try:
        result = await _gather_discogs_fields(text, {})
    except httpx.HTTPError:
        return JSONResponse(status_code=502, content={
            "ok": False, "error": "Could not reach the Discogs API.",
        })
    except _LookupError as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})

    return {"ok": True, **result}


@router.post("/api/walmart-api/create")
async def walmart_api_create(data: Dict[str, Any] = Body(...)) -> Any:
    """Save the "Create item" screen for a barcode Walmart does not carry.

    Mirrors the fields Walmart's Seller Center asks for before it will list a
    new Music item: identifiers, site copy, offer, condition and the Yes/No
    attributes. The SKU box accepts a location tag
    (``8159-SC2026-1201-CASS-USED-1010``); the page derives condition, media
    format and site start date from it before posting. Local, like everything
    else here: the record lands in ``WalmartAPI/pending.json`` and a later feed
    builder would turn it into an ``MP_ITEM`` payload.
    """
    digits = re.sub(r"\D", "", str(data.get("upc") or ""))
    if not digits or not 8 <= len(digits) <= 14:
        return JSONResponse(status_code=400, content={"ok": False, "error": "UPC/GTIN should be 8-14 digits."})

    form = data.get("listing") if isinstance(data.get("listing"), dict) else {}

    listing: Dict[str, Any] = {}
    for key, limit in _CREATE_TEXT_LIMITS.items():
        listing[key] = str(form.get(key) or "").strip()[:limit]

    missing = [label for key, label in _CREATE_REQUIRED if not listing[key]]
    if missing:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": "Required: " + ", ".join(missing) + "."},
        )

    if not listing["mainImageUrl"].lower().startswith(("http://", "https://")):
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": "Main image URL must start with http:// or https://."},
        )

    if not _is_true(form.get("certified")):
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": "Tick the certification box before creating the item."},
        )

    fulfillment = str(form.get("fulfillmentOperation") or "").strip()
    listing["fulfillmentOperation"] = (
        fulfillment if fulfillment in _CREATE_FULFILLMENT else "Seller Fulfilled"
    )
    listing["condition"] = _pick(form.get("condition"), _LISTING_CONDITIONS, "New")
    listing["mediaFormat"] = _pick(form.get("mediaFormat"), _CREATE_MEDIA_FORMATS, "Cassette Tape")
    listing["prop65"] = _pick(form.get("prop65"), ("No", "Yes"), "No")
    listing["writtenWarranty"] = _pick(form.get("writtenWarranty"), ("No", "Yes"), "No")
    listing["collectible"] = _pick(form.get("collectible"), ("Yes", "No"), "Yes")

    raw_price = str(form.get("price") or "").replace("$", "").replace(",", "").strip()
    try:
        price = round(float(raw_price), 2)
    except ValueError:
        price = 0.0
    if not math.isfinite(price) or price <= 0:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": "Selling Price must be greater than 0."},
        )
    listing["price"] = f"{price:.2f}"
    listing["certified"] = True

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _pending_lock:
        rows = _read_pending()
        record = next((r for r in rows if r.get("upc") == digits), None)
        if record is None:
            record = {
                "upc": digits,
                "gtin": _gtin14(digits),
                "addedAt": now,
                "decision": "new-item",
                "source": "create",
                "itemId": "",
                "price": None,
                "currency": "USD",
                "isMarketPlaceItem": False,
            }
            rows.append(record)
        record.update({
            "decision": "new-item",
            "source": "create",
            "title": listing["productName"],
            "brand": listing["brand"],
            "sku": listing["sku"],
            "productType": listing["productType"],
            "image": listing["mainImageUrl"],
            "price": price,
            "listing": listing,
            "submittedAt": now,
        })
        _write_pending(rows)

    return {"ok": True, "record": record, "pending": len(rows)}


@router.post("/api/walmart-api/submit")
async def walmart_api_submit(data: Dict[str, Any] = Body(...)) -> Any:
    """Save the item-setup form against a staged record.

    Still local: this stores what the fields said on ``WalmartAPI/pending.json``
    and echoes it back so the page can render it as "Your listing". Nothing is
    sent to Walmart -- a real submit would build an MP_ITEM feed from this record.
    """
    digits = re.sub(r"\D", "", str(data.get("upc") or ""))
    if not digits:
        return JSONResponse(status_code=400, content={"ok": False, "error": "No barcode to submit."})

    form = data.get("listing") if isinstance(data.get("listing"), dict) else {}

    listing: Dict[str, Any] = {}
    for key, limit in _LISTING_TEXT_LIMITS.items():
        listing[key] = str(form.get(key) or "").strip()[:limit]

    if not listing["productName"]:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Product Name is required."})
    if not listing["sku"]:
        return JSONResponse(status_code=400, content={"ok": False, "error": "SKU is required."})

    raw_price = str(form.get("price") or "").replace("$", "").replace(",", "").strip()
    try:
        price = round(float(raw_price), 2)
    except ValueError:
        price = 0.0
    if not math.isfinite(price) or price <= 0:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Selling Price must be greater than 0."})
    listing["price"] = f"{price:.2f}"

    try:
        raw_qty = float(str(form.get("quantity") or "0"))
        quantity = max(0, int(raw_qty)) if math.isfinite(raw_qty) else 0
    except (ValueError, OverflowError):
        quantity = 0
    listing["quantity"] = quantity

    condition = str(form.get("condition") or "New").strip()
    listing["condition"] = condition if condition in _LISTING_CONDITIONS else "New"

    with _pending_lock:
        rows = _read_pending()
        record = next((r for r in rows if r.get("upc") == digits), None)
        if record is None:
            return JSONResponse(
                status_code=404,
                content={"ok": False, "error": "That barcode is not in the pending list."},
            )
        record["listing"] = listing
        record["submittedAt"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _write_pending(rows)

    return {"ok": True, "record": record, "pending": len(rows)}


def _read_pending() -> List[Dict[str, Any]]:
    try:
        with open(PENDING_FILE, "r", encoding="utf-8") as fh:
            rows = json.load(fh)
    except (OSError, ValueError):
        return []
    return rows if isinstance(rows, list) else []


def _write_pending(rows: List[Dict[str, Any]]) -> None:
    tmp = PENDING_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, PENDING_FILE)
