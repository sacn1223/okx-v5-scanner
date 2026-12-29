# V5-C / V5-D 參數對照表

預設版本：`config.json` 的 `scanner_version = V5-D`。改回 `V5-C` 即恢復對照組。

放寬參數預設 `apply=shadow`：只記錄與追蹤，不發正式進場訊號。Bug 修正對 V5-D 直接生效。

| 項目 | V5-C | V5-D 正式 | Toggle | 預設模式 |
| --- | --- | --- | --- | --- |
| 策略版本 | V5-C | V5-D | `scanner_version` | live V5-D |
| 正式通知分數 | ≥65 | ≥65 | — | live |
| 分數分級 | HIGH≥75 / STANDARD≥65 / LOW | 85–100 高優先；75–84 優先審查；65–74 一般審查；60–64 觀察；<60 只統計 | — | live |
| 內部原始分 | 直接封頂 100 | 保留未封頂 raw，對外最高 100 | — | live |
| 動能重複加分 | EMA/MACD/RSI 分開累加 | 合併為 momentum 上限 10 | — | live |
| 模式 A 回踩 EMA | 近 6 根都跟最新 EMA20 比 | 每根對照當時 EMA20 | — | live（bugfix） |
| 模式 B 回踩窗口 | 只檢查距今約第 3–4 根突破 | 正式仍用窄窗口；測試看第 2–6 根 | `retest_bars_2_6` | shadow |
| 防追價 | `entry=last`，距離永遠 0 | 現價相對 15M EMA20（B 用回踩價）/ 1H ATR；0.8/1.2/1.5 分級 | — | live（bugfix） |
| 方案選擇 | 先取最高分再看 RR | 先各自算 RR 與必要條件，再從合格方案選最佳 | — | live（bugfix） |
| 模式 C 提前觀察 | 無 | 4H 順勢、1H 可回調、15M 重站 EMA20 | `mode_c` | shadow |
| 1H RSI 做多加分帶 | 42–68 | 正式仍 42–68；放寬 40–72 | `rsi_relaxed` | shadow |
| 1H RSI 做空加分帶 | 32–58 | 正式仍 32–58；放寬 28–60 | `rsi_relaxed` | shadow |
| 15M RSI 回踩 | 多 42 / 空 58 | 正式仍舊值；放寬 40 / 60 | `rsi_relaxed` | shadow |
| RSI>70 或 <30 | 不單獨淘汰，但回踩門檻可能擋下 | 強趨勢不因 RSI 極端單獨淘汰 | `rsi_relaxed` | shadow |
| ADX | <18 視為 chop；<15 或 squeeze 淘汰 | 正式規則同 V5-C；15–18 列入觀察 | `adx_weak_observe` | shadow |
| ADX<18 且 BB 收縮 | 直接淘汰 | 正式仍淘汰；觀察版追蹤，擴張/量增後重算 | `bb_squeeze_watch` | shadow |
| 正式 RR | TP1≥1R 且主目標≥2R；或 TP1≥0.85R、主目標≥2.5R、分數≥70 | 相同，並扣手續費/滑價，必要時估資金費 | — | live |
| 觀察 RR | 無 | TP1≥0.9R 且主目標≥2R | `rr_observe_tier` | shadow |
| 持倉+進場掛單達 3 | 停止掃描 | 繼續掃描與記錄，禁止新進場訊號 | — | live（bugfix） |
| 同幣冷卻 | 120 分鐘 | 正式 120 分鐘；60 分鐘只做對照 | `cooldown_60m` | shadow |
| 同一機會 | 僅靠冷卻 | 冷卻 + fingerprint，需新突破/回踩/結構才再通知 | — | live |
| 過期資料 | 無新鮮度檢查 | K 線過期則禁止進場訊號 | — | live（bugfix） |
| 大戶資料缺失 | 給中性偏支持分數 | 標記 missing，不當成支持證據 | — | live |
| 資金費 | 原始費率 | 依結算週期換算成 8H 比較 | — | live |

每個 toggle 都可獨立開關：`enabled: true/false`，`apply: shadow/live`。在沒有足夠樣本外證據前，不要把放寬條件改成 `live`。
