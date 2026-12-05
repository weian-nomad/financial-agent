"""Panshi 行情快取的唯讀介面；不下載資料、不修改來源資料庫。

既有 schema 參考 Panshi 的 lib/market-db.ts。原始 OHLCV 未還原除權息，
而每日 ingest_log 並不是不可變的逐筆版本紀錄，兩者都會在快照中明示。
"""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Sequence
from zoneinfo import ZoneInfo


class MarketDataError(ValueError):
    """來源、格式或時間範圍不足以產生合格行情快照。"""


def _timestamp(value: str, field: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError, AttributeError) as exc:
        raise MarketDataError(f"{field} must be an ISO timestamp with timezone") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise MarketDataError(f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _date(value: str, field: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise MarketDataError(f"{field} must be YYYY-MM-DD") from exc
    if parsed.isoformat() != value:
        raise MarketDataError(f"{field} must be YYYY-MM-DD")
    return parsed


def _price(value: object, field: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (ValueError, InvalidOperation) as exc:
        raise MarketDataError(f"Invalid {field}") from exc
    if not result.is_finite() or result <= 0:
        raise MarketDataError(f"{field} must be positive and finite")
    return result


class PanshiMarketAdapter:
    """每次讀取使用 mode=ro 與 query_only；建議供應已封存的 SQLite 快照。"""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path).expanduser().resolve()
        if not self.db_path.is_file():
            raise MarketDataError("Panshi database does not exist; no file was created")

    def _connect(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True)
            conn.execute("PRAGMA query_only = ON")
            conn.row_factory = sqlite3.Row
            return conn
        except sqlite3.Error as exc:
            raise MarketDataError("Cannot open Panshi database read-only") from exc

    @staticmethod
    def _check_schema(conn: sqlite3.Connection) -> bool:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "daily_prices" not in tables or "companies" not in tables:
            raise MarketDataError("Expected Panshi companies and daily_prices tables")
        required = {
            "daily_prices": {"symbol", "date", "open", "high", "low", "close", "volume"},
            "companies": {"symbol", "market", "short_name", "full_name"},
        }
        if "ingest_log" in tables:
            required["ingest_log"] = {"market", "date", "status", "ingested_at"}
        for table, fields in required.items():
            columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if not fields.issubset(columns):
                raise MarketDataError(f"Unsupported {table} schema")
        return "ingest_log" in tables

    def list_companies(self, *, query: str = "", limit: int = 100) -> list[dict]:
        """給介面查詢代碼使用；不含任何模型產生的公司資料。"""
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise MarketDataError("limit must be between 1 and 1000")
        if not isinstance(query, str):
            raise MarketDataError("query must be a string")
        try:
            with closing(self._connect()) as conn:
                self._check_schema(conn)
                rows = conn.execute(
                    "SELECT symbol, market, short_name, full_name FROM companies "
                    "WHERE symbol LIKE ? OR short_name LIKE ? ORDER BY symbol LIMIT ?",
                    (f"%{query}%", f"%{query}%", limit),
                )
                return [dict(row) for row in rows]
        except sqlite3.Error as exc:
            raise MarketDataError("Cannot read companies from source database") from exc

    def load_snapshot(
        self, symbols: Sequence[str], from_date: str, to_date: str, *, as_of: str
    ) -> dict:
        if isinstance(symbols, (str, bytes)) or not symbols or len(symbols) > 100:
            raise MarketDataError("symbols must be a list of 1 to 100 symbols")
        if any(not isinstance(s, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,19}", s) for s in symbols):
            raise MarketDataError("Invalid symbol")
        if len(set(symbols)) != len(symbols):
            raise MarketDataError("Duplicate requested symbols")
        start, end = _date(from_date, "from_date"), _date(to_date, "to_date")
        cutoff = _timestamp(as_of, "as_of")
        if start > end:
            raise MarketDataError("from_date must not exceed to_date")
        if end > cutoff.astimezone(ZoneInfo("Asia/Taipei")).date():
            raise MarketDataError("Requested trading dates exceed as_of")

        companies: list[dict] = []
        bars: list[dict] = []
        evidence: list[dict] = []
        unknown_availability = 0
        missing_ingest = False
        try:
            with closing(self._connect()) as conn:
                # 同一個讀取交易看到同一個 SQLite 視圖。
                conn.execute("BEGIN")
                has_ingest = self._check_schema(conn)
                missing_ingest = not has_ingest
                for symbol in symbols:
                    company = conn.execute(
                        "SELECT symbol, market, short_name, full_name FROM companies WHERE symbol = ?",
                        (symbol,),
                    ).fetchone()
                    if company is None:
                        raise MarketDataError(f"Company metadata missing: {symbol}")
                    company_dict = dict(company)
                    if company_dict["market"] not in ("TWSE", "TPEx"):
                        raise MarketDataError(f"Unsupported market: {symbol}")
                    companies.append(company_dict)
                    rows = conn.execute(
                        'SELECT symbol, date, open, high, low, close, volume FROM daily_prices '
                        'WHERE symbol = ? AND date >= ? AND date <= ? ORDER BY date',
                        (symbol, from_date, to_date),
                    ).fetchall()
                    if not rows:
                        raise MarketDataError(f"No price bars available: {symbol}")
                    for row in rows:
                        trading_date = _date(row["date"], "bar.date")
                        if not start <= trading_date <= end:
                            raise MarketDataError("Price bar outside requested interval")
                        values = {k: _price(row[k], k) for k in ("open", "high", "low", "close")}
                        if values["low"] > min(values["open"], values["close"]) or values["high"] < max(values["open"], values["close"]) or values["low"] > values["high"]:
                            raise MarketDataError(f"Invalid OHLC ordering: {symbol} {row['date']}")
                        volume = row["volume"]
                        if not isinstance(volume, int) or volume < 0:
                            raise MarketDataError("volume must be a nonnegative integer")
                        log = None
                        if has_ingest:
                            log = conn.execute(
                                "SELECT status, ingested_at FROM ingest_log WHERE market = ? AND date = ?",
                                (company_dict["market"], row["date"]),
                            ).fetchone()
                        retrieved_at = None
                        if log is not None:
                            if log["status"] != "ok":
                                raise MarketDataError(f"Ingest status not ok: {symbol} {row['date']}")
                            ingested = _timestamp(log["ingested_at"], "ingest_log.ingested_at")
                            if ingested > cutoff:
                                raise MarketDataError(f"Known retrieval time exceeds as_of: {symbol} {row['date']}")
                            retrieved_at = _iso(ingested)
                        else:
                            unknown_availability += 1
                        evidence_id = f"price:{company_dict['market']}:{symbol}:{row['date']}"
                        bar = {
                            "symbol": symbol, "market": company_dict["market"], "date": row["date"],
                            **{k: str(v) for k, v in values.items()}, "volume": volume,
                            "evidence_id": evidence_id, "price_adjustment": "raw",
                        }
                        bars.append(bar)
                        evidence.append({
                            "evidence_id": evidence_id,
                            "source": f"panshi:daily_prices/{company_dict['market']}/{symbol}/{row['date']}",
                            "source_type": "local_market_cache",
                            "effective_date": row["date"],
                            "published_at": None,
                            "retrieved_at": retrieved_at,
                            "availability_status": "market_day_ingest_log_only" if retrieved_at else "unknown",
                            "price_adjustment": "raw",
                        })
        except sqlite3.Error as exc:
            raise MarketDataError("Cannot read a consistent Panshi snapshot") from exc

        observed_at = _iso(datetime.now(timezone.utc))
        for item in evidence:
            item["observed_at"] = observed_at
        warnings = [
            "OHLCV prices are raw; dividends and splits must be handled before performance claims.",
            "Current cache and per-market ingest log are not immutable row versions; historical point-in-time validity is unverified.",
            "Calendar coverage, delisted constituents, and corporate-action completeness have not been validated.",
        ]
        if unknown_availability:
            warnings.append(f"Original retrieval time is unknown for {unknown_availability} price bars; it was not invented.")
        if missing_ingest:
            warnings.append("ingest_log is absent in this source database.")
        snapshot = {
            "schema_version": "1", "source_kind": "panshi_read_only_snapshot",
            "as_of": _iso(cutoff), "observed_at": observed_at,
            "from_date": from_date, "to_date": to_date, "symbols": list(symbols),
            "companies": companies, "bars": bars, "evidence": evidence,
            "price_adjustment": "raw", "point_in_time_verified": False,
            "original_availability_complete": unknown_availability == 0,
            "warnings": warnings,
        }
        digest = hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        snapshot["snapshot_id"] = "panshi-" + digest
        return snapshot
