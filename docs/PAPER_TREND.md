# S1a / S2b 前瞻紙上追蹤

這不是正式掃描，也不會下單。正式策略仍是 V5-D。

## 做什麼

每天用 OKX **公開**日線，依預先登記規則追蹤：

- **S1a**：過去 365 日報酬為正做多、為負做空；下一根日線開盤成交；持有 21 日後平倉。
- **S2b**：Turtle System 2。收盤突破前 55 日高/低後，下一根開盤進場；停損 2N（N = 20 日 ATR）；或收盤跌破/升破前 20 日反向通道後，下一根開盤平倉。

宇宙固定為 BTC、ETH、SOL、XRP、DOGE、BNB 的 USDT 永續。成本與動物園回測相同：來回 taker 0.10% + 滑價 0.04%。若公開資金費歷史涵蓋持倉期間，會再扣資金費；沒有就標記 missing，不估算。

## 不會做的事

- 不下單、不改單、不撤單
- 不呼叫 OKX 私有 API
- 不讀取任何 Secrets
- 不發 Webhook，也不喚醒 AI
- 不寫入餘額、金鑰或帳戶資料
- 不用回測歷史回填帳本。開始日是 **2026-12-29**，只向前追蹤

## 時間

OKX 日線在 **16:00 UTC** 收盤。workflow 排在每天 **00:20 UTC**，此時只使用已經 `confirm=1` 且收盤時間已到的日線。決策後的成交價是下一根日線開盤價；若該開盤價尚未出現，這次不發明價格。

## 帳本

狀態提交到獨立分支 `paper-ledger`：

- `paper/trend_ledger.jsonl`：每筆開倉/平倉一行
- `paper/summary.json`：開始日、未平倉、已平倉筆數、合併勝率、PF、累積淨報酬、MDD、更新時間
- `paper/trend_state.json`：內部狀態，同樣不含帳戶資料

同一天重跑不會重複寫入同一事件。若中間漏跑，會用後來取得的已收盤日線補算；缺 K 線就記 gap，不補假價格。

## 如何啟用

1. 合併這個 PR 到預設分支。排程只會在預設分支上的 workflow 生效。
2. 確認 Actions 允許該 workflow 的 `contents: write`，以便寫入 `paper-ledger`。
3. 之後每天 00:20 UTC 自動跑。也可以在 Actions 頁手動 `workflow_dispatch`。
4. 查看結果：切到 `paper-ledger` 分支，打開 `paper/summary.json`。

本機驗證：

```bash
python3 -m unittest tests.test_paper_trend -v
python3 paper_trend.py
```

本機執行只寫入本機 `paper/`，不會下單。
