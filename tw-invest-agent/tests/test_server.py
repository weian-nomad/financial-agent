"""唯讀 HTTP 整合測試；帳戶、行情、存取碼均為合成 fixtures。"""

import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from tw_invest.ledger import Ledger
from tw_invest.server import make_server


T0 = "2026-01-01T00:00:00Z"
T1 = "2026-01-02T00:00:00Z"
T2 = "2026-01-03T00:00:00Z"
SYNTHETIC_TOKEN = "synthetic-integration-token-only"


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.data = Path(self.directory.name) / "synthetic-data"

    def start_server(self, *, token=None):
        server = make_server(self.data, host="127.0.0.1", port=0, token=token)
        self.assertIsInstance(server, ThreadingHTTPServer)
        thread = threading.Thread(target=server.serve_forever,
                                  kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()

        def cleanup():
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive(), "測試 HTTP 服務未結束")

        self.addCleanup(cleanup)
        return server

    def request(self, server, path, *, method="GET", headers=None, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            payload = response.read()
            return response.status, dict(response.getheaders()), payload
        finally:
            connection.close()

    def json_response(self, server, path, *, status=200, **kwargs):
        actual, headers, payload = self.request(server, path, **kwargs)
        self.assertEqual(actual, status, payload)
        self.assertIn("application/json", headers["Content-Type"])
        return json.loads(payload)

    def seed_account(self):
        with Ledger(self.data / "ledger.sqlite3") as ledger:
            ledger.create_account("synthetic-http", "1000", created_at=T0)
            ledger.record_fill("synthetic-http", "synthetic-buy", "SYNTH", "BUY", "10", "10",
                               "1", "0", T1, T0)
            ledger.mark_to_market("synthetic-http", {"SYNTH": "11"}, T2)

    def test_empty_state_and_public_health_do_not_create_an_account(self):
        server = self.start_server()
        state = self.json_response(server, "/api/state")
        self.assertEqual(state["accounts"], [])
        self.assertEqual(state["proposals"], [])
        self.assertIs(state["broker_connected"], False)
        self.assertIs(state["order_execution_available"], False)
        self.assertFalse((self.data / "ledger.sqlite3").exists())
        health = self.json_response(server, "/health")
        self.assertEqual(health["status"], "ok")
        self.assertTrue(health["version"])
        self.assertIs(health["order_execution_available"], False)

    def test_token_protects_state_and_export_but_health_remains_available(self):
        self.seed_account()
        server = self.start_server(token=SYNTHETIC_TOKEN)
        for path in ("/api/state", "/api/export"):
            with self.subTest(path=path):
                self.json_response(server, path, status=401)
                self.json_response(server, path, status=401,
                                   headers={"Authorization": "Bearer synthetic-wrong-token"})
                self.json_response(server, path + "?token=" + SYNTHETIC_TOKEN, status=401)
                state = self.json_response(server, path,
                                           headers={"Authorization": "Bearer " + SYNTHETIC_TOKEN})
                self.assertEqual(state["accounts"][0]["account_id"], "synthetic-http")
                self.assertNotIn(SYNTHETIC_TOKEN, json.dumps(state))
        self.assertEqual(self.json_response(server, "/health")["status"], "ok")

    def test_loopback_without_token_rejects_untrusted_host(self):
        server = self.start_server()
        for path in ("/api/state", "/api/export"):
            with self.subTest(path=path):
                self.json_response(server, path, status=403,
                                   headers={"Host": "synthetic-attacker.invalid"})
        for host in ("localhost:8765", "127.0.0.1", "[::1]:8765"):
            with self.subTest(host=host):
                self.json_response(server, "/api/state", headers={"Host": host})

    def test_authenticated_private_proxy_host_is_supported(self):
        server = self.start_server(token=SYNTHETIC_TOKEN)
        state = self.json_response(server, "/api/state", headers={
            "Host": "synthetic-proxy.invalid", "Authorization": "Bearer " + SYNTHETIC_TOKEN,
        })
        self.assertEqual(state["accounts"], [])

    def test_external_binding_without_strong_token_is_rejected_before_opening_socket(self):
        with patch("tw_invest.server.ThreadingHTTPServer") as factory:
            for token in (None, "", "synthetic-short"):
                with self.subTest(token=token), self.assertRaises(ValueError):
                    make_server(self.data, host="0.0.0.0", port=0, token=token)
            factory.assert_not_called()

    def test_post_returns_405_and_cannot_mutate_account(self):
        self.seed_account()
        server = self.start_server(token=SYNTHETIC_TOKEN)
        headers = {"Authorization": "Bearer " + SYNTHETIC_TOKEN, "Content-Type": "application/json"}
        before = self.json_response(server, "/api/state", headers=headers)
        for path in ("/api/state", "/api/orders", "/api/export"):
            with self.subTest(path=path):
                self.json_response(server, path, status=405, method="POST", headers=headers,
                                   body=json.dumps({"account_id": "synthetic-http", "cash": "9000"}))
        self.assertEqual(self.json_response(server, "/api/state", headers=headers), before)
        with Ledger(self.data / "ledger.sqlite3") as ledger:
            self.assertEqual(len(ledger.events("synthetic-http")), 2)

    def test_state_and_export_read_persisted_account_and_valuation(self):
        self.seed_account()
        server = self.start_server()
        state = self.json_response(server, "/api/state")
        account = state["accounts"][0]
        self.assertEqual(account["cash"], "899")
        self.assertEqual(account["nav"], "1009")
        self.assertEqual(account["net_return"], "0.009")
        self.assertEqual(account["positions"][0]["symbol"], "SYNTH")
        self.assertEqual(len(account["history"]), 1)
        self.assertEqual(account["history"][0]["nav"], "1009")
        self.assertIs(account["execution_performed_by_ledger"], False)
        self.assertEqual(self.json_response(server, "/api/export"), state)

    def test_packaged_static_assets_are_served_without_exposing_data_files(self):
        self.seed_account()
        server = self.start_server()
        for path, mime in (("/", "text/html"), ("/app.js", "text/javascript"), ("/style.css", "text/css")):
            with self.subTest(path=path):
                status, headers, body = self.request(server, path)
                self.assertEqual(status, 200)
                self.assertIn(mime, headers["Content-Type"])
                self.assertGreater(len(body), 0)
                self.assertEqual(int(headers["Content-Length"]), len(body))
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(headers["Cache-Control"], "no-store")
        _, _, html = self.request(server, "/")
        self.assertIn(b"app.js", html)
        self.assertIn(b"style.css", html)
        for path in ("/ledger.sqlite3", "/../ledger.sqlite3", "/proposals/synthetic.json", "/unknown"):
            with self.subTest(path=path):
                self.json_response(server, path, status=404)

    def test_unknown_or_corrupt_proposals_are_warned_and_omitted(self):
        proposals = self.data / "proposals"
        proposals.mkdir(parents=True)
        (proposals / "synthetic-unknown.json").write_text('{"source_kind":"invented"}', encoding="utf-8")
        (proposals / "synthetic-corrupt.json").write_text("{", encoding="utf-8")
        state = self.json_response(self.start_server(), "/api/state")
        self.assertEqual(state["proposals"], [])
        self.assertEqual(len(state["warnings"]), 2)
        self.assertIs(state["order_execution_available"], False)

    def test_corrupt_ledger_returns_unavailable_without_database_contents(self):
        self.data.mkdir(parents=True)
        (self.data / "ledger.sqlite3").write_bytes(b"SYNTHETIC CORRUPT SQLITE FIXTURE")
        result = self.json_response(self.start_server(), "/api/state", status=503)
        self.assertTrue(result["error"])
        self.assertNotIn(str(self.data), json.dumps(result))
        self.assertNotIn("SYNTHETIC CORRUPT SQLITE FIXTURE", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
