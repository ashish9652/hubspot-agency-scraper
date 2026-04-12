#!/usr/bin/env python3
"""
HubSpot Solutions Partner Directory Scraper — Australia
========================================================
Strategy: Playwright browser + network interception  (PRIMARY)
          → replays the discovered API via requests for every page
          → falls back to Playwright DOM extraction if no API is found

Why NOT naive requests + BeautifulSoup:
  https://www.hubspot.com/agencies is a React/Next.js SPA. A raw GET returns
  only a hollow HTML shell — zero partner records. All data arrives via an
  internal XHR/fetch API call triggered after the JS bundle runs. We must
  render the page to observe (and then replay) that call.

Prerequisites:
  pip install playwright requests beautifulsoup4
  playwright install chromium          # downloads headless Chromium

Usage:
  python3 scraper.py

Output:
  hubspot_partners_au.csv  —  deduplicated, clean CSV
"""

import csv
import json
import logging
import os
import shutil
import sys
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse, urlunparse

import requests

# ──────────────────────────────────────────────────────────────────────────────
# LOGGING
# ──────────────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────────────────────────
# CONFIGURATION  (edit these if needed)
# ──────────────────────────────────────────────────────────────────────────────
BASE_URL = "https://www.hubspot.com/agencies"
COUNTRY_QUERY = "AUSTRALIA"          # value used in the URL / API params
OUTPUT_FILE = "hubspot_partners_au.csv"

DELAY_BETWEEN_REQUESTS = 1.5         # polite delay between paginated calls (s)
MAX_RETRIES = 4                      # attempts per page before giving up
BACKOFF_BASE = 2                     # exponential back-off seed: 2 → 4 → 8 → 16 s

# Realistic browser headers — prevent trivial bot-detection
REQUEST_HEADERS: Dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.hubspot.com/agencies",
    "Origin": "https://www.hubspot.com",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}


# ──────────────────────────────────────────────────────────────────────────────
# DATA MODEL
# ──────────────────────────────────────────────────────────────────────────────
@dataclass
class Partner:
    name: str = ""
    website: str = ""
    tier: str = ""
    location: str = ""

    def is_valid(self) -> bool:
        """A record is only kept if it has a non-empty agency name."""
        return bool(self.name and self.name.strip())


# ──────────────────────────────────────────────────────────────────────────────
# BROWSER UTILITIES
# ──────────────────────────────────────────────────────────────────────────────
def _resolve_chromium_executable() -> Optional[str]:
    """
    Finds a usable Chromium/Chrome executable.

    Playwright's default install location is checked first; if the binary is
    absent (e.g. custom PLAYWRIGHT_BROWSERS_PATH), we fall back to system PATH.
    Returns None to let Playwright use its own default discovery.
    """
    # Let Playwright handle it unless we know a specific location is needed
    # (useful in restricted CI/container environments)
    custom = os.environ.get("CHROMIUM_EXECUTABLE_PATH", "")
    if custom and os.path.isfile(custom):
        return custom

    # Fallback: common system names (covers apt-installed Chromium)
    for name in ("chromium-browser", "chromium", "google-chrome-stable", "google-chrome"):
        path = shutil.which(name)
        if path:
            return path

    return None  # let Playwright use its own bundled binary


def _make_browser(pw: Any) -> Any:
    """Launch a headless Chromium with sensible sandbox/GPU flags."""
    kwargs: Dict[str, Any] = {
        "headless": True,
        "args": [
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-extensions",
        ],
    }
    exe = _resolve_chromium_executable()
    if exe:
        log.debug(f"Using Chromium at: {exe}")
        kwargs["executable_path"] = exe
    return pw.chromium.launch(**kwargs)


