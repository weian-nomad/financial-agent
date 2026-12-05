"""合成契約測試；以下內容不是市場研究、推薦或績效紀錄。"""

import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from tw_invest.agents import AgentCoordinator, AgentValidationError, OllamaProvider, ProviderError, RecordedProvider


def fixture_snapshot():
    return {
        "snapshot_id": "synthetic-contract-test-only",
        "as_of": "2026-01-02T08:00:00Z",
        "observed_at": "2026-01-02T08:00:00Z",
        "point_in_time_verified": False,
        "evidence": [{
            "evidence_id": "test-price", "source": "fixture://not-market-data",
            "published_at": None, "retrieved_at": "2026-01-02T07:00:00Z",
            "observed_at": "2026-01-02T08:00:00Z",
        }],
        "warnings": ["SYNTHETIC TEST FIXTURE"],
    }


def fixture_recording():
    return {
        "research": {
            "summary": "合成輸出，只供格式測試", "evidence_ids": ["test-price"],
            "ideas": [{"symbol": "TEST1", "stance": "watch", "rationale": "測試提案", "evidence_ids": ["test-price"], "invalidation_conditions": ["測試條件失效"]}],
        },
        "challenge": {
            "summary": "合成反證", "evidence_ids": ["test-price"],
            "concerns": [{"symbol": None, "severity": "high", "reason": "資料是測試資料", "evidence_ids": ["test-price"]}],
            "no_change_case": "保持測試持倉不動",
        },
        "portfolio_owner": {
            "targets": [{"symbol": "TEST1", "weight": "0.25"}], "cash_weight": "0.75",
            "rationale": "僅驗證部位格式", "evidence_ids": ["test-price"],
            "invalidation_conditions": ["測試資料改變"], "response_to_challenge": "只記錄提案不執行",
        },
    }


