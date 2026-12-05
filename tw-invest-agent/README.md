# 台股投資協作台

將行情快照、研究 agent、獨立反證、組合提案和確定性帳本整合為可單獨啟動的服務。目標是用持續累積的真實紀錄，檢驗多 agent 協作是否改善一般投資流程。

這個子專案可以獨立執行，無須執行儲存庫原本的 `main.py`。目前提供研究提案、模擬帳本、外部已成交資料的手動記帳，以及私人唯讀網頁介面。尚未接上任何線上券商服務、真實帳戶或持續排程，也沒有投資績效可供宣稱。

## 既有資產如何接合

| 元件 | 已完成 | 外部接入狀態 |
|---|---|---|
| Panshi 行情 | 按既有 `companies`、`daily_prices`、`ingest_log` schema 寫成唯讀 SQLite adapter；保存來源與時間 | 需要部署環境中的一致資料庫快照；沒有內附市場資料 |
| financial-agent | 延續研究、反證、組合主責的角色分工，重新建立輸入／輸出驗證、有限輪次協作和提案留存 | 可使用已安裝的 Ollama 模型，或重播已錄製 JSON；重播不計作模型推理 |
| 既有台股交易服務 | 提案與帳本已獨立成模組，可供接入 | 需先核對既有服務的 API、模擬／正式模式與成交識別欄位；本版本沒有假設其端點 |
| 統一帳本 | 費稅、現金、持倉、股息應收／付款、拆併股、外部入出金、時間加權報酬 | `paper` 與 `manual_record` 分帳；不呼叫券商 |
| 操作介面 | 淨值、帳面現金、持倉、提案、反證、已記錄成本與帳戶比較 | 本機或私人網路服務；不提供送單、轉帳或網頁帳務寫入 |

