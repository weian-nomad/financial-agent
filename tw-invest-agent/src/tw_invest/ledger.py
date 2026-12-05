"""確定性投資帳本：模擬成交與外部成交手動記錄；不連接券商。

金額以 Decimal 計算、十進位字串儲存。`net_return` 為時間加權報酬
的小數值（0.1 代表 10%），不是年化值。所有市場時間必須包含時區。
價格必須是未還原價格；股息及拆併股另以唯一公司行動入帳。
股息應在除息時列應收款；只有付款日的紀錄會讓報酬完整性標為不足。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator, Mapping


MODES = frozenset({"paper", "manual_record"})
ZERO = Decimal("0")
ONE = Decimal("1")
_CONTEXT = Context(prec=50, rounding=ROUND_HALF_EVEN)


class LedgerError(ValueError):
    """輸入、帳務順序或帳戶狀態不符合要求。"""


class EventConflictError(LedgerError):
    """同一事件／公司行動被送入不同內容，需人工核對。"""


def _decimal(value: Any, label: str, *, minimum: Decimal | None = None,
             positive: bool = False) -> Decimal:
    if isinstance(value, bool):
        raise LedgerError(f"{label} 不接受布林值")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise LedgerError(f"{label} 必須是有效十進位數值") from exc
    if not number.is_finite():
        raise LedgerError(f"{label} 必須是有限數值")
    if positive and number <= ZERO:
        raise LedgerError(f"{label} 必須大於零")
    if minimum is not None and number < minimum:
        raise LedgerError(f"{label} 不得小於 {minimum}")
    # 防止極端指數輸入耗盡資源；保留足夠的小額費用精度。
    if number and (number.adjusted() > 30 or number.adjusted() < -24):
        raise LedgerError(f"{label} 超出支援的數值範圍")
    if len(number.as_tuple().digits) > 48:
        raise LedgerError(f"{label} 精度超出 48 位有效數字")
    return number


def _text(number: Decimal) -> str:
    # 不使用 normalize()，避免呼叫端的 Decimal context 改動事件內容。
    if number == ZERO:
        return "0"
    value = format(number, "f")
    return value.rstrip("0").rstrip(".") if "." in value else value


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise LedgerError(f"{label} 必須是 1 到 256 字元的非空字串")
    if value != value.strip() or any(ord(c) < 32 for c in value):
        raise LedgerError(f"{label} 不得包含頭尾空白或控制字元")
    return value


def _time(value: str | datetime, label: str) -> str:
    try:
        moment = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("missing timezone")
        return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise LedgerError(f"{label} 必須是含時區的 ISO 8601 時間") from exc


def _mode(value: str) -> str:
    if value not in MODES:
        raise LedgerError("mode 只接受 paper 或 manual_record；本模組不執行實際下單")
    return value


def _canonical(payload: Mapping[str, Any]) -> tuple[str, str]:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return encoded, hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class Ledger:
    """SQLite 事件帳本；每個帳戶的事件必須依市場時間先後送入。"""

    def __init__(self, db_path: str | Path):
        target = str(db_path)
        if target != ":memory:":
            Path(target).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(target, isolation_level=None, check_same_thread=False,
                                   timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.execute("PRAGMA busy_timeout = 10000")
        if target != ":memory:":
            self._db.execute("PRAGMA journal_mode = WAL")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS accounts (
                account_id TEXT PRIMARY KEY,
                mode TEXT NOT NULL CHECK(mode IN ('paper', 'manual_record')),
                initial_cash TEXT NOT NULL,
                cash TEXT NOT NULL,
                twr_factor TEXT NOT NULL DEFAULT '1',
                twr_anchor_nav TEXT NOT NULL,
                net_external_flows TEXT NOT NULL DEFAULT '0',
                total_fees TEXT NOT NULL DEFAULT '0',
                total_taxes TEXT NOT NULL DEFAULT '0',
                dividends TEXT NOT NULL DEFAULT '0',
                system_costs TEXT NOT NULL DEFAULT '0',
                realized_pnl TEXT NOT NULL DEFAULT '0',
                created_at TEXT NOT NULL,
                last_event_at TEXT,
                last_valuation_at TEXT
            );
            CREATE TABLE IF NOT EXISTS positions (
                account_id TEXT NOT NULL REFERENCES accounts(account_id),
                symbol TEXT NOT NULL,
                quantity TEXT NOT NULL,
                cost_basis TEXT NOT NULL,
                PRIMARY KEY(account_id, symbol)
            );
            CREATE TABLE IF NOT EXISTS prices (
                account_id TEXT NOT NULL REFERENCES accounts(account_id),
                symbol TEXT NOT NULL,
                price TEXT NOT NULL,
                as_of TEXT NOT NULL,
                source_kind TEXT NOT NULL,
                PRIMARY KEY(account_id, symbol)
            );
            CREATE TABLE IF NOT EXISTS events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL REFERENCES accounts(account_id),
                event_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                cash_delta TEXT NOT NULL,
                action_key TEXT,
                UNIQUE(account_id, event_id),
                UNIQUE(account_id, action_key)
            );
            CREATE TABLE IF NOT EXISTS valuations (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL REFERENCES accounts(account_id),
                event_id TEXT NOT NULL,
                as_of TEXT NOT NULL,
                kind TEXT NOT NULL,
                nav TEXT NOT NULL,
                cash TEXT NOT NULL,
                net_return TEXT NOT NULL,
                external_flow TEXT NOT NULL DEFAULT '0',
                UNIQUE(account_id, event_id)
            );
            CREATE TABLE IF NOT EXISTS dividend_receivables (
                account_id TEXT NOT NULL REFERENCES accounts(account_id),
                symbol TEXT NOT NULL,
                corporate_action_id TEXT NOT NULL,
                amount TEXT NOT NULL,
                withholding TEXT NOT NULL,
                net_amount TEXT NOT NULL,
                ex_date TEXT NOT NULL,
                accrual_event_id TEXT NOT NULL,
                paid_at TEXT,
                payment_event_id TEXT,
                PRIMARY KEY(account_id, symbol, corporate_action_id)
            );
            CREATE INDEX IF NOT EXISTS events_account_time
                ON events(account_id, occurred_at, sequence);
            CREATE INDEX IF NOT EXISTS valuations_account_time
                ON valuations(account_id, as_of, sequence);
        """)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def __enter__(self) -> "Ledger":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    @contextmanager
    def _transaction(self, *, write: bool = True) -> Iterator[None]:
        with self._lock, localcontext(_CONTEXT):
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield
            except BaseException:
                self._db.rollback()
                raise
            else:
                self._db.commit()

    def _account(self, account_id: str) -> sqlite3.Row:
        _identifier(account_id, "account_id")
        row = self._db.execute("SELECT * FROM accounts WHERE account_id = ?",
                               (account_id,)).fetchone()
        if row is None:
            raise LedgerError(f"帳戶不存在：{account_id}")
        return row

    @staticmethod
    def _chronological(account: sqlite3.Row, occurred_at: str) -> None:
        if account["last_event_at"] and occurred_at < account["last_event_at"]:
            raise LedgerError("事件時間早於已記錄事件；請依時間排序，不可回寫歷史")

    def _existing(self, account_id: str, event_id: str, payload: dict[str, Any],
                  action_key: str | None = None) -> sqlite3.Row | None:
        _identifier(event_id, "event_id")
        _, fingerprint = _canonical(payload)
        row = self._db.execute(
            "SELECT * FROM events WHERE account_id = ? AND event_id = ?",
            (account_id, event_id)).fetchone()
        if row is None and action_key is not None:
            row = self._db.execute(
                "SELECT * FROM events WHERE account_id = ? AND action_key = ?",
                (account_id, action_key)).fetchone()
        if row is not None and row["fingerprint"] != fingerprint:
            raise EventConflictError("事件或公司行動已存在，但內容不同；不能覆寫")
        return row

    def _insert_event(self, account_id: str, event_id: str, kind: str, when: str,
                      payload: dict[str, Any], cash_delta: Decimal = ZERO,
                      action_key: str | None = None) -> None:
        encoded, fingerprint = _canonical(payload)
        self._db.execute(
            "INSERT INTO events(account_id,event_id,event_type,occurred_at,payload_json,"
            "fingerprint,cash_delta,action_key) VALUES(?,?,?,?,?,?,?,?)",
            (account_id, event_id, kind, when, encoded, fingerprint,
             _text(cash_delta), action_key))
        self._db.execute("UPDATE accounts SET last_event_at = ? WHERE account_id = ?",
                         (when, account_id))

    def _result(self, account_id: str, event_id: str, *, replayed: bool = False,
                original_event_id: str | None = None) -> dict[str, Any]:
        return {"event_id": event_id, "replayed": replayed,
                "original_event_id": original_event_id or event_id,
                "snapshot": self._snapshot(account_id)}

    @staticmethod
    def _factor(account: sqlite3.Row, nav: Decimal) -> Decimal:
        anchor = Decimal(account["twr_anchor_nav"])
        factor = Decimal(account["twr_factor"])
        if anchor == ZERO:
            if nav != ZERO:
                raise LedgerError("零資金期間無法計算報酬；請先記錄外部入金")
            return factor
        return factor * nav / anchor

    def _positions(self, account_id: str) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT p.symbol,p.quantity,p.cost_basis,q.price,q.as_of AS price_as_of,"
            "q.source_kind FROM positions p LEFT JOIN prices q "
            "ON p.account_id=q.account_id AND p.symbol=q.symbol "
            "WHERE p.account_id=? ORDER BY p.symbol", (account_id,)).fetchall()

    def _nav(self, account_id: str) -> Decimal:
        account = self._account(account_id)
        nav = Decimal(account["cash"])
        for position in self._positions(account_id):
            if position["price"] is None:
                raise LedgerError(f"缺少持倉估值價格：{position['symbol']}")
            nav += Decimal(position["quantity"]) * Decimal(position["price"])
        nav += sum((Decimal(row["net_amount"]) for row in self._receivables(account_id)), ZERO)
        return nav

    def _receivables(self, account_id: str) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT symbol,corporate_action_id,amount,withholding,net_amount,ex_date,"
            "accrual_event_id FROM dividend_receivables WHERE account_id=? AND paid_at IS NULL "
            "ORDER BY ex_date,symbol,corporate_action_id", (account_id,)).fetchall()

    def _return_warnings(self, account_id: str) -> list[str]:
        # 舊帳本只有付款事件時，不能事後假定其除息日或權利價值。
        missing = self._db.execute(
            "SELECT COUNT(*) FROM events e LEFT JOIN dividend_receivables r "
            "ON r.account_id=e.account_id AND r.payment_event_id=e.event_id "
            "WHERE e.account_id=? AND e.event_type='dividend' AND r.payment_event_id IS NULL",
            (account_id,)).fetchone()[0]
        return ([f"{missing} 筆股息只有發放日紀錄，缺少除息日應收款；時間加權報酬不完整。"]
                if missing else [])

    def _snapshot(self, account_id: str) -> dict[str, Any]:
        account = self._account(account_id)
        positions = []
        quotes_current = True
        for row in self._positions(account_id):
            quantity, cost = Decimal(row["quantity"]), Decimal(row["cost_basis"])
            if row["price"] is None:
                raise LedgerError(f"缺少持倉估值價格：{row['symbol']}")
            price = Decimal(row["price"])
            value = quantity * price
            positions.append({"symbol": row["symbol"], "quantity": _text(quantity),
                              "cost_basis": _text(cost), "market_price": _text(price),
                              "market_value": _text(value),
                              "unrealized_pnl": _text(value - cost),
                              "price_as_of": row["price_as_of"],
                              "price_source_kind": row["source_kind"]})
            quotes_current &= (row["price_as_of"] == account["last_event_at"]
                               and row["source_kind"] != "split_adjusted_mark")
        nav = self._nav(account_id)
        factor = self._factor(account, nav)
        receivables = [dict(row) for row in self._receivables(account_id)]
        warnings = self._return_warnings(account_id)
        result = {key: account[key] for key in (
            "account_id", "mode", "initial_cash", "cash", "net_external_flows",
            "total_fees", "total_taxes", "dividends", "system_costs", "realized_pnl",
            "created_at", "last_event_at")}
        result.update({"positions": positions, "nav": _text(nav),
                       "dividend_receivables": receivables,
                       "dividend_receivable": _text(sum((Decimal(row["net_amount"])
                                                         for row in receivables), ZERO)),
                       "return_complete": not warnings, "return_warnings": warnings,
                       "net_return": None if warnings else _text(factor - ONE),
                       "net_return_pct": None if warnings else _text((factor - ONE) * Decimal("100")),
                       "incomplete_net_return": _text(factor - ONE) if warnings else None,
                       "net_pnl": _text(nav - Decimal(account["initial_cash"])
                                        - Decimal(account["net_external_flows"])),
                       "total_costs": _text(Decimal(account["total_fees"])
                                           + Decimal(account["total_taxes"])
                                           + Decimal(account["system_costs"])),
                       "valuation_as_of": account["last_valuation_at"],
                       "valuation_is_current": bool(quotes_current),
                       "valuation_basis": "last_available_unadjusted_prices",
                       "execution_performed_by_ledger": False})
        return result

    def create_account(self, account_id: str, initial_cash: Any, *,
                       created_at: str | datetime | None = None,
                       mode: str = "paper") -> dict[str, Any]:
        account_id, mode = _identifier(account_id, "account_id"), _mode(mode)
        cash = _decimal(initial_cash, "initial_cash", positive=True)
        timestamp = _time(created_at or datetime.now(timezone.utc), "created_at")
        with self._transaction():
            existing = self._db.execute("SELECT * FROM accounts WHERE account_id = ?",
                                        (account_id,)).fetchone()
            if existing is not None:
                if Decimal(existing["initial_cash"]) != cash or existing["mode"] != mode:
                    raise EventConflictError("既有帳戶的初始金額或模式不同")
                return self._snapshot(account_id)
            self._db.execute(
                "INSERT INTO accounts(account_id,mode,initial_cash,cash,twr_anchor_nav,"
                "created_at,last_event_at) VALUES(?,?,?,?,?,?,?)",
                (account_id, mode, _text(cash), _text(cash), _text(cash), timestamp,
                 timestamp if created_at is not None else None))
            return self._snapshot(account_id)

    def record_fill(self, account_id: str, event_id: str, symbol: str, side: str,
                    quantity: Any, price: Any, fee: Any, tax: Any,
                    executed_at: str | datetime,
                    decision_at: str | datetime | None,
                    mode: str = "paper", *,
                    price_at: str | datetime | None = None) -> dict[str, Any]:
        mode, symbol = _mode(mode), _identifier(symbol, "symbol")
        side = side.upper() if isinstance(side, str) else side
        if side not in {"BUY", "SELL"}:
            raise LedgerError("side 只接受 BUY 或 SELL")
        qty, unit_price = _decimal(quantity, "quantity", positive=True), _decimal(price, "price", positive=True)
        fee_value, tax_value = _decimal(fee, "fee", minimum=ZERO), _decimal(tax, "tax", minimum=ZERO)
        when = _time(executed_at, "executed_at")
        decision = _time(decision_at, "decision_at") if decision_at is not None else None
        quote_time = _time(price_at or executed_at, "price_at")
        if quote_time > when:
            raise LedgerError("成交不可使用成交之後的價格")
        if mode == "paper":
            if decision is None or when <= decision or quote_time <= decision:
                raise LedgerError("模擬成交與價格時間必須晚於決策時間")
        elif decision is not None and (when < decision or quote_time < decision):
            raise LedgerError("外部成交或價格不可早於所提供的決策時間")
        payload = {"kind": "fill", "mode": mode, "symbol": symbol, "side": side,
                   "quantity": _text(qty), "price": _text(unit_price),
                   "fee": _text(fee_value), "tax": _text(tax_value),
                   "executed_at": when, "decision_at": decision, "price_at": quote_time}
        with self._transaction():
            account = self._account(account_id)
            if account["mode"] != mode:
                raise LedgerError("成交模式與帳戶模式不同，不能混記模擬與手動外部成交")
            prior = self._existing(account_id, event_id, payload)
            if prior is not None:
                return self._result(account_id, event_id, replayed=True)
            self._chronological(account, when)
            row = self._db.execute("SELECT * FROM positions WHERE account_id=? AND symbol=?",
                                   (account_id, symbol)).fetchone()
            old_qty = Decimal(row["quantity"]) if row else ZERO
            old_cost = Decimal(row["cost_basis"]) if row else ZERO
            gross, costs = qty * unit_price, fee_value + tax_value
            realized = Decimal(account["realized_pnl"])
            if side == "BUY":
                delta, new_qty, new_cost = -(gross + costs), old_qty + qty, old_cost + gross + costs
            else:
                if qty > old_qty:
                    raise LedgerError("賣出數量超過持倉；不允許負持倉或放空")
                removed_cost = old_cost * qty / old_qty
                delta, new_qty, new_cost = gross - costs, old_qty - qty, old_cost - removed_cost
                realized += delta - removed_cost
            new_cash = Decimal(account["cash"]) + delta
            if new_cash < ZERO:
                raise LedgerError("現金不足，含費用後不可超額成交")
            if new_qty:
                self._db.execute(
                    "INSERT INTO positions VALUES(?,?,?,?) ON CONFLICT(account_id,symbol) "
                    "DO UPDATE SET quantity=excluded.quantity,cost_basis=excluded.cost_basis",
                    (account_id, symbol, _text(new_qty), _text(new_cost)))
            else:
                self._db.execute("DELETE FROM positions WHERE account_id=? AND symbol=?", (account_id, symbol))
            self._db.execute(
                "INSERT INTO prices VALUES(?,?,?,?,?) ON CONFLICT(account_id,symbol) "
                "DO UPDATE SET price=excluded.price,as_of=excluded.as_of,source_kind=excluded.source_kind",
                (account_id, symbol, _text(unit_price), quote_time, "recorded_fill"))
            self._db.execute(
                "UPDATE accounts SET cash=?,total_fees=?,total_taxes=?,realized_pnl=? WHERE account_id=?",
                (_text(new_cash), _text(Decimal(account["total_fees"]) + fee_value),
                 _text(Decimal(account["total_taxes"]) + tax_value), _text(realized), account_id))
            self._insert_event(account_id, event_id, "fill", when, payload, delta)
            return self._result(account_id, event_id)

    def record_dividend_receivable(self, account_id: str, event_id: str, symbol: str,
                                   amount: Any, ex_date: str | datetime, *,
                                   corporate_action_id: str, withholding: Any = 0,
                                   prices: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """於除息時認列應收淨額；需同時點完整未還原價格，再記外部入出金。"""
        symbol = _identifier(symbol, "symbol")
        action = _identifier(corporate_action_id, "corporate_action_id")
        gross = _decimal(amount, "amount", positive=True)
        withheld = _decimal(withholding, "withholding", minimum=ZERO)
        if withheld > gross:
            raise LedgerError("股息扣繳不得超過股息金額")
        when = _time(ex_date, "ex_date")
        if prices is not None and not isinstance(prices, Mapping):
            raise LedgerError("prices 必須是對照表")
        normalized = None if prices is None else {
            _identifier(k, "symbol"): _text(_decimal(v, "price", positive=True)) for k, v in prices.items()}
        payload = {"kind": "dividend_receivable", "symbol": symbol, "amount": _text(gross),
                   "withholding": _text(withheld), "ex_date": when,
                   "corporate_action_id": action, "prices": normalized}
        action_key = f"dividend_receivable:{symbol}:{action}"
        with self._transaction():
            account = self._account(account_id)
            prior = self._existing(account_id, event_id, payload, action_key)
            if prior is not None:
                return self._result(account_id, event_id, replayed=True, original_event_id=prior["event_id"])
            self._chronological(account, when)
            paid = self._db.execute(
                "SELECT 1 FROM events WHERE account_id=? AND action_key=?",
                (account_id, f"dividend:{symbol}:{action}")).fetchone()
            if paid is not None:
                raise LedgerError("股息已記付款；不可事後新增應收款，請重建依時序完整的帳本")
            flowed = self._db.execute(
                "SELECT 1 FROM events WHERE account_id=? AND event_type='external_flow' AND occurred_at=?",
                (account_id, when)).fetchone()
            if flowed is not None:
                raise LedgerError("同時點應先記除息應收款，再記外部入出金，避免錯誤報酬切段")
            if normalized is not None:
                self._apply_prices(account_id, normalized, when)
            elif any(row["price_as_of"] != when or row["source_kind"] == "split_adjusted_mark"
                     for row in self._positions(account_id)):
                raise LedgerError("股息應收需要除息同時點的完整未還原價格")
            net = gross - withheld
            self._db.execute(
                "INSERT INTO dividend_receivables(account_id,symbol,corporate_action_id,"
                "amount,withholding,net_amount,ex_date,accrual_event_id) VALUES(?,?,?,?,?,?,?,?)",
                (account_id, symbol, action, _text(gross), _text(withheld), _text(net), when, event_id))
            self._db.execute("UPDATE accounts SET dividends=?,total_taxes=? WHERE account_id=?",
                             (_text(Decimal(account["dividends"]) + gross),
                              _text(Decimal(account["total_taxes"]) + withheld), account_id))
            nav = self._nav(account_id)
            factor = self._factor(account, nav)
            self._db.execute(
                "UPDATE accounts SET twr_factor=?,twr_anchor_nav=?,last_valuation_at=? WHERE account_id=?",
                (_text(factor), _text(nav), when, account_id))
            self._insert_event(account_id, event_id, "dividend_receivable", when, payload, action_key=action_key)
            self._valuation(account_id, event_id, when, "dividend_receivable", nav,
                            Decimal(account["cash"]), factor)
            return self._result(account_id, event_id)

    def record_dividend(self, account_id: str, event_id: str, symbol: str,
                        amount: Any, paid_at: str | datetime, *,
                        corporate_action_id: str, withholding: Any = 0) -> dict[str, Any]:
        """付款結清同一公司行動應收；無應收歷史時保留現金帳並停用完整報酬。"""
        symbol = _identifier(symbol, "symbol")
        action = _identifier(corporate_action_id, "corporate_action_id")
        gross = _decimal(amount, "amount", positive=True)
        withheld = _decimal(withholding, "withholding", minimum=ZERO)
        if withheld > gross:
            raise LedgerError("股息扣繳不得超過股息金額")
        when = _time(paid_at, "paid_at")
        payload = {"kind": "dividend", "symbol": symbol, "amount": _text(gross),
                   "withholding": _text(withheld), "paid_at": when, "corporate_action_id": action}
        action_key = f"dividend:{symbol}:{action}"
        with self._transaction():
            account = self._account(account_id)
            prior = self._existing(account_id, event_id, payload, action_key)
            if prior is not None:
                return self._result(account_id, event_id, replayed=True, original_event_id=prior["event_id"])
            self._chronological(account, when)
            net = gross - withheld
            receivable = self._db.execute(
                "SELECT * FROM dividend_receivables WHERE account_id=? AND symbol=? AND corporate_action_id=?",
                (account_id, symbol, action)).fetchone()
            if receivable is not None:
                if Decimal(receivable["amount"]) != gross or Decimal(receivable["withholding"]) != withheld:
                    raise EventConflictError("股息付款金額或扣繳與既有應收款不符")
                if receivable["paid_at"] is not None:
                    raise EventConflictError("股息應收款已結清")
                self._db.execute(
                    "UPDATE dividend_receivables SET paid_at=?,payment_event_id=? "
                    "WHERE account_id=? AND symbol=? AND corporate_action_id=?",
                    (when, event_id, account_id, symbol, action))
                self._db.execute("UPDATE accounts SET cash=? WHERE account_id=?",
                                 (_text(Decimal(account["cash"]) + net), account_id))
            else:
                self._db.execute("UPDATE accounts SET cash=?,dividends=?,total_taxes=? WHERE account_id=?",
                                 (_text(Decimal(account["cash"]) + net),
                                  _text(Decimal(account["dividends"]) + gross),
                                  _text(Decimal(account["total_taxes"]) + withheld), account_id))
            self._insert_event(account_id, event_id, "dividend", when, payload, net, action_key)
            return self._result(account_id, event_id)

    def _apply_prices(self, account_id: str, prices: Mapping[str, Any], as_of: str) -> dict[str, str]:
        if not isinstance(prices, Mapping):
            raise LedgerError("prices 必須是 symbol 到未還原價格的對照表")
        normalized = {_identifier(symbol, "symbol"): _text(_decimal(value, "price", positive=True))
                      for symbol, value in prices.items()}
        held = {row["symbol"] for row in self._positions(account_id)}
        missing = held - normalized.keys()
        if missing:
            raise LedgerError("估值缺少持倉價格：" + ", ".join(sorted(missing)))
        for symbol, value in normalized.items():
            self._db.execute(
                "INSERT INTO prices VALUES(?,?,?,?,?) ON CONFLICT(account_id,symbol) "
                "DO UPDATE SET price=excluded.price,as_of=excluded.as_of,source_kind=excluded.source_kind",
                (account_id, symbol, value, as_of, "raw_mark"))
        return normalized

    def _valuation(self, account_id: str, event_id: str, when: str, kind: str,
                   nav: Decimal, cash: Decimal, factor: Decimal,
                   flow: Decimal = ZERO) -> None:
        self._db.execute(
            "INSERT INTO valuations(account_id,event_id,as_of,kind,nav,cash,net_return,external_flow) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (account_id, event_id, when, kind, _text(nav), _text(cash), _text(factor - ONE), _text(flow)))

    def mark_to_market(self, account_id: str, prices: Mapping[str, Any],
                       as_of: str | datetime, *, event_id: str | None = None,
                       price_basis: str = "raw") -> dict[str, Any]:
        if price_basis != "raw":
            raise LedgerError("帳本只接受 raw 未還原價格；股息與拆併股必須另行記錄")
        when = _time(as_of, "as_of")
        identifier = event_id or f"mark:{when}"
        if not isinstance(prices, Mapping):
            raise LedgerError("prices 必須是對照表")
        normalized = {_identifier(k, "symbol"): _text(_decimal(v, "price", positive=True))
                      for k, v in prices.items()}
        payload = {"kind": "mark", "prices": normalized, "as_of": when, "price_basis": "raw"}
        with self._transaction():
            account = self._account(account_id)
            prior = self._existing(account_id, identifier, payload)
            if prior is not None:
                result = self._snapshot(account_id)
                result.update({"replayed": True, "event_id": identifier})
                return result
            self._chronological(account, when)
            self._apply_prices(account_id, normalized, when)
            nav = self._nav(account_id)
            factor = self._factor(account, nav)
            self._db.execute(
                "UPDATE accounts SET twr_factor=?,twr_anchor_nav=?,last_valuation_at=? WHERE account_id=?",
                (_text(factor), _text(nav), when, account_id))
            self._insert_event(account_id, identifier, "mark", when, payload)
            self._valuation(account_id, identifier, when, "mark", nav, Decimal(account["cash"]), factor)
            result = self._snapshot(account_id)
            result.update({"replayed": False, "event_id": identifier})
            return result

    def record_external_flow(self, account_id: str, event_id: str, amount: Any,
                             occurred_at: str | datetime, *,
                             prices: Mapping[str, Any] | None = None) -> dict[str, Any]:
        flow = _decimal(amount, "amount")
        if flow == ZERO:
            raise LedgerError("外部入出金不得為零")
        when = _time(occurred_at, "occurred_at")
        if prices is not None and not isinstance(prices, Mapping):
            raise LedgerError("prices 必須是對照表")
        normalized = None if prices is None else {
            _identifier(k, "symbol"): _text(_decimal(v, "price", positive=True)) for k, v in prices.items()}
        payload = {"kind": "external_flow", "amount": _text(flow),
                   "occurred_at": when, "prices": normalized}
        with self._transaction():
            account = self._account(account_id)
            prior = self._existing(account_id, event_id, payload)
            if prior is not None:
                return self._result(account_id, event_id, replayed=True)
            self._chronological(account, when)
            cash = Decimal(account["cash"]) + flow
            if cash < ZERO:
                raise LedgerError("出金超過可用現金")
            if normalized is not None:
                self._apply_prices(account_id, normalized, when)
            elif any(row["price_as_of"] != when or row["source_kind"] == "split_adjusted_mark"
                     for row in self._positions(account_id)):
                raise LedgerError("有持倉的入出金需要同時點完整價格或先完成同時點估值")
            before = self._nav(account_id)
            factor = self._factor(account, before)
            after = before + flow
            self._db.execute(
                "UPDATE accounts SET cash=?,net_external_flows=?,twr_factor=?,twr_anchor_nav=?,"
                "last_valuation_at=? WHERE account_id=?",
                (_text(cash), _text(Decimal(account["net_external_flows"]) + flow),
                 _text(factor), _text(after), when, account_id))
            self._insert_event(account_id, event_id, "external_flow", when, payload, flow)
            self._valuation(account_id, event_id, when, "external_flow", after, cash, factor, flow)
            return self._result(account_id, event_id)

    def record_cost(self, account_id: str, event_id: str, amount: Any,
                    occurred_at: str | datetime, category: str = "system") -> dict[str, Any]:
        cost = _decimal(amount, "amount", positive=True)
        when, category = _time(occurred_at, "occurred_at"), _identifier(category, "category")
        payload = {"kind": "cost", "amount": _text(cost), "occurred_at": when, "category": category}
        with self._transaction():
            account = self._account(account_id)
            prior = self._existing(account_id, event_id, payload)
            if prior is not None:
                return self._result(account_id, event_id, replayed=True)
            self._chronological(account, when)
            cash = Decimal(account["cash"]) - cost
            if cash < ZERO:
                raise LedgerError("現金不足以支付系統成本")
            self._db.execute("UPDATE accounts SET cash=?,system_costs=? WHERE account_id=?",
                             (_text(cash), _text(Decimal(account["system_costs"]) + cost), account_id))
            self._insert_event(account_id, event_id, "cost", when, payload, -cost)
            return self._result(account_id, event_id)

    def record_split(self, account_id: str, event_id: str, symbol: str, ratio: Any,
                     effective_at: str | datetime, *, corporate_action_id: str) -> dict[str, Any]:
        symbol, action = _identifier(symbol, "symbol"), _identifier(corporate_action_id, "corporate_action_id")
        multiplier, when = _decimal(ratio, "ratio", positive=True), _time(effective_at, "effective_at")
        if multiplier == ONE:
            raise LedgerError("拆併股比例不得為 1")
        payload = {"kind": "split", "symbol": symbol, "ratio": _text(multiplier),
                   "effective_at": when, "corporate_action_id": action}
        action_key = f"split:{symbol}:{action}"
        with self._transaction():
            account = self._account(account_id)
            prior = self._existing(account_id, event_id, payload, action_key)
            if prior is not None:
                return self._result(account_id, event_id, replayed=True, original_event_id=prior["event_id"])
            self._chronological(account, when)
            position = next((p for p in self._positions(account_id) if p["symbol"] == symbol), None)
            if position is None:
                raise LedgerError("拆併股標的沒有持倉")
            self._db.execute("UPDATE positions SET quantity=? WHERE account_id=? AND symbol=?",
                             (_text(Decimal(position["quantity"]) * multiplier), account_id, symbol))
            # 拆併股只能換算既有價格，不能把舊觀測提升成當日行情。
            self._db.execute("UPDATE prices SET price=?,source_kind='split_adjusted_mark' "
                             "WHERE account_id=? AND symbol=?",
                             (_text(Decimal(position["price"]) / multiplier), account_id, symbol))
            self._insert_event(account_id, event_id, "split", when, payload, action_key=action_key)
            return self._result(account_id, event_id)

    def snapshot(self, account_id: str) -> dict[str, Any]:
        with self._transaction(write=False):
            return self._snapshot(account_id)

    def list_accounts(self) -> list[dict[str, Any]]:
        with self._transaction(write=False):
            ids = self._db.execute("SELECT account_id FROM accounts ORDER BY account_id").fetchall()
            return [self._snapshot(row["account_id"]) for row in ids]

    @staticmethod
    def _limit(limit: int) -> int:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5000:
            raise LedgerError("limit 必須是 1 到 5000 的整數")
        return limit

    def valuation_history(self, account_id: str, limit: int = 100) -> list[dict[str, Any]]:
        limit = self._limit(limit)
        with self._transaction(write=False):
            self._account(account_id)
            rows = self._db.execute(
                "SELECT * FROM (SELECT as_of,kind,nav,cash,net_return,external_flow,"
                "event_id,sequence FROM valuations WHERE account_id=? ORDER BY sequence DESC LIMIT ?) "
                "ORDER BY sequence", (account_id, limit)).fetchall()
            warnings = self._return_warnings(account_id)
            history = []
            for row in rows:
                item = dict(row)
                item["return_complete"] = not warnings
                item["return_warnings"] = list(warnings)
                item["incomplete_net_return"] = item["net_return"] if warnings else None
                if warnings:
                    item["net_return"] = None
                history.append(item)
            return history

    def events(self, account_id: str, limit: int = 100) -> list[dict[str, Any]]:
        limit = self._limit(limit)
        with self._transaction(write=False):
            self._account(account_id)
            rows = self._db.execute(
                "SELECT * FROM (SELECT sequence,event_id,event_type,occurred_at,payload_json,"
                "cash_delta FROM events WHERE account_id=? ORDER BY sequence DESC LIMIT ?) "
                "ORDER BY sequence", (account_id, limit)).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["payload"] = json.loads(item.pop("payload_json"))
                result.append(item)
            return result
