"""
FX historical backfill: Frankfurter (ECB rates) -> Xano fx_rates_daily (x2_121)
One-time batch job. Resumable via progress file.

Usage:
  python fx_backfill.py --test              # 1 year, 5s between batches
  python fx_backfill.py --dry-run --test    # fetch + build only, no writes
  python fx_backfill.py                     # full run, 4 min between batches
"""

import argparse
import json
import time
from pathlib import Path

import requests

# ── Config ────────────────────────────────────────────────
XANO_BASE = "https://xdil-abvj-o7rq.e2.xano.io/api:U4p_NznD"
CURRENCIES_URL = f"{XANO_BASE}/currencies/list"
BULK_INSERT_URL = f"{XANO_BASE}/fx-rates/bulk-insert"

FRANKFURTER_BASE = "https://api.frankfurter.dev/v1"

TARGET_CURRENCIES = [
    "GBP", "EUR", "CAD", "AUD", "CHF",
    "NOK", "SEK", "JPY", "INR", "NZD", "DKK", "SGD",
]

START_YEAR = 2000
END_YEAR = 2025  # last full year before existing fx_rates_daily starts (2026-01-14)

BATCH_SIZE = 1000
BATCH_DELAY_SECONDS = 240  # 4 minutes between write batches

PROGRESS_FILE = Path("fx_backfill_progress.json")

HEADERS = {}


def load_progress() -> dict:
    if PROGRESS_FILE.exists():
        return json.loads(PROGRESS_FILE.read_text())
    return {"completed_years": [], "year_batches_done": {}}


def save_progress(progress: dict) -> None:
    PROGRESS_FILE.write_text(json.dumps(progress, indent=2))


def request_with_retries(method: str, url: str, *, retries: int = 5, backoff: float = 10.0, **kwargs) -> requests.Response:
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.request(method, url, **kwargs)
            if resp.status_code in {429, 500, 502, 503, 504, 522}:
                raise requests.HTTPError(f"{resp.status_code} {resp.reason}", response=resp)
            resp.raise_for_status()
            return resp
        except (requests.RequestException, requests.HTTPError) as e:
            last_error = e
            if attempt == retries:
                break
            wait = backoff * attempt
            print(f"  Request failed (attempt {attempt}/{retries}): {e}. Retrying in {wait:.0f}s...")
            time.sleep(wait)
    raise last_error


