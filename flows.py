# -*- coding: utf-8 -*-
"""收盤後的三大法人：證交所「三大法人買賣金額統計表」＋ 外資連幾天、近 5 日 ＋ 外資台指期未平倉。

- 證交所 BFI82U（14:30～15:00 公布）：外資、投信、自營商（自行／避險）、合計，單位元 → 億
- 證交所 FMTQIK：加權指數收盤、漲跌、大盤成交金額
- 期交所 futContractsDateDown：臺股期貨（大台）三大法人未平倉，取外資及陸資的多空淨額，跟前一天比
- 外資每天的買賣超存在守門員的加密存檔裡（fi_hist），算連幾天、近 5 日不用每天重抓

這裡的數字只傳到 Telegram，不寫進 log（repo 是公開的）。
"""
from __future__ import annotations

import csv
import html
import io
import time
from datetime import date, timedelta

import requests

UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) TIDEWISE-guard/1.0',
      'Accept': 'application/json, text/csv, */*'}
BFI = 'https://www.twse.com.tw/rwd/zh/fund/BFI82U'
IDX = 'https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK'
FUT = 'https://www.taifex.com.tw/cht/3/futContractsDateDown'
WEEK = '一二三四五六日'
STREAK_MAX = 20        # 外資連買／連賣最多往回找幾個交易日
SPOT_FLAT = 30e8       # 外資現貨買賣超不到 30 億：當作沒方向
FUT_FLAT = 1000        # 外資台指期淨口數變動不到 1,000 口：當作沒動


def _num(s):
    try:
        return int(str(s).replace(',', '').strip())
    except (TypeError, ValueError):
        return None


def _yi(v, width=0, minus='−'):
    """元 → 億，帶正負號，兩位小數（跟證交所、新聞一樣無條件捨去：207.708 億 → 207.70）。"""
    t = f'{int(v / 1e6) / 100:+,.2f}'.replace('-', minus)
    return t.rjust(width) if width else t


def bfi(d: date):
    """那天的三大法人（元）；還沒公布／休市回傳 None。"""
    r = requests.get(BFI, params={'type': 'day', 'dayDate': d.strftime('%Y%m%d'), 'response': 'json'},
                     headers=UA, timeout=20)
    j = r.json()
    if j.get('stat') != 'OK' or j.get('date') != d.strftime('%Y%m%d'):
        return None
    out = {}
    for row in j.get('data') or []:
        name, buy, sell, net = row[0], _num(row[1]), _num(row[2]), _num(row[3])
        if net is None:
            continue
        if name.startswith('自營商(自行'):
            out['dealer_self'] = net
        elif name.startswith('自營商(避險'):
            out['dealer_hedge'] = net
        elif name.startswith('投信'):
            out['trust'] = net
        elif name.startswith('外資及陸資'):
            out['foreign'] = net
        elif name.startswith('外資自營商'):
            out['foreign_dealer'] = net
        elif name.startswith('合計'):
            out['total'], out['buy'], out['sell'] = net, buy, sell
    return out if {'foreign', 'trust', 'total'} <= set(out) else None


def market(d: date):
    """(加權收盤, 漲跌點數, 大盤成交金額 元)；抓不到回傳 None。"""
    r = requests.get(IDX, params={'date': d.strftime('%Y%m%d'), 'response': 'json'}, headers=UA, timeout=20)
    j = r.json()
    roc = f'{d.year - 1911}/{d.month:02d}/{d.day:02d}'
    for row in j.get('data') or []:
        if row and row[0].strip() == roc:
            try:
                return float(row[4].replace(',', '')), float(row[5].replace(',', '')), _num(row[2])
            except (ValueError, IndexError):
                return None
    return None


def futures(d: date, prev: date):
    """外資及陸資 臺股期貨（大台）未平倉多空淨額：(今天, 前一個交易日)；今天的還沒公布回傳 None。"""
    r = requests.post(FUT, data={'queryStartDate': prev.strftime('%Y/%m/%d'), 'queryEndDate': d.strftime('%Y/%m/%d'),
                                 'commodityId': 'TXF'}, headers=UA, timeout=25)
    rows = list(csv.reader(io.StringIO(r.content.decode('big5', errors='replace'))))
    if not rows or '日期' not in rows[0][0]:
        return None
    head = rows[0]
    try:
        k_net = head.index('多空未平倉口數淨額')
    except ValueError:
        return None
    nets = {}
    for row in rows[1:]:
        if len(row) > k_net and row[2].strip() == '外資及陸資':
            nets[row[0].strip()] = _num(row[k_net])
    today, before = nets.get(d.strftime('%Y/%m/%d')), nets.get(prev.strftime('%Y/%m/%d'))
    return (today, before) if today is not None else None


