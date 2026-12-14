# -*- coding: utf-8 -*-
"""開盤前提醒：美股（那指、道瓊）、台指期夜盤、VIX，加上回測的開高／開低機率。

回測（12/14 做的，加權指數 2016-02～2026-12-11）：
- 美股同方向、夜盤同方向，猜「開高／開低」很準（兩個都漲 89% 開高、都跌 82.5% 開低）。
- 但照訊號 9:00 買 0050 抱到收盤只有 51～53%、台指期 48～49%，等於丟銅板，所以這裡只給掛單建議。
- VIX 超過 20 的日子，加權一天振幅平均 1.40%，20 以下 0.97%（大約多 4 成）。

這裡的數字只傳到 Telegram，不寫進 log（repo 是公開的）。
"""
from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta, timezone

import requests

TW = timezone(timedelta(hours=8))
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) TIDEWISE-guard/1.0',
      'Accept': 'application/json, */*'}
WEEK = '一二三四五六日'

# (美股, 夜盤) → (開高機率 %, 回測次數)。美股：up=那指道瓊都漲、down=都跌、mix=一漲一跌、None=沒有新的美股收盤
ODDS = {
    ('up', 'up'): (88.9, 844), ('up', 'down'): (45.4, 119),
    ('down', 'up'): (74.5, 157), ('down', 'down'): (17.5, 578),
    ('mix', 'up'): (77.0, 282), ('mix', 'down'): (34.0, 268),
    ('up', None): (82.9, 1098), ('down', None): (29.0, 832), ('mix', None): (56.0, 623),
    (None, 'up'): (84.1, 1323), (None, 'down'): (25.8, 997),
}
VIX_HIGH = 20


def _md(d):
    return f'{d.month}/{d.day}（{WEEK[d.weekday()]}）'


def _pct(x):
    return f'{x * 100:+.2f}%'


# ───────── 美股、VIX（Yahoo Finance 日 K，日期用美國當地日期） ─────────
def _yf_closes(symbol):
    for host in ('query1', 'query2'):
        try:
            r = requests.get(f'https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}',
                             params={'range': '1mo', 'interval': '1d'}, headers=UA, timeout=12)
            r.raise_for_status()
            res = r.json()['chart']['result'][0]
            break
        except Exception:
            res = None
    if not res:
        return []
    off = res['meta'].get('gmtoffset') or 0
    ts = res.get('timestamp') or []
    cl = (res.get('indicators') or {}).get('quote', [{}])[0].get('close') or []
    rows = []
    for i, t in enumerate(ts):
        d = datetime.fromtimestamp(t + off, timezone.utc).date()
        c = cl[i] if i < len(cl) else None
        if c is None and i == len(ts) - 1:
            c = res['meta'].get('regularMarketPrice')
        if c is not None:
            rows.append((d, float(c)))
    return rows


def us_move(symbol, today, prev_day):
    """台股上次收盤之後，美股累積漲跌（遇到台股連假會把中間幾天加起來）。
    回傳 (漲跌幅, 美股最後一天) 或 (None, None)。"""
    rows = _yf_closes(symbol)
    if not rows:
        return None, None
    a = [r for r in rows if r[0] < today]
    b = [r for r in rows if r[0] < prev_day]
    if not a or not b:
        return None, None
    if a[-1][0] == b[-1][0]:            # 中間美股沒開
        return 0.0, None
    return a[-1][1] / b[-1][1] - 1, a[-1][0]


def vix_last(today):
    rows = [r for r in _yf_closes('%5EVIX') if r[0] < today]
    return rows[-1][1] if rows else None


# ───────── 台指期夜盤 ─────────
def night_taifex(today, prev_day):
    """期交所每日行情：交易日 = today 的「盤後」那筆，就是昨天下午 15:00 到今天 05:00 的夜盤。
    跟 prev_day 日盤收盤（同一個月份）比。回傳 (夜盤收盤, 漲跌幅) 或 None。"""
    data = {'down_type': '1', 'commodity_id': 'TX', 'commodity_id2': '',
            'queryStartDate': (prev_day - timedelta(days=3)).strftime('%Y/%m/%d'),
            'queryEndDate': today.strftime('%Y/%m/%d')}
    for _ in range(2):
        try:
            r = requests.post('https://www.taifex.com.tw/cht/3/futDataDown', data=data,
                              headers=UA, timeout=20)
            rows = list(csv.reader(io.StringIO(r.content.decode('cp950', errors='ignore'))))
            break
        except Exception:
            rows = []
    night, day = None, {}
    for c in rows[1:]:
        c = [x.strip() for x in c]
        if len(c) < 18 or c[1] != 'TX' or '/' in c[2] or c[6] in ('', '-'):
            continue
        try:
            d = datetime.strptime(c[0], '%Y/%m/%d').date()
            close, vol = float(c[6]), int(c[9] or 0)
        except ValueError:
            continue
        if '盤後' in c[17]:
            if d == today and (night is None or vol > night[2]):
                night = (c[2], close, vol)
        elif d == prev_day:
            day[c[2]] = (close, vol)
    if not night or not day:
        return None
    base = day.get(night[0]) or max(day.values(), key=lambda v: v[1])
    return night[1], night[1] / base[0] - 1


