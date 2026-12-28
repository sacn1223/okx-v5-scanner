# OKX Strategy V5-C Top-50 掃描器與持倉 Watchdog

本倉庫是一套 **完全不使用 AI** 的 24/7 監控程式：以 GitHub Actions 每 10 分鐘執行一次，對 OKX USDT 永續合約做唯讀掃描與持倉監看。程式只會讀取帳戶與公開行情，**不會下單、撤單或改單**。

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
- 日誌不會輸出密鑰、簽名或驗證標頭。
- 冷卻與里程碑狀態存在 `state/daemon_state.json`，由 Actions Cache 在每次執行間傳遞，**不會提交到 git**。

## GitHub Actions Secrets 設定

1. 開啟 GitHub 倉庫 → **Settings** → **Secrets and variables** → **Actions**。
2. 新增上述 5 個 Repository secrets。
3. 確認 `.github/workflows/okx-scan.yml` 已在 `main` 上，並允許 Actions 的 `schedule` 與 `workflow_dispatch`。
4. 可到 **Actions** 頁手動執行一次 `OKX V5-C Scan` 做首次驗證。

建議 OKX API Key 只勾選讀取權限，並限制 IP（若你的接收端需要固定來源，請自行在接收端驗證簽章）。

## 本機測試（不需私有金鑰）

```bash
python3 -m pip install -r requirements.txt
python3 -m py_compile scanner.py
python3 scanner.py --dry-run
```

`--dry-run` 會跑完整公開 Top-50 掃描，不讀取 OKX 私有 API，也不發送 Webhook。

## 執行邏輯摘要

- **持倉 Watchdog**：計算每筆持倉相對進場價與交易所 SL 的即時 R 倍數；在 +1.0R / +1.5R / +2.0R、R ≤ -0.65R、缺少交易所 SL、持倉消失、掛單超過 12 小時、以及持倉期間 BTC 1H 波動 ≥ 1.5% 時發送警報（條件冷卻 2 小時；R 里程碑每筆持倉只通知一次）。
- **V5-C 掃描**：當 `未平倉 + 進場掛單 < 3` 時，掃描成交額與價差合格的 Top 50 USDT 加密永續，結合 4H/1H/15m 指標與 OKX Rubik 大戶數據，只對新鮮、未持有、未冷卻、`composite_score >= 65` 的 READY 訊號發送 `NEW_SIGNAL`。
- 排程：`*/10 * * * *`（每 10 分鐘），並以 `okx-v5-scan` 避免重疊執行互相取消。

## 唯讀聲明

此系統是監控與訊號通知工具，不是交易機器人。它不會在 OKX 建立、修改或取消任何委託。任何實際下單都必須由你在 OKX 或其他系統中自行決定與執行。
