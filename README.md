# TIDEWISE 持股守門員

盤中持股跌破「支一」、「支二」各用 Telegram 通知一次；收盤站回那條線以上才會重新盯。
支一／支二跟 TIDEWISE UP 用同一套公式（`levels.py`），每天早上用前一天收盤算一次。

- 每個交易日 08:45 由 cron-job.org 叫醒（`workflow_dispatch`），GitHub 排程當備援。
- 持股清單和通知紀錄加密存在 `state.enc`，密碼是 Secrets 的 `HOLDINGS_KEY`；repo 公開也看不到內容。
- 執行紀錄只寫數量和狀態，不寫代號、價格、token。

## Telegram 指令（只聽 `TELEGRAM_CHAT_ID`）

| 傳這個 | 做什麼 |
|---|---|
| `買 3491 100` | 加入持股（股數可以不寫，也可以寫 `2張`） |
| `賣 3491 50` | 賣掉一部分 |
| `賣 3491` | 整檔移除 |
| `持股` | 看清單、現價、支一／支二／壓一／壓二 |
| `2330` 或 `台積` | 只查這檔的支撐壓力，不加入持股；盤中還會說今天有沒有跌破支一又站回 |

一則訊息可以打好幾行，一行一個。盤中 1～2 分鐘內回；盤後大約每 15 分鐘處理一次。

## 需要的 Secrets

`TELEGRAM_TOKEN`、`TELEGRAM_CHAT_ID`、`HOLDINGS_KEY`
