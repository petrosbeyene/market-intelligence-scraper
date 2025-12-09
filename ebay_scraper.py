from __future__ import annotations

"""
eBay Market Intelligence Scraper
Purpose: Extract pricing data from eBay and generate analytics.
"""

import asyncio
import math
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import pandas as pd
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

# Configuration
# Each product entry:
#   name       – the search keyword
#   category   – eBay category ID (limits results to the right product type)
#   min_price  – floor price to skip obvious parts/accessories
#
# eBay category IDs:
#   111422 = PC Laptops & Netbooks
#   31388  = Digital Cameras
#   27386  = Computer Graphics/Video Cards
PRODUCTS = [
    {"name": "MacBook Pro M3",   "category": "111422", "min_price": 500},
    {"name": "Sony A7 IV camera", "category": "31388",  "min_price": 500},
    {"name": "Nvidia RTX 4090",  "category": "27386",  "min_price": 600},
]
PAGES_PER_PRODUCT = 3   # Number of result pages to crawl per product
DB_PATH = Path(__file__).parent / "market_data.db"
HEADLESS = True          # Set False to watch the browser in action
SILENT    = False         # Set True by run_scrapers.py to suppress the per-site report


# Database setup
def init_db() -> sqlite3.Connection:
    """Create the SQLite DB and listings table if they don't already exist."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS listings (
            item_id       TEXT PRIMARY KEY,
            search_term   TEXT NOT NULL,
            title         TEXT,
            price         REAL,
            shipping      TEXT,
            condition     TEXT,
            location      TEXT,
            seller_rating TEXT,
            url           TEXT,
            photo_url     TEXT,
            scraped_at    TEXT
        )
    """)
    conn.commit()
    print(f"[DB] Initialised → {DB_PATH}")
    return conn


def insert_listing(conn: sqlite3.Connection, row: dict) -> bool:
    """Insert a listing row; silently skip if item_id already exists."""
    try:
        conn.execute("""
            INSERT OR IGNORE INTO listings
                (item_id, search_term, title, price, shipping, condition,
                 location, seller_rating, url, photo_url, scraped_at)
            VALUES
                (:item_id, :search_term, :title, :price, :shipping,
                 :condition, :location, :seller_rating, :url, :photo_url,
                 :scraped_at)
        """, row)
        conn.commit()
        return True
    except sqlite3.Error as e:
        print(f"  [DB] Insert error: {e}")
        return False


# Data cleaning
def clean_price(raw: str | None) -> float | None:
    """Extract the first dollar amount from a messy string like '$1,299.99'."""
    if not raw:
        return None
    raw = raw.replace(",", "")
    match = re.search(r"\$?([\d]+\.?\d*)", raw)
    return float(match.group(1)) if match else None


# URL helpers
def _get_url_parameter(url: str, param: str, default=None) -> Optional[str]:
    """Get a URL query parameter value."""
    query_params = dict(parse_qsl(urlparse(url).query))
    return query_params.get(param) or default


def _update_url_param(url: str, **params):
    """Add/replace URL parameters."""
    parsed_url = urlparse(url)
    query_params = dict(parse_qsl(parsed_url.query))
    query_params.update(params)
    updated_url = parsed_url._replace(query=urlencode(query_params))
    return urlunparse(updated_url)


