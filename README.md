# Market Intelligence Web Scraper Suite

A web scraping suite designed to extract, aggregate, and analyze product pricing data from major e-commerce platforms (eBay, BestBuy) into a unified SQLite database. Built with Python, Playwright, and Pandas.

## Features

- **Headless Browser Automation:** Uses Playwright to navigate dynamic sites and bypass basic bot detection.
- **Advanced Stealth Techniques:** Implements `playwright-stealth` to patch JavaScript fingerprints (e.g., navigator, WebGL, headless flags).
- **Resilient Parsing:** Handles multiple DOM structures (e.g., eBay's old `s-item` vs new `s-card` layouts) and complex text extraction.
- **Database Persistence:** Centralized SQLite database (`market_data.db`) with automatic deduplication across multiple scraping runs.
- **Data Analysis & Reporting:** Uses Pandas to generate terminal-based market intelligence reports, highlighting median prices and spotting potential arbitrage bargains.
- **Centralized Runner:** Orchestrate multiple scrapers from a single CLI command (`run_scrapers.py`).

##  Tech Stack

- **Python 3.9+**
- **Playwright** (Async API)
- **playwright-stealth**
- **Pandas** (Data analysis)
- **SQLite3** (Storage)

## Setup & Installation

1. Clone the repository:
   ```bash
   git clone <your-repo-url>
   cd Web_crawling
   ```

2. Create and activate a virtual environment:
   ```bash
   python3 -m venv venv
   source venv/bin/activate
   ```

3. Install the dependencies:
   ```bash
   pip install -r requirements.txt
   ```

4. Install Playwright browsers:
   ```bash
   playwright install firefox
   ```

## Usage

Run the unified orchestrator to scrape data and generate a report:

```bash
# Run all enabled scrapers (eBay by default)
python run_scrapers.py

# Run specific sites
python run_scrapers.py --sites ebay bestbuy

# Override product configuration from the CLI
python run_scrapers.py --sites ebay --products "MacBook Pro M3" "Sony A7 IV" --pages 2
```

Or run an individual scraper directly:
```bash
python ebay_scraper.py
```
