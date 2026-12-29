# 復原方式

## 1. 設定切回 V5-C（對照組，不必改程式）

把 `config.json` 改成：

```json
{
  "scanner_version": "V5-C"
}
```

或在執行環境設定 `SCANNER_VERSION=V5-C`。下一次掃描就會走原本 V5-C 評估、滿 3 筆停止掃描、以及 V5-C 通知邏輯。公開日誌仍不會輸出帳戶權益。

單一放寬參數若被改成 `live`，把該 toggle 的 `apply` 改回 `shadow` 或把 `enabled` 設為 `false`。

V5-E 各模組也有獨立開關。預設是 `shadow` 或 `disabled`。若有人把它改成 `live`，把 `config.json` 裡對應的 `v5e.<name>.apply` 改回 `shadow`/`disabled`。正式策略仍由 `scanner_version` 決定，預設 `V5-D`。

## 2. Git revert

若要整包回到升級前：

```bash
git revert <V5-D-merge-commit>
git push origin main
```

或把 `main` 指回升級前的 commit（需有權限，且會改寫歷史，通常不建議）。

升級前基準：`e6ecbba`（V5-C，每 5 分鐘排程）。

## 3. 追蹤資料

訊號追蹤存在 Actions cache 與 `okx-v5-signal-ledger` artifact，不進 git。復原程式不會刪這些 artifact；它們不含帳戶權益或 API 金鑰。