class AgentTests(unittest.TestCase):
    def run_fixture(self, recording=None, snapshot=None, **kwargs):
        provider = RecordedProvider(recording or fixture_recording())
        result = AgentCoordinator(provider, **kwargs).run(
            snapshot or fixture_snapshot(), {"cash": "100", "positions": {}},
            decision_at="2026-01-02T08:01:00Z", allowed_symbols=["TEST1"],
        )
        return result, provider

    def test_three_roles_only_propose_and_keep_independent_challenge(self):
        result, provider = self.run_fixture()
        self.assertEqual(result["status"], "proposal_only")
        self.assertIs(result["execution_enabled"], False)
        self.assertEqual(result["provider_call_count"], 3)
        self.assertEqual(result["model_call_count"], 0)
        self.assertEqual(result["proposal"]["targets"][0]["weight"], "0.25")
        self.assertNotIn("research", provider.calls[1]["payload"])
        self.assertIn("research", provider.calls[2]["payload"])
        self.assertIn("challenge", provider.calls[2]["payload"])
        self.assertIsNone(result["performance_claim"])
        self.assertIsNone(result["system_cost_twd"])

    def test_model_provider_calls_are_counted_separately_from_recording(self):
        provider = MagicMock()
        provider.name = "ollama"
        provider.model = "synthetic-model-mock-only"
        provider.generate.side_effect = lambda role, system, payload: fixture_recording()[role]
        result = AgentCoordinator(provider).run(
            fixture_snapshot(), {}, decision_at="2026-01-02T08:01:00Z", allowed_symbols=["TEST1"],
        )
        self.assertEqual(provider.generate.call_count, 3)
        self.assertEqual(result["provider_call_count"], 3)
        self.assertEqual(result["model_call_count"], 3)

    def test_replay_id_is_stable_for_same_input(self):
        self.assertEqual(self.run_fixture()[0]["proposal_id"], self.run_fixture()[0]["proposal_id"])

    def test_invalid_json_stops_before_other_roles(self):
        recording = fixture_recording()
        recording["research"] = "the answer is probably good"
        provider = RecordedProvider(recording)
        with self.assertRaises(AgentValidationError):
            AgentCoordinator(provider).run(fixture_snapshot(), {}, decision_at="2026-01-02T08:01:00Z", allowed_symbols=["TEST1"])
        self.assertEqual(len(provider.calls), 1)

    def test_missing_recording_is_not_an_empty_success(self):
        with self.assertRaises(ProviderError):
            RecordedProvider({}).generate("research", "", {})

    def test_unknown_evidence_rejected(self):
        data = fixture_recording()
        data["portfolio_owner"]["evidence_ids"] = ["invented"]
        with self.assertRaises(AgentValidationError):
            self.run_fixture(data)

    def test_future_evidence_rejected_before_call(self):
        snap = fixture_snapshot()
        snap["evidence"][0]["published_at"] = "2026-01-02T08:02:00Z"
        provider = RecordedProvider(fixture_recording())
        with self.assertRaises(AgentValidationError):
            AgentCoordinator(provider).run(snap, {}, decision_at="2026-01-02T08:01:00Z", allowed_symbols=["TEST1"])
        self.assertEqual(provider.calls, [])

    def test_malformed_input_is_rejected_before_model_calls(self):
        for snapshot in (["not-an-object"], {**fixture_snapshot(), "warnings": "invalid"}):
            with self.subTest(snapshot=snapshot):
                provider = RecordedProvider(fixture_recording())
                with self.assertRaises(AgentValidationError):
                    AgentCoordinator(provider).run(snapshot, {}, decision_at="2026-01-02T08:01:00Z", allowed_symbols=["TEST1"])
                self.assertEqual(provider.calls, [])

    def test_evidence_must_not_exceed_snapshot_cutoff(self):
        snap = fixture_snapshot()
        snap["evidence"][0]["published_at"] = "2026-01-02T08:00:30Z"
        with self.assertRaises(AgentValidationError):
            self.run_fixture(snapshot=snap)

    def test_snapshot_observed_after_decision_is_rejected(self):
        snap = fixture_snapshot()
        snap["observed_at"] = "2026-01-02T08:02:00Z"
        with self.assertRaises(AgentValidationError):
            self.run_fixture(snapshot=snap)

    def test_future_portfolio_times_rejected_before_model_calls(self):
        future = "2026-01-03T08:00:00Z"
        portfolios = [
            {"last_event_at": future},
            {"valuation_as_of": future},
            {"positions": [{"symbol": "TEST1", "price_as_of": future}]},
            {"positions": {"TEST1": {"price_as_of": future}}},
        ]
        for portfolio in portfolios:
            with self.subTest(portfolio=portfolio):
                provider = RecordedProvider(fixture_recording())
                with self.assertRaises(AgentValidationError):
                    AgentCoordinator(provider).run(fixture_snapshot(), portfolio, decision_at="2026-01-02T08:01:00Z", allowed_symbols=["TEST1"])
                self.assertEqual(provider.calls, [])

    def test_portfolio_times_require_timezone(self):
        naive = "2026-01-02T08:00:00"
        for portfolio in ({"last_event_at": naive}, {"valuation_as_of": naive}, {"positions": [{"price_as_of": naive}]}):
            with self.subTest(portfolio=portfolio):
                provider = RecordedProvider(fixture_recording())
                with self.assertRaises(AgentValidationError):
                    AgentCoordinator(provider).run(fixture_snapshot(), portfolio, decision_at="2026-01-02T08:01:00Z", allowed_symbols=["TEST1"])
                self.assertEqual(provider.calls, [])

    def test_portfolio_event_time_is_normalized_but_creation_metadata_is_not_cutoff(self):
        portfolio = {
            "last_event_at": "2026-01-02T16:01:00+08:00",
            "valuation_as_of": "2026-01-02T08:00:00Z",
            "created_at": "2026-12-05T08:00:00Z",
            "positions": [{"symbol": "TEST1", "price_as_of": "2026-01-02T16:00:00+08:00"}],
        }
        result = AgentCoordinator(RecordedProvider(fixture_recording())).run(
            fixture_snapshot(), portfolio, decision_at="2026-01-02T08:01:00Z", allowed_symbols=["TEST1"],
        )
        self.assertEqual(result["status"], "proposal_only")

    def test_invalid_position_shape_fails_before_model_calls(self):
        for positions in ("invalid", ["invalid"], {"TEST1": "invalid"}):
            with self.subTest(positions=positions):
                provider = RecordedProvider(fixture_recording())
                with self.assertRaises(AgentValidationError):
                    AgentCoordinator(provider).run(fixture_snapshot(), {"positions": positions}, decision_at="2026-01-02T08:01:00Z", allowed_symbols=["TEST1"])
                self.assertEqual(provider.calls, [])

    def test_missing_original_times_are_explicit_not_invented(self):
        snap = fixture_snapshot()
        snap["evidence"][0]["retrieved_at"] = None
        result, _ = self.run_fixture(snapshot=snap)
        self.assertTrue(any("unknown" in message for message in result["warnings"]))

    def test_overallocation_duplicate_and_unknown_symbols_rejected(self):
        cases = [
            ([{"symbol": "TEST1", "weight": "0.9"}], "0.2"),
            ([{"symbol": "TEST1", "weight": "0.2"}, {"symbol": "TEST1", "weight": "0.2"}], "0.6"),
            ([{"symbol": "UNLISTED", "weight": "0.25"}], "0.75"),
            ([{"symbol": "TEST1", "weight": "NaN"}], "0.75"),
            ([{"symbol": "TEST1", "weight": True}], "0.75"),
            ([{"symbol": [], "weight": "0.25"}], "0.75"),
        ]
        for targets, cash in cases:
            with self.subTest(targets=targets):
                data = fixture_recording()
                data["portfolio_owner"]["targets"] = targets
                data["portfolio_owner"]["cash_weight"] = cash
                with self.assertRaises(AgentValidationError):
                    self.run_fixture(data)

    def test_position_cap_is_enforced(self):
        with self.assertRaises(AgentValidationError):
            self.run_fixture(max_position_weight="0.1")

    def test_unknown_execution_field_is_rejected(self):
        recording = fixture_recording()
        recording["portfolio_owner"]["execute_now"] = True
        with self.assertRaises(AgentValidationError):
            self.run_fixture(recording)

    def test_duplicate_json_fields_are_rejected(self):
        recording = fixture_recording()
        recording["research"] = '{"summary":"a","summary":"b","evidence_ids":[],"ideas":[]}'
        with self.assertRaises(AgentValidationError):
            self.run_fixture(recording)

    def test_recording_can_be_loaded_from_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recorded-test-only.json"
            path.write_text(json.dumps(fixture_recording()), encoding="utf-8")
            provider = RecordedProvider(path)
            self.assertEqual(provider.generate("research", "", {})["summary"], "合成輸出，只供格式測試")

    def test_naive_decision_time_is_rejected(self):
        with self.assertRaises(AgentValidationError):
            AgentCoordinator(RecordedProvider(fixture_recording())).run(fixture_snapshot(), {}, decision_at="2026-01-02T08:01:00", allowed_symbols=["TEST1"])