def night_mis():
    """備援：期交所即時報價的夜盤近月（跟日盤結算價比）。"""
    body = {'MarketType': '1', 'SymbolType': 'F', 'KindID': '1', 'CID': 'TXF', 'ExpireMonth': '',
            'RowSize': '全部', 'PageNo': '', 'SortColumn': '', 'AscDesc': 'A'}
    try:
        r = requests.post('https://mis.taifex.com.tw/futures/api/getQuoteList', json=body,
                          headers=UA, timeout=15)
        for q in r.json().get('RtData', {}).get('QuoteList', []):
            sid = q.get('SymbolID') or ''
            if not sid.startswith('TXF') or sid.endswith('-P'):
                continue
            last, ref = float(q.get('CLastPrice') or 0), float(q.get('CRefPrice') or 0)
            if last > 0 and ref > 0:
                return last, last / ref - 1
            return None
    except Exception:
        return None
    return None


# ───────── 組訊息 ─────────
def _dir(x):
    if x is None or abs(x) < 1e-9:
        return None
    return 'up' if x > 0 else 'down'


def build(today: date, prev_day: date):
    """回傳要傳的文字；全部抓不到回 None。"""
    nq, us_day = us_move('%5EIXIC', today, prev_day)
    dj, _ = us_move('%5EDJI', today, prev_day)
    vix = vix_last(today)
    nt = night_taifex(today, prev_day) or night_mis()

    lines = [f'🌅 開盤前　{_md(today)}']
    us = None
    if nq is None or dj is None:
        lines.append('美股：抓不到')
    elif us_day is None:
        lines.append('美股：台股上次收盤後美股沒開')
    else:
        a, b = _dir(nq), _dir(dj)
        us = a if a == b and a else ('mix' if a and b else (a or b))
        word = {'up': '都漲', 'down': '都跌', 'mix': '一漲一跌'}.get(us, '平盤')
        lines.append(f'美股 {_md(us_day)}：那指 {_pct(nq)}　道瓊 {_pct(dj)} → {word}')
    night = None
    if nt:
        night = _dir(nt[1])
        lines.append(f'台指期夜盤：{nt[0]:,.0f}（{_pct(nt[1])}）→ {"漲" if night == "up" else "跌" if night == "down" else "平"}')
    else:
        lines.append('台指期夜盤：抓不到')
    if vix is not None:
        lines.append(f'VIX：{vix:.1f}' + (' → 超過 20，今天晃比較大' if vix > VIX_HIGH else ' → 20 以下，比較平穩'))
    if nq is None and dj is None and not nt and vix is None:
        return None

    lines.append('──────')
    odds = ODDS.get((us, night))
    if odds:
        up, n = odds
        if up >= 50:
            lines.append(f'回測：這種組合 {int(up + 0.5)}% 開高（{n:,} 次）')
        else:
            lines.append(f'回測：這種組合 {int(100 - up + 0.5)}% 開低（{n:,} 次）')
        if up >= 70:
            lines.append('👉 要賣的股票可以等開盤再賣')
        elif up <= 35:
            lines.append('👉 要買的股票別用昨天收盤價掛，掛低一點等')
        else:
            lines.append('👉 方向不明，照平常做')
    if vix is not None and vix > VIX_HIGH:
        lines.append('👉 波動大約多 4 成：停損放寬或部位縮小')
    lines.append('（只猜得準開盤；9 點進場到收盤勝率約 5 成，別拿來追價）')
    return '\n'.join(lines)


if __name__ == '__main__':          # 本機試跑：python preopen.py
    t = datetime.now(TW).date()
    p = t - timedelta(days=1)
    while p.weekday() >= 5:
        p -= timedelta(days=1)
    print(build(t, p))
