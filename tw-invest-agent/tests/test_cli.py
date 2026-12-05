"""CLI 整合測試；所有金額、標的、行情與角色輸出均為合成測試資料。"""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tw_invest.cli import main
from tw_invest.ledger import Ledger
from tw_invest.server import load_state


T0 = "2026-01-01T00:00:00Z"
T1 = "2026-01-02T00:00:00Z"
T2 = "2026-01-03T00:00:00Z"
T3 = "2026-01-04T00:00:00Z"


def synthetic_snapshot():
    return {
        "snapshot_id": "synthetic-cli-test-only", "as_of": T1, "observed_at": T1,
        "point_in_time_verified": False,
        "evidence": [{
            "evidence_id": "synthetic-price", "source": "fixture://not-real-market-data",
            "published_at": T0, "retrieved_at": T1, "observed_at": T1,
            "data": {"symbol": "SYNTH", "close": "10", "fixture_only": True},
        }],
        "warnings": ["SYNTHETIC CLI TEST FIXTURE; NOT INVESTMENT PERFORMANCE"],
        "provenance": {"synthetic": True, "purpose": "保存完整依據的整合測試"},
    }


def synthetic_recording():
    return {
        "research": {
            "summary": "合成研究輸出", "evidence_ids": ["synthetic-price"],
            "ideas": [{"symbol": "SYNTH", "stance": "watch", "rationale": "僅供測試",
                       "evidence_ids": ["synthetic-price"],
                       "invalidation_conditions": ["合成條件改變"]}],
        },
        "challenge": {
            "summary": "合成反證輸出", "evidence_ids": ["synthetic-price"],
            "concerns": [{"symbol": None, "severity": "high", "reason": "資料是合成測試內容",
                          "evidence_ids": ["synthetic-price"]}],
            "no_change_case": "不異動測試帳戶",
        },
        "portfolio_owner": {
            "targets": [{"symbol": "SYNTH", "weight": "0.25"}], "cash_weight": "0.75",
            "rationale": "只測提案契約", "evidence_ids": ["synthetic-price"],
            "invalidation_conditions": ["合成條件改變"],
            "response_to_challenge": "保留反證並且不執行成交",
        },
    }


class CliTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.data = self.root / "synthetic-data"

    def invoke(self, *arguments, expected=0):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = main(["--data-dir", str(self.data), *arguments])
        self.assertEqual(code, expected, error.getvalue())
        if expected == 0:
            self.assertEqual(error.getvalue(), "")
            return json.loads(output.getvalue())
        self.assertEqual(output.getvalue(), "")
        value = json.loads(error.getvalue())
        self.assertEqual(value["status"], "error")
        return value

    def write_fixture(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return str(path)

    def test_init_and_report_persist_independent_account_modes(self):
        paper = self.invoke("init-account", "synthetic-paper", "--cash", "500")
        manual = self.invoke("init-account", "synthetic-manual", "--cash", "250",
                             "--mode", "manual_record")
        self.assertEqual(paper["mode"], "paper")
        self.assertEqual(manual["mode"], "manual_record")
        for value in (paper, manual):
            self.assertIs(value["execution_performed_by_ledger"], False)
            self.assertEqual(value["net_return"], "0")
        self.assertEqual(self.invoke("report", "synthetic-paper"), paper)
        self.assertEqual(self.invoke("report", "synthetic-manual"), manual)
        self.assertEqual({item["account_id"] for item in self.invoke("report")},
                         {"synthetic-paper", "synthetic-manual"})

    def test_recorded_proposal_is_offline_auditable_and_does_not_trade(self):
        before = self.invoke("init-account", "synthetic-paper", "--cash", "500")
        snapshot = synthetic_snapshot()
        snapshot_path = self.write_fixture("synthetic-snapshot.json", snapshot)
        recorded_path = self.write_fixture("synthetic-recording.json", synthetic_recording())
        # 真實 provider 與網路連線均設為立即失敗，確保重播不會偷跑推理或送單。
        with (
            patch("tw_invest.agents.urlopen", side_effect=AssertionError("合成重播不可呼叫模型")) as model,
            patch("socket.socket.connect", side_effect=AssertionError("合成重播不可建立網路連線")) as network,
        ):
            output = self.invoke("propose", "synthetic-paper", "--snapshot", snapshot_path,
                                 "--symbols", "SYNTH", "--decision-at", T2,
                                 "--provider", "recorded", "--recorded", recorded_path,
                                 "--max-position-weight", "0.4")
        model.assert_not_called()
        network.assert_not_called()
        result = output["result"]
        self.assertEqual(result["source_kind"], "recorded_replay")
        self.assertEqual(result["provider_kind"], "recorded")
        self.assertEqual(result["model_call_count"], 0)
        self.assertEqual(result["provider_call_count"], 3)
        self.assertEqual(result["execution"], "proposal_only")
        self.assertIs(result["execution_enabled"], False)
        self.assertIsNone(result["performance_claim"])
        self.assertEqual(result["evidence_snapshot"], snapshot)
        self.assertEqual(result["portfolio_snapshot"], before)
        self.assertEqual(result["constraints"]["allowed_symbols"], ["SYNTH"])
        self.assertEqual(result["constraints"]["max_position_weight"], "0.4")
        self.assertTrue(result["proposal_id"])
        self.assertTrue(result["run_id"])
        saved = Path(output["saved"])
        self.assertEqual(saved.parent, self.data / "proposals")
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8")), result)
        Path(snapshot_path).unlink()
        Path(recorded_path).unlink()
        # 原始輸入檔移除後仍能從提案檔核對依據，不依賴外部路徑或記憶體。
        self.assertEqual(load_state(self.data)["proposals"], [result])
        self.assertEqual(self.invoke("report", "synthetic-paper"), before)
        with Ledger(self.data / "ledger.sqlite3") as ledger:
            self.assertEqual(ledger.events("synthetic-paper"), [])

    def test_invalid_future_evidence_creates_no_saved_proposal(self):
        before = self.invoke("init-account", "synthetic-paper", "--cash", "500")
        snapshot = synthetic_snapshot()
        snapshot["evidence"][0]["published_at"] = T3
        snapshot_path = self.write_fixture("synthetic-future-snapshot.json", snapshot)
        recording_path = self.write_fixture("synthetic-recording.json", synthetic_recording())
        self.invoke("propose", "synthetic-paper", "--snapshot", snapshot_path,
                    "--symbols", "SYNTH", "--decision-at", T2, "--provider", "recorded",
                    "--recorded", recording_path, expected=2)
        self.assertEqual(list((self.data / "proposals").glob("*.json")), [])
        self.assertEqual(self.invoke("report", "synthetic-paper"), before)

    def test_manual_fill_import_is_bookkeeping_and_report_reflects_cost(self):
        self.invoke("init-account", "synthetic-manual", "--cash", "250", "--mode", "manual_record")
        fill = self.write_fixture("synthetic-manual-fill.json", {
            "account_id": "synthetic-manual", "event_id": "synthetic-external-fill",
            "symbol": "SYNTH", "side": "BUY", "quantity": "2", "price": "10",
            "fee": "1", "tax": "0", "executed_at": T1, "decision_at": None,
            "mode": "manual_record",
        })
        with patch("socket.socket.connect", side_effect=AssertionError("記帳不可建立網路連線")):
            imported = self.invoke("record-fill", fill)
            self.assertTrue(self.invoke("record-fill", fill)["replayed"])
        account = self.invoke("report", "synthetic-manual")
        self.assertEqual(account, imported["snapshot"])
        self.assertEqual(account["cash"], "229")
        self.assertEqual(account["nav"], "249")
        self.assertEqual(account["total_fees"], "1")
        self.assertIs(account["execution_performed_by_ledger"], False)

    def test_dividend_receivable_cli_preserves_return_across_deposit(self):
        self.invoke("init-account", "synthetic-paper", "--cash", "1000")
        fill = self.write_fixture("synthetic-buy.json", {
            "account_id": "synthetic-paper", "event_id": "synthetic-buy",
            "symbol": "SYNTH", "side": "BUY", "quantity": "10", "price": "100",
            "fee": "0", "tax": "0", "executed_at": T1, "decision_at": T0,
        })
        self.invoke("record-fill", fill)
        accrual = self.write_fixture("synthetic-receivable.json", {
            "account_id": "synthetic-paper", "event_id": "synthetic-ex-dividend",
            "symbol": "SYNTH", "amount": "100", "ex_date": T2,
            "corporate_action_id": "synthetic-dividend", "prices": {"SYNTH": "90"},
        })
        self.invoke("record-dividend-receivable", accrual)
        flow = self.write_fixture("synthetic-deposit.json", {
            "account_id": "synthetic-paper", "event_id": "synthetic-deposit",
            "amount": "900", "occurred_at": T2,
        })
        self.invoke("record-flow", flow)
        payment = self.write_fixture("synthetic-payment.json", {
            "account_id": "synthetic-paper", "event_id": "synthetic-dividend-payment",
            "symbol": "SYNTH", "amount": "100", "paid_at": T3,
            "corporate_action_id": "synthetic-dividend",
        })
        self.invoke("record-dividend", payment)
        account = self.invoke("report", "synthetic-paper")
        self.assertEqual(account["nav"], "1900")
        self.assertEqual(account["net_return"], "0")
        self.assertTrue(account["return_complete"])
        self.assertEqual(account["dividend_receivable"], "0")

    def test_invalid_import_is_json_error_without_partial_trade(self):
        before = self.invoke("init-account", "synthetic-paper", "--cash", "500")
        path = self.write_fixture("synthetic-invalid-input.json", ["not-an-object"])
        error = self.invoke("record-fill", path, expected=2)
        self.assertTrue(error["message"])
        self.assertEqual(self.invoke("report", "synthetic-paper"), before)
        self.invoke("report", "synthetic-missing-account", expected=2)


if __name__ == "__main__":
    unittest.main()
