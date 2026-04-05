#!/usr/bin/env python3
"""
HubSpot Solutions Partner Directory Scraper — Australia
========================================================
Target  : https://www.hubspot.com/agencies
Output  : hubspot_agencies_au.csv
Columns : Agency Name | Website | HubSpot Tier | Location

Strategy
--------
1. Load the directory page with a real browser User-Agent to collect session
   cookies and discover the internal JSON API endpoint embedded in the page JS.
2. Drive the discovered (or best-guess candidate) JSON API with full pagination.
3. If every API attempt fails, fall back to parsing the server-rendered HTML
   with BeautifulSoup.

Usage
-----
    pip install requests beautifulsoup4
    python scraper.py                        # write hubspot_agencies_au.csv
    python scraper.py --dry-run              # print first page only, no file
    python scraper.py --output my_file.csv   # custom output filename
"""

import argparse
import csv
import json
import re
import sys
import time
from typing import Generator, Optional

import requests
from bs4 import BeautifulSoup

# ── Configuration ─────────────────────────────────────────────────────────────

PAGE_URL      = "https://www.hubspot.com/agencies"
COUNTRY_PARAM = "AUSTRALIA"
OUTPUT_FILE   = "hubspot_agencies_au.csv"
PAGE_SIZE     = 12       # agencies per API page (HubSpot default is 12)
REQUEST_DELAY = 1.5      # seconds between pages — be a polite scraper
TIMEOUT       = 30       # HTTP timeout in seconds

# Realistic browser headers to avoid trivial bot-detection
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection":      "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}

# HubSpot has moved / versioned their partner directory several times.
# These candidates are tried in order; the first one that returns valid JSON wins.
API_CANDIDATES = [
    # Current ecosystem marketplace API (post-2023)
    "https://ecosystem.hubspot.com/marketplace/solutions/api/search",
    "https://ecosystem.hubspot.com/marketplace/solutions/api/providers",
    # Legacy agencies-page API (pre-2023)
    "https://www.hubspot.com/agencies/services/api/search",
    "https://www.hubspot.com/agencies/services/api/results",
]

CSV_FIELDS = ["Agency Name", "Website", "HubSpot Tier", "Location"]


# ── HTTP session ──────────────────────────────────────────────────────────────

def make_session() -> requests.Session:
    """Return a session pre-loaded with browser headers and page cookies."""
    session = requests.Session()
    session.headers.update(BROWSER_HEADERS)

    try:
        resp = session.get(PAGE_URL, timeout=TIMEOUT,
                           params={"country": COUNTRY_PARAM})
        resp.raise_for_status()
        _discover_api_base(resp.text)   # opportunistic endpoint discovery
        print(f"[init] Loaded {PAGE_URL} — status {resp.status_code}")
    except requests.RequestException as exc:
        print(f"[warn] Could not pre-load page ({exc}); continuing anyway.")

    return session


def _discover_api_base(html: str) -> Optional[str]:
    """
    Scan the page's inline <script> tags for API base URLs.
    Prints any candidate found; the caller can extend API_CANDIDATES if needed.
    """
    patterns = [
        r'["\'](https://[^"\']*api[^"\']*agencies[^"\']*)["\']',
        r'["\'](https://[^"\']*agencies[^"\']*api[^"\']*)["\']',
        r'["\'](https://ecosystem\.hubspot\.com/marketplace/solutions/api/[^"\']+)["\']',
    ]
    for pat in patterns:
        for match in re.findall(pat, html, re.IGNORECASE):
            print(f"[discover] Found API candidate in page source: {match}")
    return None


# ── JSON API scraper ──────────────────────────────────────────────────────────

def _api_params(page: int) -> dict:
    """Build query-string parameters for a given page number (1-based)."""
    return {
        "country": COUNTRY_PARAM,
        "page":    page,
        "limit":   PAGE_SIZE,
        # Some endpoint versions use offset instead of page
        "offset":  (page - 1) * PAGE_SIZE,
    }


def _parse_api_response(data: dict) -> list[dict]:
    """
    Normalise a JSON response dict into our canonical list of agency dicts.
    Handles the field-name variations seen across HubSpot API versions.
    """
    agencies = []

    # Locate the results array — different API versions use different keys
    results = (
        data.get("results")
        or data.get("providers")
        or data.get("agencies")
        or data.get("data")
        or []
    )

    for item in results:
        # Agency name
        name = (
            item.get("name")
            or item.get("companyName")
            or item.get("agencyName")
            or ""
        ).strip()

        # Website
        website = (
            item.get("websiteUrl")
            or item.get("website")
            or item.get("url")
            or item.get("siteUrl")
            or ""
        ).strip()

        # HubSpot tier / badge
        tier = (
            item.get("tier")
            or item.get("badgeTier")
            or item.get("partnerTier")
            or item.get("badge")
            or item.get("certificationLevel")
            or ""
        ).strip()

        # Location — prefer "city, state" or "city, country" style
        city    = item.get("city", "")
        state   = item.get("state", "") or item.get("region", "")
        country = item.get("country", "") or item.get("countryName", "")
        if city:
            location = f"{city}, {state}".strip(", ") if state else city
            if country and country.lower() not in location.lower():
                location = f"{location}, {country}"
        else:
            location = country or "Australia"

        if name:
            agencies.append({
                "Agency Name": name,
                "Website":     website,
                "HubSpot Tier": tier,
                "Location":    location,
            })

    return agencies


