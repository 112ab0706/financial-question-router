# 財務問題路由器

這個路由器接收財務問題，以及選填的公司與年度。它補入必要的查詢條件，驗證問題改寫，再從原題摘錄各項查詢需求。Jev 根據科目清單與原文條件，逐項選擇數值資料庫或完整財報（RAG）。命令列回傳含整題路徑、各子問題來源及改寫紀錄的 JSON。接入 Python agent 後，可取得查詢回覆與交接紀錄。

## 安裝與設定

需要 Python 3.11 以上。在專案根目錄執行下列指令，並在 `.env` 填入 `OPENAI_API_KEY` 和 `TYPESAFE_API_KEY`。Windows PowerShell 的設定步驟見 [組員協作指南](SHARING.md)。

```bash
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
```

OpenAI 負責查詢條件判斷、改寫與驗證，以及從原文摘錄需求。預設模型與 Jev 來源規劃設定在 [group_a_config.json](group_a_config.json)，數值資料庫的科目範圍取自 [四大財務報表科目清單](database/2025q4_accounting_items.md)。

## 執行範例

以下範例會呼叫模型 API。營收成長使用數值資料庫，收入認列政策查完整財報附註，整題預期回傳 `route: both`。

```bash
.venv/bin/python main_a.py "台積電 2025 年度合併營收相比 2024 年成長多少，同時說明 2025 年財報附註列出的主要收入認列政策。"
```

前端也可用 `--input-json` 傳入 `original_question`、`latest_year`（西元整數）與 `current_company`（公司名稱或代號）。程式只補入必要且原題缺少的條件。[前端 JSON 範例](examples/group_a_frontend_request.json)

| `route` | 意義 |
| --- | --- |
| `database` | 由數值資料庫處理 |
| `full_report` | 由完整財報 agent 處理 |
| `both` | 兩個 agent 各自處理指定的子問題 |
| `clarification` | 需要釐清指標或查詢範圍 |
| `unsupported` | 至少一項需求需要兩個來源以外的資料 |

`source_plan.subquestions` 列出原文片段、來源與分流理由。`preprocessing.question_used` 是採用的題目，`context_resolution` 記錄實際補入的公司和年度。執行失敗時結束碼為 1，分流服務的錯誤會在 JSON 中標示 `status: error` 與 `route: null`。

可用 `--log 路徑` 另外儲存模型呼叫、使用量與費用試算。

## 接入 agent

把查詢函式傳給 `run_question` 的 `database_agent` 和 `full_report_agent`。各 agent 接收自己的 `subquestions` 及 `requirements`，並參照 `contextual_question` 中的完整題意。資料庫 agent 應確認公司、期間及明細在實際資料中可用，回傳 `needs_full_report` 或 `insufficient_data` 時會轉交完整財報。若執行查詢仍缺必要條件，系統會先要求釐清。兩個 agent 的個別回覆可從 `attempts` 讀取。[Python 整合範例](examples/group_a_integration.py)

## 離線測試

```bash
.venv/bin/python -m unittest discover -s tests
```