def foreign_history(hist: dict, d: date, today_net: int, prev_day, need=STREAK_MAX):
    """回傳 [(日期, 外資買賣超)]，從今天往回 need 個交易日；hist 沒有的就去證交所補（中間停 2 秒）。"""
    hist[d.isoformat()] = today_net
    out, day, fetched = [(d, today_net)], d, 0
    while len(out) < need:
        day = prev_day(day)
        key = day.isoformat()
        if key not in hist:
            if fetched >= need:
                break
            time.sleep(2)                          # 證交所會擋太密的請求
            fetched += 1
            try:
                got = bfi(day)
            except Exception:
                got = None
            if not got:
                continue                           # 臨時休市之類：跳過
            hist[key] = got['foreign']
        out.append((day, hist[key]))
    for k in sorted(hist)[:-40]:                   # 存檔只留最近 40 天
        hist.pop(k, None)
    return out


def streak(days):
    """外資連幾天同方向、近 5 日合計。"""
    sign = 1 if days[0][1] > 0 else -1 if days[0][1] < 0 else 0
    n = 0
    for _d, v in days:
        if sign and (v > 0) == (sign > 0) and v != 0:
            n += 1
        else:
            break
    return sign, n, sum(v for _d, v in days[:5]), min(5, len(days))


def read(spot, fut_delta):
    """一句話：現貨跟期貨同方向才算數。"""
    s = 1 if spot >= SPOT_FLAT else -1 if spot <= -SPOT_FLAT else 0
    f = None if fut_delta is None else (1 if fut_delta >= FUT_FLAT else -1 if fut_delta <= -FUT_FLAT else 0)
    if f is None:
        return ''
    if s > 0 and f > 0:
        return '現貨買、期貨也偏多 → 外資這次是真的偏多'
    if s > 0 and f < 0:
        return '現貨買、期貨卻加空 → 比較像避險，還不算轉多'
    if s < 0 and f < 0:
        return '現貨賣、期貨也加空 → 外資現貨期貨同步偏空'
    if s < 0 and f > 0:
        return '現貨賣、期貨回補空單 → 空方在收手，賣壓可能快到了'
    if s == 0 and f != 0:
        return '現貨沒什麼方向，看期貨：' + ('偏多' if f > 0 else '加空')
    if s != 0:
        return '期貨沒什麼變，只有現貨' + ('買超' if s > 0 else '賣超')
    return '現貨期貨都沒什麼方向'


def _fut_line(net, before):
    side = '淨空' if net < 0 else '淨多'
    line = f'外資台指期（大台）{side} {abs(net):,} 口'
    if before is None:
        return line, None
    delta = net - before
    if delta == 0:
        return line + '（跟昨天一樣）', 0
    if net < 0 or (net >= 0 and before < 0 and delta > 0):
        change = f'空單少 {delta:,} 口' if delta > 0 else f'空單多 {-delta:,} 口'
    else:
        change = f'多單多 {delta:,} 口' if delta > 0 else f'多單少 {-delta:,} 口'
    return line + f'，比昨天{change}', delta


def build(d: date, prev_day, hist: dict, need_futures=True):
    """組出整則訊息（Telegram HTML：金額放在等寬字裡才會對齊）；證交所還沒公布回傳 None。
    need_futures=True 時期交所還沒公布也回傳 None（等一下再試）。"""
    b = bfi(d)
    if not b:
        return None
    time.sleep(1)
    try:
        fut = futures(d, prev_day(d))
    except Exception:
        fut = None
    if fut is None and need_futures:
        return None
    time.sleep(1)
    try:
        mk = market(d)
    except Exception:
        mk = None
    days = foreign_history(hist, d, b['foreign'], prev_day)
    sign, n, sum5, n5 = streak(days)
    dealer = b.get('dealer_self', 0) + b.get('dealer_hedge', 0)
    w = 9
    table = [f'外資　　{_yi(b["foreign"], w, "-")} 億',
             f'投信　　{_yi(b["trust"], w, "-")} 億',
             f'自營商　{_yi(dealer, w, "-")} 億',
             f'　自行　{_yi(b.get("dealer_self", 0), w, "-")}',
             f'　避險　{_yi(b.get("dealer_hedge", 0), w, "-")}',
             f'合計　　{_yi(b["total"], w, "-")} 億']
    if b.get('foreign_dealer'):
        table.insert(1, f'外資自營{_yi(b["foreign_dealer"], w, "-")} 億')
    rest = []
    if mk:
        close, chg, value = mk
        rest.append(f'加權 {close:,.0f}（{chg:+,.0f}）・成交 {value / 1e12:.2f} 兆'.replace('-', '−'))
    word = '買超' if sign > 0 else '賣超' if sign < 0 else '沒買沒賣'
    rest.append(f'外資連 {n} 天{word}・近 {n5} 日 {_yi(sum5)} 億' if sign else f'外資今天{word}・近 {n5} 日 {_yi(sum5)} 億')
    delta = None
    if fut:
        text, delta = _fut_line(*fut)
        rest.append(text)
    else:
        rest.append('外資台指期：期交所還沒公布')
    msg = read(b['foreign'], delta)
    if msg:
        rest.append('解讀：' + msg)
    esc = lambda t: html.escape(t, quote=False)
    return (f'<b>📊 三大法人 {d.month}/{d.day}（{WEEK[d.weekday()]}）</b>\n'
            f'<pre>{esc(chr(10).join(table))}</pre>\n' + esc('\n'.join(rest)))