class OllamaTests(unittest.TestCase):
    @patch("tw_invest.agents.urlopen")
    def test_generate_uses_nonstreaming_json_and_preserves_usage(self, mocked):
        response = MagicMock()
        response.read.return_value = json.dumps({"done": True, "response": '{"ok":true}', "eval_count": 2, "prompt_eval_count": 4}).encode()
        mocked.return_value.__enter__.return_value = response
        provider = OllamaProvider("test-model")
        self.assertEqual(provider.generate("research", "test-system", {"data": "fixture"}), '{"ok":true}')
        request = mocked.call_args.args[0]
        payload = json.loads(request.data)
        self.assertIs(payload["stream"], False)
        self.assertEqual(payload["format"], "json")
        self.assertEqual(provider.calls[0]["eval_count"], 2)
        self.assertIsNone(provider.calls[0]["cost_twd"])

    @patch("tw_invest.agents.urlopen")
    def test_incomplete_generation_is_failure(self, mocked):
        response = MagicMock()
        response.read.return_value = b'{"done":false,"response":"{}"}'
        mocked.return_value.__enter__.return_value = response
        with self.assertRaises(ProviderError):
            OllamaProvider("test-model").generate("research", "", {})

    def test_url_and_timeout_validation(self):
        for url in ("file:///tmp/example", "http://user:password@localhost", "http://localhost/?token=secret"):
            with self.subTest(url=url), self.assertRaises(ProviderError):
                OllamaProvider("test-model", base_url=url)
        with self.assertRaises(ProviderError):
            OllamaProvider("test-model", timeout=61)


if __name__ == "__main__":
    unittest.main()
