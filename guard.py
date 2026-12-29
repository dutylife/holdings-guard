# -*- coding: utf-8 -*-
"""TIDEWISE 持股守門員

盤中持股第一次跌破「支二」就用 Telegram 通知一次；收盤站回支二以上才重新盯。
支一／支二跟 TIDEWISE UP 同一套公式（levels.py），每天早上用昨天收盤算一次。

持股清單、通知紀錄都加密存在 state.enc（密碼＝Secrets 的 HOLDINGS_KEY），
所以 repo 是公開的也看不到你的持股。執行紀錄（log）只寫數量和狀態，不寫代號、價格。

Telegram 指令（只聽 TELEGRAM_CHAT_ID 這個人）：
  買 3491 100    賣 3491 50    賣 3491    持股    說明
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Decimal

import pandas as pd
import requests
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

import flows
import levels
import watch as W
import preopen

TW = timezone(timedelta(hours=8))
ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(ROOT, 'state.enc')
SALT_FILE = os.path.join(ROOT, 'salt.txt')
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) TIDEWISE-guard/1.0',
      'Accept': 'application/json, */*'}

# 台股休市（不含週六日），臺灣證券交易所 115／116 年開休市表。之後的年份：
# 平日一律當交易日，但 09:20 還沒有任何成交就當作休市、收工。
HOLIDAYS = {
    '2026-01-01', '2026-02-12', '2026-02-13', '2026-02-16', '2026-02-17', '2026-02-18', '2026-02-19',
    '2026-02-20', '2026-02-27', '2026-04-03', '2026-04-06', '2026-05-01', '2026-06-19', '2026-09-25',
    '2026-09-28', '2026-10-09', '2026-10-26', '2026-12-25',
    '2027-01-01', '2027-02-02', '2027-02-03', '2027-02-04', '2027-02-05', '2027-02-08', '2027-02-09',
    '2027-02-10', '2027-03-01', '2027-04-05', '2027-04-06', '2027-04-30', '2027-06-09', '2027-09-15',
    '2027-09-28', '2027-10-11', '2027-10-25', '2027-12-24', '2027-12-31',
}

WAKE = (8, 30)        # 08:30 以後被叫起來才開工（cron-job.org 08:45 叫）
OPEN = (9, 0)
END = (13, 36)        # 13:30 收盤，多等幾分鐘拿最後一筆
QUOTE_EVERY = 60      # 每 60 秒看一次報價
HOT_EVERY = 15        # 有持股鎖漲停時，改成每 15 秒看一次（漲停一打開就能快點通知）
RELOCK_SECS = 30      # 打開後要再鎖住超過 30 秒，之後又打開才會再通知
MAX_LU_ALERTS = 5     # 漲停打開每檔每天最多通知幾次
TABLE_KICK = (14, 5)  # 收盤後這個時間叫「全市場支撐壓力表」（levels.yml）
FLOWS_FROM = (14, 30)  # 三大法人：證交所大約 14:30～15:00 公布，這時候開始每 2 分鐘看一次
FLOWS_NO_FUT = (15, 40)  # 過了這時間期交所還沒公布台指期，就先發現貨的部分
FLOWS_UNTIL = (16, 30)  # 等到這時間還沒公布就收工（之後每 15 分鐘的排程會再補）
FLOWS_LAST = (20, 0)  # 排程補發最晚到這時間
FLOWS_EVERY = 120
WATCH_INST_FROM = (15, 30)    # 盯盤：投信轉賣（證交所 T86 大約 15:00～16:30 公布）
WATCH_INST_UNTIL = (18, 0)
WATCH_MARGIN_FROM = (21, 30)  # 盯盤：融資（證交所大約 21:00 後公布）
# 收盤後的出場提醒（12/09 回測 2,954 個 ▲：這兩條加上跌破支二，平均少虧最多、抱最短）
REARM_SECS = 300      # 跌破通知過的線：現價站回那條線上面 5 分鐘，之後又跌破就再通知
MAX_REBREAK = 3       # 同一條線一天最多再通知幾次
BIG_VOL = 2.0         # 🟠 爆量收黑：今天量 ≥ 前 20 日均量 2 倍、收黑、而且比買進那天收盤高 → 先賣一半
WAIT_DAYS = 5         # ⏳ 買進後的最高點之後，連續 5 個交易日沒創新高 → 考慮抽出資金
SUFFIX = {'TW': '.TW', 'TWO': '.TWO'}
MARKET_NAME = {'TW': '上市', 'TWO': '上櫃'}

TOKEN = os.environ.get('TELEGRAM_TOKEN', '').strip()
CHAT = os.environ.get('TELEGRAM_CHAT_ID', '').strip()
KEY = os.environ.get('HOLDINGS_KEY', '')
EVENT = os.environ.get('GITHUB_EVENT_NAME', 'manual')


# ───────────────────────── 小工具 ─────────────────────────
def now_tw():
    return datetime.now(TW)


def hm(t):
    return (t.hour, t.minute)


def log(msg):
    """公開 repo 的 log 誰都看得到：這裡只寫狀態，不寫代號、價格、token。"""
    print(now_tw().strftime('%H:%M:%S'), msg, flush=True)


def is_trading_day(d):
    return d.weekday() < 5 and d.isoformat() not in HOLIDAYS


def prev_trading_day(d):
    p = d - timedelta(days=1)
    while not is_trading_day(p):
        p -= timedelta(days=1)
    return p


def next_trading_day(d):
    p = d + timedelta(days=1)
    while not is_trading_day(p):
        p += timedelta(days=1)
    return p


def fmt(v):
    """價位顯示：整數不帶小數，其他最多兩位。"""
    if v is None:
        return '—'
    v = float(v)
    if abs(v - round(v)) < 1e-6:
        return f'{v:,.0f}'
    return f'{v:,.2f}'.rstrip('0').rstrip('.')


def md(iso):
    return f'{int(iso[5:7])}/{int(iso[8:10])}'


# ───────────────────────── Telegram ─────────────────────────
class Telegram:
    def __init__(self, token, chat):
        self.base = f'https://api.telegram.org/bot{token}/'
        self.chat = str(chat)

    def call(self, method, wait=20, **params):
        try:
            r = requests.post(self.base + method, json=params, timeout=wait)
            data = r.json()
            if not data.get('ok'):
                log(f'Telegram {method} 被拒絕（HTTP {r.status_code}）')
                return None
            return data.get('result')
        except Exception as e:      # 不印錯誤內容：裡面可能有含 token 的網址
            log(f'Telegram {method} 連不上（{type(e).__name__}）')
            return None

    def send(self, text, silent=False):
        return self.call('sendMessage', chat_id=self.chat, text=text,
                         disable_notification=bool(silent), disable_web_page_preview=True)

    def send_html(self, text, silent=False):
        return self.call('sendMessage', chat_id=self.chat, text=text, parse_mode='HTML',
                         disable_notification=bool(silent), disable_web_page_preview=True)

    def updates(self, offset, wait=0):
        return self.call('getUpdates', wait=wait + 15, offset=offset, timeout=wait,
                         allowed_updates=['message']) or []


# ───────────────────────── 加密存檔 ─────────────────────────
def new_state():
    return {'v': 1, 'holdings': {}, 'levels': {}, 'levels_for': '', 'alerts': {},
            'tg_offset': 0, 'done': '', 'done_at': 0, 'hello': '', 'warned': ''}


def git_push():
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        return True
    subprocess.run(['git', 'add', 'state.enc'], cwd=ROOT, capture_output=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'update'], cwd=ROOT, capture_output=True)
    for _ in range(3):
        if subprocess.run(['git', 'push', '-q'], cwd=ROOT, capture_output=True).returncode == 0:
            return True
        subprocess.run(['git', 'pull', '--rebase', '-q'], cwd=ROOT, capture_output=True)
        time.sleep(3)
    log('存檔推不上 GitHub（git push 失敗）')
    return False


class Store:
    def __init__(self, key):
        salt = base64.b64decode(open(SALT_FILE, encoding='utf-8').read().strip())
        kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=390000)
        self.f = Fernet(base64.urlsafe_b64encode(kdf.derive(key.encode('utf-8'))))
        self.st = new_state()
        self.key_changed = False
        if os.path.exists(STATE_FILE):
            try:
                self.st.update(json.loads(self.f.decrypt(open(STATE_FILE, 'rb').read()).decode('utf-8')))
            except (InvalidToken, ValueError):
                self.key_changed = True
        old = self.st.pop('alert', None)            # 舊版只記支二 → 新版支一、支二分開記
        for code, al in (old or {}).items():
            self.st['alerts'].setdefault(code, {})['s2'] = al
        self._saved = self._dump()

    def _dump(self):
        return json.dumps(self.st, ensure_ascii=False, sort_keys=True)

    def save(self):
        s = self._dump()
        if s == self._saved and not self.key_changed:
            return False
        with open(STATE_FILE, 'wb') as fh:
            fh.write(self.f.encrypt(s.encode('utf-8')))
        self._saved = s
        self.key_changed = False
        git_push()
        return True


# ───────────────────────── 行情 ─────────────────────────
def yahoo_chart(symbol, params):
    """回傳 chart.result[0]；查無此代號回 None；連線問題丟 RuntimeError（不帶網址）。"""
    last = 'unknown'
    for host in ('query1', 'query2'):
        try:
            r = requests.get(f'https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}',
                             params=params, headers=UA, timeout=12)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            res = (r.json().get('chart') or {}).get('result')
            return res[0] if res else None
        except Exception as e:
            last = type(e).__name__
    raise RuntimeError(last)


def daily_bars(code, market, before):
    """一年日 K（跟 TIDEWISE UP 一樣用 Yahoo 1y），只留 before 這天之前的 K 棒。"""
    res = yahoo_chart(code + SUFFIX[market], {'range': '1y', 'interval': '1d'})
    if not res:
        return None
    ts = res.get('timestamp') or []
    q = (res.get('indicators') or {}).get('quote', [{}])[0]
    rows = []
    for i, stamp in enumerate(ts):
        vals = {k: (q.get(k) or [None] * len(ts))[i] for k in ('open', 'high', 'low', 'close')}
        if any(vals[k] is None for k in vals):
            continue
        d = datetime.fromtimestamp(stamp, TW).date()
        if d >= before:
            continue
        vol = (q.get('volume') or [None] * len(ts))[i]
        rows.append({'date': d.isoformat(), **vals, 'volume': float(vol or 0)})
    return pd.DataFrame(rows) if rows else None


# ── 即時報價：證交所 MIS（約 5 秒更新）。Yahoo 的台股報價固定晚 20 分鐘（12/10 實測），只當備援。
MIS_URL = 'https://mis.twse.com.tw/stock/api/getStockInfo.jsp'
_MIS = {'s': None, 'cache': {}, 'at': 0.0}


def _mis_num(x):
    try:
        v = float(str(x).split('_')[0])
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def ytw_quotes(items):
    """Yahoo 奇摩股市（台灣站）即時報價：延遲 0，一次可問很多檔。[(代號, 市場)] → {代號: 報價}。"""
    import requests
    out = {}
    for k in range(0, len(items), 30):
        syms = ','.join(f'{c}.{m}' for c, m in items[k:k + 30])
        try:
            r = requests.get('https://tw.stock.yahoo.com/_td-stock/api/resource/StockServices.stockList;symbols='
                             + syms, headers={'User-Agent': 'Mozilla/5.0'}, timeout=10)
            arr = r.json()
        except Exception:
            continue
        for x in arr if isinstance(arr, list) else []:
            def raw(key):
                v = x.get(key)
                v = v.get('raw') if isinstance(v, dict) else v
                try:
                    v = float(v)
                except (TypeError, ValueError):
                    return None
                return v if v > 0 else None
            code = str(x.get('systexId') or str(x.get('symbol') or '').split('.')[0])
            try:
                day = datetime.fromisoformat(str(x.get('regularMarketTime')).replace('Z', '+00:00')).astimezone(TW).date()
            except ValueError:
                continue
            price, low = raw('price'), raw('regularMarketDayLow')
            if code and price and low:
                out[code] = {'price': price, 'low': low, 'high': raw('regularMarketDayHigh'),
                             'prev': raw('regularMarketPreviousClose'), 'day': day, 'limit_up': raw('limitUpPrice'),
                             'src': 'ytw'}
    return out


def live_quotes(items, replace=True):
    """先 Yahoo 奇摩即時，沒拿到的再問證交所 MIS。"""
    out = ytw_quotes(items)
    rest = [(c, m) for c, m in items if c not in out]
    if rest:
        out.update(mis_quotes(rest, replace=False))
    if replace:
        _MIS['cache'], _MIS['at'] = dict(out), time.time()
    else:
        _MIS['cache'].update(out)
    return out


def mis_quotes(items, replace=True):
    """[(代號, 市場)] → {代號: 報價}；一次問完全部持股。失敗回 {}（之後改用 Yahoo）。
    replace=False：只補進快取（查單一檔時用），不動「全部持股」那份的時間。"""
    import requests
    if not items:
        return {}
    if _MIS['s'] is None:
        s = requests.Session()
        s.headers['User-Agent'] = 'Mozilla/5.0'
        try:
            s.get('https://mis.twse.com.tw/stock/index.jsp', timeout=10)
        except Exception:
            pass
        _MIS['s'] = s
    out = {}
    for k in range(0, len(items), 40):
        chans = '|'.join(f"{'otc' if m == 'TWO' else 'tse'}_{c}.tw" for c, m in items[k:k + 40])
        try:
            r = _MIS['s'].get(MIS_URL, params={'ex_ch': chans, 'json': '1', 'delay': '0',
                                               '_': int(time.time() * 1000)}, timeout=10)
            arr = r.json().get('msgArray') or []
        except Exception:
            _MIS['s'] = None
            continue
        for x in arr:
            code = str(x.get('c') or '')
            d = str(x.get('d') or '')
            try:
                day = datetime.strptime(d, '%Y%m%d').date()
            except ValueError:
                continue
            low, high = _mis_num(x.get('l')), _mis_num(x.get('h'))
            price = (_mis_num(x.get('z')) or _mis_num(x.get('pz')) or _mis_num(x.get('b'))
                     or _mis_num(x.get('a')))          # 兩次撮合之間沒成交價：用買賣價，不用開盤價
            if code and price and low:
                out[code] = {'price': price, 'low': low, 'high': high, 'prev': _mis_num(x.get('y')), 'day': day,
                             'limit_up': _mis_num(x.get('u')), 'src': 'mis', 'time': x.get('t')}
    if replace:
        _MIS['cache'], _MIS['at'] = dict(out), time.time()
    else:
        _MIS['cache'].update(out)
    return out


def quote(code, market):
    """盤中報價：現價、今天最低、資料日期。先用剛抓的證交所即時報價；沒有才問 Yahoo（晚 20 分鐘）。"""
    q = _MIS['cache'].get(code) if time.time() - _MIS['at'] < 30 else None
    if q is None:
        q = live_quotes([(code, market)], replace=False).get(code)
    if q:
        return q
    return quote_yahoo(code, market)


def quote_yahoo(code, market):
    """盤中報價（Yahoo，台股晚 20 分鐘）：現價、今天最低、資料日期。"""
    res = yahoo_chart(code + SUFFIX[market], {'range': '1d', 'interval': '1m'})
    if not res:
        return None
    meta = res.get('meta') or {}
    q = (res.get('indicators') or {}).get('quote', [{}])[0]
    lows = [x for x in (q.get('low') or []) if x is not None and x > 0]
    closes = [x for x in (q.get('close') or []) if x is not None and x > 0]
    highs = [x for x in (q.get('high') or []) if x is not None and x > 0]
    price = meta.get('regularMarketPrice') or (closes[-1] if closes else None)
    low = meta.get('regularMarketDayLow') or None
    if lows:
        low = min(lows + ([low] if low else []))
    high = meta.get('regularMarketDayHigh') or None
    if highs:
        high = max(highs + ([high] if high else []))
    prev = meta.get('chartPreviousClose') or meta.get('previousClose') or meta.get('regularMarketPreviousClose')
    stamp = meta.get('regularMarketTime')
    day = datetime.fromtimestamp(stamp, TW).date() if stamp else None
    return {'price': price, 'low': low, 'high': high, 'prev': prev, 'day': day}


def tick_size(p, etf=False):
    """台股升降單位（股票／ETF）。"""
    if etf:
        return Decimal('0.01') if p < 50 else Decimal('0.05')
    for bound, t in ((10, '0.01'), (50, '0.05'), (100, '0.1'), (500, '0.5'), (1000, '1')):
        if p < bound:
            return Decimal(t)
    return Decimal('5')


def limit_up(prev, etf=False):
    """漲停價＝昨收 × 1.1，往下取到合法的升降單位。"""
    raw = Decimal(str(prev)) * Decimal('1.1')
    t = tick_size(raw, etf)
    return float((raw / t).to_integral_value(rounding=ROUND_FLOOR) * t)


_LISTS = None


def stock_lists():
    """代號 → (名稱, 市場)。證交所、櫃買中心公司基本資料（跟 TIDEWISE UP 同來源）。"""
    global _LISTS
    if _LISTS is not None:
        return _LISTS
    out = {}
    for market, url in (('TW', 'https://openapi.twse.com.tw/v1/opendata/t187ap03_L'),
                        ('TWO', 'https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O')):
        got, err = 0, None
        for wait in (0, 5, 15):                 # 12/18 櫃買中心一次抓不到，整個上櫃就從查詢表消失：多試兩次
            if wait:
                time.sleep(wait)
            try:
                r = requests.get(url, headers=UA, timeout=20)
                r.raise_for_status()
                for rec in r.json():
                    code = next((str(rec[k]).strip() for k in ('公司代號', 'SecuritiesCompanyCode', 'CompanyCode', 'Code')
                                 if rec.get(k)), '')
                    name = next((str(rec[k]).strip() for k in ('公司簡稱', 'CompanyAbbreviation', 'CompanyShortName',
                                                                 '公司名稱', 'CompanyName') if rec.get(k)), '')
                    if code and name:
                        out.setdefault(code, (name, market))
                        got += 1
                if got:
                    break
            except Exception as e:
                err = e
        if not got:
            log(f'公司名單（{MARKET_NAME[market]}）抓不到（{type(err).__name__ if err else "空的"}），改用證交所 ISIN 名單')
            for code, name in isin_list(market).items():
                out.setdefault(code, (name, market))
    _LISTS = out
    return out


def isin_list(market):
    """備用名單：證交所「有價證券代號」頁（上市 strMode=2、上櫃 strMode=4），只取 4 碼的股票。"""
    mode = {'TW': 2, 'TWO': 4}[market]
    for wait in (0, 5, 15):
        if wait:
            time.sleep(wait)
        try:
            r = requests.get(f'https://isin.twse.com.tw/isin/C_public.jsp?strMode={mode}', headers=UA, timeout=30)
            r.raise_for_status()
            text = r.content.decode('cp950', errors='replace')
            rows = re.findall(r'<td[^>]*>(\d{4})\u3000([^<]+?)</td>', text)
            out = {c: n.strip() for c, n in rows}
            if out:
                return out
        except Exception:
            continue
    log(f'ISIN 名單（{MARKET_NAME[market]}）也抓不到')
    return {}


def find_stock(token):
    """「3491」或「昇達科」→ [(代號, 名稱, 市場)]；找不到回 []，多筆回多筆。"""
    t = token.strip().upper()
    lists = stock_lists()
    if t in lists:
        return [(t, *lists[t])]
    if re.fullmatch(r'\d{4,6}[A-Z]?', t):
        for market in ('TW', 'TWO'):        # 名單沒有（ETF、名單抓不到）：直接問 Yahoo
            try:
                if yahoo_chart(t + SUFFIX[market], {'range': '5d', 'interval': '1d'}):
                    return [(t, t, market)]
            except RuntimeError:
                pass
        return []
    exact = [(c, n, m) for c, (n, m) in lists.items() if n == token.strip()]
    if exact:
        return exact
    return [(c, n, m) for c, (n, m) in lists.items() if token.strip() in n][:6]


def status_line(lv, q):
    """盤中一句話：今天最低、現價 跟 昨天收盤算的支撐壓力 比。"""
    s1, s2, r1, r2 = lv.get('s1'), lv.get('s2'), lv.get('r1'), lv.get('r2')
    low, p = q.get('low'), q.get('price')
    if not low or not p:
        return None
    if s1 is not None and low < s1:
        if p >= s1:
            return '✅ 今天曾跌破支一，現價已站回支一上面 → 支一有撐'
        if s2 is not None and low < s2:
            return '↩️ 今天跌破支二後拉回，但還在支一下面' if p >= s2 else '🔴 現價在支二下面'
        return '🟡 現價在支一下面（還在支二上面）'
    if r2 is not None and p > r2:
        return '📈 現價站上壓二'
    if r1 is not None and p > r1:
        return '📈 現價站上壓一'
    return '今天還沒碰到支一'


def kick_table():
    """用這次執行自帶的 GITHUB_TOKEN 叫 levels.yml，cron-job.org 就不用再設第二個排程。"""
    return _dispatch('levels.yml', {}, '全市場支撐壓力表')


def kick_flows():
    """收盤後另外叫一次守門員專門等三大法人（這次的執行到 15:00 會超過 GitHub 6 小時上限）。"""
    return _dispatch('guard.yml', {'flows': 'true'}, '三大法人')


def _dispatch(workflow, inputs, what):
    token = os.environ.get('GITHUB_TOKEN', '')
    repo = os.environ.get('GITHUB_REPOSITORY', '')
    if not token or not repo:
        log(f'沒有 GITHUB_TOKEN，跳過叫{what}')
        return False
    try:
        r = requests.post(f'https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches',
                          json={'ref': 'main', 'inputs': inputs}, timeout=20,
                          headers={'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json',
                                   'X-GitHub-Api-Version': '2022-11-28'})
        ok = r.status_code == 204
        log(f'已叫{what}' if ok else f'叫{what}失敗（HTTP {r.status_code}）')
        return ok
    except Exception as e:
        log(f'叫{what}失敗（{type(e).__name__}）')
        return False


# ───────────────────────── 守門員本體 ─────────────────────────
class Guard:
    def __init__(self, store, tg):
        self.store = store
        self.st = store.st
        self.tg = tg
        self.hot = set()           # 現在鎖漲停的持股

    # ---- 支撐壓力 ----
    def calc_levels(self, code, before, market=None):
        market = market or self.st['holdings'][code]['market']
        bars = daily_bars(code, market, before)
        return levels.compute_levels(bars) if bars is not None else None

    def refresh_levels(self, today):
        """早上：先看昨天收盤有沒有站回支一／支二（解除通知），再用昨天收盤算今天的價位。"""
        failed = []
        for code in list(self.st['holdings']):
            try:
                lv = self.calc_levels(code, today)
            except RuntimeError:
                lv = None
            if not lv:
                failed.append(code)
                continue
            al = self.st['alerts'].get(code) or {}
            for key, rec in list(al.items()):        # 收盤站回那條線：那條線重新開始盯
                if lv['asof'] >= rec['date'] and lv['close'] >= rec['level']:
                    al.pop(key, None)
            if not al:
                self.st['alerts'].pop(code, None)
            self.st['levels'][code] = lv
        self.st['levels_for'] = today.isoformat()
        return failed

    # ---- Telegram 指令 ----
    def handle_updates(self, wait=0):
        t0 = time.time()
        ups = self.tg.updates(self.st['tg_offset'], wait)
        if wait and not ups and time.time() - t0 < 2:
            time.sleep(min(wait, 10))          # Telegram 連不上時別狂打
        handled = others = 0
        for u in ups:
            self.st['tg_offset'] = max(self.st['tg_offset'], int(u.get('update_id', 0)) + 1)
            msg = u.get('message') or {}
            chat = str((msg.get('chat') or {}).get('id', ''))
            if chat != CHAT:                 # 只聽主人的
                others += 1
                continue
            text = (msg.get('text') or '').strip()
            lines = [x.strip() for x in text.splitlines() if x.strip()]
            for line in lines[:30]:            # 一則訊息可以好幾行：一行一個指令
                self.command(line)
                handled += 1
        if ups:
            self.store.save()               # 馬上存，避免同一個指令做兩次
        if ups or not wait:
            log(f'Telegram 新訊息 {len(ups)} 則，處理 {handled} 個指令'
                + (f'（{others} 則不是 TELEGRAM_CHAT_ID 傳的，略過）' if others else ''))
        return handled

    def command(self, text):
        t = text.replace('　', ' ').translate(str.maketrans('０１２３４５６７８９，', '0123456789,')).strip()
        if t.startswith('/'):
            t = t[1:]
        m = re.match(r'^(買進日|買入日|進場日)\s*(\S+)\s+(\d{1,2})\s*[/／\-.月]\s*(\d{1,2})日?\s*$', t)
        if m:
            return self.cmd_since(m.group(2), int(m.group(3)), int(m.group(4)))
        m = re.match(r'^(買進|買入|買|加入|加)\s*(\S+)(?:\s+([\d,]+)\s*(張|股)?)?\s*$', t)
        if m:
            return self.cmd_buy(m.group(2), self._shares(m.group(3), m.group(4)))
        m = re.match(r'^(賣出|賣掉|賣|移除|刪除|刪)\s*(\S+)(?:\s+([\d,]+)\s*(張|股)?)?\s*$', t)
        if m:
            return self.cmd_sell(m.group(2), self._shares(m.group(3), m.group(4)))
        if t in ('持股', '清單', 'list'):
            return self.cmd_list()
        m = re.match(r'^(休息|停工|放假)\s*(今天|明天)?\s*$', t)
        if m:
            return self.cmd_rest(m.group(2))
        if t in ('上班', '開工', '復工', '回來上班'):
            return self.cmd_back()
        if t in ('盯', '盯盤', '盯哪些'):
            return self.cmd_watch_list()
        m = re.match(r'^(不盯|取消盯|別盯)\s*(\S+)\s*$', t)
        if m:
            return self.cmd_unwatch(m.group(2))
        m = re.match(r'^盯\s+(.+)$', t)
        if m:
            return self.cmd_watch(m.group(1))
        if t.lower() in ('說明', 'help', 'start', '?', '？', '指令'):
            return self.tg.send(HELP)
        m = re.match(r'^(查詢|查|看)?\s*(\S+)$', t)
        if m:                                   # 只打代號或名稱：查支撐壓力，不加入持股
            return self.cmd_query(m.group(2))
        return self.tg.send(HELP)

    @staticmethod
    def _shares(num, unit):
        if not num:
            return None
        n = int(num.replace(',', ''))
        return n * 1000 if unit == '張' else n

    def _pick(self, token):
        hits = find_stock(token)
        if not hits:
            self.tg.send(f'找不到「{token}」，請用股票代號，例如：買 3491 100')
            return None
        if len(hits) > 1:
            self.tg.send('有好幾檔符合，請改用代號：\n' + '\n'.join(f'{c} {n}' for c, n, _ in hits))
            return None
        return hits[0]

    # ---------- 休息／上班（12/23：停工跟發報分開）----------
    def rest_day(self, today):
        """今天是不是休息日：Telegram「休息」、repo 裡的 rest.txt 或變數 GUARD_REST（YYYY-MM-DD）。"""
        iso = today.isoformat()
        days = {x.strip() for x in os.environ.get('GUARD_REST', '').split(',') if x.strip()}
        try:                                    # rest.txt：一行一個日期（Claude 幫忙排休用）
            with open(os.path.join(ROOT, 'rest.txt'), encoding='utf-8') as f:
                days |= {x.split('#')[0].strip() for x in f}
        except OSError:
            pass
        return self.st.get('rest') == iso or iso in days

    def cmd_rest(self, which=None):
        n = now_tw()
        d = n.date()
        if which == '明天' or not is_trading_day(d) or hm(n) >= END:
            d = next_trading_day(d)
        self.st['rest'] = d.isoformat()
        self.store.save()
        return self.tg.send(f'好，{d.month}/{d.day} 休息：不盯持股、不盯盤。\n'
                            '開盤前提醒、收盤後三大法人照發；查詢、買賣指令照常。\n'
                            '要提早回來傳「上班」。')

    def cmd_back(self):
        was = self.st.get('rest')
        self.st['rest'] = ''
        self.store.save()
        n = now_tw()
        if is_trading_day(n.date()) and WAKE <= hm(n) < END and was == n.date().isoformat():
            return self.tg.send('收到，回來上班：下一次排程（15 分鐘內）就開始盯。')
        return self.tg.send('收到，照常上班。')

    def cmd_buy(self, token, shares):
        hit = self._pick(token)
        if not hit:
            return
        code, name, market = hit
        h = self.st['holdings'].get(code)
        if h:
            if shares:
                h['shares'] = (h.get('shares') or 0) + shares
            head = f'已更新 {code} {h["name"]}'
        else:
            self.st['holdings'][code] = h = {'name': name, 'market': market, 'shares': shares,
                                             'since': now_tw().date().isoformat()}
            head = f'已加入 {code} {name}（買進日 {md(h["since"])}）'
        lv = self._fresh_levels(code)
        lines = [head + (f'｜{h["shares"]:,} 股' if h.get('shares') else '')]
        if lv:
            self.st['levels'][code] = lv
            lines.append(f'支一 {fmt(lv["s1"])}　支二 {fmt(lv["s2"])}（依 {md(lv["asof"])} 收盤）')
            lines.append('盤中跌破支一、支二會各通知你一次；收盤後會看🟠爆量收黑、⏳5天沒創新高。')
        else:
            lines.append('現在抓不到它的日 K，明天早上開工會再算支撐。')
        self.tg.send('\n'.join(lines))

    def cmd_sell(self, token, shares):
        t = token.strip().upper()
        code = t if t in self.st['holdings'] else next(
            (c for c, h in self.st['holdings'].items() if h['name'] == token.strip()), None)
        if not code:
            return self.tg.send(f'持股裡沒有「{token}」。傳「持股」可以看清單。')
        h = self.st['holdings'][code]
        if shares and not h.get('shares'):
            return self.tg.send(f'{code} {h["name"]} 沒有記股數，先繼續盯。\n'
                                f'要整檔移除請傳「賣 {code}」。')
        if shares and shares < h['shares']:
            h['shares'] -= shares
            return self.tg.send(f'已更新 {code} {h["name"]}｜剩 {h["shares"]:,} 股，繼續盯。')
        self.st['holdings'].pop(code, None)
        self.st['levels'].pop(code, None)
        self.st['alerts'].pop(code, None)
        self.tg.send(f'已移除 {code} {h["name"]}，不再盯。')

    def cmd_since(self, token, month, day):
        t = token.strip().upper()
        code = t if t in self.st['holdings'] else next(
            (c for c, h in self.st['holdings'].items() if h['name'] == token.strip()), None)
        if not code:
            return self.tg.send(f'持股裡沒有「{token}」。先傳「買 {token}」加入。')
        today = now_tw().date()
        try:
            d = today.replace(month=month, day=day)
        except ValueError:
            return self.tg.send('日期看不懂，請用「買進日 3661 12/3」這樣的寫法。')
        if d > today:
            d = d.replace(year=d.year - 1)
        h = self.st['holdings'][code]
        h['since'] = d.isoformat()
        for k in ('since_auto', 'orange', 'wait_peak'):
            h.pop(k, None)
        self.tg.send(f'已設定 {code} {h["name"]} 買進日 {md(h["since"])}。\n收盤後的🟠爆量收黑、⏳{WAIT_DAYS}天沒創新高從這天開始算。')

    def close_check(self, today):
        """收盤後（14:05）看每檔持股的日 K：
        🟠 爆量收黑：量 ≥ 前 20 日均量 2 倍、收盤低於開盤、而且還比買進那天收盤高 → 回測是先賣一半
        ⏳ 買進後的最高點之後，連續 WAIT_DAYS 個交易日沒創新高 → 回測是抽出資金
        兩種都是每一波只通知一次（⏳ 創了新高、又停 5 天才會再通知）。"""
        sent = 0
        for code, h in list(self.st['holdings'].items()):
            if not h.get('since'):
                h['since'] = today.isoformat()
                h['since_auto'] = True
            try:
                bars = daily_bars(code, h['market'], today + timedelta(days=1))
            except RuntimeError:
                continue
            if bars is None or bars.empty or bars['date'].iloc[-1] != today.isoformat():
                continue                                    # 今天的日 K 還沒出來
            d = bars[bars['volume'] > 0].reset_index(drop=True)
            after = d[d['date'] >= h['since']].reset_index(drop=True)
            if after.empty or len(d) < 21:
                continue
            row = d.iloc[-1]
            entry = float(after['close'].iloc[0])           # 買進那天收盤（當作買進價）
            v20 = float(d['volume'].iloc[-21:-1].mean())
            pct = (row['close'] / entry - 1) * 100
            if (not h.get('orange') and v20 > 0 and row['volume'] >= BIG_VOL * v20
                    and row['close'] < row['open'] and row['close'] > entry):
                h['orange'] = today.isoformat()
                self.tg.send(f'🟠 爆量收黑｜{code} {h["name"]}\n'
                             f'今天 {row["volume"] / 1000:,.0f} 張，是 20 日均量 {row["volume"] / v20:.1f} 倍；'
                             f'開 {fmt(row["open"])} 收 {fmt(row["close"])}\n'
                             f'比買進那天收盤 {fmt(entry)} 還高 {pct:+.1f}%\n'
                             f'回測：這種日子先賣一半，剩下的照支二／{WAIT_DAYS}天沒創新高處理。')
                sent += 1
            k = int(after['high'].to_numpy().argmax())
            peak_date = after['date'].iloc[k]
            waited = len(after) - 1 - k
            if waited >= WAIT_DAYS and h.get('wait_peak') != peak_date:
                h['wait_peak'] = peak_date
                self.tg.send(f'⏳ {WAIT_DAYS} 天沒創新高｜{code} {h["name"]}\n'
                             f'買進（{md(h["since"])}）後最高 {fmt(after["high"].iloc[k])}（{md(peak_date)}），'
                             f'之後 {waited} 個交易日都沒過\n'
                             f'收盤 {fmt(row["close"])}，比買進那天收盤 {pct:+.1f}%\n'
                             f'回測：卡著不動時這裡抽出資金，比一直抱著少虧。'
                             + ('\n（這檔原本沒有記買進日，是從守門員第一次看到它那天算；要改傳「買進日 '
                                f'{code} 月/日」）' if h.get('since_auto') else ''))
                sent += 1
        log(f'收盤檢查：通知 {sent} 則')

    # ───────── 盯盤條件（watch.py） ─────────
    def cmd_watch(self, text):
        token, rule = W.parse(text)
        if token is None:
            return self.tg.send(rule)
        hit = self._pick(token)
        if not hit:
            return
        code, name, market = hit
        self.st.setdefault('watch', {})[code] = {'name': name, 'market': market, **rule}
        self.store.save()
        lv = self._fresh_levels(code, market) or {}
        self.tg.send(f'👀 開始盯 {code} {name}\n{W.describe(rule)}\n'
                     f'（現在 支一 {W.fmt(lv.get("s1"))}、支二 {W.fmt(lv.get("s2"))}、'
                     f'壓一 {W.fmt(lv.get("r1"))}、壓二 {W.fmt(lv.get("r2"))}）\n'
                     f'每個條件一天只通知一次；取消傳「不盯 {name}」')

    def cmd_unwatch(self, token):
        hit = self._pick(token)
        if not hit:
            return
        code, name, _m = hit
        if (self.st.get('watch') or {}).pop(code, None) is None:
            return self.tg.send(f'{code} {name} 本來就沒在盯')
        self.store.save()
        self.tg.send(f'不盯 {code} {name} 了')

    def cmd_watch_list(self):
        ws = self.st.get('watch') or {}
        if not ws:
            return self.tg.send('目前沒有盯任何股票。\n例：盯 世芯 上 4870 量 6000 下 4460 融資 500')
        self.tg.send(f'目前盯 {len(ws)} 檔：\n' + '\n'.join(f'{c} {w["name"]}　{W.describe(w)}' for c, w in ws.items()))

    def _watch_once(self, code, key, today):
        """同一檔、同一個條件，一天只通知一次。"""
        sent = self.st.setdefault('watch_sent', {})
        k = f'{code}:{key}'
        if sent.get(k) == today.isoformat():
            return False
        sent[k] = today.isoformat()
        for old in [x for x, d in sent.items() if d < today.isoformat()]:
            sent.pop(old, None)
        return True

    def watch_intraday(self, today):
        """盤中：碰到「上」那條 → 👀（要看收盤才算）。"""
        n = 0
        for code, w in (self.st.get('watch') or {}).items():
            up = w.get('up')
            if up is None:
                continue
            try:
                q = quote(code, w['market'])
            except RuntimeError:
                continue
            if not q or q.get('day') != today or not q.get('high') or q['high'] < up:
                continue
            if self._watch_once(code, 'touch', today):
                need = f'量超過 {w["vol"]:,} 張' if w.get('vol') else f'量超過 20 日均量 {w.get("vol_x") or 1.5:g} 倍'
                self.tg.send(f'👀 {w["name"]} 盤中站上 {W.fmt(up)}（現價 {W.fmt(q.get("price"))}）\n'
                             f'還要收盤站穩、{need}才算確認。')
                n += 1
        if n:
            self.store.save()
            log(f'盯盤：盤中通知 {n} 則')

    def watch_close(self, today):
        """收盤後：站上「上」而且量夠 → 🚀；跌破「下」→ ⚠️。順便記下今天收盤、漲跌，晚上融資要用。"""
        n = 0
        day = self.st.setdefault('watch_day', {})
        for code, w in (self.st.get('watch') or {}).items():
            try:
                bars = daily_bars(code, w['market'], today + timedelta(days=1))
            except RuntimeError:
                continue
            if bars is None or bars.empty or bars['date'].iloc[-1] != today.isoformat():
                continue
            d = bars[bars['volume'] > 0].reset_index(drop=True)
            if len(d) < 2:
                continue
            row, prev = d.iloc[-1], d.iloc[-2]
            close, vol = float(row['close']), float(row['volume']) / 1000
            v20 = float(d['volume'].iloc[-21:-1].mean()) / 1000 if len(d) > 5 else 0
            chg = (close / float(prev['close']) - 1) * 100
            day[code] = {'date': today.isoformat(), 'close': close, 'chg': chg}
            up = w.get('up')
            if up is not None and close >= up:
                enough = vol >= w['vol'] if w.get('vol') else (v20 > 0 and vol >= (w.get('vol_x') or 1.5) * v20)
                if enough and self._watch_once(code, 'confirm', today):
                    hi60 = float(d['high'].iloc[-61:-1].max()) if len(d) > 2 else None
                    hi250 = float(d['high'].iloc[:-1].max()) if len(d) > 2 else None
                    above = [f'60 日最高 {W.fmt(hi60)}'] if hi60 and hi60 > close else []
                    if hi250 and hi250 > close and hi250 != hi60:
                        above.append(f'一年最高 {W.fmt(hi250)}')
                    self.tg.send(f'🚀 {w["name"]} 收盤 {W.fmt(close)} 站上 {W.fmt(up)}，'
                                 f'量 {vol:,.0f} 張（20 日均量 {vol / v20:.1f} 倍）→ 確認噴出\n'
                                 + (('上面：' + '、'.join(above)) if above else '已經在一年新高，上面沒有套牢區')
                                 + '\n可以加碼')
                    n += 1
            lv = self._fresh_levels(code, w['market']) or {}
            broken = [px for px in w.get('down') or [] if close < px]
            if broken:                                      # 一次跌破好幾條：只講最低那條
                px = min(broken)
                if self._watch_once(code, f'down{px:g}', today):
                    self.tg.send(f'⚠️ {w["name"]} 收盤 {W.fmt(close)} 跌破 {W.fmt(px)} → '
                                 f'{W.down_note(w, px, lv.get("s2"))}')
                    n += 1
        self.st['watch_close'] = today.isoformat()
        self.store.save()
        log(f'盯盤：收盤通知 {n} 則')

    def watch_inst(self, today):
        """投信轉賣：前一天還在買、今天賣超 N 張以上。回傳 True＝今天的資料看過了。"""
        ws = {c: w for c, w in (self.st.get('watch') or {}).items() if w.get('trust') and w['market'] == 'TW'}
        if not ws:
            self.st['watch_inst'] = today.isoformat()
            return True
        try:
            now = W.trust_nets(today, set(ws))
        except Exception as e:
            log(f'盯盤：投信資料抓不到（{type(e).__name__}）')
            return False
        if now is None:
            return False
        hist = self.st.setdefault('trust_hist', {})
        prev_day = prev_trading_day(today).isoformat()
        missing = [c for c in ws if prev_day not in (hist.get(c) or {})]
        if missing:
            time.sleep(2)
            try:
                before = W.trust_nets(prev_trading_day(today), set(missing)) or {}
            except Exception:
                before = {}
            for c, v in before.items():
                hist.setdefault(c, {})[prev_day] = v
        n = 0
        for c, w in ws.items():
            v = now.get(c)
            if v is None:
                continue
            hist.setdefault(c, {})[today.isoformat()] = v
            for k in sorted(hist[c])[:-10]:
                hist[c].pop(k, None)
            y = hist[c].get(prev_day)
            if y is not None and y > 0 and v <= -w['trust'] and self._watch_once(c, 'trust', today):
                self.tg.send(f'⚠️ {w["name"]} 投信由買轉賣：昨天 {W.signed(y)} 張，今天 {W.signed(v)} 張 → 主力下車，先減碼')
                n += 1
        self.st['watch_inst'] = today.isoformat()
        self.store.save()
        log(f'盯盤：投信通知 {n} 則')
        return True

    def watch_margin(self, today):
        """融資大增、股價漲不動 → 散戶在接棒。回傳 True＝今天的資料看過了。"""
        ws = {c: w for c, w in (self.st.get('watch') or {}).items()
              if (w.get('margin') or w.get('margin_pct')) and w['market'] == 'TW'}
        if not ws:
            self.st['watch_margin'] = today.isoformat()
            return True
        try:
            rows = W.margin_rows(today, set(ws))
        except Exception as e:
            log(f'盯盤：融資資料抓不到（{type(e).__name__}）')
            return False
        if rows is None:
            return False
        n = 0
        for c, w in ws.items():
            if c not in rows:
                continue
            before, now = rows[c]
            if before is None or now is None:
                continue
            inc = now - before
            need = w['margin'] if w.get('margin') else before * w['margin_pct'] / 100
            info = (self.st.get('watch_day') or {}).get(c) or {}
            chg = info.get('chg') if info.get('date') == today.isoformat() else None
            if chg is None:
                try:
                    bars = daily_bars(c, w['market'], today + timedelta(days=1))
                    if bars is not None and len(bars) >= 2 and bars['date'].iloc[-1] == today.isoformat():
                        chg = (float(bars['close'].iloc[-1]) / float(bars['close'].iloc[-2]) - 1) * 100
                except RuntimeError:
                    pass
            if inc >= need and chg is not None and chg < W.FLAT_CHG and self._watch_once(c, 'margin', today):
                self.tg.send(f'⚠️ {w["name"]} 融資單日 {W.signed(inc)} 張（餘額 {now:,}），股價只 {W.signed(chg, 1)}% '
                             f'→ 散戶在接棒，先收一半')
                n += 1
        self.st['watch_margin'] = today.isoformat()
        self.store.save()
        log(f'盯盤：融資通知 {n} 則')
        return True

    def watch_after_hours(self, today, n):
        """盤後的排程順便看：收盤條件（萬一盤中那次沒跑到）、投信、融資。"""
        if not is_trading_day(today) or not self.st.get('watch'):
            return
        if hm(n) >= TABLE_KICK and self.st.get('watch_close') != today.isoformat():
            self.watch_close(today)
        if WATCH_INST_FROM <= hm(n) and self.st.get('watch_inst') != today.isoformat():
            self.watch_inst(today)
        if hm(n) >= WATCH_MARGIN_FROM and self.st.get('watch_margin') != today.isoformat():
            self.watch_margin(today)

    def cmd_query(self, token):
        hit = self._pick(token)
        if not hit:
            return
        code, name, market = hit
        held = code in self.st['holdings']
        lv = (self.st['levels'].get(code) if held and self._market_open() else None) \
            or self._fresh_levels(code, market)
        q = None
        try:
            q = quote(code, market)
        except RuntimeError:
            pass
        lines = [f'🔎 {code} {name}（{MARKET_NAME[market]}）']
        lines += self._price_lines(lv, q, '')
        lines.append('（在你的持股裡，盤中會盯）' if held else f'（只是查詢，沒有加入持股；要盯它請傳「買 {code}」）')
        self.tg.send('\n'.join(lines))

    def cmd_list(self):
        hs = self.st['holdings']
        if not hs:
            return self.tg.send('目前沒有持股。傳「買 代號 股數」加入，例如：買 3491 100')
        lines = ['📋 持股（盤中跌破支一、支二會通知）']
        for code, h in hs.items():
            lv = self.st['levels'].get(code) if self._market_open() else None
            lv = lv or self._fresh_levels(code)
            q = None
            try:
                q = quote(code, h['market'])
            except RuntimeError:
                pass
            lines.append('')
            lines.append(f'{code} {h["name"]}' + (f'　{h["shares"]:,} 股' if h.get('shares') else '')
                         + (f'　買進 {md(h["since"])}' if h.get('since') else ''))
            lines += self._price_lines(lv, q, '  ')
            for key, label in (('s1', '支一'), ('s2', '支二')):
                rec = (self.st['alerts'].get(code) or {}).get(key)
                if rec:
                    lines.append(f'  ⚠️ {md(rec["date"])} 已通知跌破{label} {fmt(rec["level"])}；收盤站回才會再盯')
            if h.get('orange'):
                lines.append(f'  🟠 {md(h["orange"])} 已通知爆量收黑')
            if h.get('wait_peak'):
                lines.append(f'  ⏳ 已通知 {WAIT_DAYS} 天沒創新高（最高在 {md(h["wait_peak"])}）')
        self.tg.send('\n'.join(lines))

    def _price_lines(self, lv, q, pad):
        """價格＋四個價位；盤中多一句「今天碰到哪條線、有沒有站回」。"""
        out = []
        live = self._market_open() and q and q.get('day') == now_tw().date()
        if q and q.get('price'):
            if live and q.get('low'):
                out.append(f'{pad}現價 {fmt(q["price"])}　今天最低 {fmt(q["low"])}')
            else:
                out.append(f'{pad}{"現價" if live else "收盤價"} {fmt(q["price"])}')
        if not lv:
            out.append(f'{pad}支撐壓力暫時抓不到')
            return out
        out.append(f'{pad}支一 {fmt(lv["s1"])}　支二 {fmt(lv["s2"])}')
        out.append(f'{pad}壓一 {fmt(lv["r1"])}　壓二 {fmt(lv["r2"])}（依 {md(lv["asof"])} 收盤）')
        if lv.get('guess'):
            out.append(f'{pad}※ 有些價位是 ATR 推估（歷史上沒有對應的高低點）')
        if live:
            st = status_line(lv, q)
            if st:
                out.append(pad + st)
        return out

    def _market_open(self):
        n = now_tw()
        return is_trading_day(n.date()) and OPEN <= hm(n) < END

    def _fresh_levels(self, code, market=None):
        """盤中用今天早上那組（昨天收盤）；收盤後連今天的 K 棒一起算（＝明天用的那組）。"""
        n = now_tw()
        before = n.date()
        if not is_trading_day(n.date()) or hm(n) >= END:
            before = n.date() + timedelta(days=1)
        try:
            return self.calc_levels(code, before, market)
        except RuntimeError:
            return None

    # ---- 盤中 ----
    def _rebreak(self, code, h, q, lv, al, today):
        """通知過的線（支一／支二）：現價站回「今天的」那條線上面 REARM_SECS 秒，之後又跌破 → 再通知。
        之前只有「收盤站回」才重新盯，會漏掉「盤中站回又撐不住」（12/10 波若威）。回傳 True＝這輪發過通知。"""
        price, now, sent = q.get('price'), time.time(), False
        if not price:
            return False
        for key, name in (('s2', '支二'), ('s1', '支一')):
            r, level = al.get(key), lv.get(key)
            if not r or level is None:
                continue
            if r.get('rb_day') != today.isoformat():          # 每天重算次數
                r.update(rb_day=today.isoformat(), rb_n=0, armed=False, above=None)
            if price >= level:
                r['above'] = r.get('above') or now
                if not r.get('armed') and now - r['above'] >= REARM_SECS and r['rb_n'] < MAX_REBREAK:
                    r['armed'] = True                     # 只放在記憶體；重開的話再站 5 分鐘就好
                continue
            r['above'] = None
            if not r.get('armed') or sent:
                continue
            again = r.get('date') == today.isoformat()        # 今天已經通知過這條線 →「又」跌破
            r.update(armed=False, rb_n=r['rb_n'] + 1, level=level, low=q['low'], date=today.isoformat())
            if key == 's2' and 's1' in al:
                al['s1'].update(armed=False, above=None)
            nxt = (f'下一道是支二 {fmt(lv.get("s2"))}' if key == 's1' and lv.get('s2') is not None
                   else f'支一 {fmt(lv.get("s1"))}')
            more = (f'再站回 5 分鐘以上又跌破才會再通知（今天還剩 {MAX_REBREAK - r["rb_n"]} 次）。'
                    if r['rb_n'] < MAX_REBREAK else f'今天這條線已通知 {MAX_REBREAK} 次，收盤站回才會重新盯。')
            icon = '🔴' if key == 's2' else '🟡'
            self.tg.send('\n'.join([
                f'{icon} {"又" if again else ""}跌破{name}｜{code} {h["name"]}',
                f'{name} {fmt(level)} → 現價 {fmt(price)}（剛剛站回{name}上面，又撐不住）',
                f'今天最低 {fmt(q["low"])}　{nxt}　昨收 {fmt(lv["close"])}',
                more]))
            sent = True
            self.store.save()
            log('發出 1 則再跌破通知')
        return sent

    def check_quotes(self, today):
        """回傳 (試了幾檔, 成功筆數, 有今天成交的筆數)。"""
        tried = ok = traded = 0
        items = [(c, h['market']) for c, h in self.st['holdings'].items()]
        items += [(c, w['market']) for c, w in (self.st.get('watch') or {}).items() if c not in self.st['holdings']]
        live_quotes(items)                                      # 一次抓全部（持股＋盯盤，即時）
        for code, h in list(self.st['holdings'].items()):
            lv = self.st['levels'].get(code)
            if not lv or (lv.get('s1') is None and lv.get('s2') is None):
                continue
            tried += 1
            try:
                q = quote(code, h['market'])
            except RuntimeError:
                continue
            ok += 1
            if not q or q.get('day') != today or not q.get('low'):
                continue
            traded += 1
            self._limit_check(code, h, q, lv, today)
            al = self.st['alerts'].get(code) or {}
            low, s1, s2 = q['low'], lv.get('s1'), lv.get('s2')
            rec = lambda lvl: {'level': lvl, 'date': today.isoformat(), 'low': low}
            if self._rebreak(code, h, q, lv, al, today):
                continue
            if s2 is not None and low < s2 and 's2' not in al:
                al['s2'] = rec(s2)
                if s1 is not None and 's1' not in al:
                    al['s1'] = rec(s1)
                text = [f'🔴 跌破支二｜{code} {h["name"]}',
                        f'支二 {fmt(s2)} → 今天最低 {fmt(low)}，現價 {fmt(q["price"])}',
                        f'支一 {fmt(s1)}　昨收 {fmt(lv["close"])}',
                        '站回支二上面 5 分鐘以上又跌破，會再通知（一天最多 3 次）。']
            elif s1 is not None and low < s1 and 's1' not in al and 's2' not in al:
                al['s1'] = rec(s1)
                text = [f'🟡 跌破支一｜{code} {h["name"]}',
                        f'支一 {fmt(s1)} → 今天最低 {fmt(low)}，現價 {fmt(q["price"])}',
                        f'下一道是支二 {fmt(s2)}　昨收 {fmt(lv["close"])}',
                        '跌破支二會再通知；站回支一上面 5 分鐘以上又跌破，也會再通知。']
            else:
                continue
            self.st['alerts'][code] = al
            self.tg.send('\n'.join(text))
            self.store.save()
            log('發出 1 則跌破通知')
        try:
            self.watch_intraday(today)
        except Exception as e:
            log(f'盯盤：盤中檢查出錯（{type(e).__name__}）')
        return tried, ok, traded

    def _limit_check(self, code, h, q, lv, today):
        """今天碰過漲停、現價又掉下來＝漲停打開，馬上通知。
        打開之後如果又鎖回漲停超過 30 秒、再被打開，會再通知（每檔每天最多 5 次）。"""
        prev = q.get('prev') or lv.get('close')
        if not prev or not q.get('high') or not q.get('price'):
            return
        lim = q.get('limit_up') or limit_up(prev, etf=code.startswith('00'))   # 證交所直接給漲停價
        iso = today.isoformat()
        book = {c: r for c, r in (self.st.get('lu') or {}).items() if r.get('d') == iso}
        rec = book.get(code) or {'d': iso, 'n': 1 if (self.st.get('lu_open') or {}).get(code) == iso else 0,
                                 'armed': False, 'since': 0}
        touched = q['high'] >= lim - 1e-6
        locked = touched and q['price'] >= lim - 1e-6
        now = time.time()
        fire = False
        if locked:
            self.hot.add(code)                 # 鎖漲停中：看快一點
            rec['since'] = rec['since'] or now
            if rec['n'] and not rec['armed'] and now - rec['since'] >= RELOCK_SECS:
                rec['armed'] = True            # 又鎖住超過 30 秒：下次打開要再通知
        else:
            self.hot.discard(code)
            rec['since'] = 0
            fire = touched and (rec['n'] == 0 or rec['armed']) and rec['n'] < MAX_LU_ALERTS
        if fire:
            rec['n'] += 1
            rec['armed'] = False
        book[code] = rec
        self.st['lu'] = book
        if not fire:
            return
        last = rec['n'] >= MAX_LU_ALERTS
        self.tg.send('\n'.join([
            f'🔓 漲停打開{'' if rec['n'] == 1 else '（第 ' + str(rec['n']) + ' 次）'}｜{code} {h["name"]}',
            f'漲停 {fmt(lim)} → 現價 {fmt(q["price"])}（{(q["price"] / lim - 1) * 100:+.1f}%）',
            f'支一 {fmt(lv.get("s1"))}　昨收 {fmt(prev)}',
            f'今天這檔已通知 {MAX_LU_ALERTS} 次，不再通知漲停打開。' if last
            else f'再鎖回漲停超過 {RELOCK_SECS} 秒後又打開，會再通知。']))
        self.store.save()
        log('發出 1 則漲停打開通知')

    def preopen(self, today):
        """開盤前提醒（美股、台指期夜盤、VIX＋回測機率）：一天一次，09:00 以後才開工就不傳了。"""
        if self.st.get('preopen') == today.isoformat() or hm(now_tw()) >= OPEN:
            return
        self.st['preopen'] = today.isoformat()
        try:
            text = preopen.build(today, prev_trading_day(today))
        except Exception as e:
            text = None
            log(f'開盤前提醒出錯：{type(e).__name__}')
        if text:
            self.tg.send(text)
            log('開盤前提醒已送出')
        else:
            log('開盤前提醒：資料都抓不到，今天不傳')
        self.store.save()

    def run_day(self, today):
        self.preopen(today)
        if self.st['levels_for'] != today.isoformat():
            failed = self.refresh_levels(today)
            self.store.save()
        else:
            failed = []
        if self.st['hello'] != today.isoformat():
            self.st['hello'] = today.isoformat()
            hs = self.st['holdings']
            if not hs:
                text = '已上班（還沒有持股：傳「買 代號 股數」給我）'
            else:
                rows = []
                for c, h in hs.items():
                    lv = self.st['levels'].get(c) or {}
                    al = self.st['alerts'].get(c) or {}
                    rows.append(f'{c} {h["name"]}　支一 {fmt(lv.get("s1"))}　支二 {fmt(lv.get("s2"))}'
                                + ('（支二已通知過）' if 's2' in al else
                                   '（支一已通知過）' if 's1' in al else ''))
                text = f'已上班｜今天盯 {len(hs)} 檔\n' + '\n'.join(rows)
                if failed:
                    text += f'\n（{len(failed)} 檔今天抓不到日 K，沿用上一次的價位）'
            self.tg.send(text, silent=True)
            self.store.save()
        log(f'開工：盯 {len(self.st["holdings"])} 檔')

        last_quote = 0.0
        fails = 0
        while True:
            n = now_tw()
            if hm(n) >= END:
                break
            every = HOT_EVERY if self.hot else QUOTE_EVERY
            if hm(n) >= OPEN and time.time() - last_quote >= every:
                last_quote = time.time()
                tried, ok, traded = self.check_quotes(today)
                fails = fails + 1 if tried and not ok else 0
                if fails == 10 and self.st['warned'] != today.isoformat():
                    self.st['warned'] = today.isoformat()
                    self.tg.send('抓不到報價已經 10 分鐘，我會繼續重試。', silent=True)
                    log('報價連續失敗 10 次')
                if (hm(n) >= (9, 20) and ok and not traded and today.isoformat() > '2027-12-31'):
                    self.tg.send('09:20 還沒有任何成交，看起來今天休市，先收工。', silent=True)
                    break
            # 用 Telegram 長輪詢當作等待：有指令馬上回，沒有就等到下一次看報價
            every = HOT_EVERY if self.hot else QUOTE_EVERY
            wait = every - (time.time() - last_quote) if hm(n) >= OPEN else 50
            self.handle_updates(wait=int(max(1, min(50, wait))))
        self.st['done'] = today.isoformat()
        self.st['done_at'] = int(time.time())
        self.store.save()
        log('收盤')
        # 收盤後多等到 14:05（期間照樣回指令），再叫全市場支撐壓力表；一天只叫一次
        while hm(now_tw()) < TABLE_KICK:
            self.handle_updates(wait=50)
        if self.st.get('close_check') != today.isoformat():
            try:
                self.close_check(today)
            except Exception as e:                      # 出錯也不能影響下面叫全市場表
                log(f'收盤檢查出錯：{type(e).__name__}')
            self.st['close_check'] = today.isoformat()
            self.store.save()
        if self.st.get('watch') and self.st.get('watch_close') != today.isoformat():
            try:
                self.watch_close(today)
            except Exception as e:
                log(f'盯盤：收盤檢查出錯（{type(e).__name__}）')
        if self.st.get('table_kick') != today.isoformat() and kick_table():
            self.st['table_kick'] = today.isoformat()
            self.store.save()
        if self.st.get('flows_sent') != today.isoformat() and self.st.get('flows_kick') != today.isoformat():
            if kick_flows():
                self.st['flows_kick'] = today.isoformat()
                self.store.save()
        log('收工')

    # ───────── 三大法人（收盤後，一天一則） ─────────
    def send_flows(self, day, need_futures=True, test=False):
        """組好就送；證交所（或期交所，need_futures 時）還沒公布回傳 False。"""
        try:
            text = flows.build(day, prev_trading_day, self.st.setdefault('fi_hist', {}), need_futures)
        except Exception as e:
            log(f'三大法人抓取出錯：{type(e).__name__}')
            return False
        if not text:
            return False
        head = '（測試）' if test else ''
        if not self.tg.send_html(head + text):             # HTML 被拒就改送純文字
            import html as _html
            plain = _html.unescape(re.sub(r'</?(b|pre)>', '', text))
            if not self.tg.send(head + plain):
                return False
        if not test:
            self.st['flows_sent'] = day.isoformat()
        self.store.save()
        log('三大法人：已送出' + ('（測試）' if test else ''))
        return True

    def flows_wait(self, today):
        """14:30 起每 2 分鐘看一次，公布了就發；等待時照樣回 Telegram 指令。"""
        last, waited = 0, False
        while self.st.get('flows_sent') != today.isoformat() and hm(now_tw()) < FLOWS_UNTIL:
            waited = True
            if hm(now_tw()) >= FLOWS_FROM and time.time() - last >= FLOWS_EVERY:
                last = time.time()
                if self.send_flows(today, need_futures=hm(now_tw()) < FLOWS_NO_FUT):
                    break
            self.handle_updates(wait=50)
        if waited and self.st.get('flows_sent') != today.isoformat():
            log('三大法人：到 16:30 還沒公布，交給之後的排程補發')
        last = 0
        while (self.st.get('watch') and self.st.get('watch_inst') != today.isoformat()
               and hm(now_tw()) < WATCH_INST_UNTIL):             # 盯盤的投信轉賣：T86 出來就看
            if hm(now_tw()) >= WATCH_INST_FROM and time.time() - last >= 180:
                last = time.time()
                if self.watch_inst(today):
                    break
            self.handle_updates(wait=50)


HELP = ('我是持股守門員，可以這樣跟我說：\n'
        '買 3491 100　加入持股（股數可以不寫，也可以寫「2張」）\n'
        '賣 3491 50　賣掉一部分\n'
        '賣 3491　整檔移除\n'
        '持股　看清單和支撐壓力\n'
        '2330 或 台積　只查這檔的支撐壓力，不加入持股（盤中幾秒就回，'
        '還會告訴你今天有沒有跌破支一又站回）\n'
        '買進日 3661 12/3　改買進日（收盤提醒從這天算）\n'
        '盯 世芯 上 4870 量 6000 下 4460 融資 500　不用持有也能盯（上＝盤中碰到、收盤站上帶量；下＝收盤跌破；'
        '投信 N＝投信由買轉賣 N 張；融資 N 或 N%＝融資大增股價漲不動）\n'
        '盯　看在盯哪些；不盯 世芯　取消\n'
        '休息　今天（收盤後傳＝下一個交易日）不盯盤；休息 明天　明天休息；上班　提早回來\n'
        '（休息日開盤前提醒、三大法人照發，查詢和買賣指令照常）\n'
        '一則訊息可以打好幾行，一行一個。\n\n'
        '每個交易日 08:45 左右開工，先傳一則開盤前提醒（美股、費半、台積電ADR、台指期夜盤、VIX，加上回測的開高／開低機率、開盤跟 10:30 買進到收盤的勝率；費半跌超過 3% 會加⚠️大跌警報）；盤中跌破支一、支二各通知一次，漲停被打開也會馬上通知，'
        '站回那條線上面 5 分鐘以上又跌破，會再通知（一天最多 3 次）。\n'
        '收盤後（14:05）：🟠 爆量收黑（量是 20 日均量 2 倍、收黑、還在賺）→ 回測是先賣一半；'
        f'⏳ 買進後的最高點之後 {WAIT_DAYS} 個交易日沒創新高 → 回測是抽出資金。')


def main():
    missing = [k for k, v in (('TELEGRAM_TOKEN', TOKEN), ('TELEGRAM_CHAT_ID', CHAT), ('HOLDINGS_KEY', KEY)) if not v]
    if missing:
        log('Secrets 少了：' + '、'.join(missing) + '（repo → Settings → Secrets and variables → Actions）')
        sys.exit(1)
    tg = Telegram(TOKEN, CHAT)
    if os.environ.get('GITHUB_ACTIONS') == 'true':    # 排隊等過的執行拿到的是舊存檔：先拉最新的再讀
        subprocess.run(['git', 'pull', '-q', '--ff-only'], cwd=ROOT, capture_output=True)
    store = Store(KEY)
    guard = Guard(store, tg)
    if store.key_changed:
        log('HOLDINGS_KEY 跟上次不一樣，舊存檔讀不到，重新開始')
        tg.send('HOLDINGS_KEY 換過了，舊的持股清單讀不到。請重新傳「買 代號 股數」。')
        store.save()

    if os.environ.get('KICK_TABLE') == 'true':      # 測試用：只叫全市場表
        kick_table()
        return
    if os.environ.get('FLOWS_TEST') == 'true':      # 測試用：馬上傳一次最近一個交易日的三大法人
        d = now_tw().date()
        if not is_trading_day(d) or hm(now_tw()) < FLOWS_FROM:
            d = prev_trading_day(d)
        if not guard.send_flows(d, need_futures=False, test=True):
            d = prev_trading_day(d)                 # 今天的還沒公布：用前一個交易日
            if not guard.send_flows(d, need_futures=False, test=True):
                tg.send('（測試）三大法人資料抓不到', silent=True)
        return
    if os.environ.get('PREOPEN_TEST') == 'true':    # 測試用：馬上傳一次開盤前提醒
        d = now_tw().date()
        while not is_trading_day(d):
            d += timedelta(days=1)
        text = preopen.build(d, prev_trading_day(d))
        tg.send('（測試）' + (text or '開盤前資料都抓不到'), silent=True)
        log('開盤前提醒測試：' + ('已送出' if text else '資料都抓不到'))
        return
    guard.handle_updates()
    n = now_tw()
    today = n.date()
    manual = EVENT in ('workflow_dispatch', 'repository_dispatch', 'manual')
    flows_due = (is_trading_day(today) and store.st.get('flows_sent') != today.isoformat()
                 and FLOWS_FROM <= hm(n) < FLOWS_LAST)
    if os.environ.get('FLOWS') == 'true':           # 收盤後被叫來專門等三大法人
        if is_trading_day(today) and store.st.get('flows_sent') != today.isoformat() and hm(n) < FLOWS_LAST:
            guard.flows_wait(today)
            if store.st.get('flows_sent') != today.isoformat() and FLOWS_UNTIL <= hm(now_tw()) < FLOWS_LAST:
                guard.send_flows(today, need_futures=False)   # 16:30 以後才被叫：直接試一次
        store.save()
        return
    resting = is_trading_day(today) and guard.rest_day(today)
    if resting and WAKE <= hm(n) < END:              # 休息日：只發開盤前提醒，不盯盤
        guard.preopen(today)
        if store.st.get('rest_note') != today.isoformat():
            store.st['rest_note'] = today.isoformat()
            tg.send('今天休息：不盯持股、不盯盤。收盤後三大法人照發。\n要回來傳「上班」。', silent=True)
        log('休息日：不盯盤')
    elif is_trading_day(today) and WAKE <= hm(n) < END and store.st['done'] != today.isoformat():
        guard.run_day(today)
    elif manual:
        if not is_trading_day(today):
            tg.send('測試成功 ✅ 今天休市，不監控。', silent=True)
        elif hm(n) < WAKE:
            tg.send('測試成功 ✅ 還沒到 08:30，等一下會自動開工。', silent=True)
        elif time.time() - store.st.get('done_at', 0) > 15 * 60:
            tg.send('測試成功 ✅ 今天已經收盤，下一個交易日 08:45 開工。', silent=True)
        log('手動／外部觸發：回報狀態後結束')
    elif flows_due:                                  # 排程補發：上面那次沒等到（或沒被叫起來）
        guard.send_flows(today, need_futures=hm(n) < FLOWS_NO_FUT)
        log('排程：處理完指令、看過三大法人後結束')
    else:
        log('排程：處理完指令後結束')
    try:
        if not resting:
            guard.watch_after_hours(today, n)          # 盯盤：收盤條件補做、投信、融資（休息日不做）
    except Exception as e:
        log(f'盯盤：盤後檢查出錯（{type(e).__name__}）')
    store.save()


if __name__ == '__main__':
    main()
