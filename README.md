# OKX Strategy V5-D Top-50 掃描器與持倉 Watchdog

本倉庫是一套 **第一關完全不使用 AI** 的監控程式：以 GitHub Actions 期望每 5 分鐘執行一次，對 OKX USDT 永續合約做唯讀掃描與持倉監看。預設策略是 **V5-D**；把 `config.json` 的 `scanner_version` 設成 `V5-C` 即可回到對照組。程式只會讀取帳戶與公開行情，**不會下單、撤單或改單**。

第二關 AI 審查仍由既有 Webhook 接收端負責。Stage 1 只做程式評分與通知。

## 安全原則

- 倉庫內 **不得** 寫入任何 API Key、Secret、Passphrase、Webhook URL 或簽章密鑰。
- 下列 5 個值只能放在 GitHub Actions Encrypted Secrets，執行時由環境變數讀取：
  1. `OKX_API_KEY`
  2. `OKX_SECRET_KEY`
  3. `OKX_PASSPHRASE`
  4. `WEBHOOK_URL`
  5. `WEBHOOK_SECRET`
- OKX API Key 請建立為 **只讀（Read）** 權限。
- 對 OKX 僅發送已簽名的 **GET**：`balance`、`positions`、`orders-pending`、`orders-algo-pending`。
- 唯一的 POST 目標是你自己的 `WEBHOOK_URL`，並以 Stripe 風格 HMAC-SHA256 簽章（`X-OKX-Daemon-Signature`）。
- 公開日誌只記錄持倉/掛單數量，**不輸出**帳戶餘額、權益、API 資訊。
- 冷卻、里程碑與訊號追蹤存在 `state/`，由 Actions Cache 與 artifact 在每次執行間傳遞，**不會提交到 git**。

## GitHub Actions Secrets 設定

1. 開啟 GitHub 倉庫 → **Settings** → **Secrets and variables** → **Actions**。
2. 新增上述 5 個 Repository secrets。
3. 確認 `.github/workflows/okx-scan.yml` 已在 `main` 上，並允許 Actions 的 `schedule` 與 `workflow_dispatch`。
4. 可到 **Actions** 頁手動執行一次 `OKX V5-D Scan` 做首次驗證。若只想公開掃描，把 `dry_run` 設為 true。

建議 OKX API Key 只勾選讀取權限，並限制 IP（若你的接收端需要固定來源，請自行在接收端驗證簽章）。

## 本機測試（不需私有金鑰）

```bash
python3 -m pip install -r requirements.txt
python3 -m py_compile scanner.py v5d.py v5e.py tracking.py freshness.py scanner_config.py backtest.py closed_bars.py exits.py
python3 -m unittest discover -s tests -v
python3 scanner.py --dry-run
python3 scanner.py --dry-run --version V5-C
python3 backtest.py
```

`--dry-run` 會跑完整公開 Top-50 掃描，不讀取 OKX 私有 API，也不發送 Webhook。

## 執行邏輯摘要

- **持倉 Watchdog**：計算每筆持倉相對進場價與交易所 SL 的即時 R 倍數；在 +1.0R / +1.5R / +2.0R、R ≤ -0.65R、缺少交易所 SL、持倉消失、掛單超過 12 小時、以及持倉期間 BTC 1H 波動 ≥ 1.5% 時發送警報（條件冷卻 2 小時；R 里程碑每筆持倉只通知一次）。
- **V5-D 掃描**：即使 `未平倉 + 進場掛單 >= 3` 仍繼續掃描與記錄，但滿額期間不發新進場訊號。正式通知仍要求分數 ≥ 65、正式 RR、資料新鮮、未持有、未冷卻、且不是同一機會。
- **觀察模式**：模式 C、放寬 RSI、ADX 15–18、BB 收縮觀察、觀察 RR、60 分鐘冷卻、2–6 根回踩，預設只記錄不發正式進場訊號。
- 排程：`*/5 * * * *`。GitHub schedule 實際可能延遲；超過 10 分鐘未成功掃描會標記異常。詳見 `docs/SCHEDULER.md`。

參數表、追蹤保存方式與復原步驟見 `docs/`。

## 唯讀聲明

此系統是監控與訊號通知工具，不是交易機器人。它不會在 OKX 建立、修改或取消任何委託。任何實際下單都必須由你在 OKX 或其他系統中自行決定與執行。
