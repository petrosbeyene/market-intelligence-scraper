#!/usr/bin/env python3
"""
Market Intelligence Suite Runner
Orchestrates one or more scrapers from a single command.
"""

import argparse
import asyncio
import importlib
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

# Registry maps CLI name -> module filename
REGISTRY = {
    "ebay":    "ebay_scraper",
    "bestbuy": "bestbuy_scraper",
}

DB_PATH = Path(__file__).parent / "market_data.db"


# CLI Argument Parsing
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Market Intelligence Scraper Suite",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python run_scrapers.py                         Run all sites
  python run_scrapers.py --sites ebay            Run eBay only
  python run_scrapers.py --pages 5               All sites, 5 pages each
  python run_scrapers.py --sites ebay --pages 2  eBay, 2 pages per product
        """,
    )
    parser.add_argument(
        "--sites",
        nargs="+",
        choices=list(REGISTRY.keys()) + ["all"],
        default=["ebay"],
        metavar="SITE",
        help=f"Sites to scrape: {', '.join(REGISTRY.keys())}, all  (default: ebay)",
    )
    parser.add_argument(
        "--pages",
        type=int,
        default=None,
        metavar="N",
        help="Number of pages to scrape per product (overrides each scraper's default)",
    )
    parser.add_argument(
        "--products",
        nargs="+",
        default=None,
        metavar="KEYWORD",
        help='Override product search terms, e.g. --products "MacBook Pro M3" "RTX 4090"',
    )
    return parser.parse_args()


# Cross-site summary report
def print_cross_site_report(sites_run: list[str]) -> None:
    """
    Reads the shared DB and prints a comparison table showing
    median prices for each product across all sites that were scraped.
    """
    if not DB_PATH.exists():
        print("\n[Report] No database found — nothing to compare.")
        return

    conn = sqlite3.connect(DB_PATH)
    df = pd.read_sql_query("SELECT * FROM listings WHERE price IS NOT NULL", conn)
    conn.close()

    if df.empty:
        print("\n[Report] Database is empty.")
        return

    print("\n" + "=" * 75)
    print("  CROSS-SITE PRICE COMPARISON REPORT")
    print(f"  Sites scraped: {', '.join(s.upper() for s in sites_run)}")
    print(f"  Generated:     {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}")
    print("=" * 75)

    all_terms = df["search_term"].unique()
    all_sources = df["source"].unique()

    for term in sorted(all_terms):
        sub = df[df["search_term"] == term]
        total = len(sub)
        print(f"\n📦  {term}  ({total} total listings across all sources)")

        # Price comparison table per source
        rows = []
        for source in sorted(all_sources):
            src_data = sub[sub["source"] == source]
            if src_data.empty:
                continue
            rows.append({
                "Source":  source.capitalize(),
                "Listings": len(src_data),
                "Median $": round(src_data["price"].median(), 2),
                "Mean $":   round(src_data["price"].mean(), 2),
                "Min $":    round(src_data["price"].min(), 2),
                "Max $":    round(src_data["price"].max(), 2),
            })

        if rows:
            comparison = pd.DataFrame(rows).set_index("Source")
            print(comparison.to_string())

            # Highlight the cheapest source
            cheapest = comparison["Median $"].idxmin()
            cheapest_med = comparison.loc[cheapest, "Median $"]
            print(f"\n  ✅ Cheapest source by median: {cheapest} (${cheapest_med:.2f})")

    print("\n" + "=" * 75)
    print(f"  Total listings in DB: {len(df)}")
    print("=" * 75 + "\n")


# Main Runner
async def main() -> None:
    args = parse_args()

    # Resolve sites list
    sites = list(REGISTRY.keys()) if "all" in args.sites else args.sites
    # Deduplicate while preserving order
    seen = set()
    sites = [s for s in sites if not (s in seen or seen.add(s))]

    print("=" * 60)
    print("  MARKET INTELLIGENCE SCRAPER SUITE")
    print(f"  Sites:    {', '.join(s.upper() for s in sites)}")
    if args.pages:
        print(f"  Pages:    {args.pages} per product (overriding defaults)")
    if args.products:
        print(f"  Products: {', '.join(args.products)}")
    print("=" * 60 + "\n")

    results = {}   # site → rows inserted

    for site in sites:
        module_name = REGISTRY[site]
        print(f"\n{'─'*60}")
        print(f"  ▶  Starting {site.upper()} scraper")
        print(f"{'─'*60}")

        # Dynamically import the scraper module
        try:
            module = importlib.import_module(module_name)
        except ImportError as e:
            print(f"[Error] Could not import '{module_name}': {e}")
            results[site] = "IMPORT ERROR"
            continue

        # Override pages per product if --pages was passed
        if args.pages is not None:
            module.PAGES_PER_PRODUCT = args.pages

        # Override products if --products was passed
        if args.products is not None:
            current_min = {p["name"]: p.get("min_price", 0) for p in module.PRODUCTS}
            module.PRODUCTS = [
                {"name": kw, "min_price": current_min.get(kw, 0)}
                for kw in args.products
            ]

        # Suppress per-site report — runner prints a combined report at the end
        module.SILENT = True

        # Run the scraper
        try:
            await module.main()
            results[site] = "✅ Done"
        except Exception as e:
            print(f"\n[Error] {site.upper()} scraper crashed: {e}")
            results[site] = f"❌ {e}"

    # Summary of run
    print("\n" + "=" * 60)
    print("  RUN SUMMARY")
    for site, status in results.items():
        print(f"  {site.upper():<10} {status}")
    print("=" * 60)

    # Cross-site comparison (only meaningful if multiple sites were scraped)
    sites_that_ran = [s for s, r in results.items() if r.startswith("✅")]
    if len(sites_that_ran) >= 1:
        print_cross_site_report(sites_that_ran)


if __name__ == "__main__":
    asyncio.run(main())
