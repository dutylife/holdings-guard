# TIDEWISE 持股守門員

盤中持股跌破「支一」、「支二」各用 Telegram 通知一次；收盤站回那條線以上才會重新盯。
漲停被打開（今天碰過漲停、現價又掉下來）也會馬上通知；之後又鎖回漲停超過 30 秒、再被打開會再通知（每檔每天最多 5 次）。鎖漲停時改成每 15 秒看一次。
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

## 支壓查詢機器人（給你和朋友，24 小時秒回）

- `build_table.py` + `levels.yml`：每個交易日收盤後，把全部上市櫃股票＋ETF 的支一／支二／壓一／壓二算好，
  發布到 `table` 分支的 `levels.json`。
- `worker/`：Cloudflare Worker，接 Telegram 訊息、翻這張表回覆；盤中多一行現價、今天最低、有沒有跌破支一又站回。
- 只有主人（`TELEGRAM_CHAT_ID`）和用邀請碼加入的人能查。主人對查詢機器人傳 `設定邀請碼 xxxx`，
  朋友傳 `加入 xxxx`。主人另有 `邀請碼`、`成員`、`移除 名字或ID`、`清除成員`。
- 部署：Secrets 加上 `LEVELS_BOT_TOKEN`、`CLOUDFLARE_API_TOKEN`、`CLOUDFLARE_ACCOUNT_ID`，
  到 Actions →「部署查詢機器人」→ Run workflow。
