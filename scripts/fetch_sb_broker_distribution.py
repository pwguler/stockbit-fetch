"""Fetch Stockbit broker distribution (smart-money flow by broker) into MongoDB.

Source: Stockbit API. Needs BEARER_TOKEN in .env. Collection: `brokerdistribution`.
Supports --start-date/--end-date for backfill.

Only pairs that have no document yet are requested, so re-running a
half-finished day costs nothing for the pairs already stored. A pair that comes
back as the throttle stub (HTTP 200, empty body) is retried with backoff; the run
stops once the stub streak says the endpoint's request budget is spent, and it
exits non-zero when traded stock-days are still missing -- a partial day must
never report as done.
"""

import argparse
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import requests
from dotenv import load_dotenv
from pymongo import MongoClient

import net
from lib import (
    Throttled,
    coverage,
    get_trading_dates,
    is_stub_payload,
    load_holidays,
    load_stock_list,
)

_tls = __import__("threading").local()


def _session():
    if not hasattr(_tls, "s"):
        _tls.s = net.requests_session()
    return _tls.s


load_dotenv()
BEARER_TOKEN = os.getenv("BEARER_TOKEN")

BASE_URL = "https://exodus.stockbit.com"

# Seconds slept before re-asking for a pair that came back as a throttle stub.
# A stub is HTTP 200 with an empty body, i.e. the account's request budget for
# this endpoint is spent, so each retry waits longer instead of hammering.
STUB_BACKOFF = [5, 15]

# Set from --pace: sleep this long before every request.
PACE = 0.0


def get_broker_distribution(symbol, date, max_retries=3):
    """Return the `data` object for one symbol/date, or raise Throttled.

    A stub never comes back as data: the budget can refill between attempts, but
    if it does not, the caller has to hear about it instead of receiving an empty
    payload that looks like a quiet trading day.
    """
    url = f"{BASE_URL}/order-trade/broker/distribution"

    headers = {"authorization": f"Bearer {BEARER_TOKEN}", "user-agent": "okhttp/4.12.0"}

    params = {"symbol": symbol, "date": date}

    for attempt in range(max_retries):
        try:
            if PACE:
                time.sleep(PACE)
            response = _session().get(url, headers=headers, params=params)

            if response.status_code == 200:
                data = (response.json() or {}).get("data") or {}
                if not is_stub_payload(data):
                    return data
                if attempt < len(STUB_BACKOFF) and attempt < max_retries - 1:
                    time.sleep(STUB_BACKOFF[attempt])
                    continue
                raise Throttled(f"empty stub on {attempt + 1} attempt(s) - rate limited")

            if attempt < max_retries - 1:
                wait_time = (attempt + 1) * 2
                time.sleep(wait_time)
            else:
                raise Exception(f"error {response.status_code}: {response.text[:100]}")

        except requests.exceptions.RequestException as e:
            if attempt < max_retries - 1:
                wait_time = (attempt + 1) * 2
                time.sleep(wait_time)
            else:
                raise Exception(f"request failed: {str(e)}")

    raise Exception("max retries exceeded")


def fetch_broker_distribution_data(stock, date, db, max_retries=3):
    """Fetch and upsert one pair. max_retries=1 hands the retry to the caller.

    fill_stockbit_gaps.py re-queues missing pairs for a later pass, so it asks for
    one attempt per pair and keeps the request budget for fresh pairs.
    """
    try:
        distribution_data = get_broker_distribution(stock, date, max_retries=max_retries)

        # Last line of defence at the write site: a throttled run used to upsert
        # the empty stub over a real day and still count 958/958.
        if is_stub_payload(distribution_data):
            raise Throttled("empty stub at write site - not written")

        db.brokerdistribution.update_one(
            {"date": date, "stock_code": stock},
            {"$set": {**distribution_data, "date": date, "stock_code": stock}},
            upsert=True,
        )

        return {"status": "success", "stock": stock, "date": date}

    except Throttled as e:
        return {"status": "throttled", "stock": stock, "date": date, "error": str(e)}
    except Exception as e:
        return {"status": "failed", "stock": stock, "date": date, "error": str(e)}


