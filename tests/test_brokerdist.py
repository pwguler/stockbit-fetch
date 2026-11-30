"""Tests for the brokerdistribution stub/throttle classification and the run's
honesty about gaps.

Run: python -m unittest discover -s tests
No network, no MongoDB: the session, the client and the fetcher are faked.
"""

import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))

import lib  # noqa: E402
import fetch_sb_broker_distribution as bd  # noqa: E402

REAL_DATA = {
    "date_info": "2026-11-27",
    "start_date": "2026-11-27",
    "end_date": "2026-11-27",
    "by_value": {"top_broker_buy": [{"detail": {"code": "CC", "amount": 1}}]},
}
STUB_DATA = {"by_value": {}, "date_info": "", "start_date": "", "end_date": ""}


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = ""

    def json(self):
        return self._payload


class FakeSession:
    """Returns the queued responses in order and records each call."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, headers=None, params=None):
        self.calls.append(params)
        return self.responses.pop(0)


class FakeCollection:
    def __init__(self, docs=()):
        self.docs = [dict(d) for d in docs]
        self.upserts = 0

    def find(self, query=None, projection=None):
        return iter([d for d in self.docs if _matches(d, query or {})])

    def update_one(self, query, update, upsert=False):
        for doc in self.docs:
            if _matches(doc, query):
                doc.update(update["$set"])
                return
        self.docs.append(dict(update["$set"]))
        self.upserts += 1


def _matches(doc, query):
    for key, want in query.items():
        have = doc.get(key)
        if isinstance(want, dict):
            if "$gt" in want and not (have is not None and have > want["$gt"]):
                return False
        elif have != want:
            return False
    return True


class FakeDB:
    def __init__(self, collections=None):
        self.collections = {k: FakeCollection(v) for k, v in (collections or {}).items()}

    def __getitem__(self, name):
        return self.collections.setdefault(name, FakeCollection())

    def __getattr__(self, name):
        return self[name]


class FakeClient:
    def __init__(self, db):
        self.stockbit = db

    def close(self):
        pass


class ClassificationTest(unittest.TestCase):
    def test_stub_payload_separates_throttle_from_quiet_day(self):
        # A genuinely quiet day still echoes the requested range back.
        self.assertFalse(lib.is_stub_payload(REAL_DATA))
        self.assertTrue(lib.is_stub_payload(STUB_DATA))
        self.assertTrue(lib.is_stub_payload({}))

    def test_retries_a_stub_then_returns_the_data(self):
        session = FakeSession([FakeResponse({"data": STUB_DATA}), FakeResponse({"data": REAL_DATA})])
        with patch.object(bd, "_session", return_value=session), patch.object(bd.time, "sleep"):
            self.assertEqual(bd.get_broker_distribution("BBRI", "2026-11-27"), REAL_DATA)
        self.assertEqual(len(session.calls), 2)

    def test_raises_throttled_instead_of_returning_a_stub(self):
        session = FakeSession([FakeResponse({"data": STUB_DATA}) for _ in range(3)])
        with patch.object(bd, "_session", return_value=session), patch.object(bd.time, "sleep") as sleep:
            with self.assertRaises(lib.Throttled):
                bd.get_broker_distribution("BBRI", "2026-11-27")
        self.assertEqual(len(session.calls), 3)
        # The retries waited, they did not hammer.
        self.assertEqual([c.args[0] for c in sleep.call_args_list], bd.STUB_BACKOFF)

    def test_a_throttled_pair_is_never_written(self):
        db = FakeDB()
        with patch.object(bd, "get_broker_distribution", side_effect=lib.Throttled("spent")):
            result = bd.fetch_broker_distribution_data("BBRI", "2026-11-27", db)
        self.assertEqual(result["status"], "throttled")
        self.assertEqual(db.brokerdistribution.docs, [])

    def test_retries_can_be_handed_to_the_caller(self):
        # fill_stockbit_gaps re-queues throttled pairs for a later pass, so it asks
        # for a single attempt instead of burning 20s of backoff per miss.
        db = FakeDB()
        with patch.object(
            bd, "get_broker_distribution", side_effect=lib.Throttled("spent")
        ) as fetch:
            bd.fetch_broker_distribution_data("BBRI", "2026-11-27", db, max_retries=1)
        self.assertEqual(fetch.call_args.kwargs["max_retries"], 1)

    def test_a_real_payload_is_upserted(self):
        db = FakeDB()
        with patch.object(bd, "get_broker_distribution", return_value=REAL_DATA):
            result = bd.fetch_broker_distribution_data("BBRI", "2026-11-27", db)
        self.assertEqual(result["status"], "success")
        self.assertEqual(db.brokerdistribution.docs[0]["stock_code"], "BBRI")


class CoverageTest(unittest.TestCase):
    def test_only_traded_stocks_count_as_gaps(self):
        db = FakeDB(
            {
                "brokerdistribution": [{"date": "2026-11-27", "stock_code": "AADI"}],
                "idxstocksummary": [
                    {"Date": "2026-11-27", "StockCode": "AADI", "Frequency": 10},
                    {"Date": "2026-11-27", "StockCode": "BBRI", "Frequency": 5},
                    {"Date": "2026-11-27", "StockCode": "QUIET", "Frequency": 0},
                ],
            }
        )
        line, missing = lib.coverage(db, "brokerdistribution", "2026-11-27", ["AADI", "BBRI", "QUIET"])
        self.assertEqual(missing, 1)
        self.assertIn("1 stored", line)
        self.assertIn("1/2 traded-missing", line)

    def test_missing_idx_summary_does_not_pass_silently(self):
        db = FakeDB({"brokerdistribution": []})
        line, missing = lib.coverage(db, "brokerdistribution", "2026-11-27", ["AADI", "BBRI"])
        self.assertEqual(missing, 2)
        self.assertIn("idxstocksummary empty", line)


class RunExitCodeTest(unittest.TestCase):
    """The bug: a run that left pairs unwritten still exited 0, so run_all.sh
    printed "done (rc=0)" and the nightly recap said nothing."""

    def _run(self, db, date="2026-11-27", extra=()):
        argv = [
            "fetch_sb_broker_distribution.py",
            "--start-date",
            date,
            "--end-date",
            date,
            "--mongo-uri",
            "mongodb://fake",
            *extra,
        ]
        with patch.object(bd, "MongoClient", return_value=FakeClient(db)), patch.object(
            bd, "load_stock_list", return_value=["AADI", "BBRI", "QUIET"]
        ), patch.object(
            bd,
            "load_holidays",
            return_value=set(),
        ), patch.object(
            bd, "get_trading_dates", return_value=[date]
        ), patch.object(
            bd, "get_broker_distribution", side_effect=self._fetch
        ), patch.object(
            sys, "argv", argv
        ), patch("builtins.print"):
            return bd.main()

    _throttled = ()

    def _fetch(self, symbol, date, max_retries=3):
        if symbol in self._throttled:
            raise lib.Throttled("budget spent")
        return REAL_DATA
    def _db(self, traded=("AADI", "BBRI", "QUIET"), stored=()):
        return FakeDB(
            {
                "brokerdistribution": [{"date": "2026-11-27", "stock_code": s} for s in stored],
                "idxstocksummary": [
                    {"Date": "2026-11-27", "StockCode": s, "Frequency": 10} for s in traded
                ],
            }
        )

    def test_a_throttled_pair_makes_the_run_fail(self):
        self._throttled = ("BBRI",)
        with self.assertRaises(SystemExit) as caught:
            self._run(self._db())
        self.assertEqual(caught.exception.code, 1)

    def test_a_complete_day_exits_zero(self):
        self._throttled = ()
        self._run(self._db())

    def test_already_stored_pairs_are_not_refetched(self):
        self._throttled = ()
        db = self._db(stored=("AADI", "BBRI", "QUIET"))
        with patch.object(bd, "get_broker_distribution") as fetch:
            self._run(db)
        fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