# Search result parser
async def parse_search_page(page, search_term: str) -> List[Dict]:
    """Parse the currently loaded eBay search page for listing data."""
    previews = []

    # eBay uses two different card layouts. We try both.
    # New layout: uses <div> or <li> with class containing "s-card"
    # Old layout: uses <li class="s-item">

    # Try new s-card layout first
    cards = await page.query_selector_all(".s-card__link")
    if cards:
        # New layout path – iterate parent containers
        containers = await page.query_selector_all("li:has(.s-card__link), div:has(.s-card__link)")
        print(f"        → Using new s-card layout, {len(containers)} containers")

        for box in containers:
            try:
                # Price
                price_el = await box.query_selector(".s-card__price")
                price_text = await price_el.inner_text() if price_el else None
                if not price_text:
                    continue  # Skip non-product cards

                # URL
                link_el = await box.query_selector("a.s-card__link, a.su-link")
                href = await link_el.get_attribute("href") if link_el else None
                item_id_match = re.search(r"/itm/(\d+)", href or "")
                item_id = item_id_match.group(1) if item_id_match else None
                if not item_id:
                    continue

                # Title
                title_el = await box.query_selector(".s-card__title span")
                title = await title_el.inner_text() if title_el else None

                # Subtitle (condition)
                sub_el = await box.query_selector(".s-card__subtitle span")
                subtitle = await sub_el.inner_text() if sub_el else None

                # Shipping
                ship_el = await box.query_selector("[class*='delivery']")
                if not ship_el:
                    # Try xpath for text containing "delivery"
                    ship_els = await box.query_selector_all("span")
                    shipping_text = None
                    for sp in ship_els:
                        txt = await sp.inner_text()
                        if "delivery" in txt.lower() or "shipping" in txt.lower():
                            shipping_text = txt
                            break
                else:
                    shipping_text = await ship_el.inner_text()

                # Location
                loc_els = await box.query_selector_all("span")
                location = None
                for sp in loc_els:
                    txt = await sp.inner_text()
                    if "located" in txt.lower():
                        location = txt.split("Located in ")[-1] if "Located in " in txt else txt
                        break

                # Rating
                rating_els = await box.query_selector_all("span")
                seller_rating = None
                for sp in rating_els:
                    txt = await sp.inner_text()
                    if "positive" in txt.lower():
                        seller_rating = txt
                        break

                # Photo
                img_el = await box.query_selector("img")
                photo = None
                if img_el:
                    photo = await img_el.get_attribute("data-src") or await img_el.get_attribute("src")

                previews.append({
                    "item_id": item_id,
                    "search_term": search_term,
                    "title": title,
                    "price": clean_price(price_text),
                    "shipping": shipping_text,
                    "condition": subtitle,
                    "location": location,
                    "seller_rating": seller_rating,
                    "url": href.split("?")[0] if href else None,
                    "photo_url": photo,
                    "scraped_at": datetime.utcnow().isoformat(),
                })

            except Exception as e:
                print(f"  [Warn] Error parsing s-card: {e}")
                continue

    else:
        # Fall back to old s-item layout
        items = await page.query_selector_all("li.s-item")
        print(f"        → Using old s-item layout, {len(items)} items")

        for item in items:
            try:
                link_el = await item.query_selector("a.s-item__link")
                href = await link_el.get_attribute("href") if link_el else None
                item_id_match = re.search(r"/itm/(\d+)", href or "")
                item_id = item_id_match.group(1) if item_id_match else None
                if not item_id:
                    continue

                title_el = await item.query_selector(".s-item__title")
                title_raw = await title_el.inner_text() if title_el else None
                if title_raw and "Shop on eBay" in title_raw:
                    continue

                price_el = await item.query_selector(".s-item__price")
                price_raw = await price_el.inner_text() if price_el else None
                if price_raw and " to " in price_raw:
                    price_raw = price_raw.split(" to ")[0]

                ship_el = await item.query_selector(".s-item__shipping, .s-item__freeXDays")
                ship_raw = await ship_el.inner_text() if ship_el else None

                cond_el = await item.query_selector(".SECONDARY_INFO")
                cond_raw = await cond_el.inner_text() if cond_el else None

                loc_el = await item.query_selector(".s-item__location")
                location = await loc_el.inner_text() if loc_el else None

                previews.append({
                    "item_id": item_id,
                    "search_term": search_term,
                    "title": title_raw,
                    "price": clean_price(price_raw),
                    "shipping": ship_raw,
                    "condition": cond_raw,
                    "location": location,
                    "seller_rating": None,
                    "url": href.split("?")[0] if href else None,
                    "photo_url": None,
                    "scraped_at": datetime.utcnow().isoformat(),
                })

            except Exception as e:
                print(f"  [Warn] Error parsing s-item: {e}")
                continue

    return previews


