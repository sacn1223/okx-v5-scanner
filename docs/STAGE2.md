# 第二關 AI 接收介面（本倉庫沒有 Stage-2 程式）

第一關仍只發既有 `NEW_SIGNAL` webhook。V5-E 不改正式通知格式。外部 AI 審查器必須自己送出完整決策，本倉庫**不會**用事後行情回推過去沒有紀錄的 AI 決定。

## 第一關送給第二關的欄位

`signal_id`, `coin`, `instId`, `side`, `mode`, `score`, `stage1_score`, `regime`, `market_regime`, `original_entry`, `entry`, `stop`, `sl`, `tp1`, `tp2`, `strategy_version`

## 第二關必須回傳

| 欄位 | 說明 |
| --- | --- |
| `signal_id` | 必須回傳第一關給的同一 ID |
| `coin` | 幣種，例如 `BTC-USDT-SWAP` |
| `side` | `long` 或 `short` |
| `mode` | `A` / `B` / `C` |
| `score` | 第一關分數 |
| `regime` | 當下市場狀態 |
| `original_entry` | 第一關原始進場價 |
| `ai_finish_time` | AI 完成審查的時間 |
| `price_at_reply` | 回覆當下可成交價 |
| `sl` | 原始停損，不可為了過 RR 而縮小 |
| `tp1` | 原始 TP1，不可為了過 RR 而放寬 |
| `tp2` | 原始 TP2 |
| `decision` | `approve` / `reject` / `wait` / `timeout`。`agree` 視為 `approve` 別名 |
| `reason` | 文字原因 |
| `model` | 模型名稱 |
| `model_version` | 模型版本 |

接收函式：`stage2_interface.receive_stage2_decision()`。通過驗證的決策會追加到 `state/stage2_decisions.jsonl`。

## 第二關之後必須重驗

1. 用最新可成交價重算 RR、追價距離與資料新鮮度。
2. 若停損已觸及、TP 已到、資料過期或追價超限，即使 AI 同意也不得當成可執行。
3. 同意、拒絕、等待、逾時要分開追蹤，並做每日/每週比較：第一關全部合格、AI 同意、AI 拒絕、避開的虧損、錯失的獲利、延遲價差、平均 R、最大回撤、通過率、淨收益影響。
4. 禁止把沒有決策紀錄的歷史訊號，用事後價格假裝成 AI 當時的選擇。

過去沒有完整 AI 決策紀錄，因此本次不能回測「AI 當初會怎麼決定」。