def _total_pages(data: dict) -> int:
    """Derive total page count from a response envelope."""
    total = data.get("total") or data.get("totalCount") or data.get("count") or 0
    limit = data.get("limit") or data.get("pageSize") or PAGE_SIZE
    if total and limit:
        return (int(total) + int(limit) - 1) // int(limit)
    # Some responses include totalPages directly
    return int(data.get("totalPages") or data.get("pages") or 0)


def scrape_via_api(session: requests.Session) -> Optional[list[dict]]:
    """
    Try each API candidate in order, paginate through all results, and return
    the full list of agencies.  Returns None if every candidate fails.
    """
    json_headers = {**BROWSER_HEADERS,
                    "Accept":           "application/json, text/plain, */*",
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer":          PAGE_URL}

    for endpoint in API_CANDIDATES:
        print(f"\n[api] Trying endpoint: {endpoint}")
        agencies: list[dict] = []

        try:
            # ── probe page 1 ──────────────────────────────────────────────────
            resp = session.get(endpoint, headers=json_headers,
                               params=_api_params(1), timeout=TIMEOUT)
            if resp.status_code != 200:
                print(f"[api] {resp.status_code} — skipping.")
                continue

            try:
                data = resp.json()
            except ValueError:
                print("[api] Response is not JSON — skipping.")
                continue

            page_agencies = _parse_api_response(data)
            if not page_agencies:
                print("[api] Valid JSON but no agency records found — skipping.")
                continue

            agencies.extend(page_agencies)
            total_pages = _total_pages(data)
            print(f"[api] Page 1 — {len(page_agencies)} agencies "
                  f"(~{total_pages or '?'} pages total)")

            # ── paginate ──────────────────────────────────────────────────────
            page = 2
            while True:
                if total_pages and page > total_pages:
                    break

                time.sleep(REQUEST_DELAY)
                resp = session.get(endpoint, headers=json_headers,
                                   params=_api_params(page), timeout=TIMEOUT)
                if resp.status_code != 200:
                    print(f"[api] Page {page}: HTTP {resp.status_code} — stopping.")
                    break

                try:
                    data = resp.json()
                except ValueError:
                    print(f"[api] Page {page}: not JSON — stopping.")
                    break

                batch = _parse_api_response(data)
                if not batch:
                    print(f"[api] Page {page}: empty — done.")
                    break

                agencies.extend(batch)
                print(f"[api] Page {page} — {len(batch)} agencies "
                      f"({len(agencies)} total so far)")

                # Guard: if response doesn't tell us total pages, stop when
                # a page returns fewer results than PAGE_SIZE
                if not total_pages and len(batch) < PAGE_SIZE:
                    break

                page += 1

            print(f"[api] Collected {len(agencies)} agencies via {endpoint}")
            return agencies

        except requests.RequestException as exc:
            print(f"[api] Request error: {exc} — skipping.")

    return None   # all candidates exhausted


# ── HTML fallback scraper ─────────────────────────────────────────────────────

def _parse_html_page(html: str) -> list[dict]:
    """
    Parse a single rendered HTML page from the HubSpot agencies directory.
    HubSpot has used several markup patterns over the years; we try them all.
    """
    soup = BeautifulSoup(html, "html.parser")
    agencies = []

    # ── Strategy A: look for embedded JSON in <script> tags (SSR data) ────────
    for script in soup.find_all("script"):
        text = script.string or ""
        # React / Next.js often injects __INITIAL_STATE__ or similar
        for pattern in [
            r'window\.__INITIAL_STATE__\s*=\s*(\{.*?\});',
            r'window\.__DATA__\s*=\s*(\{.*?\});',
            r'"agencies"\s*:\s*(\[.*?\])',
            r'"providers"\s*:\s*(\[.*?\])',
            r'"results"\s*:\s*(\[.*?\])',
        ]:
            match = re.search(pattern, text, re.DOTALL)
            if match:
                try:
                    obj = json.loads(match.group(1))
                    parsed = _parse_api_response(
                        obj if isinstance(obj, dict) else {"results": obj}
                    )
                    if parsed:
                        print(f"[html] Extracted {len(parsed)} agencies from inline JSON.")
                        agencies.extend(parsed)
                except (json.JSONDecodeError, KeyError):
                    pass

    if agencies:
        return agencies

    # ── Strategy B: card-based HTML selectors (multiple known class names) ────
    card_selectors = [
        {"class": "agency-card"},
        {"class": "partner-card"},
        {"class": "solutions-provider-card"},
        {"data-test": "provider-card"},
        {"class": "agency-listing"},
        {"class": "partner-listing"},
    ]

    cards = []
    for selector in card_selectors:
        cards = soup.find_all("div", selector)
        if cards:
            break
    # Last resort: any <article> elements
    if not cards:
        cards = soup.find_all("article")

    for card in cards:
        try:
            # Name — usually in h2 or h3
            name_tag = card.find(["h2", "h3", "h4"])
            name = name_tag.get_text(strip=True) if name_tag else ""

            # Website — look for an external link (not a HubSpot internal link)
            website = ""
            for a in card.find_all("a", href=True):
                href = a["href"]
                if href.startswith("http") and "hubspot.com" not in href:
                    website = href
                    break

            # Tier — span/div with tier-related class names
            tier = ""
            for cls in ["tier", "badge", "partner-tier", "certification"]:
                tag = card.find(["span", "div"], class_=re.compile(cls, re.I))
                if tag:
                    tier = tag.get_text(strip=True)
                    break

            # Location
            location = "Australia"
            for cls in ["location", "city", "address", "geo"]:
                tag = card.find(["span", "div", "p"], class_=re.compile(cls, re.I))
                if tag:
                    location = tag.get_text(strip=True)
                    break

            if name:
                agencies.append({
                    "Agency Name": name,
                    "Website":     website,
                    "HubSpot Tier": tier,
                    "Location":    location,
                })
        except Exception as exc:
            print(f"[html] Error parsing card: {exc}")

    return agencies


def _next_page_url(soup: BeautifulSoup, current_page: int) -> Optional[str]:
    """Return the URL for the next pagination link, or None if on last page."""
    # Look for a <a> with rel="next" or text "Next"
    next_link = soup.find("a", rel="next") or soup.find("a", string=re.compile(r"next", re.I))
    if next_link and next_link.get("href"):
        href = next_link["href"]
        return href if href.startswith("http") else f"https://www.hubspot.com{href}"
    # Look for numbered pagination and see if current+1 exists
    for a in soup.find_all("a", href=True):
        if re.search(rf"[?&]page={current_page + 1}(&|$)", a["href"]):
            return a["href"] if a["href"].startswith("http") \
                   else f"https://www.hubspot.com{a['href']}"
    return None


def scrape_via_html(session: requests.Session) -> list[dict]:
    """Paginate through the rendered HTML pages as a fallback."""
    print("\n[html] Falling back to HTML scraping.")
    all_agencies: list[dict] = []
    page = 1
    url = PAGE_URL
    params: dict = {"country": COUNTRY_PARAM}

    while True:
        print(f"[html] Fetching page {page} …")
        try:
            resp = session.get(url, params=params if page == 1 else None,
                               timeout=TIMEOUT)
            resp.raise_for_status()
        except requests.RequestException as exc:
            print(f"[html] Request failed: {exc}")
            break

        soup = BeautifulSoup(resp.text, "html.parser")
        agencies = _parse_html_page(resp.text)

        if not agencies:
            print("[html] No agencies found on this page — stopping.")
            break

        all_agencies.extend(agencies)
        print(f"[html] Page {page} — {len(agencies)} agencies found.")

        next_url = _next_page_url(soup, page)
        if not next_url:
            print("[html] No next-page link found — done.")
            break

        url = next_url
        params = {}
        page += 1
        time.sleep(REQUEST_DELAY)

    return all_agencies


# ── CSV output ────────────────────────────────────────────────────────────────

def save_csv(agencies: list[dict], filename: str) -> None:
    with open(filename, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(agencies)
    print(f"\n[done] Wrote {len(agencies)} rows → {filename}")


# ── Entry point ───────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scrape HubSpot Solutions Partner Directory — Australia"
    )
    parser.add_argument(
        "--output", "-o",
        default=OUTPUT_FILE,
        help=f"Output CSV filename (default: {OUTPUT_FILE})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scrape first page only and print results; do not write file",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    print("HubSpot Agency Scraper — Australia")
    print("=" * 40)

    session = make_session()

    # ── Try JSON API first ────────────────────────────────────────────────────
    agencies = scrape_via_api(session)

    # ── Fall back to HTML if needed ───────────────────────────────────────────
    if agencies is None:
        agencies = scrape_via_html(session)

    if not agencies:
        print("\n[error] No agencies collected. "
              "HubSpot may have changed their markup or API. "
              "Inspect Network requests in DevTools to find the current endpoint.")
        sys.exit(1)

    print(f"\n[result] Total agencies collected: {len(agencies)}")

    if args.dry_run:
        print("\n--- DRY RUN (first 5 results) ---")
        for row in agencies[:5]:
            print(row)
        return

    save_csv(agencies, args.output)


if __name__ == "__main__":
    main()