def main():
    parser = argparse.ArgumentParser(
        description="fetch broker distribution data from stockbit api and save to mongodb"
    )
    parser.add_argument(
        "--start-date",
        type=str,
        help="start date (YYYY-MM-DD). if not provided, fetches today only",
    )
    parser.add_argument(
        "--end-date",
        type=str,
        help="end date (YYYY-MM-DD). if not provided, fetches today only",
    )
    parser.add_argument(
        "--mongo-uri",
        type=str,
        default="mongodb://user:pass@localhost:27017/",
        help="mongodb connection uri",
    )
    parser.add_argument(
        "--workers", type=int, default=1, help="number of parallel workers"
    )
    parser.add_argument(
        "--pace",
        type=float,
        default=0.0,
        help="seconds to sleep before every request (0 = as fast as one worker goes)",
    )
    parser.add_argument(
        "--stub-limit",
        type=int,
        default=12,
        help=(
            "stop the run after this many throttle stubs in a row: past that the "
            "endpoint's budget is spent and further requests only deepen the "
            "penalty (default 12, 0 = never stop early)"
        ),
    )

    net.add_cli_args(parser)

    args = parser.parse_args()
    net.apply_cli_args(args)
    print(net.describe())

    global PACE
    PACE = args.pace
    if PACE:
        print(f"pace: {PACE}s between requests")

    holidays = load_holidays()

    start_date = None
    end_date = None
    if args.start_date and args.end_date:
        start_date = datetime.strptime(args.start_date, "%Y-%m-%d")
        end_date = datetime.strptime(args.end_date, "%Y-%m-%d")

    trading_dates = get_trading_dates(start_date, end_date, holidays)

    if not trading_dates:
        print("no trading dates to process (weekend, holiday, or invalid date range)")
        return

    client = MongoClient(args.mongo_uri)
    db = client.stockbit

    stock_list = load_stock_list()

    # Only the pairs this date has no document for. A re-run of a half-finished
    # day therefore costs nothing for the pairs already stored, instead of
    # spending the whole request budget on data that is already in Mongo.
    tasks = []
    for date in trading_dates:
        have = {
            d["stock_code"]
            for d in db.brokerdistribution.find({"date": date}, {"stock_code": 1})
        }
        tasks += [(stock, date) for stock in stock_list if stock not in have]
    already_stored = len(trading_dates) * len(stock_list) - len(tasks)
    total_requests = len(tasks)

    if len(trading_dates) == 1:
        print(f"fetching broker distribution for {trading_dates[0]}")
    else:
        print(
            f"fetching broker distribution for {len(trading_dates)} trading days: {trading_dates[0]} to {trading_dates[-1]}"
        )
    print(f"processing {len(stock_list)} stocks")
    print(f"already stored (skipped): {already_stored}")
    print(f"total requests: {total_requests}")
    print(f"parallel workers: {args.workers}")
    print(f"mongodb: {args.mongo_uri}\n")

    success = 0
    failed = 0
    throttled = 0
    stubs_in_a_row = 0
    start_time = time.time()

    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {
            executor.submit(fetch_broker_distribution_data, stock, date, db): (stock, date)
            for stock, date in tasks
        }

        for i, future in enumerate(as_completed(futures), 1):
            result = future.result()

            if result["status"] == "success":
                success += 1
                stubs_in_a_row = 0
                print(f"[{i}/{total_requests}] {result['date']} {result['stock']} - ok")
            elif result["status"] == "throttled":
                throttled += 1
                stubs_in_a_row += 1
                print(
                    f"[{i}/{total_requests}] {result['date']} {result['stock']} - throttled (not written)"
                )
            else:
                failed += 1
                stubs_in_a_row = 0
                print(f"[{i}/{total_requests}] {result['date']} {result['stock']} - failed: {result['error']}")

            if args.stub_limit > 0 and stubs_in_a_row >= args.stub_limit:
                print(
                    f"  !! {stubs_in_a_row} stubs in a row: the request budget for "
                    "brokerdistribution is spent. Stopping instead of burning the "
                    "rest of the run on stubs; the pairs left below stay missing."
                )
                for f in futures:
                    f.cancel()
                break

            if i % 100 == 0:
                elapsed = time.time() - start_time
                rate = i / elapsed
                remaining = (total_requests - i) / rate
                print(
                    f"  progress: {i}/{total_requests} ({i/total_requests*100:.1f}%) | elapsed: {elapsed/60:.1f}m | eta: {remaining/60:.1f}m"
                )

    elapsed = time.time() - start_time
    processed = success + failed + throttled
    print(f"\n\ndone in {elapsed/60:.1f} minutes!")
    print(f"success: {success}/{total_requests}")
    print(f"failed: {failed}/{total_requests}")
    print(f"throttled (NOT written): {throttled}/{total_requests}")
    if processed < total_requests:
        print(f"not attempted (stopped early): {total_requests - processed}/{total_requests}")
    print("\ndata saved to mongodb:")
    print("  - database: stockbit")
    print("  - collection: brokerdistribution")

    # Presence alone is not completeness: compare against the stocks that traded
    # that day, so a party day where everyone traded cannot pass while the tail of
    # the alphabet is missing.
    gaps = 0
    for date in trading_dates:
        line, missing = coverage(db, "brokerdistribution", date, stock_list)
        print(line)
        gaps += missing

    if gaps:
        print(
            f"\n!! GAP: {gaps} traded stock-days are still missing for "
            f"{', '.join(trading_dates)}. Exiting non-zero so the run is not "
            "reported as done; fill them with scripts/fill_stockbit_gaps.py."
        )
        client.close()
        sys.exit(1)

    client.close()


if __name__ == "__main__":
    main()
