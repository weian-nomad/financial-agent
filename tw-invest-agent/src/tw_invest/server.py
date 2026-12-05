"""唯讀 HTTP 操作台；不存在下單、轉帳或變更帳務的網頁端點。"""
from __future__ import annotations

import hmac
import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from . import __version__


def validate_saved_proposal(value):
    if not isinstance(value, dict):
        raise ValueError("提案不是物件")
    if (value.get("schema_version") != "1" or value.get("status") != "proposal_only"
            or value.get("execution_enabled") is not False
            or value.get("execution") != "proposal_only"
            or value.get("performance_claim") is not None):
        raise ValueError("提案狀態未通過核對")
    for field in ("proposal_id", "account_id", "snapshot_id", "decision_at", "run_id"):
        if not isinstance(value.get(field), str) or not value[field].strip():
            raise ValueError("提案識別與時間缺漏")
    expected = {"recorded": "recorded_replay", "ollama": "model_inference"}
    provider_kind = value.get("provider_kind")
    provider = value.get("provider")
    if (provider_kind not in expected or value.get("source_kind") != expected[provider_kind]
            or not isinstance(provider, dict) or provider.get("name") != provider_kind):
        raise ValueError("提案推理來源未核對")
    snapshot = value.get("evidence_snapshot")
    if not isinstance(snapshot, dict) or snapshot.get("snapshot_id") != value["snapshot_id"]:
        raise ValueError("提案缺少完整行情依據")
    for field in ("research", "challenge", "proposal", "portfolio_snapshot", "constraints"):
        if not isinstance(value.get(field), dict):
            raise ValueError("提案角色或輸入紀錄不完整")
    return value


def load_state(data_dir):
    data_dir = Path(data_dir)
    state = {"version": __version__, "accounts": [], "proposals": [], "warnings": [],
             "broker_connected": False, "order_execution_available": False,
             "retail_benchmark_status": "尚未取得真實散戶帳戶基準",
             "scheduler_status": "未設定持續排程"}
    if (data_dir / "ledger.sqlite3").exists():
        from .ledger import Ledger
        with Ledger(data_dir / "ledger.sqlite3") as ledger:
            for item in ledger.list_accounts():
                account_id = item["account_id"] if isinstance(item, dict) else item
                snapshot = ledger.snapshot(account_id)
                snapshot["history"] = ledger.valuation_history(account_id, limit=120)
                state["accounts"].append(snapshot)
    paths = sorted((data_dir / "proposals").glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in paths[:20]:
        try:
            value = validate_saved_proposal(json.loads(path.read_text(encoding="utf-8")))
            state["proposals"].append(value)
        except (ValueError, OSError):
            state["warnings"].append("有一份提案無法讀取，請檢查紀錄完整性")
    return state


def make_server(data_dir, host="127.0.0.1", port=8765, token=None):
    if host not in {"127.0.0.1", "localhost", "::1"} and (not token or len(token) < 16):
        raise ValueError("對外監聽需設定至少 16 字元 TW_INVEST_API_TOKEN，並由 HTTPS／私人網路代理存取")
    web = Path(__file__).resolve().parent / "web"
    data_dir = Path(data_dir)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            # 不記錄可能含敏感資訊的 URL、查詢或請求標頭。
            pass

        def send(self, code, body, content_type="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/health":
                return self.send(200, {"status": "ok", "version": __version__, "order_execution_available": False})
            if path in {"/api/state", "/api/export"}:
                if not token:
                    try:
                        hostname = urlparse("http://" + self.headers.get("Host", "")).hostname
                    except ValueError:
                        hostname = None
                    if hostname not in {"127.0.0.1", "localhost", "::1"}:
                        return self.send(403, {"error": "本機模式只接受本機主機名稱"})
                supplied = self.headers.get("Authorization", "")
                if token and not hmac.compare_digest(supplied.encode("utf-8"), ("Bearer " + token).encode("utf-8")):
                    return self.send(401, {"error": "請輸入私人存取碼"})
                try:
                    return self.send(200, load_state(data_dir))
                except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
                    return self.send(503, {"error": "帳務資料暫時無法核對，請檢查服務紀錄", "error_type": type(exc).__name__})
            static = {"/": ("index.html", "text/html; charset=utf-8"),
                      "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                      "/style.css": ("style.css", "text/css; charset=utf-8")}
            if path in static:
                name, mime = static[path]
                return self.send(200, (web / name).read_bytes(), mime)
            self.send(404, {"error": "Not found"})

        def do_POST(self):
            self.send(405, {"error": "唯讀介面；請用本機指令匯入帳務，券商成交由使用者自行完成"})

    return ThreadingHTTPServer((host, port), Handler)


def serve(data_dir, host, port, token=None):
    server = make_server(data_dir, host, port, token)
    print(f"研究與帳本操作台：http://{host}:{server.server_port}（此執行環境）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