Panshi 來源：[panshi-company-market-astrology](https://github.com/weian-nomad/panshi-company-market-astrology)。舊角色設計來源為本儲存庫原有程式。

## 本機啟動

需要 Python 3.11 以上；執行程式只用標準函式庫。

```bash
cd tw-invest-agent
export PYTHONPATH=src
python3 -m tw_invest serve
```

開啟 `http://127.0.0.1:8765`。初次啟動顯示空白帳本，不會填入示範獲利或持倉。

也可安裝套件：

```bash
python3 -m pip install .
tw-invest serve
```

以下 `100000` 只是建立帳面的命令示意，並非真實入金或任何人的試跑金額：

```bash
python3 -m tw_invest init-account agents-paper --cash 100000 --mode paper
python3 -m tw_invest init-account external-records --cash 100000 --mode manual_record
python3 -m tw_invest report agents-paper
```

`--data-dir PATH` 是全域選項，放在子指令前；預設為 `data`，也可設定 `TW_INVEST_DATA_DIR`。帳戶、提案與來源快照均留在本機資料目錄，禁止提交個人執行資料到公開儲存庫。

## 研究流程

先從 Panshi 取得一致快照，再載入需要的標的與日期。以下日期與代碼是指令格式示意；應替換成已核對的研究範圍。

```bash
python3 -m tw_invest market-snapshot \
  --market-db /path/to/panshi-snapshot.db \
  --symbols 2330 2317 \
  --from-date 2026-01-01 --to-date 2026-12-04 \
  --as-of 2026-12-05T00:00:00Z \
  --out data/market-snapshot.json

python3 -m tw_invest propose agents-paper \
  --snapshot data/market-snapshot.json \
  --symbols 2330 2317 \
  --provider ollama --model YOUR_INSTALLED_MODEL \
  --max-position-weight 0.25
```

Ollama 預設位置為 `http://127.0.0.1:11434`；可用 `--ollama-url` 指定自己的服務。本專案不安裝或啟動模型。`--decision-at` 未指定時使用開始研究時的 UTC 時間；手動指定時不能早於快照實際讀取時間、資料可得時間或帳戶事件時間。

一次流程有三個角色：

1. 研究角色根據原始資料提出觀察、證據與失效條件。
2. 反證角色獨立讀相同原始資料，不讀研究角色的結論。
3. 組合主責讀兩者並整合一次，產生目標權重；所有標的加現金必須精確合計為 1。

資料不足可維持不動；無效 JSON、未知證據、未允許標的、未來資料或超額權重會直接失敗，不用空物件繼續。系統不以多數決分配資金，也不無限重試模型。

每次成功研究會保存完整 `evidence_snapshot`、`portfolio_snapshot`、限制條件、三個角色輸出、provider/model、決策時間、提案識別及執行識別。只保存目標配置，不會把提案當作成交。模型與資料實際費用需要另用 `record-cost` 記帳；未知成本不等於零。

### 錄製輸出重播

```bash
python3 -m tw_invest propose agents-paper \
  --snapshot data/market-snapshot.json --symbols 2330 2317 \
  --provider recorded --recorded /path/to/recorded-roles.json
```

錄製檔的最上層為 `research`、`challenge`、`portfolio_owner` 三個物件；欄位定義在 `src/tw_invest/agents.py` 的 `SCHEMAS`。重播會清楚標為 `recorded_replay`，`provider_call_count=3`、`model_call_count=0`。合成測試資料只存在 `tests`，不會作為正式帳戶內容。

## 帳務輸入

帳務指令讀取一個 JSON 物件，欄位與 `Ledger` 對應方法相同。金額、股數、價格和比率以十進位字串提供；時間必須附時區。所有事件依市場時間先後記錄，相同事件 ID 的相同內容可安全重試，內容衝突會拒絕。

| CLI | 對應內容 |
|---|---|
| `record-fill FILE` | `account_id, event_id, symbol, side, quantity, price, fee, tax, executed_at, decision_at, mode`；可附 `price_at` |
| `record-dividend-receivable FILE` | `account_id, event_id, symbol, amount, ex_date, corporate_action_id`；可附 `withholding, prices` |
| `record-dividend FILE` | `account_id, event_id, symbol, amount, paid_at, corporate_action_id`；可附 `withholding` |
| `record-flow FILE` | `account_id, event_id, amount, occurred_at`；有持倉時需當時完整價格，可附 `prices` |
| `record-cost FILE` | `account_id, event_id, amount, occurred_at`；可附 `category` |
| `record-split FILE` | `account_id, event_id, symbol, ratio, effective_at, corporate_action_id` |
| `mark FILE` | `account_id, prices, as_of`；可附 `event_id`，`price_basis` 必須為 `raw` |

`side` 為 `buy` 或 `sell`。`prices` 例如 `{"TEST": "100"}`，必須涵蓋當時全部持倉；`TEST` 是說明用代碼。買賣手續費與稅額由實際明細或明示的模擬假設輸入，程式不推測使用者的券商折扣或適用稅率。

`manual_record` 代表記錄使用者在外部完成的成交，`decision_at` 可為 `null`，不會因此宣稱那筆交易由 AI 決定。`paper` 成交時間及價格時間必須嚴格晚於決策；程式不自動模擬撮合、滑價或市場流動性，因此單靠手動紙上帳本不能宣稱為可信回測。

### 報酬計算

- 淨值包含現金、持倉按最後可得未還原價估值，以及尚未付款的股息淨應收。
- `net_return` 是扣除**已記錄**費稅與系統成本的時間加權報酬，小數 `0.1` 代表 10%，不是年化值。
- 外部入出金不列為投資收益；有持倉的入出金須取得當時完整價格，供報酬分段連乘。
- 股息在除息日先確認淨應收，付款日以同一 `corporate_action_id` 結清，避免付款被當成新增收益。若只有付款資料而缺除息應收，帳務仍可記錄，但 `return_complete=False`、`net_return=None`，畫面不顯示可比較的報酬數字。
- 拆併股同步調整股數和成本，不會把舊行情時間改成新行情；拆股推導價格不能當作當時完整市價來處理入出金。
- `valuation_is_current` 表示對帳本最後事件時間的價格完整性，不保證相對牆上時間仍新鮮。畫面保留估值時點，交易前仍需自己的資料時效規則。

帳戶比較需對齊期間、資金規則與風險。固定配置或定期投入策略可作為事先定義的對照，但不代表全台散戶帳戶平均。本版本尚未自動執行對照策略或產生超額報酬宣稱。

## 資料可追溯範圍

Adapter 以 SQLite `mode=ro` 及 `query_only` 讀取，單次交易建立快照，不建表、不下載、不修改 Panshi 資料。若來源正在使用 WAL，請以 SQLite backup API 或來源服務的備份功能建立一致快照；不能只複製主 `.db` 而忽略 WAL。

Panshi 價格是 `raw`。日層級 ingest log 不等於不可變的逐筆歷史版本；缺原始取得時間時保留未知值。所有輸出均標示 `point_in_time_verified=False`，不得據此宣稱歷史回測沒有前視偏誤。完整公司行動、財報公布時點、交易日曆及成交報告需要各自核對來源。

## 容器與部署

```bash
export TW_INVEST_API_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
docker compose up --build -d
```

Compose 使用獨立的持久資料卷，將介面綁在主機 `127.0.0.1:8765`。需對外存取時，將它放在自己的 HTTPS 反向代理或私人網路之後；API 存取碼至少 16 字元，只透過 Authorization 標頭傳送，前端只保存在分頁記憶體。設定 `0.0.0.0` 監聽而沒有足夠存取碼時，服務會拒絕啟動。

`GET /health` 只回通用健康狀態，不等於券商登入、模型就緒或排程正常。`GET /api/state` 與 `/api/export` 提供目前畫面資料；最多包含最近 20 份提案與每帳戶 120 筆估值，不是完整備份。完整備份應保留整個資料目錄，並用 SQLite backup API 備份正在使用的帳本。

現有交易服務的接入順序詳見 [integration.md](docs/integration.md)。此版本沒有附個人伺服器位置、券商憑證或真實帳戶資料，也沒有啟用排程。

## 驗證

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

測試涵蓋會影響決策、計算或資料存取的邊界，包括未來資料、角色輸出契約、唯讀市場來源、公司行動、入出金與股息時間加權報酬、事件去重、模式隔離、來源保存及 HTTP 存取限制。測試只使用合成資料及模型 HTTP mock，不需要券商、外部模型或個人帳戶。

