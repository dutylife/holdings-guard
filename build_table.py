# -*- coding: utf-8 -*-
"""每個交易日收盤後：把全部上市櫃股票（＋ETF）的支一／支二／壓一／壓二算好，存成 levels.json。

查詢機器人（worker/）直接翻這張表，所以打「台積」可以秒回。
公式＝levels.py（跟 TIDEWISE UP 一樣），資料＝Yahoo 一年日 K（跟 TIDEWISE UP 一樣）。

用法：python build_table.py 輸出檔 [上一份表]
  - 上一份表已經是最新交易日的 → 不重算，也不寫輸出檔（workflow 看到沒檔案就跳過發布）
  - 某幾檔這次抓不到 → 沿用上一份表的數字
"""
from __future__ import annotations

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta

import requests

import guard as G
import levels

WORKERS = 6
MIN_UNIVERSE = 500          # 名單少於這個數字，代表名單沒抓好
MARKET_MIN = 300            # 上市、上櫃各自少於這個數字，代表那個市場的名單沒抓好（12/18 上櫃整個不見）


def latest_session(now):
    """最近一個「已經收盤」的交易日。"""
    d = now.date()
    if G.is_trading_day(d) and G.hm(now) >= (14, 0):
        return d
    d -= timedelta(days=1)
    while not G.is_trading_day(d):
        d -= timedelta(days=1)
    return d


def etf_list():
    """ETF（代號 00 開頭）：證交所、櫃買中心每日收盤行情裡挑出來。"""
    out = {}
    for market, url, kc, kn in (
            ('TW', 'https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL', 'Code', 'Name'),
            ('TWO', 'https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes',
             'SecuritiesCompanyCode', 'CompanyName')):
        try:
            r = requests.get(url, headers=G.UA, timeout=30)
            r.raise_for_status()
            for rec in r.json():
                code, name = str(rec.get(kc, '')).strip(), str(rec.get(kn, '')).strip()
                if code.startswith('00') and name:
                    out.setdefault(code, (name, market))
        except Exception as e:
            G.log(f'ETF 名單（{G.MARKET_NAME[market]}）抓不到（{type(e).__name__}）')
    return out


def one(code, market, before):
    for wait in (0, 3, 8, 20):
        if wait:
            time.sleep(wait)
        try:
            bars = G.daily_bars(code, market, before)
            if bars is None:
                return None
            return levels.compute_levels(bars)
        except RuntimeError:
            continue
    raise RuntimeError('retry')


def r2(v):
    return None if v is None else round(float(v), 2)


def main():
    out_path = sys.argv[1] if len(sys.argv) > 1 else 'out/levels.json'
    prev_path = sys.argv[2] if len(sys.argv) > 2 else None
    prev = {}
    if prev_path and os.path.exists(prev_path):
        try:
            prev = json.load(open(prev_path, encoding='utf-8'))
        except ValueError:
            prev = {}
    session = latest_session(G.now_tw())
    lagging = sum(1 for r in prev.get('s', {}).values() if r[7] < session.isoformat())
    per_market = {m: sum(1 for r in prev.get('s', {}).values() if r[1] == m) for m in ('TW', 'TWO')}
    lost = [m for m, n in per_market.items() if n < MARKET_MIN]
    if prev.get('s') and lost:
        G.log(f'上一份表少了整個{"、".join(G.MARKET_NAME[m] for m in lost)}，再算一次')
    elif prev.get('date') == session.isoformat() and len(prev.get('s', {})) > 1000 \
            and lagging < 100 and os.environ.get('FORCE') != '1':
        G.log(f'表已經是 {session} 收盤的，不用重算')
        return
    if prev.get('date') == session.isoformat():
        G.log(f'上一份表有 {lagging} 檔還停在更早的日期，再算一次')
    universe = dict(G.stock_lists())
    for code, v in etf_list().items():
        universe.setdefault(code, v)
    for m in ('TW', 'TWO'):                     # 某個市場的名單還是太少：把上一份表裡那個市場的股票補回來
        have = sum(1 for _n, mk in universe.values() if mk == m)
        old = {c: (r[0], r[1]) for c, r in prev.get('s', {}).items() if r[1] == m}
        if len(old) >= MARKET_MIN and have < 0.5 * len(old):
            G.log(f'{G.MARKET_NAME[m]}名單只抓到 {have} 檔，沿用上一份表的 {len(old)} 檔')
            for c, v in old.items():
                universe.setdefault(c, v)
    count = {m: sum(1 for _n, mk in universe.values() if mk == m) for m in ('TW', 'TWO')}
    G.log(f'名單：上市 {count["TW"]} 檔、上櫃 {count["TWO"]} 檔')
    if min(count.values()) < MARKET_MIN:
        G.log('有一個市場的名單幾乎是空的，這次不發布，保留上一份表')
        sys.exit(1)
    if len(universe) < MIN_UNIVERSE:
        G.log(f'公司名單只有 {len(universe)} 檔，看起來沒抓好，這次不發布')
        sys.exit(1)
    before = session + timedelta(days=1)
    rows, failed = {}, []
    t0 = time.time()
    with ThreadPoolExecutor(WORKERS) as ex:
        futs = {ex.submit(one, c, m, before): (c, n, m) for c, (n, m) in universe.items()}
        for f in as_completed(futs):
            c, n, m = futs[f]
            try:
                lv = f.result()
            except Exception:
                lv = None
                failed.append(c)
            if lv:
                rows[c] = [n, m, r2(lv['s1']), r2(lv['s2']), r2(lv['r1']), r2(lv['r2']),
                           r2(lv['close']), lv['asof']]
    kept = 0
    for c in failed:
        if c in prev.get('s', {}):
            rows[c] = prev['s'][c]
            kept += 1
    G.log(f'算完 {len(rows)} 檔（抓不到 {len(failed)} 檔，其中 {kept} 檔沿用上一份），'
          f'花 {time.time() - t0:.0f} 秒')
    if len(rows) < 0.6 * len(universe):
        G.log('成功的太少，這次不發布，保留上一份表')
        sys.exit(1)
    os.makedirs(os.path.dirname(out_path) or '.', exist_ok=True)
    data = {'date': session.isoformat(), 'built': G.now_tw().strftime('%Y-%m-%dT%H:%M+08:00'),
            'fields': ['name', 'market', 's1', 's2', 'r1', 'r2', 'close', 'asof'], 's': rows}
    with open(out_path, 'w', encoding='utf-8') as fh:
        json.dump(data, fh, ensure_ascii=False, separators=(',', ':'))
    G.log(f'寫好 levels.json（{os.path.getsize(out_path) // 1024} KB）')


if __name__ == '__main__':
    main()
