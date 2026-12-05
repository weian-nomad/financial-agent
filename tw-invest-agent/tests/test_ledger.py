"""合成帳務 fixtures；不代表任何真實市場資料或投資績效。"""

from decimal import Decimal, localcontext
import json
from pathlib import Path
import tempfile
import unittest

from tw_invest.ledger import EventConflictError, Ledger, LedgerError


T0 = "2025-01-01T00:00:00+00:00"
T1 = "2025-01-02T00:00:00+00:00"
T2 = "2025-01-03T00:00:00+00:00"
T3 = "2025-01-04T00:00:00+00:00"
T4 = "2025-01-05T00:00:00+00:00"


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger(":memory:")
        self.ledger.create_account("fixture", "1000", created_at=T0)

    def tearDown(self):
        self.ledger.close()

    def buy(self, *, event_id="buy-1", quantity="10", price="10", fee="1", tax="0",
            executed_at=T1, decision_at=T0, **kwargs):
        return self.ledger.record_fill("fixture", event_id, "TEST", "BUY", quantity,
                                       price, fee, tax, executed_at, decision_at, **kwargs)

    def test_fill_and_sell_include_costs_and_cost_basis(self):
        self.buy()
        first = self.ledger.snapshot("fixture")
        self.assertEqual(first["cash"], "899")
        self.assertEqual(first["nav"], "999")
        self.assertEqual(first["net_return"], "-0.001")
        self.assertEqual(first["positions"][0]["cost_basis"], "101")
        self.ledger.record_fill("fixture", "sell-1", "TEST", "SELL", "5", "12",
                                "1", "0.5", T2, T1)
        result = self.ledger.snapshot("fixture")
        self.assertEqual(result["cash"], "957.5")
        self.assertEqual(result["positions"][0]["quantity"], "5")
        self.assertEqual(result["positions"][0]["cost_basis"], "50.5")
        self.assertEqual(result["realized_pnl"], "8")
        self.assertEqual(result["total_costs"], "2.5")
        self.assertEqual(result["nav"], "1017.5")

    def test_event_retry_is_idempotent_and_conflict_rejected(self):
        self.buy()
        self.ledger.mark_to_market("fixture", {"TEST": "12"}, T2)
        before = self.ledger.snapshot("fixture")
        result = self.buy()
        self.assertTrue(result["replayed"])
        self.assertEqual(result["snapshot"], before)
        self.assertEqual(len(self.ledger.events("fixture")), 2)
        with self.assertRaises(EventConflictError):
            self.buy(quantity="11")
        self.assertEqual(self.ledger.snapshot("fixture"), before)

    def test_deposit_and_withdrawal_do_not_create_return(self):
        self.ledger.record_external_flow("fixture", "deposit", "500", T1)
        result = self.ledger.mark_to_market("fixture", {}, T2)
        self.assertEqual(result["nav"], "1500")
        self.assertEqual(result["net_return"], "0")
        self.ledger.record_external_flow("fixture", "withdrawal", "-200", T3)
        result = self.ledger.mark_to_market("fixture", {}, T4)
        self.assertEqual(result["nav"], "1300")
        self.assertEqual(result["net_external_flows"], "300")
        self.assertEqual(result["net_return"], "0")
        self.assertEqual(result["net_pnl"], "0")

    def test_twr_links_return_segments_around_flow(self):
        self.buy(quantity="100", fee="0")
        self.ledger.mark_to_market("fixture", {"TEST": "11"}, T2)
        self.ledger.record_external_flow("fixture", "deposit", "1100", T3,
                                         prices={"TEST": "11"})
        result = self.ledger.mark_to_market("fixture", {"TEST": "12.1"}, T4)
        # 入金前 10%，入金後現金占一半、股票上漲 10%，該段為 5%。
        self.assertEqual(Decimal(result["net_return"]), Decimal("1.1") * Decimal("1.05") - 1)
        self.assertEqual(result["nav"], "2310")
        self.assertEqual(result["net_pnl"], "210")

    def test_external_flow_requires_current_complete_marks(self):
        self.buy()
        before = self.ledger.snapshot("fixture")
        with self.assertRaises(LedgerError):
            self.ledger.record_external_flow("fixture", "deposit", "100", T2)
        with self.assertRaises(LedgerError):
            self.ledger.record_external_flow("fixture", "deposit", "100", T2, prices={})
        self.assertEqual(self.ledger.snapshot("fixture"), before)
        self.ledger.mark_to_market("fixture", {"TEST": "10"}, T2)
        self.ledger.record_external_flow("fixture", "deposit", "100", T2)
        self.assertEqual(self.ledger.snapshot("fixture")["net_return"], "-0.001")

    def test_dividend_unique_corporate_action_and_withholding(self):
        self.buy(fee="0")
        self.ledger.record_dividend_receivable(
            "fixture", "receivable-1", "TEST", "10", T2,
            corporate_action_id="TEST-cash-Q1", withholding="2", prices={"TEST": "9"})
        first = self.ledger.record_dividend("fixture", "dividend-1", "TEST", "10", T3,
                                            corporate_action_id="TEST-cash-Q1", withholding="2")
        self.assertEqual(first["snapshot"]["cash"], "908")
        self.assertEqual(first["snapshot"]["dividend_receivable"], "0")
        self.assertEqual(first["snapshot"]["dividends"], "10")
        self.assertEqual(first["snapshot"]["total_taxes"], "2")
        again = self.ledger.record_dividend("fixture", "duplicate-import", "TEST", "10", T3,
                                            corporate_action_id="TEST-cash-Q1", withholding="2")
        self.assertTrue(again["replayed"])
        self.assertEqual(again["original_event_id"], "dividend-1")
        self.assertEqual(len(self.ledger.events("fixture")), 3)
        with self.assertRaises(EventConflictError):
            self.ledger.record_dividend("fixture", "bad-revision", "TEST", "20", T3,
                                        corporate_action_id="TEST-cash-Q1", withholding="2")
        # 原始價除息後下跌 1，收到股息 10、扣繳 2，總損益只剩扣繳費用。
        marked = self.ledger.mark_to_market("fixture", {"TEST": "9"}, T4)
        self.assertEqual(marked["nav"], "998")
        self.assertEqual(marked["net_return"], "-0.002")
        self.assertTrue(marked["return_complete"])

    def test_dividend_receivable_preserves_twr_across_ex_date_deposit(self):
        self.buy(quantity="10", price="100", fee="0")
        accrued = self.ledger.record_dividend_receivable(
            "fixture", "ex-dividend", "TEST", "100", T2,
            corporate_action_id="TEST-synthetic-dividend", prices={"TEST": "90"})
        self.assertEqual(accrued["snapshot"]["nav"], "1000")
        self.assertEqual(accrued["snapshot"]["cash"], "0")
        self.assertEqual(accrued["snapshot"]["dividend_receivable"], "100")
        self.assertEqual(accrued["snapshot"]["net_return"], "0")
        self.ledger.record_external_flow("fixture", "ex-date-deposit", "900", T2)
        paid = self.ledger.record_dividend(
            "fixture", "paid-dividend", "TEST", "100", T3,
            corporate_action_id="TEST-synthetic-dividend")
        self.assertEqual(paid["snapshot"]["nav"], "1900")
        self.assertEqual(paid["snapshot"]["cash"], "1000")
        self.assertEqual(paid["snapshot"]["dividend_receivable"], "0")
        self.assertEqual(paid["snapshot"]["dividend_receivables"], [])
        self.assertEqual(paid["snapshot"]["net_pnl"], "0")
        self.assertEqual(paid["snapshot"]["net_return"], "0")
        self.assertEqual(self.ledger.mark_to_market("fixture", {"TEST": "90"}, T4)["net_return"], "0")

    def test_dividend_receivable_is_not_cash_and_requires_matching_settlement(self):
        self.buy(quantity="10", price="100", fee="0")
        arguments = dict(account_id="fixture", symbol="TEST", amount="100", ex_date=T2,
                         corporate_action_id="TEST-synthetic-dividend", prices={"TEST": "90"})
        self.ledger.record_dividend_receivable(event_id="accrued", **arguments)
        replay = self.ledger.record_dividend_receivable(event_id="accrued-again", **arguments)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["original_event_id"], "accrued")
        before = self.ledger.snapshot("fixture")
        with self.assertRaises(LedgerError):
            self.buy(event_id="cannot-spend-receivable", quantity="1", price="50", fee="0",
                     executed_at=T3, decision_at=T2)
        with self.assertRaises(EventConflictError):
            self.ledger.record_dividend("fixture", "wrong-net", "TEST", "100", T3,
                                        corporate_action_id="TEST-synthetic-dividend", withholding="1")
        with self.assertRaises(EventConflictError):
            self.ledger.record_dividend("fixture", "wrong-gross", "TEST", "99", T3,
                                        corporate_action_id="TEST-synthetic-dividend")
        with self.assertRaises(LedgerError):
            self.ledger.record_dividend("fixture", "early-payment", "TEST", "100", T1,
                                        corporate_action_id="TEST-synthetic-dividend")
        self.assertEqual(self.ledger.snapshot("fixture"), before)

    def test_dividend_accrual_requires_ex_date_prices_before_external_flow(self):
        self.buy(quantity="10", price="100", fee="0")
        before = self.ledger.snapshot("fixture")
        with self.assertRaises(LedgerError):
            self.ledger.record_dividend_receivable("fixture", "no-ex-price", "TEST", "100", T2,
                                                   corporate_action_id="TEST-synthetic-dividend")
        self.assertEqual(self.ledger.snapshot("fixture"), before)
        self.ledger.record_external_flow("fixture", "deposit-first", "900", T2, prices={"TEST": "90"})
        before = self.ledger.snapshot("fixture")
        with self.assertRaises(LedgerError):
            self.ledger.record_dividend_receivable("fixture", "late-accrual", "TEST", "100", T2,
                                                   corporate_action_id="TEST-synthetic-dividend")
        self.assertEqual(self.ledger.snapshot("fixture"), before)

    def test_paid_date_only_dividend_does_not_claim_complete_twr(self):
        self.buy(quantity="10", price="100", fee="0")
        self.ledger.record_external_flow("fixture", "deposit", "900", T2, prices={"TEST": "90"})
        result = self.ledger.record_dividend("fixture", "payment-only", "TEST", "100", T3,
                                             corporate_action_id="TEST-missing-ex-date")["snapshot"]
        self.assertEqual(result["nav"], "1900")
        self.assertEqual(result["net_pnl"], "0")
        self.assertFalse(result["return_complete"])
        self.assertIsNone(result["net_return"])
        self.assertIsNone(result["net_return_pct"])
        self.assertEqual(result["incomplete_net_return"], "-0.05")
        self.assertTrue(result["return_warnings"])
        for value in self.ledger.valuation_history("fixture"):
            self.assertFalse(value["return_complete"])
            self.assertIsNone(value["net_return"])
        with self.assertRaises(LedgerError):
            self.ledger.record_dividend_receivable("fixture", "invented-ex-date", "TEST", "100", T3,
                                                   corporate_action_id="TEST-missing-ex-date", prices={"TEST": "90"})

    def test_adjusted_prices_rejected_to_avoid_double_counting(self):
        self.buy()
        before = self.ledger.snapshot("fixture")
        with self.assertRaises(LedgerError):
            self.ledger.mark_to_market("fixture", {"TEST": "10"}, T2,
                                       price_basis="total_return_adjusted")
        self.assertEqual(self.ledger.snapshot("fixture"), before)

    def test_split_preserves_value_and_is_idempotent(self):
        self.buy(fee="0")
        before = self.ledger.snapshot("fixture")
        self.ledger.record_split("fixture", "split", "TEST", "2", T2,
                                  corporate_action_id="TEST-split-2-for-1")
        after = self.ledger.snapshot("fixture")
        self.assertEqual(after["nav"], before["nav"])
        self.assertEqual(after["net_return"], "0")
        self.assertEqual(after["positions"][0]["quantity"], "20")
        self.assertEqual(after["positions"][0]["market_price"], "5")
        self.assertEqual(after["positions"][0]["cost_basis"], "100")
        self.assertEqual(after["positions"][0]["price_as_of"], before["positions"][0]["price_as_of"])
        self.assertFalse(after["valuation_is_current"])
        replay = self.ledger.record_split("fixture", "reimport-split", "TEST", "2", T2,
                                           corporate_action_id="TEST-split-2-for-1")
        self.assertTrue(replay["replayed"])

    def test_split_cannot_promote_old_price_to_external_flow_valuation(self):
        self.buy(quantity="10", price="100", fee="0")
        self.ledger.record_split("fixture", "split", "TEST", "2", T3,
                                  corporate_action_id="TEST-synthetic-split")
        before = self.ledger.snapshot("fixture")
        with self.assertRaises(LedgerError):
            self.ledger.record_external_flow("fixture", "deposit", "1100", T3)
        self.assertEqual(self.ledger.snapshot("fixture"), before)
        self.ledger.record_external_flow("fixture", "deposit", "1100", T3, prices={"TEST": "55"})
        marked = self.ledger.mark_to_market("fixture", {"TEST": "55"}, T4)
        self.assertEqual(marked["nav"], "2200")
        self.assertEqual(marked["net_return"], "0.1")

    def test_synthetic_split_price_is_not_current_even_with_equal_timestamp(self):
        self.buy(quantity="10", price="100", fee="0")
        self.ledger.record_split("fixture", "split", "TEST", "2", T1,
                                  corporate_action_id="TEST-synthetic-split")
        self.assertFalse(self.ledger.snapshot("fixture")["valuation_is_current"])
        with self.assertRaises(LedgerError):
            self.ledger.record_external_flow("fixture", "deposit", "100", T1)

    def test_overspend_oversell_and_excess_withdrawal_are_atomic(self):
        initial = self.ledger.snapshot("fixture")
        with self.assertRaises(LedgerError):
            self.buy(quantity="100", fee="1")
        self.assertEqual(self.ledger.snapshot("fixture"), initial)
        self.buy()
        before = self.ledger.snapshot("fixture")
        with self.assertRaises(LedgerError):
            self.ledger.record_fill("fixture", "sell-over", "TEST", "SELL", "11", "10",
                                    "0", "0", T2, T1)
        with self.assertRaises(LedgerError):
            self.ledger.record_external_flow("fixture", "withdraw-over", "-900", T2,
                                             prices={"TEST": "10"})
        self.assertEqual(self.ledger.snapshot("fixture"), before)

    def test_costs_reduce_return_and_retry_does_not_double_charge(self):
        self.ledger.record_cost("fixture", "llm-run", "2.5", T1, "llm")
        again = self.ledger.record_cost("fixture", "llm-run", "2.50", T1, "llm")
        self.assertTrue(again["replayed"])
        result = self.ledger.mark_to_market("fixture", {}, T2)
        self.assertEqual(result["nav"], "997.5")
        self.assertEqual(result["net_return"], "-0.0025")
        self.assertEqual(result["system_costs"], "2.5")

    def test_timestamps_and_quote_availability_are_enforced(self):
        with self.assertRaises(LedgerError):
            self.buy(executed_at=T0, decision_at=T1)
        with self.assertRaises(LedgerError):
            self.buy(executed_at=T1, decision_at=T1)
        with self.assertRaises(LedgerError):
            self.buy(price_at=T0)
        with self.assertRaises(LedgerError):
            self.buy(price_at=T2)
        with self.assertRaises(LedgerError):
            self.buy(executed_at="2025-01-02T00:00:00")
        self.buy()
        self.ledger.mark_to_market("fixture", {"TEST": "10"}, T3)
        with self.assertRaises(LedgerError):
            self.ledger.record_cost("fixture", "late-import", "1", T2)

    def test_missing_or_invalid_mark_rolls_back_all_prices(self):
        self.buy()
        self.ledger.record_fill("fixture", "buy-2", "OTHER", "BUY", "1", "10",
                                "0", "0", T2, T1)
        before = self.ledger.snapshot("fixture")
        with self.assertRaises(LedgerError):
            self.ledger.mark_to_market("fixture", {"TEST": "20"}, T3)
        self.assertEqual(self.ledger.snapshot("fixture"), before)
        for bad in ["NaN", "Infinity", "-1", "0", True]:
            with self.assertRaises(LedgerError):
                self.ledger.mark_to_market("fixture", {"TEST": bad, "OTHER": "10"}, T3)
        self.assertEqual(self.ledger.snapshot("fixture"), before)

    def test_mark_replay_and_revision_conflict(self):
        self.buy()
        first = self.ledger.mark_to_market("fixture", {"TEST": "12"}, T2)
        again = self.ledger.mark_to_market("fixture", {"TEST": "12.0"}, T2)
        self.assertTrue(again["replayed"])
        self.assertEqual(first["nav"], again["nav"])
        self.assertEqual(len(self.ledger.valuation_history("fixture")), 1)
        with self.assertRaises(EventConflictError):
            self.ledger.mark_to_market("fixture", {"TEST": "13"}, T2)

    def test_manual_record_is_explicit_and_cannot_mix_with_paper(self):
        self.ledger.create_account("manual-fixture", "1000", created_at=T0,
                                    mode="manual_record")
        result = self.ledger.record_fill("manual-fixture", "external-fill", "TEST", "BUY",
                                         "1", "10", "1", "0", T1, None,
                                         mode="manual_record")
        self.assertEqual(result["snapshot"]["mode"], "manual_record")
        self.assertFalse(result["snapshot"]["execution_performed_by_ledger"])
        with self.assertRaises(LedgerError):
            self.ledger.record_fill("manual-fixture", "bad", "TEST", "BUY",
                                    "1", "10", "0", "0", T2, T1, mode="paper")
        with self.assertRaises(LedgerError):
            self.buy(mode="manual_record")
        with self.assertRaises(LedgerError):
            self.ledger.create_account("live", "1000", mode="live")
        self.assertEqual(len(self.ledger.list_accounts()), 2)

    def test_account_creation_retries_do_not_reset_balance(self):
        self.buy()
        before = self.ledger.snapshot("fixture")
        self.assertEqual(self.ledger.create_account("fixture", "1000"), before)
        with self.assertRaises(EventConflictError):
            self.ledger.create_account("fixture", "2000")
        with self.assertRaises(EventConflictError):
            self.ledger.create_account("fixture", "1000", mode="manual_record")

    def test_zero_balance_withdrawal_and_redeposit(self):
        self.ledger.record_external_flow("fixture", "close-cash", "-1000", T1)
        self.assertEqual(self.ledger.snapshot("fixture")["net_return"], "0")
        self.ledger.record_external_flow("fixture", "reopen-cash", "500", T2)
        self.assertEqual(self.ledger.snapshot("fixture")["net_return"], "0")
        self.assertEqual(self.ledger.snapshot("fixture")["nav"], "500")

    def test_sqlite_persistence_and_json_serialization(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.sqlite3"
            with Ledger(path) as first:
                first.create_account("persist", "1000", created_at=T0)
                first.record_cost("persist", "cost", "0.1", T1)
                first.record_cost("persist", "cost-2", "0.2", T2)
                first.mark_to_market("persist", {}, T3)
            with Ledger(path) as second:
                snapshot = second.snapshot("persist")
                self.assertEqual(snapshot["cash"], "999.7")
                self.assertEqual(snapshot["net_return"], "-0.0003")
                self.assertEqual(len(second.events("persist")), 3)
                self.assertEqual(len(second.valuation_history("persist")), 1)
                json.dumps({"snapshot": snapshot, "history": second.valuation_history("persist")})

    def test_callers_decimal_context_cannot_round_event_values(self):
        with localcontext() as context:
            context.prec = 6
            self.buy(quantity="2.111111111", price="1.123456789", fee="0.111111111")
            snapshot = self.ledger.snapshot("fixture")
            event = self.ledger.events("fixture")[0]
        with localcontext() as context:
            context.prec = 50
            expected = Decimal("1000") - Decimal("2.111111111") * Decimal("1.123456789") - Decimal("0.111111111")
        self.assertEqual(Decimal(snapshot["cash"]), expected)
        self.assertEqual(event["payload"]["price"], "1.123456789")
        self.assertEqual(event["payload"]["quantity"], "2.111111111")
        self.assertEqual(event["payload"]["fee"], "0.111111111")


if __name__ == "__main__":
    unittest.main()
