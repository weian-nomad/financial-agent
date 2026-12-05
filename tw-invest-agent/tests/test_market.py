"""完全合成的 Panshi schema 測試，不代表實際行情或報酬。"""

import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest

from tw_invest.market import MarketDataError, PanshiMarketAdapter


def make_fixture(path, *, ingest=True):
    with sqlite3.connect(path) as conn:
        conn.executescript('''
            CREATE TABLE companies (symbol TEXT PRIMARY KEY, market TEXT, short_name TEXT, full_name TEXT);
            CREATE TABLE daily_prices (symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER, PRIMARY KEY(symbol,date));
            INSERT INTO companies VALUES ('TEST1','TWSE','合成測試','合成測試公司');
            INSERT INTO daily_prices VALUES ('TEST1','2026-01-02',10,12,9,11,100);
            INSERT INTO daily_prices VALUES ('TEST1','2026-01-05',11,13,10,12,200);
        ''')
        if ingest:
            conn.executescript('''
                CREATE TABLE ingest_log (market TEXT, date TEXT, status TEXT, row_count INTEGER, ingested_at TEXT, PRIMARY KEY(market,date));
                INSERT INTO ingest_log VALUES ('TWSE','2026-01-02','ok',1,'2026-01-02T07:00:00Z');
                INSERT INTO ingest_log VALUES ('TWSE','2026-01-05','ok',1,'2026-01-05T07:00:00Z');
            ''')


class MarketTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "synthetic-market.db"
        make_fixture(self.path)
        self.adapter = PanshiMarketAdapter(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def load(self, **kwargs):
        values = dict(symbols=["TEST1"], from_date="2026-01-02", to_date="2026-01-05", as_of="2026-01-05T08:00:00Z")
        values.update(kwargs)
        return self.adapter.load_snapshot(**values)

    def test_reads_real_schema_without_changing_database(self):
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()
        result = self.load()
        after = hashlib.sha256(self.path.read_bytes()).hexdigest()
        self.assertEqual(before, after)
        self.assertEqual(len(result["bars"]), 2)
        self.assertEqual(result["bars"][0]["close"], "11.0")
        self.assertEqual(result["price_adjustment"], "raw")
        self.assertIs(result["point_in_time_verified"], False)
        self.assertIs(result["original_availability_complete"], True)
        self.assertIsNone(result["evidence"][0]["published_at"])
        self.assertEqual(result["evidence"][0]["retrieved_at"], "2026-01-02T07:00:00Z")
        self.assertTrue(result["snapshot_id"].startswith("panshi-"))

    def test_database_rejects_writes(self):
        conn = self.adapter._connect()
        try:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM daily_prices")
        finally:
            conn.close()

    def test_missing_database_is_not_created(self):
        missing = Path(self.temp.name) / "not-created.db"
        with self.assertRaises(MarketDataError):
            PanshiMarketAdapter(missing)
        self.assertFalse(missing.exists())

    def test_explicit_interval_excludes_later_rows(self):
        result = self.load(to_date="2026-01-02", as_of="2026-01-02T08:00:00Z")
        self.assertEqual([b["date"] for b in result["bars"]], ["2026-01-02"])

    def test_future_requested_date_is_rejected(self):
        with self.assertRaises(MarketDataError):
            self.load(as_of="2026-01-02T08:00:00Z")

    def test_original_retrieval_after_cutoff_is_rejected(self):
        with self.assertRaises(MarketDataError):
            self.load(to_date="2026-01-02", as_of="2026-01-02T06:00:00Z")

    def test_missing_ingest_times_are_unknown_not_reconstructed(self):
        path = Path(self.temp.name) / "no-ingest.db"
        make_fixture(path, ingest=False)
        snap = PanshiMarketAdapter(path).load_snapshot(["TEST1"], "2026-01-02", "2026-01-02", as_of="2026-01-02T08:00:00Z")
        self.assertIsNone(snap["evidence"][0]["retrieved_at"])
        self.assertEqual(snap["evidence"][0]["availability_status"], "unknown")
        self.assertIs(snap["original_availability_complete"], False)
        self.assertTrue(any("not invented" in text for text in snap["warnings"]))

    def test_missing_symbol_has_no_fabricated_bars(self):
        with self.assertRaises(MarketDataError):
            self.load(symbols=["UNKNOWN"])

    def test_bad_price_is_rejected(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE daily_prices SET close=-1 WHERE date='2026-01-02'")
        with self.assertRaises(MarketDataError):
            self.load()

    def test_failed_ingest_is_not_assumed_good(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE ingest_log SET status='error' WHERE date='2026-01-02'")
        with self.assertRaises(MarketDataError):
            self.load()

    def test_company_query_is_parameterized(self):
        self.assertEqual(self.adapter.list_companies(query="TEST")[0]["symbol"], "TEST1")
        self.assertEqual(self.adapter.list_companies(query="' OR 1=1 --"), [])

    def test_timezone_and_duplicate_symbols_are_rejected(self):
        with self.assertRaises(MarketDataError):
            self.load(as_of="2026-01-05T08:00:00")
        with self.assertRaises(MarketDataError):
            self.load(symbols=["TEST1", "TEST1"])


if __name__ == "__main__":
    unittest.main()
