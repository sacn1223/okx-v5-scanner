# 第二關 AI 接收介面（本倉庫沒有 Stage-2 程式）

第一關仍只發既有 `NEW_SIGNAL` webhook。V5-E 不改正式通知格式。

## 第一關送給第二關的建議欄位

`signal_id`, `instId`, `side`, `mode`, `stage1_score`, `market_regime`, `entry`, `stop`, `tp1`, `tp2`, `strategy_version`

## 第二關應回傳

`signal_id`, `decision` (`agree|reject|wait|timeout|fail`), `reason`, `model`, `reviewed_at`, `price_at_review`, `strategy_version`

## 第二關需要配合的修改

1. 接收並回傳 `signal_id`。
2. 審查完成後用最新價格重算 RR、追價距離與資料新鮮度，禁止沿用過期進場價。
3. 把同意、拒絕、等待、逾時都寫入可跨日保存的決策紀錄。
4. 不要用事後行情回推過去沒有紀錄的 AI 決定。
5. 每日/每週用同一批原始候選比較：第一關全部合格、AI 同意、AI 拒絕、避開的虧損、錯失的獲利、延遲價差、平均 R、最大回撤、通過率、淨收益影響。

過去沒有完整 AI 決策紀錄，因此本次不能回測「AI 當初會怎麼決定」。
