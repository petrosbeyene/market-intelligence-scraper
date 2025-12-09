from __future__ import annotations

"""
BestBuy Market Intelligence Scraper
Purpose: Extract pricing data from BestBuy and generate analytics.
"""

import asyncio
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError
from playwright_stealth import Stealth

# Configuration
PRODUCTS = [
    {"name": "MacBook Pro M3",  "min_price": 600},
    {"name": "Nvidia RTX 4090", "min_price": 600},
    {"name": "Sony A7 IV",      "min_price": 500},
]
PAGES_PER_PRODUCT = 3
DB_PATH = Path(__file__).parent / "market_data.db"
SOURCE = "bestbuy"
HEADLESS = True
SILENT    = False         # Set True by run_scrapers.py to suppress the per-site report


# Database setup
def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS listings (
            item_id        TEXT,
            source         TEXT NOT NULL DEFAULT 'ebay',
            search_term    TEXT NOT NULL,
            title          TEXT,
            price          REAL,
            original_price REAL,
            shipping       TEXT,
            condition      TEXT,
            rating         TEXT,
            rating_count   INTEGER,
            url            TEXT,
            photo_url      TEXT,
            scraped_at     TEXT,
            PRIMARY KEY (item_id, source)
        )
    """)
    for col, definition in [("source", "TEXT NOT NULL DEFAULT 'ebay'"),
                             ("original_price", "REAL"),
                             ("rating_count", "INTEGER")]:
        try:
            conn.execute(f"ALTER TABLE listings ADD COLUMN {col} {definition}")
        except sqlite3.OperationalError:
            pass
    conn.commit()
    print(f"[DB] Initialised → {DB_PATH}")
    return conn


def insert_listing(conn: sqlite3.Connection, row: dict) -> bool:
    try:
        conn.execute("""
            INSERT OR IGNORE INTO listings
                (item_id, source, search_term, title, price, original_price,
                 shipping, condition, rating, rating_count, url, photo_url, scraped_at)
            VALUES
                (:item_id, :source, :search_term, :title, :price, :original_price,
                 :shipping, :condition, :rating, :rating_count, :url, :photo_url,
                 :scraped_at)
        """, row)
        conn.commit()
        return conn.execute("SELECT changes()").fetchone()[0] > 0
    except sqlite3.Error as e:
        print(f"  [DB] Insert error: {e}")
        return False


# Data cleaning
def clean_price(raw: Optional[str]) -> Optional[float]:
    if not raw:
        return None
    raw = raw.replace(",", "")
    match = re.search(r"\$?([\d]+\.?\d*)", raw)
    return float(match.group(1)) if match else None


async def parse_search_page(page, search_term: str, min_price: float) -> List[Dict]:
    # Wait up to 15s for the product grid to render
    try:
        await page.wait_for_selector(".product-grid-view-container li", timeout=15_000)
    except PlaywrightTimeoutError:
        print("        [Warn] Product grid didn't appear in time — likely blocked or no results.")
        return []

    cards = await page.query_selector_all(".product-grid-view-container li")
    print(f"        Found {len(cards)} product cards")
    previews = []

    for card in cards:
        try:
            # Skip skeleton/loading placeholders
            skeleton = await card.query_selector(".a-skeleton-shimmer")
            if skeleton:
                continue

            # ── Title ──────────────────────────────────────────────────
            title_el = await card.query_selector(".product-title")
            title = await title_el.get_attribute("title") if title_el else None
            if not title:
                continue

            # ── SKU / item_id ──────────────────────────────────────────
            # BestBuy uses data-testid on the <li> as a unique SKU
            sku = await card.get_attribute("data-testid")
            if not sku:
                continue
            item_id = sku

            # ── URL ────────────────────────────────────────────────────
            link_el = await card.query_selector("a.product-list-item-link")
            href = await link_el.get_attribute("href") if link_el else None
            if href and not href.startswith("http"):
                href = f"https://www.bestbuy.com{href}"

            # ── Sale price ─────────────────────────────────────────────
            price_el = await card.query_selector('[data-testid="price-block-customer-price"] span')
            price_text = await price_el.inner_text() if price_el else None
            price = clean_price(price_text)
            if price is None or price < min_price:
                continue  # skip accessories / bundles under floor

            # ── Original / was-price ───────────────────────────────────
            orig_price_el = await card.query_selector('[data-testid="price-block-regular-price"] span')
            original_price = None
            if orig_price_el:
                orig_text = await orig_price_el.inner_text()
                if "$" in (orig_text or ""):
                    original_price = clean_price(orig_text)

            # ── Rating & count ─────────────────────────────────────────
            rating_el = await card.query_selector(".font-weight-bold")
            rating = await rating_el.inner_text() if rating_el else None

            rating_count = 0
            rc_el = await card.query_selector(".c-reviews")
            if rc_el:
                rc_text = await rc_el.inner_text()
                count_match = re.findall(r"\(([0-9,]+)\s+reviews?\)", rc_text)
                if count_match:
                    rating_count = int(count_match[0].replace(",", ""))

            # ── Photo ──────────────────────────────────────────────────
            img_el = await card.query_selector("img[data-testid='product-image']")
            photo = None
            if img_el:
                photo = await img_el.get_attribute("src") or await img_el.get_attribute("srcset")
                if photo and " " in photo:  # srcset has multiple URLs — take the first
                    photo = photo.split(" ")[0]

            previews.append({
                "item_id":        item_id,
                "source":         SOURCE,
                "search_term":    search_term,
                "title":          title.strip(),
                "price":          price,
                "original_price": original_price,
                "shipping":       None,        # BestBuy shows shipping at checkout
                "condition":      "New",       # BestBuy sells new retail items
                "rating":         rating,
                "rating_count":   rating_count,
                "url":            href,
                "photo_url":      photo,
                "scraped_at":     datetime.utcnow().isoformat(),
            })

        except Exception as e:
            print(f"  [Warn] Card parse error: {e}")
            continue

    return previews


# Playwright crawler
async def scrape_product(page, product: dict, max_pages: int, conn: sqlite3.Connection):
    search_term = product["name"]
    min_price   = product.get("min_price", 0)

    base_url = "https://www.bestbuy.com/site/searchpage.jsp"
    inserted_total = 0

    for page_num in range(1, max_pages + 1):
        params = f"?st={search_term.replace(' ', '+')}"
        if page_num > 1:
            params += f"&cp={page_num}"
        page_url = base_url + params

        print(f"\n[Crawl] BestBuy '{search_term}' – page {page_num}/{max_pages}")
        print(f"        URL: {page_url}")

        try:
            await page.goto(page_url, wait_until="domcontentloaded", timeout=60_000)
        except PlaywrightTimeoutError:
            print(f"[Warn] Timeout on page {page_num}, skipping.")
            continue

        # BestBuy is React — give JS time to render the product cards
        await asyncio.sleep(5)

        # Scroll down to trigger lazy loading
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight / 2)")
        await asyncio.sleep(2)
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        await asyncio.sleep(2)

        title = await page.title()
        if "access denied" in title.lower() or "blocked" in title.lower():
            print(f"[BLOCKED] BestBuy blocked us: '{title}' – stopping.")
            break

        items = await parse_search_page(page, search_term, min_price)
        print(f"        Parsed {len(items)} valid listings")

        for item in items:
            if insert_listing(conn, item):
                inserted_total += 1

        await asyncio.sleep(2)

    print(f"\n[Done] BestBuy '{search_term}' → {inserted_total} new rows inserted")
    return inserted_total


# Search result parser
def print_report(conn: sqlite3.Connection):
    df = pd.read_sql_query("SELECT * FROM listings WHERE price IS NOT NULL", conn)
    if df.empty:
        print("\n[Report] No data yet.")
        return

    print("\n" + "=" * 70)
    print("  MARKET INTELLIGENCE REPORT — BestBuy")
    print("  Generated: " + datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"))
    print("=" * 70)

    bb_df = df[df["source"] == SOURCE]
    if bb_df.empty:
        print("  No BestBuy listings scraped yet.")
        return

    for term in bb_df["search_term"].unique():
        sub = bb_df[bb_df["search_term"] == term]
        print(f"\n📦  {term}  ({len(sub)} listings from BestBuy)")
        print(f"    Overall  →  median ${sub['price'].median():.2f} "
              f"| mean ${sub['price'].mean():.2f} "
              f"| min ${sub['price'].min():.2f} "
              f"| max ${sub['price'].max():.2f}")

        # Discount analysis — items being sold below their original price
        if "original_price" in df.columns:
            discounted = sub[sub["original_price"].notna() & (sub["original_price"] > sub["price"])]
            if not discounted.empty:
                discounted = discounted.copy()
                discounted["discount_pct"] = (
                    (discounted["original_price"] - discounted["price"]) / discounted["original_price"] * 100
                )
                print(f"\n  🏷️  Sale items ({len(discounted)} on sale):")
                for _, r in discounted.nlargest(3, "discount_pct").iterrows():
                    short = (r["title"][:55] + "…") if len(str(r["title"])) > 55 else r["title"]
                    print(f"     {r['discount_pct']:.0f}% off  ${r['price']:.2f} (was ${r['original_price']:.2f})  {short}")

        # Cross-site comparison
        for other_source in ["ebay", "newegg"]:
            other = df[(df["source"] == other_source) & (df["search_term"] == term)]
            if not other.empty:
                other_med = other["price"].median()
                bb_med = sub["price"].median()
                diff = ((bb_med - other_med) / other_med) * 100
                direction = "higher" if diff > 0 else "lower"
                print(f"    vs {other_source.capitalize():<7}→  {other_source.capitalize()} median ${other_med:.2f} "
                      f"| BestBuy is {abs(diff):.1f}% {direction}")

    print("\n" + "=" * 70)
    print(f"  Total BestBuy listings in DB: {len(bb_df)}")
    print("=" * 70 + "\n")


# Main entrypoint
async def main():
    conn = init_db()

    async with async_playwright() as pw:
        browser = await pw.firefox.launch(headless=HEADLESS)
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:128.0) "
                "Gecko/20100101 Firefox/128.0"
            ),
            viewport={"width": 1440, "height": 900},
            locale="en-US",
            timezone_id="America/New_York",
        )
        page = await context.new_page()
        # Patch all JS fingerprints that reveal this is a headless browser
        await Stealth().apply_stealth_async(page)

        for product in PRODUCTS:
            await scrape_product(page, product, PAGES_PER_PRODUCT, conn)

        await browser.close()

    if not SILENT:
        print_report(conn)
    conn.close()


if __name__ == "__main__":
    asyncio.run(main())