# ──────────────────────────────────────────────────────────────────────────────
# PHASE 1 — API DISCOVERY via Playwright network interception
# ──────────────────────────────────────────────────────────────────────────────
def discover_api_endpoint() -> Tuple[Optional[str], Dict, Dict]:
    """
    Opens the HubSpot partner directory in a headless browser with the
    Australia filter pre-applied via the URL query string.

    Every XHR / fetch response from hubspot.com is inspected.  The first
    response that:
      • has Content-Type: application/json
      • contains keys resembling partner records ('name', 'tier', etc.)
    is treated as the partner-data API call.

    Returns:
        (endpoint_url, base_params, captured_request_headers)
        or (None, {}, {}) if nothing was captured.
    """
    from playwright.sync_api import sync_playwright

    captures: List[Dict] = []

    def _on_response(response: Any) -> None:
        # Only care about XHR / fetch from hubspot.com
        if response.request.resource_type not in ("fetch", "xhr"):
            return
        if "hubspot.com" not in response.url:
            return
        if response.status not in range(200, 300):
            return
        ct = response.headers.get("content-type", "")
        if "json" not in ct:
            return
        try:
            body = response.json()
        except Exception:
            return
        # Heuristic: partner-data responses contain a list of objects that
        # have a 'name' key (agency name). We also accept 'tier', 'website'.
        body_str = json.dumps(body).lower()
        if any(kw in body_str for kw in ('"name"', '"tier"', '"website"', "partner", "agency")):
            log.info(f"  [discovery] Captured API call: {response.url[:100]}")
            captures.append(
                {
                    "url": response.url,
                    "req_headers": dict(response.request.headers),
                    "body_sample": body,
                }
            )

    log.info("Phase 1 — Launching browser to intercept the partner-data API …")
    with sync_playwright() as pw:
        browser = _make_browser(pw)
        ctx = browser.new_context(
            user_agent=REQUEST_HEADERS["User-Agent"],
            viewport={"width": 1280, "height": 900},
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        page = ctx.new_page()
        page.on("response", _on_response)

        target = f"{BASE_URL}?country={COUNTRY_QUERY}"
        log.info(f"  Navigating to: {target}")
        try:
            page.goto(target, wait_until="networkidle", timeout=60_000)
        except Exception as exc:
            log.warning(f"  Navigation warning (non-fatal): {exc}")

        # Some SPAs fire API calls only after a user interaction; try scrolling
        # and briefly interacting with the page to trigger any lazy fetches.
        try:
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            time.sleep(2)
            page.evaluate("window.scrollTo(0, 0)")
        except Exception:
            pass
        time.sleep(3)  # let deferred/lazy requests settle

        browser.close()

    if not captures:
        log.warning("  No partner-data API call detected via interception.")
        return None, {}, {}

    # Use the first (earliest) captured call — most likely the initial data load
    best = captures[0]
    parsed = urlparse(best["url"])
    params = {
        k: v[0] if len(v) == 1 else v
        for k, v in parse_qs(parsed.query).items()
    }
    endpoint = urlunparse(parsed._replace(query=""))

    log.info(f"  API endpoint : {endpoint}")
    log.info(f"  Base params  : {params}")
    return endpoint, params, best["req_headers"]


# ──────────────────────────────────────────────────────────────────────────────
# PHASE 2a — FETCH DATA via requests (with retry / exponential back-off)
# ──────────────────────────────────────────────────────────────────────────────
def fetch_data(
    session: requests.Session,
    url: str,
    params: Dict,
    page_num: int,
) -> Optional[Any]:
    """
    GETs one page of partner data from the discovered API.

    Pagination assumption: the API accepts a 'page' (or 'offset' / 'start')
    query parameter.  We increment whichever key is already present; if none
    exists we inject 'page'.

    Retries up to MAX_RETRIES times with exponential back-off on any transient
    HTTP or network error.
    """
    page_params = dict(params)

    # Detect the pagination key used by this particular endpoint
    pagination_key = next(
        (k for k in ("page", "offset", "start", "from") if k in page_params),
        "page",
    )
    page_params[pagination_key] = page_num

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.get(url, params=page_params, timeout=30)
            resp.raise_for_status()
            return resp.json()
        except requests.HTTPError as exc:
            log.warning(
                f"  HTTP {exc.response.status_code} on page {page_num}, "
                f"attempt {attempt}/{MAX_RETRIES}"
            )
        except requests.RequestException as exc:
            log.warning(
                f"  Network error on page {page_num}, "
                f"attempt {attempt}/{MAX_RETRIES}: {exc}"
            )
        except json.JSONDecodeError:
            log.warning(
                f"  JSON decode error on page {page_num}, "
                f"attempt {attempt}/{MAX_RETRIES}"
            )

        if attempt < MAX_RETRIES:
            wait = BACKOFF_BASE ** attempt
            log.info(f"  Retrying in {wait}s …")
            time.sleep(wait)

    log.error(f"  Gave up on page {page_num} after {MAX_RETRIES} attempts.")
    return None


# ──────────────────────────────────────────────────────────────────────────────
# RESULT PARSING  (handles multiple possible HubSpot JSON shapes)
# ──────────────────────────────────────────────────────────────────────────────
def _dig(obj: Any, *keys: Any, default: Any = "") -> Any:
    """Safely traverse a nested dict/list without raising KeyError/TypeError."""
    for key in keys:
        if isinstance(obj, dict):
            obj = obj.get(key, default)
        elif isinstance(obj, list) and isinstance(key, int) and key < len(obj):
            obj = obj[key]
        else:
            return default
        if obj is None:
            return default
    return obj if obj != "" else default


def parse_results(data: Any) -> List[Partner]:
    """
    Extracts Partner records from a raw API response.

    HubSpot's directory has shipped several JSON shapes over the years; we
    probe the most common containers in order:
      • {"results": [...]}       — HubSpot CRM / search style
      • {"partners": [...]}
      • {"agencies": [...]}
      • {"items": [...]}
      • top-level list           — bare array
      • any top-level list value — last-resort recursive scan
    """
    partners: List[Partner] = []

    # ── Normalise to a flat list of raw items ─────────────────────────────────
    items: List[Dict] = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for key in (
            "results", "partners", "agencies", "items",
            "data", "solutions", "directories", "listing",
        ):
            val = data.get(key)
            if isinstance(val, list) and val:
                items = val
                break
        if not items:
            # Last resort: first non-empty list of dicts at the top level
            for val in data.values():
                if isinstance(val, list) and val and isinstance(val[0], dict):
                    items = val
                    break

    if not items:
        log.debug("  parse_results: no recognisable results list found")
        return partners

    # ── Extract fields from each item ─────────────────────────────────────────
    for item in items:
        if not isinstance(item, dict):
            continue

        # Agency name — try multiple field names
        name = (
            _dig(item, "name")
            or _dig(item, "companyName")
            or _dig(item, "partnerName")
            or _dig(item, "agencyName")
            or _dig(item, "title")
            or ""
        )

        # Website URL
        website = (
            _dig(item, "website")
            or _dig(item, "websiteUrl")
            or _dig(item, "url")
            or _dig(item, "website_url")
            or _dig(item, "companyWebsite")
            or _dig(item, "siteUrl")
            or ""
        )

        # HubSpot partner tier (Elite / Platinum / Gold / Silver)
        tier = (
            _dig(item, "tier")
            or _dig(item, "partnerTier")
            or _dig(item, "tierName")
            or _dig(item, "badge")
            or _dig(item, "level")
            or _dig(item, "partnerLevel")
            or ""
        )

        # Location: try both flat keys and one level of nesting
        city = (
            _dig(item, "city")
            or _dig(item, "location", "city")
            or _dig(item, "address", "city")
            or _dig(item, "headquarters", "city")
            or ""
        )
        country = (
            _dig(item, "country")
            or _dig(item, "location", "country")
            or _dig(item, "address", "country")
            or _dig(item, "headquarters", "country")
            or "Australia"
        )
        location = f"{city}, {country}".strip(", ") if city else str(country)

        p = Partner(
            name=str(name).strip(),
            website=str(website).strip(),
            tier=str(tier).strip(),
            location=str(location).strip(),
        )
        if p.is_valid():
            partners.append(p)

    return partners


def has_more_pages(data: Any, page_num: int, batch_size: int) -> bool:
    """
    Determines whether additional pages exist after page_num.

    Handles all pagination contracts observed in HubSpot APIs:
      • Boolean flags      hasMore / has_more / hasNextPage
      • Total-count math   total + limit  →  (page * limit) < total
      • Cursor / token     next / nextPage / cursor / after
      • HubSpot CRM v3     paging.next object
      • Implicit           batch_size < page_size  →  we're on the last page
    """
    if batch_size == 0:
        return False
    if not isinstance(data, dict):
        return False

    # Boolean flag  ────────────────────────────────────────────────────────────
    for key in ("hasMore", "has_more", "hasNextPage", "moreResults", "more"):
        val = data.get(key)
        if val is not None:
            return bool(val)

    # Total-count arithmetic  ──────────────────────────────────────────────────
    for total_key in ("total", "totalCount", "totalResults", "count"):
        total = data.get(total_key)
        if total is not None:
            limit = int(
                data.get("limit")
                or data.get("pageSize")
                or data.get("perPage")
                or batch_size
            )
            return (page_num * limit) < int(total)

    # Next-page cursor / token  ────────────────────────────────────────────────
    for key in ("next", "nextPage", "nextOffset", "cursor", "after"):
        if data.get(key):
            return True

    # HubSpot CRM v3 paging object  ────────────────────────────────────────────
    paging = data.get("paging", {})
    if isinstance(paging, dict) and paging.get("next"):
        return True

    # Implicit: fewer results than page size means we're on the last page
    page_size = int(
        data.get("limit") or data.get("pageSize") or data.get("perPage") or 0
    )
    if page_size and batch_size < page_size:
        return False

    # Cannot determine — assume more pages exist; main loop stops on empty batch
    return True


# ──────────────────────────────────────────────────────────────────────────────
# PHASE 2b — DOM FALLBACK via Playwright (used when API interception fails)
# ──────────────────────────────────────────────────────────────────────────────
def scrape_via_dom() -> Tuple[List[Partner], int]:
    """
    Full DOM-based fallback.  Renders the page, extracts partner cards, then
    clicks 'next page' until the button disappears.

    Also checks window.__NEXT_DATA__ (Next.js hydration blob) before doing
    manual DOM traversal — it is faster and more structured when present.

    Returns:
        (all_partners, pages_processed)
    """
    from playwright.sync_api import sync_playwright

    all_partners: List[Partner] = []
    page_num = 0

    with sync_playwright() as pw:
        browser = _make_browser(pw)
        ctx = browser.new_context(
            user_agent=REQUEST_HEADERS["User-Agent"],
            viewport={"width": 1280, "height": 900},
        )
        page = ctx.new_page()

        target = f"{BASE_URL}?country={COUNTRY_QUERY}"
        log.info(f"[DOM] Navigating to: {target}")
        try:
            page.goto(target, wait_until="networkidle", timeout=60_000)
        except Exception as exc:
            log.warning(f"[DOM] Navigation warning: {exc}")

        while True:
            page_num += 1
            time.sleep(2)  # let lazy content settle

            # ── Try structured __NEXT_DATA__ first ────────────────────────────
            batch = _extract_next_data(page)

            # ── Fall back to raw DOM traversal ────────────────────────────────
            if not batch:
                batch = _extract_dom_cards(page)

            log.info(f"[DOM] Page {page_num}: {len(batch)} partners found")
            all_partners.extend(batch)

            if not batch:
                log.info("[DOM] Empty page — stopping.")
                break

            # ── Navigate to next page ─────────────────────────────────────────
            next_btn = page.query_selector(
                ", ".join(
                    [
                        "[aria-label='Next page']",
                        "[data-test='next-page']",
                        "button[aria-label*='next' i]:not([disabled])",
                        "a[aria-label*='next' i]",
                        ".pagination-next:not([disabled])",
                        "li.next > a",
                        "nav a[rel='next']",
                        "[class*='nextPage']:not([disabled])",
                    ]
                )
            )
            if not next_btn or not next_btn.is_enabled():
                log.info("[DOM] No enabled next-page control — all pages done.")
                break

            log.info("[DOM] Clicking next page …")
            next_btn.click()
            try:
                page.wait_for_load_state("networkidle", timeout=20_000)
            except Exception:
                pass
            time.sleep(DELAY_BETWEEN_REQUESTS)

        browser.close()

    return all_partners, page_num


def _extract_next_data(page: Any) -> List[Partner]:
    """
    Pull partner records out of the Next.js __NEXT_DATA__ hydration blob.
    Recursively walks the JSON tree looking for lists of objects that look
    like partner/agency records.
    """
    try:
        raw = page.evaluate("JSON.stringify(window.__NEXT_DATA__)")
        if not raw:
            return []
        blob = json.loads(raw)
    except Exception:
        return []

    partners: List[Partner] = []

    def _search(obj: Any, depth: int = 0) -> None:
        if depth > 12:
            return
        if isinstance(obj, list):
            for item in obj:
                if isinstance(item, dict):
                    name = (
                        item.get("name")
                        or item.get("companyName")
                        or item.get("partnerName")
                        or ""
                    )
                    if name and len(str(name)) > 2:
                        city = (
                            item.get("city")
                            or _dig(item, "location", "city")
                            or ""
                        )
                        country = (
                            item.get("country")
                            or _dig(item, "location", "country")
                            or "Australia"
                        )
                        location = f"{city}, {country}".strip(", ") if city else country
                        p = Partner(
                            name=str(name).strip(),
                            website=str(
                                item.get("website") or item.get("websiteUrl") or ""
                            ).strip(),
                            tier=str(
                                item.get("tier")
                                or item.get("partnerTier")
                                or item.get("badge")
                                or ""
                            ).strip(),
                            location=str(location).strip(),
                        )
                        if p.is_valid():
                            partners.append(p)
                _search(item, depth + 1)
        elif isinstance(obj, dict):
            for v in obj.values():
                _search(v, depth + 1)

    _search(blob)
    return partners


def _extract_dom_cards(page: Any) -> List[Partner]:
    """
    Extract partner cards from the rendered DOM using a selector cascade.

    Priority order:
      1. data-test attributes   — stable, explicit, set by HubSpot devs
      2. semantic article tags  — common in card-list layouts
      3. microdata              — Organization schema markup
      4. class-name hints       — last resort, fragile but tries common patterns

    For each card we look for name, external website, tier badge, location.
    """
    partners: List[Partner] = []

    # ── Find the card container elements ─────────────────────────────────────
    card_selectors = [
        "[data-test='partner-card']",
        "[data-test='agency-card']",
        "[data-test='solution-provider-card']",
        "article[class*='partner' i]",
        "article[class*='agency' i]",
        "[itemtype*='Organization']",
        "[class*='PartnerCard' i]",
        "[class*='AgencyCard' i]",
        "[class*='partner-card' i]",
        "[class*='agency-card' i]",
    ]
    cards = []
    for sel in card_selectors:
        cards = page.query_selector_all(sel)
        if cards:
            log.debug(f"  DOM: matched cards via '{sel}'")
            break

    if not cards:
        # Broad fallback: any <article> or list item containing a heading
        all_articles = page.query_selector_all("article, [role='listitem']")
        cards = [el for el in all_articles if el.query_selector("h2, h3, h4")]

    # ── Parse each card ───────────────────────────────────────────────────────
    for card in cards:
        try:
            # Name
            name_el = card.query_selector(
                "h2, h3, h4, [data-test='name'], [itemprop='name'], "
                "[class*='name' i]:not(input)"
            )
            name = name_el.inner_text().strip() if name_el else ""
            if not name:
                continue

            # Website — skip links that stay on hubspot.com
            website = ""
            for anchor in card.query_selector_all("a[href^='http']"):
                href = anchor.get_attribute("href") or ""
                if "hubspot.com" not in href:
                    website = href
                    break

            # Tier badge
            tier_el = card.query_selector(
                "[data-test='tier'], [data-test='badge'], "
                "[class*='tier' i], [class*='badge' i], "
                "[class*='level' i], [itemprop='award']"
            )
            tier = tier_el.inner_text().strip() if tier_el else ""

            # Location
            loc_el = card.query_selector(
                "[data-test='location'], [itemprop='addressLocality'], "
                "[class*='location' i], [class*='address' i], "
                "[class*='city' i], address"
            )
            location = loc_el.inner_text().strip() if loc_el else "Australia"

            p = Partner(name=name, website=website, tier=tier, location=location)
            if p.is_valid():
                partners.append(p)
        except Exception as exc:
            log.debug(f"  Card parse error: {exc}")

    return partners


# ──────────────────────────────────────────────────────────────────────────────
# CSV OUTPUT
# ──────────────────────────────────────────────────────────────────────────────
def save_to_csv(partners: List[Partner], filename: str = OUTPUT_FILE) -> int:
    """
    Writes the partner list to a CSV file.

    Deduplication: two records with identical (name, website) pairs (case-
    insensitive) are collapsed into one.  Rows where name is blank are
    silently dropped.

    Returns the number of unique records written.
    """
    seen: set = set()
    unique: List[Partner] = []
    for p in partners:
        if not p.is_valid():
            continue
        dedup_key = (p.name.casefold().strip(), (p.website or "").casefold().strip())
        if dedup_key not in seen:
            seen.add(dedup_key)
            unique.append(p)

    fieldnames = ["Agency Name", "Website URL", "HubSpot Tier", "Location"]
    with open(filename, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for p in unique:
            writer.writerow(
                {
                    "Agency Name": p.name,
                    "Website URL": p.website,
                    "HubSpot Tier": p.tier,
                    "Location": p.location,
                }
            )

    log.info(f"Saved {len(unique)} unique records → {filename}")
    return len(unique)


# ──────────────────────────────────────────────────────────────────────────────
# MAIN ORCHESTRATION
# ──────────────────────────────────────────────────────────────────────────────
def main() -> None:
    log.info("══════════════════════════════════════════════════════")
    log.info("  HubSpot Solutions Partner Directory — Australia     ")
    log.info("══════════════════════════════════════════════════════")

    all_partners: List[Partner] = []
    pages_processed = 0

    # ── Phase 1: discover the real internal API endpoint ──────────────────────
    api_url, api_params, api_req_headers = discover_api_endpoint()

    if api_url:
        # ── Phase 2a: paginate via requests (fast path) ───────────────────────
        log.info(f"\nPhase 2 (API mode) — Paginating via requests …")

        session = requests.Session()
        session.headers.update(REQUEST_HEADERS)

        # Forward any session-bound headers captured from the browser
        # (cookies, CSRF tokens, correlation IDs) so the API doesn't reject us
        for hdr in (
            "cookie",
            "x-csrf-token",
            "authorization",
            "x-hubspot-correlation-id",
            "x-hs-referer",
        ):
            if hdr in api_req_headers:
                session.headers[hdr] = api_req_headers[hdr]

        page_num = 1
        while True:
            log.info(f"  Fetching page {page_num} …")
            data = fetch_data(session, api_url, api_params, page_num)

            if data is None:
                log.error("  Fetch failed; stopping pagination.")
                break

            batch = parse_results(data)
            pages_processed += 1

            if not batch:
                log.info("  Empty batch — pagination exhausted.")
                break

            all_partners.extend(batch)
            log.info(
                f"  Page {page_num}: {len(batch)} partners "
                f"(running total: {len(all_partners)})"
            )

            if not has_more_pages(data, page_num, len(batch)):
                log.info("  API signals no further pages.")
                break

            page_num += 1
            time.sleep(DELAY_BETWEEN_REQUESTS)

    else:
        # ── Phase 2b: full Playwright DOM extraction (fallback) ───────────────
        log.info("\nPhase 2 (DOM mode) — API not found; using Playwright DOM scraping …")
        all_partners, pages_processed = scrape_via_dom()

    # ── Phase 3: save results ─────────────────────────────────────────────────
    if not all_partners:
        log.warning("No partners were extracted. Verify network access and page structure.")
        sys.exit(1)

    unique_count = save_to_csv(all_partners)

    print("\n" + "═" * 54)
    print(f"  Total records extracted  : {unique_count}")
    print(f"  Pages processed          : {pages_processed}")
    print(f"  Output file              : {OUTPUT_FILE}")
    print("═" * 54)


if __name__ == "__main__":
    main()