def get_currency_map() -> dict:
    resp = request_with_retries("GET", CURRENCIES_URL, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    currencies = data["currencies"]
    return {row["Currency"]: row["id"] for row in currencies}


def fetch_year(year: int, currencies: list) -> dict:
    symbols = ",".join(currencies)
    full_url = f"{FRANKFURTER_BASE}/{year}-01-01..{year}-12-31?from=USD&symbols={symbols}"
    try:
        resp = request_with_retries("GET", full_url, timeout=120)
        return resp.json()["rates"]
    except requests.RequestException as e:
        print(f"  Full-year fetch failed ({e}), trying quarterly chunks...")

    merged: dict = {}
    quarters = [
        (f"{year}-01-01", f"{year}-03-31"),
        (f"{year}-04-01", f"{year}-06-30"),
        (f"{year}-07-01", f"{year}-09-30"),
        (f"{year}-10-01", f"{year}-12-31"),
    ]
    for start, end in quarters:
        url = f"{FRANKFURTER_BASE}/{start}..{end}?from=USD&symbols={symbols}"
        resp = request_with_retries("GET", url, timeout=90)
        merged.update(resp.json()["rates"])
        time.sleep(0.3)
    return merged


def build_records(rates_by_date: dict, currency_map: dict) -> list:
    records = []
    unmapped = set()
    for date_str, rates in rates_by_date.items():
        for code, rate in rates.items():
            currency_id = currency_map.get(code)
            if currency_id is None:
                unmapped.add(code)
                continue
            records.append({
                "rate_date": date_str,
                "currency_id": currency_id,
                "usd_per_unit": rate,
            })
    if unmapped:
        print(f"  WARNING: unmapped currency codes, skipped: {sorted(unmapped)}")
    return records


def chunk_records(records: list, size: int) -> list[list]:
    return [records[i : i + size] for i in range(0, len(records), size)]


def push_batch(batch: list, year: int, batch_idx: int, total_batches: int, dry_run: bool) -> None:
    label = f"Year {year} batch {batch_idx + 1}/{total_batches} ({len(batch)} records)"
    if dry_run:
        print(f"  [dry-run] would insert {label}")
        return

    resp = request_with_retries(
        "POST",
        BULK_INSERT_URL,
        json={"items": batch},
        headers=HEADERS,
        timeout=120,
    )
    if resp.status_code != 200:
        print(f"  FAILED {label}: {resp.status_code} {resp.text[:500]}")
        resp.raise_for_status()
    print(f"  Inserted {label}")


def wait_between_batches(seconds: float) -> None:
    if seconds <= 0:
        return
    mins, secs = divmod(int(seconds), 60)
    print(f"  Waiting {mins}m {secs}s before next batch...")
    time.sleep(seconds)


def push_year(
    records: list,
    year: int,
    progress: dict,
    *,
    batch_size: int,
    batch_delay: float,
    dry_run: bool,
) -> None:
    batches = chunk_records(records, batch_size)
    start_batch = progress["year_batches_done"].get(str(year), 0)
    total = len(batches)

    if start_batch >= total:
        return

    if start_batch > 0:
        print(f"  Resuming year {year} from batch {start_batch + 1}/{total}")

    for batch_idx in range(start_batch, total):
        push_batch(batches[batch_idx], year, batch_idx, total, dry_run)
        progress["year_batches_done"][str(year)] = batch_idx + 1
        save_progress(progress)

        if batch_idx < total - 1:
            wait_between_batches(batch_delay)


def main() -> None:
    parser = argparse.ArgumentParser(description="FX historical backfill (Frankfurter -> Xano)")
    parser.add_argument(
        "--test",
        action="store_true",
        help="Test run: only 2024, 5s delay between batches",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and build records but do not call bulk-insert",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=BATCH_SIZE,
        help=f"Records per bulk-insert request (default: {BATCH_SIZE})",
    )
    parser.add_argument(
        "--batch-delay",
        type=float,
        default=None,
        help="Seconds to wait between write batches (default: 240, or 5 with --test)",
    )
    args = parser.parse_args()

    start_year = START_YEAR
    end_year = END_YEAR
    batch_delay = args.batch_delay

    if args.test:
        start_year = end_year = 2024
        if batch_delay is None:
            batch_delay = 5.0
        print("TEST MODE: year 2024 only, short batch delay\n")
    elif batch_delay is None:
        batch_delay = float(BATCH_DELAY_SECONDS)

    if args.dry_run:
        print("DRY RUN: no data will be written to Xano\n")

    progress = load_progress()

    print("Fetching currency map from Xano...")
    currency_map = get_currency_map()

    missing = [c for c in TARGET_CURRENCIES if c not in currency_map]
    if missing:
        raise RuntimeError(f"Currencies missing from x2_37: {missing}")

    relevant_map = {k: v for k, v in currency_map.items() if k in TARGET_CURRENCIES}
    print(f"Currency map (target only): {relevant_map}")
    print(f"Batch size: {args.batch_size}, delay between batches: {batch_delay}s\n")

    for year in range(start_year, end_year + 1):
        if year in progress["completed_years"]:
            print(f"Year {year}: already done, skipping")
            continue

        print(f"Year {year}: fetching from Frankfurter...")
        try:
            rates_by_date = fetch_year(year, TARGET_CURRENCIES)
            records = build_records(rates_by_date, currency_map)
            print(f"  Built {len(records)} records in {len(chunk_records(records, args.batch_size))} batch(es)")

            if not records:
                print(f"  Year {year}: no records returned, skipping insert")
            else:
                push_year(
                    records,
                    year,
                    progress,
                    batch_size=args.batch_size,
                    batch_delay=batch_delay,
                    dry_run=args.dry_run,
                )

            progress["completed_years"].append(year)
            progress["year_batches_done"].pop(str(year), None)
            save_progress(progress)

        except Exception as e:
            print(f"  ERROR on year {year}: {e}")
            print("  Stopping. Progress saved — fix and rerun to resume.")
            return

        time.sleep(0.5)

    print("\nBackfill complete.")
    print(f"Years done: {sorted(progress['completed_years'])}")


if __name__ == "__main__":
    main()