# Playwright crawler
async def scrape_product(
    page,
    product: dict,
    max_pages: int,
    conn: sqlite3.Connection,
):
    """Navigate eBay search results and scrape listings for one product."""
    search_term = product["name"]
    category    = product.get("category", "")
    min_price   = product.get("min_price", 0)

    base_url = "https://www.ebay.com/sch/i.html"
    # _sacat = eBay category ID  → restricts to correct product type
    # _udlo  = price lower bound → excludes cheap accessories/parts
    params = (
        f"?_nkw={search_term.replace(' ', '+')}"
        f"&_sop=15"          # sort: newly listed
        f"&LH_BIN=1"         # Buy It Now only
        f"&_ipg=240"         # 240 results per page
        f"&_sacat={category}" # category filter
        f"&_udlo={min_price}" # minimum price
    )
    url = base_url + params

    inserted_total = 0

    for page_num in range(1, max_pages + 1):
        page_url = url if page_num == 1 else _update_url_param(url, _pgn=str(page_num))
        print(f"\n[Crawl] {search_term!r} – page {page_num}/{max_pages}")
        print(f"        URL: {page_url}")

        try:
            await page.goto(page_url, wait_until="domcontentloaded", timeout=30_000)
        except PlaywrightTimeoutError:
            print(f"[Warn] Timeout loading page {page_num}, skipping.")
            continue

        # Give JS time to render content
        await asyncio.sleep(4)

        # Check page title to detect blocks
        title = await page.title()
        if "access denied" in title.lower() or "blocked" in title.lower():
            print(f"[BLOCKED] eBay returned '{title}' – aborting this product.")
            break

        # Parse the search results
        items = await parse_search_page(page, search_term)
        print(f"        Parsed {len(items)} listings")

        for item in items:
            if insert_listing(conn, item):
                inserted_total += 1

        # Polite delay between pages
        await asyncio.sleep(2)

    print(f"\n[Done] '{search_term}' → {inserted_total} new rows inserted into DB")
    return inserted_total


# Analysis report
def print_report(conn: sqlite3.Connection):
    """Load the DB into pandas and print a market summary."""
    df = pd.read_sql_query("SELECT * FROM listings WHERE price IS NOT NULL", conn)

    if df.empty:
        print("\n[Report] No data in DB yet — nothing to analyse.")
        return

    print("\n" + "=" * 65)
    print("  MARKET INTELLIGENCE REPORT")
    print("  Generated: " + datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"))
    print("=" * 65)

    for term in df["search_term"].unique():
        sub = df[df["search_term"] == term]
        print(f"\n📦  {term}  ({len(sub)} listings)")
        print(f"    Overall  →  median ${sub['price'].median():.2f} "
              f"| mean ${sub['price'].mean():.2f} "
              f"| min ${sub['price'].min():.2f} "
              f"| max ${sub['price'].max():.2f}")

        # Breakdown by condition
        if sub["condition"].notna().any():
            by_cond = (
                sub[sub["condition"].notna()]
                .groupby("condition")["price"]
                .agg(count="count", median="median", mean="mean",
                     min_price="min", max_price="max")
                .sort_values("median")
            )
            print("\n    By Condition:")
            print(by_cond.to_string())

        # ── Arbitrage spotter: listings 20%+ below median ──────────────
        median_price = sub["price"].median()
        threshold = median_price * 0.80
        bargains = sub[sub["price"] < threshold][["title", "price", "condition", "url"]]
        if not bargains.empty:
            print(f"\n  🔥 Potential bargains (>20% below median ${median_price:.2f}):")
            for _, r in bargains.head(5).iterrows():
                title_short = (r['title'][:55] + "…") if r['title'] and len(r['title']) > 55 else r['title']
                print(f"     ${r['price']:.2f}  [{r['condition']}]  {title_short}")
                print(f"     → {r['url']}")

    print("\n" + "=" * 65)
    print(f"  Total listings in DB: {len(df)}")
    print("=" * 65 + "\n")


# Main entrypoint
async def main():
    conn = init_db()

    async with async_playwright() as pw:
        # Firefox is much harder for eBay's anti-bot to detect than Chromium
        browser = await pw.firefox.launch(
            headless=HEADLESS,
        )
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:128.0) "
                "Gecko/20100101 Firefox/128.0"
            ),
            viewport={"width": 1366, "height": 768},
            locale="en-US",
            timezone_id="America/New_York",
        )
        page = await context.new_page()

        for product in PRODUCTS:
            await scrape_product(page, product, PAGES_PER_PRODUCT, conn)

        await browser.close()

    if not SILENT:
        print_report(conn)
    conn.close()


if __name__ == "__main__":
    asyncio.run(main())
