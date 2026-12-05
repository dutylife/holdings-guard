# -*- coding: utf-8 -*-
"""支一／支二／壓一／壓二：跟 TIDEWISE UP（TW_Levels.py v3.26）同一套公式，原樣搬過來。

只改了外面包裝：輸入是日 K（date/high/low/close），回傳四個價位。
計算只用「昨天（含）以前」的 K 棒，所以早上算一次，整天都用同一組。
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def _candidate_levels(prices, dates, kind, close_now, atr_pct):
    """Two observed price levels on the appropriate side of current close.

    Confirmed local turning points rank above ordinary historical extremes,
    but are never called verified future support/resistance. No fixed +/-4%.
    All candidates exclude the most recent still-forming session.
    """
    values = np.asarray(prices, dtype=float)
    n = len(values)
    if n < 8 or not np.isfinite(close_now) or close_now <= 0:
        return []
    threshold = .998 if kind == 'support' else 1.002
    candidates = []
    def acceptable(p):
        return np.isfinite(p) and p > 0 and (p < close_now * threshold if kind == 'support' else p > close_now * threshold)
    def append(i, source, weight):
        if i < 0 or i >= n - 1:
            return
        p = float(values[i])
        if not acceptable(p):
            return
        d = dates[i]
        candidates.append(dict(price=p, i=i, date=str(pd.Timestamp(d).date()),
                               age=n - 1 - i, source=source, weight=weight))
    # A pivot needs 2 subsequent price bars before it is confirmed.
    for i in range(max(2, n - 251), n - 3):
        w=values[i-2:i+3]
        if not np.isfinite(w).all():
            continue
        turning = np.nanmin(w) if kind=='support' else np.nanmax(w)
        if np.isclose(values[i],turning,rtol=0,atol=1e-10):
            append(i, '轉折', 4)
    # Historical period high/low: 10/20/35/60/120/250 sessions, excluding latest.
    for period in (10,20,35,60,120,250):
        w = min(period, n-1)
        if w < 6:continue
        start = n-1-w
        window = values[start:n-1]
        if not np.isfinite(window).any(): continue
        idx = int(np.nanargmin(window) if kind=='support' else np.nanargmax(window)) + start
        append(idx,'歷史',2)
    # Other observed bars are a last resort when price action lacks pivots.
    # This allows four useful historical reference levels without fabricating them.
    for i in range(n-2, max(-1,n-251), -1):
        if np.isfinite(values[i]):append(i,'歷史',1)
    if not candidates:return []
    # Combine near-duplicate observations; choose an ACTUAL observed value,
    # not a mathematically interpolated price between distinct trades.
    tol = max(.006, min(.012, atr_pct*.35))
    candidates.sort(key=lambda r:r['price'])
    clusters=[]
    for c in candidates:
        if clusters and abs(c['price']-clusters[-1][0]['price'])/close_now <= tol:
            clusters[-1].append(c)
        else:
            clusters.append([c])
    options=[]
    for cluster in clusters:
        best=min(cluster, key=lambda r:(-r['weight'],r['age'],abs(r['price']-close_now)))
        dates_count=len({x['date'] for x in cluster if x['source']=='轉折'})
        options.append({**best,'touches':dates_count})
    # Directional proximity, confirmed turns, recency. Always distinguish quality.
    options.sort(key=lambda r:(abs(r['price']-close_now)/close_now - .004*(r['source']=='轉折'),
                               -r['touches'],r['age']))
    selected=[]
    gap=max(.012,min(.035,atr_pct*.65))
    for c in options:
        if any(abs(c['price']-v['price'])/close_now < gap for v in selected):
            continue
        selected.append(c)
        if len(selected)==2:break
    # Nearest support is higher of two; nearest resistance is lower of two.
    selected.sort(key=lambda r:r['price'],reverse=(kind=='support'))
    return selected




def _price_tick_v326(price):
    """TW listed-stock conventional minimum increments; projections only."""
    if price < 10: return .01
    if price < 50: return .05
    if price < 100: return .1
    if price < 500: return .5
    if price < 1000: return 1.
    return 5.


def _project_missing_v326(result, current, atr):
    """Fill absent directional reference slots with disclosed ATR projections.

    An ATR projection is NOT an observed historical support/resistance.
    All four values are shown only when >=20 valid actual bars exist.
    """
    import math
    step = max(float(atr), current*.012)
    step = min(step,current*.08)
    if not np.isfinite(step) or step<=0:return
    pairs=(('support','support2',-1),('resistance','resistance2',1))
    for k1,k2,sgn in pairs:
        previous=None
        for k in (k1,k2):
            old=result.get(k)
            if old is not None and np.isfinite(old) and old>0:
                previous=float(old)
                continue
            source = previous if previous is not None else current
            ideal = source + sgn*step
            if ideal <= 0:continue
            tick=_price_tick_v326(ideal)
            # Historical supports remain on the lower side; resistances the upper.
            if sgn<0:
                guess=math.floor((ideal+1e-9)/tick)*tick
            else:
                guess=math.ceil((ideal-1e-9)/tick)*tick
            guess=round(guess,4)
            if guess<=0 or (sgn<0 and guess>=source) or (sgn>0 and guess<=source):
                continue
            result[k]=float(guess)
            result['level_quality'][k]='推估'
            result['level_sources'][k]=(f'ATR(14)推算參考值，步長 {step:.2f} 元；'
                                       f'並非已交易的歷史支撐／壓力，起點 {source:.2f}')
            previous=float(guess)


def compute_levels(daily):
    """daily：DataFrame(date, high, low, close)，最後一根＝昨天收盤。

    跟 TIDEWISE UP 的 analyze_levels_v3121 一樣：取最近 251 根、ATR(14)、
    轉折點＋歷史高低點選出兩個支撐、兩個壓力；不足時用 ATR 推估並標「推估」。
    """
    result = {'level_quality': {}, 'level_sources': {}}
    if daily is None or len(daily) < 8:
        return None
    joint = daily[['date', 'high', 'low', 'close']].copy()
    joint['date'] = pd.to_datetime(joint['date'], errors='coerce').dt.normalize()
    for col in ('high', 'low', 'close'):
        joint[col] = pd.to_numeric(joint[col], errors='coerce')
    joint = (joint.dropna(subset=['date', 'high', 'low', 'close'])
             .sort_values('date').drop_duplicates('date', keep='last')
             .tail(251).reset_index(drop=True))
    if len(joint) < 8:
        return None
    current = float(joint.iloc[-1]['close'])
    if not np.isfinite(current) or current <= 0:
        return None
    tr = []
    for i in range(max(1, len(joint) - 14), len(joint)):
        r = joint.iloc[i]; prev = joint.iloc[i - 1]
        tr.append(max(r['high'] - r['low'], abs(r['high'] - prev['close']), abs(r['low'] - prev['close'])))
    atr = float(np.nanmean(tr)) if tr else max(current * .02, .01)
    atr_pct = atr / max(current, .01)
    supports = _candidate_levels(joint['low'], joint['date'].tolist(), 'support', current, atr_pct)
    resistances = _candidate_levels(joint['high'], joint['date'].tolist(), 'resistance', current, atr_pct)
    mapping = {'support': supports[0] if supports else None,
               'support2': supports[1] if len(supports) > 1 else None,
               'resistance': resistances[0] if resistances else None,
               'resistance2': resistances[1] if len(resistances) > 1 else None}
    for key, c in mapping.items():
        result[key] = float(c['price']) if c else None
        if c:
            result['level_quality'][key] = c['source']
    if len(joint) >= 20:
        _project_missing_v326(result, current, atr)
    return {'s1': result.get('support'), 's2': result.get('support2'),
            'r1': result.get('resistance'), 'r2': result.get('resistance2'),
            'close': current, 'asof': str(joint.iloc[-1]['date'].date()),
            'guess': sorted(k for k, q in result['level_quality'].items() if q == '推估')}
