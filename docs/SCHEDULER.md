# 排程延遲與常駐方案比較

GitHub Actions 的 `*/5 * * * *` 只是期望頻率。本倉庫近期成功排程實際間隔大約 32–93 分鐘，遠高於 5 分鐘，也經常超過 10 分鐘異常門檻。

V5-D 已加入：

- 記錄每次實際執行時間與上次成功掃描時間
- 間隔 >10 分鐘標記 `SCAN_GAP_ANOMALY`
- 檢查 15M/1H K 線新鮮度
- 資料過期時禁止發送進場訊號
- workflow `concurrency` + 本機 lock，避免重疊執行與重複通知

以下方案只做比較，**沒有**在本次升級中架設。

| 方案 | 準時性 | 成本 | 維運 | 重複執行風險 | 說明 |
| --- | --- | --- | --- | --- | --- |
| 維持 GitHub Actions | 差，公共 runner 常延遲 | 低 | 低 | 已用 concurrency 降低 | 適合繼續當備援，不適合當唯一 5 分鐘時鐘 |
| 外部 cron（cron-job.org、EasyCron）打 `workflow_dispatch` | 中 | 低 | 低 | 需保留 concurrency | 仍受 Actions 排隊影響，但可比 GitHub schedule 穩 |
| GitHub App / 自架 runner 常駐 | 中高 | 中 | 中 | 需 lock | runner 常駐可減少冷啟動，但仍走 Actions |
| VPS / systemd timer 每 5 分鐘跑 `scanner.py` | 高 | 中 | 中 | 需 lock + 狀態目錄 | 最接近真正 5 分鐘掃描；Secrets 放主機環境變數 |
| 雲端排程（Cloud Scheduler / EventBridge）呼叫小型容器 | 高 | 中 | 中 | 需 lock | 適合之後若要離開 GitHub schedule |

建議：在改用常駐主機或外部排程前，先把 V5-D 的 gap/freshness 日誌跑一段時間。若 10 分鐘異常持續出現，再把執行環境換成 VPS systemd timer 或外部 cron，GitHub Actions 留作手動與備援。無論哪種方案，都維持唯讀 API、Webhook 通知，不下單。
