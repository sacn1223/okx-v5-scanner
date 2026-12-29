# 被淘汰訊號追蹤如何跨執行保存

公開倉庫不能把帳戶資料或執行狀態提交進 git。V5-D 採用兩層保存：

1. **GitHub Actions cache**（`okx-v5-state-*`）保存 `state/signal_ledger.jsonl`、follow-up、index、`run_meta.json` 與原本的 daemon state。每次執行用新 key 寫入，並用 restore-keys 取回上一份。
2. **Artifact `okx-v5-signal-ledger`**（保留 90 天）。若 cache 被逐出，下一次執行會下載最近一份未過期 artifact 再繼續追加。

帳本是 append-only JSONL：同一機會 8 小時內去重，不會每次掃描覆寫舊紀錄。後續 1H/2H/4H/8H 結果寫到另一份 follow-up JSONL。同一根 K 若無法判斷先止盈或先止損，記為 `ambiguous`，不算獲利。

這些檔案只含幣種、指標、分數、價位與淘汰原因，不含權益、餘額、API key 或 webhook secret。
