"""所有帳務寫入都由明確的本機指令觸發；本模組不含券商下單功能。"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import __version__


def _json_pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"JSON 重複欄位：{key}")
        value[key] = item
    return value


def _nonfinite(value):
    raise ValueError(f"JSON 不接受非有限數值：{value}")


def read_json(path):
    with open(path, encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=_json_pairs, parse_constant=_nonfinite)


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".write-", suffix=".tmp", delete=False) as stream:
            temp = Path(stream.name)
            stream.write(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def parser():
    root = argparse.ArgumentParser(description="台股投資協作：研究提案、模擬及手動成交帳本")
    root.add_argument("--version", action="version", version=__version__)
    root.add_argument("--data-dir", default=os.environ.get("TW_INVEST_DATA_DIR", "data"))
    sub = root.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init-account", help="建立獨立帳戶；不會存入任何真實資金")
    init.add_argument("account")
    init.add_argument("--cash", required=True, help="起始帳面現金，台幣")
    init.add_argument("--mode", choices=["paper", "manual_record"], default="paper")

    report = sub.add_parser("report", help="列出帳戶或查看單一帳戶")
    report.add_argument("account", nargs="?")

    fill = sub.add_parser("record-fill", help="以 JSON 記錄模擬或已在券商完成的外部成交")
    fill.add_argument("input", help="包含 record_fill 參數的 JSON；不是委託送單")
    dividend = sub.add_parser("record-dividend", help="記錄股息，一筆公司行動只記一次")
    dividend.add_argument("input")
    receivable = sub.add_parser("record-dividend-receivable", help="在除息日確認股息應收，供報酬計算")
    receivable.add_argument("input")
    flow = sub.add_parser("record-flow", help="記錄外部入出金，排除對投資報酬的干擾")
    flow.add_argument("input")
    cost = sub.add_parser("record-cost", help="記錄資料、模型等系統成本")
    cost.add_argument("input")
    split = sub.add_parser("record-split", help="記錄拆併股並同步調整股數與原始價格")
    split.add_argument("input")
    mark = sub.add_parser("mark", help="以原始價格估值持倉")
    mark.add_argument("input", help="account_id, prices, as_of 等參數的 JSON")

    market = sub.add_parser("market-snapshot", help="從 Panshi 唯讀快照擷取研究資料")
    market.add_argument("--market-db", required=True)
    market.add_argument("--symbols", nargs="+", required=True)
    market.add_argument("--from-date", required=True)
    market.add_argument("--to-date", required=True)
    market.add_argument("--as-of", required=True, help="含時區的資料截止時間")
    market.add_argument("--out", required=True)

    proposal = sub.add_parser("propose", help="執行研究、反證、組合主責；僅保存提案")
    proposal.add_argument("account")
    proposal.add_argument("--snapshot", required=True)
    proposal.add_argument("--symbols", nargs="+", required=True)
    proposal.add_argument("--decision-at", help="含時區時間；未指定時在執行研究前取目前 UTC 時間")
    proposal.add_argument("--provider", choices=["recorded", "ollama"], required=True)
    proposal.add_argument("--recorded", help="重播已錄製的角色輸出，不宣稱有新推理")
    proposal.add_argument("--model", help="已安裝的 Ollama 模型名稱")
    proposal.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    proposal.add_argument("--max-position-weight", default="1")

    serve = sub.add_parser("serve", help="啟動唯讀操作台")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    return root


def dispatch(args):
    data_dir = Path(args.data_dir).resolve()
    if args.command == "serve":
        from .server import serve
        serve(data_dir, args.host, args.port, os.environ.get("TW_INVEST_API_TOKEN"))
        return None
    if args.command == "market-snapshot":
        from .market import PanshiMarketAdapter
        snapshot = PanshiMarketAdapter(args.market_db).load_snapshot(
            args.symbols, args.from_date, args.to_date, as_of=args.as_of
        )
        write_json(args.out, snapshot)
        return {"saved": str(Path(args.out).resolve()), "snapshot_id": snapshot["snapshot_id"],
                "warnings": snapshot.get("warnings", [])}

    from .ledger import Ledger
    data_dir.mkdir(parents=True, exist_ok=True)
    with Ledger(data_dir / "ledger.sqlite3") as ledger:
        return dispatch_ledger(args, ledger, data_dir)


def dispatch_ledger(args, ledger, data_dir):
    if args.command == "init-account":
        return ledger.create_account(args.account, args.cash, mode=args.mode)
    if args.command == "report":
        return ledger.snapshot(args.account) if args.account else ledger.list_accounts()
    writes = {
        "record-fill": "record_fill", "record-dividend": "record_dividend",
        "record-flow": "record_external_flow", "record-cost": "record_cost", "mark": "mark_to_market",
        "record-split": "record_split",
        "record-dividend-receivable": "record_dividend_receivable",
    }
    if args.command in writes:
        payload = read_json(args.input)
        if not isinstance(payload, dict):
            raise ValueError("帳務輸入必須是 JSON 物件")
        return getattr(ledger, writes[args.command])(**payload)
    if args.command == "propose":
        from .agents import AgentCoordinator, OllamaProvider, RecordedProvider
        if args.provider == "recorded":
            if not args.recorded:
                raise ValueError("recorded 模式需要 --recorded 檔案")
            provider = RecordedProvider(args.recorded)
        else:
            if not args.model:
                raise ValueError("ollama 模式需要 --model")
            provider = OllamaProvider(args.model, base_url=args.ollama_url)
        snapshot = read_json(args.snapshot)
        portfolio = ledger.snapshot(args.account)
        decision_at = args.decision_at or datetime.now(timezone.utc).isoformat()
        result = AgentCoordinator(provider, max_position_weight=args.max_position_weight).run(
            snapshot, portfolio,
            decision_at=decision_at, allowed_symbols=args.symbols,
        )
        result["run_id"] = uuid.uuid4().hex
        result["evidence_snapshot"] = snapshot
        result["portfolio_snapshot"] = portfolio
        result["constraints"] = {"allowed_symbols": args.symbols,
                                 "max_position_weight": args.max_position_weight}
        result["account_id"] = args.account
        result["provider_kind"] = args.provider
        result["created_at"] = datetime.now(timezone.utc).isoformat()
        result["source_kind"] = "recorded_replay" if args.provider == "recorded" else "model_inference"
        result["execution"] = "proposal_only"
        result["cost_accounting"] = "尚須以 record-cost 記錄實際模型與資料成本"
        path = data_dir / "proposals" / (result["run_id"] + ".json")
        write_json(path, result)
        return {"saved": str(path), "result": result}
    raise ValueError("未知指令")


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = dispatch(args)
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, sqlite3.Error) as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
