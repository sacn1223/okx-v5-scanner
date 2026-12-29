# 策略動物園預先登記

寫下時間：2026-12-29，任何本次動物園回測之前。正式掃描仍是 V5-D。本文件列出的策略全部只做研究，預設不進正式通知。

## 共同規則

- 只用已收盤 K 線。OKX `ts` 是開盤時間，決策時必須 `confirm=1` 且 `open+period <= decision`。
- 成交價是決策後下一根可交易 K 線開盤。
- 成本：來回 taker 0.05%×2 + 滑價 0.02%×2 = 0.14%。有資金費資料時另扣資金費；沒有就標記 missing，不估算。
- 宇宙：固定六幣 BTC、ETH、SOL、XRP、DOGE、BNB USDT 永續。歷史 Top-N 排名不可得，不用今天的名單回填。
- 倉位受 OKX `minSz` / `lotSz` 限制；同時最多 3 個方向性持倉。買入持有與截面組合另外註明。
- 研究折不包含已看過的 OLD_HOLDOUT（2026-12-01 至 2026-12-29）。該段只做最終檢查。
- 壓力測試：滑價 ×1.5、滑價 ×2、費用 +50%。
- 成功標準（必須同時成立）：研究折至少一半平均結果為正；合併 PF ≥ 1.30；合併扣成本後平均為正；日線策略至少 30 筆、較短週期至少 40 筆；滑價 ×2 後合併仍為正；OLD_HOLDOUT 不作為挑選依據，但若檢查為負，不得稱為可升級。
- 多重比較：組合數超過 30 時，單一漂亮結果可能是運氣。只有通過上述全部條件才叫穩健。

日線與 4H 歷史目標從 2024-10-20 起，約兩年。資金費公開歷史先前只回到約三個月；OI 日線公開歷史這次探測約 100 天。資料不夠的策略仍登記，結果必須標成資料不足，不得補假資料。

## 策略與組合

| ID | 類型 | 來源 | 預設規則 | 允許組合 |
| --- | --- | --- | --- | --- |
| S1 | 時間序列動能 | Moskowitz, Ooi, Pedersen, *Time Series Momentum*, JFE 2012. https://doi.org/10.1016/j.jfineco.2011.11.003 | 過去報酬為正做多、為負做空；波動縮放不改變方向 | S1a 日線 365 日；S1b 日線 90 日；S1c 4H 過去 180 根 |
| S2 | Donchian / Turtle | Curtis Faith, *Way of the Turtle*；Original Turtle Rules https://www.vfmdirect.com/info/turtle_trading.pdf | System1：20 日突破，前次突破若為勝則跳過，10 日反向出場，停損 2N。System2：55 日突破，20 日反向出場，停損 2N | S2a System1 日線；S2b System2 日線；S2c System2 改 4H（55/20 根） |
| S3 | 均線趨勢 | Faber 200-day 規則的公開 BTC 覆核，例如 https://thefinancial.ai/backtests/200-day-trend/btc ；Detzel 等均線擇時傳統 | 收盤在均線上做多，跌破平倉；本永續版本跌破後改為空手，不自動翻空，除非組合寫明 | S3a 50 日；S3b 200 日；S3c 50/200 黃金交叉 |
| S4 | 截面動能 | Liu, Tsyvinski, Wu, *Common Risk Factors in Cryptocurrency*, JF 2022. https://doi.org/10.1111/jofi.13119 | 每週依過去報酬排序；做多最強、做空最弱 | S4a 3 週多空；S4b 1 週多空；S4c 3 週只做多第一名 |
| S5 | 資金費 carry | Christin, Routledge, Soska, Zetlin-Jones, *The Crypto Carry Trade*, 2022. https://www.andrew.cmu.edu/user/azj/files/CarryTrade.v1.0.pdf | 資金費為正時，永續空頭收取資金費；本研究只做永續單邊，不做現貨避險，並把價格損益算進去 | S5a 資金費 > 0 做空；S5b 資金費 > 0.01%/8h 做空 |
| S6 | 極端資金費反向 | EdgeOrNot 522 幣測試，門檻先寫死為 ±0.10%/8h。https://edgeornot.com/research/does-extreme-funding-predict-reversals | 資金費 ≥ +0.10% 做空，≤ -0.10% 做多，持有 24h | S6a ±0.10%；S6b ±0.05% |
| S7 | OI / 級聯反轉 | EdgeDepth 級聯定義：短時間大跌且 OI 下降。https://edgedepth.com/blog/cascades-do-not-rebound ；Thanaaya 預先登記失敗案例 https://thanaaya.com/papers/a-test-that-could-say-yes-211ea9e2.pdf | 日線跌幅 ≤ -5% 且 OI 下降 ≥ 3% 後，下一根開盤做多，持有 3 日 | S7a 上述預設；S7b 跌幅 -8% 且 OI -5% |
| S8 | 區間 RSI(2) 回歸 | Connors RSI(2)：https://chartschool.stockcharts.com/table-of-contents/trading-strategies-and-models/trading-strategies/rsi-2 。只在區間狀態交易 | RSI(2)<5 且非趨勢時做多，RSI(2)>95 做空；收盤回到 SMA5 出場。本實作加 2×ATR 災難停損 | S8a RSI 5/95；S8b RSI 10/90 |
| S9 | 波動收縮突破 | Carter TTM Squeeze：https://chartschool.stockcharts.com/table-of-contents/technical-indicators-and-overlays/technical-indicators/ttm-squeeze | BB(20,2) 完全在 KC(20,1.5 ATR) 內為 squeeze；squeeze 解除且動能同向進場；動能連續兩根減弱出場 | S9a 日線；S9b 4H |
| S10 | BTC 領先、山寨落後 | Ssrn 2026：小時領先很弱，regime 收斂較明顯。https://doi.org/10.2139/ssrn.7485359 | BTC 4H 報酬絕對值 ≥ 1% 時，下一根 4H 開盤讓其他五幣跟同方向，持有 1 根 4H | S10a 門檻 1%；S10b 門檻 2% |
| S11 | 星期效應 | Qadan, Aharon, Eichel, *Day of the week effect*, FRL 2019. https://doi.org/10.1016/j.frl.2018.11.012 。後續文獻指效果不穩 | 週一 UTC 開盤做多 BTC，週二開盤平倉 | S11a 只做多週一；S11b 週六日空手、其餘持有 BTC |
| S12 | 高波動異常 | 本倉庫上一輪診斷觀察，現在才預先登記。不是外部論文 | 只在既有 `high_vol_anomaly` 標籤成立時，接受 V5-D-fixed 訊號 | S12a 只做 high_vol；S12b high_vol 且 BTC 4H/1H 同向 |

基準：

- B0：BTC 買入持有，同期扣一次進出成本
- B1：隨機進場，出場規則與 S2b 相同（20 日反向或 2N），用來比較不是靠出場規則本身

## 組合總數

上表策略組合共 31 個，另加 2 個基準。壓力測試是對同一批組合作成本敏感度，不另算新策略。

## 不做的事

- 不在看過結果後改門檻
- 不把 OLD_HOLDOUT 拿來挑冠軍
- 不把任何組合設成 live
- 不因單一組合好看就忽略其他失敗組合
