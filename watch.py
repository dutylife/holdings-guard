# -*- coding: utf-8 -*-
"""盯盤條件（12/19）：持股以外，指定幾檔股票、幾條價位，碰到就通知。

在守門員打（一行一檔，可以一次貼好幾行）：
  盯 世芯 上 4870 量 6000 下 4460 融資 500
  盯 啟碁 上 266 量 1.5倍 下 250.5 240.5 投信 1000 融資 3%
  盯              → 看目前在盯哪些
  不盯 世芯        → 取消

  上 X      盤中碰到 X → 👀；收盤站上 X 而且量夠 → 🚀（量：張數，或「1.5倍」＝20 日均量的倍數；沒寫就 1.5 倍）
  下 X Y…   收盤跌破 → ⚠️（寫兩條：第一條＝先減碼、最後一條＝照規則賣；只寫一條＝短線結束）
  投信 N    投信前一天還在買，今天轉成賣超 N 張以上 → ⚠️（證交所 T86，只有上市股）
  融資 N / N%  融資單日增加 N 張（或前一天餘額的 N%）以上、股價漲不到 1% → ⚠️（證交所 MI_MARGN，晚上 21:30 後）

每檔每個條件一天只通知一次。盯的清單存在加密存檔裡，repo 公開也看不到。
log 只印「幾則」，不印代號、價位（repo 是公開的）。
"""
from __future__ import annotations

import re
from datetime import date

import requests

UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) TIDEWISE-guard/1.0'}
T86 = 'https://www.twse.com.tw/rwd/zh/fund/T86'
MARGIN = 'https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN'
FLAT_CHG = 1.0          # 融資大增時，股價漲幅不到這個 % 才算「漲不動」
DEFAULT_VOL_X = 1.5

NUM = r'(\d+(?:\.\d+)?)'


def parse(text):
    """「世芯 上 4870 量 6000 下 4460 融資 500」→ (股票, 規則 dict)；格式不對回 (None, 錯誤說明)。"""
    t = text.replace('　', ' ').replace('％', '%').strip()
    m = re.match(r'^(\S+)\s*(.*)$', t)
    if not m:
        return None, '格式：盯 世芯 上 4870 下 4460'
    token, rest = m.group(1), m.group(2)
    rule = {'up': None, 'vol': None, 'vol_x': None, 'down': [], 'trust': None, 'margin': None, 'margin_pct': None}
    for key, val in re.findall(r'(上|量|下|投信|融資)\s*((?:\d+(?:\.\d+)?(?:\s*倍|\s*%|\s*張)?\s*)+)', rest):
        nums = re.findall(NUM + r'\s*(倍|%|張)?', val)
        if key == '上':
            rule['up'] = float(nums[0][0])
        elif key == '量':
            v, unit = nums[0]
            if unit == '倍':
                rule['vol_x'] = float(v)
            else:
                rule['vol'] = int(float(v))
        elif key == '下':
            rule['down'] = sorted({float(v) for v, _u in nums}, reverse=True)
        elif key == '投信':
            rule['trust'] = int(float(nums[0][0]))
        elif key == '融資':
            v, unit = nums[0]
            if unit == '%':
                rule['margin_pct'] = float(v)
            else:
                rule['margin'] = int(float(v))
    if rule['up'] is None and not rule['down'] and rule['trust'] is None \
            and rule['margin'] is None and rule['margin_pct'] is None:
        return None, '要寫至少一個條件，例如：盯 世芯 上 4870 下 4460'
    if rule['up'] is not None and rule['vol'] is None and rule['vol_x'] is None:
        rule['vol_x'] = DEFAULT_VOL_X
    return token, rule


def fmt(v):
    if v is None:
        return '—'
    v = float(v)
    return f'{v:,.0f}' if v == int(v) else f'{v:,.2f}'.rstrip('0').rstrip('.')


def signed(v, d=0):
    """+1,889／−1,500（負號用全形減號，不會動到股名裡的 -KY）。"""
    return f'{v:+,.{d}f}'.replace('-', '−')


def describe(rule):
    parts = []
    if rule.get('up') is not None:
        need = f'量 {rule["vol"]:,} 張' if rule.get('vol') else f'量 {rule.get("vol_x") or DEFAULT_VOL_X:g} 倍均量'
        parts.append(f'上 {fmt(rule["up"])}（{need}）')
    if rule.get('down'):
        parts.append('下 ' + '、'.join(fmt(x) for x in rule['down']))
    if rule.get('trust'):
        parts.append(f'投信轉賣 {rule["trust"]:,} 張')
    if rule.get('margin'):
        parts.append(f'融資 +{rule["margin"]:,} 張')
    if rule.get('margin_pct'):
        parts.append(f'融資 +{rule["margin_pct"]:g}%')
    return '｜'.join(parts)


def down_note(rule, px, s2):
    """跌破哪一條、要做什麼。"""
    downs = rule.get('down') or []
    if len(downs) == 1:
        tail = f'；下一關支二 {fmt(s2)}，跌破照規則賣' if s2 else ''
        return '這波短線結束，先減碼' + tail
    if px == downs[-1]:
        return '這波結束，照規則賣'
    return f'第一個警訊，先減碼（下一條 {fmt(downs[downs.index(px) + 1])}）'


def _num(s):
    try:
        return int(str(s).replace(',', '').strip())
    except (TypeError, ValueError):
        return None


def trust_nets(d: date, codes):
    """那天每檔的投信買賣超（張）；證交所還沒公布回傳 None。"""
    r = requests.get(T86, params={'date': d.strftime('%Y%m%d'), 'selectType': 'ALLBUT0999', 'response': 'json'},
                     headers=UA, timeout=30)
    j = r.json()
    if j.get('stat') != 'OK' or j.get('date') != d.strftime('%Y%m%d'):
        return None
    fields = j.get('fields') or []
    try:
        k = next(i for i, f in enumerate(fields) if f.startswith('投信買賣超'))
    except StopIteration:
        return None
    out = {}
    for row in j.get('data') or []:
        c = str(row[0]).strip()
        if c in codes:
            v = _num(row[k])
            if v is not None:
                out[c] = v / 1000
    return out


def margin_rows(d: date, codes):
    """那天每檔的融資（前日餘額、今日餘額，張）；還沒公布回傳 None。"""
    r = requests.get(MARGIN, params={'date': d.strftime('%Y%m%d'), 'selectType': 'ALL', 'response': 'json'},
                     headers=UA, timeout=40)
    j = r.json()
    if j.get('stat') != 'OK' or j.get('date') != d.strftime('%Y%m%d'):
        return None
    out = {}
    for t in j.get('tables') or []:
        f = t.get('fields') or []
        if not f or '代號' not in f[0]:
            continue
        for row in t.get('data') or []:
            c = str(row[0]).strip()
            if c in codes:
                out[c] = (_num(row[5]), _num(row[6]))
    return out or None
