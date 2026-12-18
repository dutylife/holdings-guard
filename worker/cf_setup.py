# -*- coding: utf-8 -*-
"""部署查詢機器人時用的小工具（GitHub Actions 裡跑）。不印任何金鑰。

  python cf_setup.py prepare            → 準備 KV（成員名單）和 workers.dev 網址，結果寫進 GITHUB_OUTPUT
  python cf_setup.py webhook URL SECRET → 叫 Telegram 把訊息送到這個網址
"""
import json
import os
import random
import re
import string
import sys
import urllib.error
import urllib.request

API = 'https://api.cloudflare.com/client/v4'
KV_TITLE = 'tidewise-members'


def cf(method, path, body=None):
    req = urllib.request.Request(API + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={'Authorization': 'Bearer ' + os.environ['CLOUDFLARE_API_TOKEN'],
                                          'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except ValueError:
            return {'success': False, 'errors': [{'message': f'HTTP {e.code}'}]}


def errors(res):
    return '；'.join(str(e.get('message')) for e in res.get('errors') or []) or '不明原因'


def output(key, value):
    with open(os.environ.get('GITHUB_OUTPUT', '/dev/null'), 'a', encoding='utf-8') as fh:
        fh.write(f'{key}={value}\n')


def prepare():
    acct = os.environ['CLOUDFLARE_ACCOUNT_ID'].strip()
    # 1) KV：存「誰用邀請碼加入了」
    res = cf('GET', f'/accounts/{acct}/storage/kv/namespaces?per_page=100')
    if not res.get('success'):
        print('Cloudflare 拒絕讀取 KV：' + errors(res))
        print('→ 檢查 CLOUDFLARE_ACCOUNT_ID 是否正確、API token 是不是用「Edit Cloudflare Workers」範本建的')
        sys.exit(1)
    kv = next((n['id'] for n in res.get('result') or [] if n.get('title') == KV_TITLE), None)
    if not kv:
        res = cf('POST', f'/accounts/{acct}/storage/kv/namespaces', {'title': KV_TITLE})
        if not res.get('success'):
            print('建立 KV 失敗：' + errors(res))
            sys.exit(1)
        kv = res['result']['id']
        print('已建立 KV（成員名單）')
    else:
        print('KV（成員名單）已經有了')
    output('kv', kv)
    # 2) workers.dev 子網域：新帳號第一次要先取一個
    res = cf('GET', f'/accounts/{acct}/workers/subdomain')
    sub = (res.get('result') or {}).get('subdomain') if res.get('success') else None
    if not sub:
        for name in ['dutylife', 'dutylife-tw'] + [
                'dutylife-' + ''.join(random.choices(string.ascii_lowercase + string.digits, k=5)) for _ in range(3)]:
            res = cf('PUT', f'/accounts/{acct}/workers/subdomain', {'subdomain': name})
            if res.get('success'):
                sub = name
                print(f'已建立 workers.dev 子網域：{name}')
                break
            print(f'子網域 {name} 不能用：' + errors(res))
        if not sub:
            print('→ 到 Cloudflare 網站左邊 Workers & Pages 點一次，讓它幫你建立子網域，再重跑')
            sys.exit(1)
    else:
        print(f'workers.dev 子網域：{sub}')
    output('sub', sub)


def bot_token():
    """去掉空白、換行、前面多打的 bot。"""
    t = re.sub(r'\s+', '', os.environ.get('BOT_TOKEN', ''))
    if t.lower().startswith('bot') and t[3:4].isdigit():
        t = t[3:]
    return t


def checkbot():
    """問 Telegram 這串 token 是哪個機器人的（只印機器人帳號，不印 token）。"""
    t = bot_token()
    ok_shape = bool(re.fullmatch(r'\d{6,12}:[A-Za-z0-9_-]{30,40}', t))
    print(f'LEVELS_BOT_TOKEN：長度 {len(t)}，格式{"看起來正常" if ok_shape else "不對（應該是：一串數字＋冒號＋約 35 個英數字）"}')
    try:
        with urllib.request.urlopen(f'https://api.telegram.org/bot{t}/getMe', timeout=30) as r:
            me = json.loads(r.read()).get('result') or {}
        print(f'這串 token 屬於：@{me.get("username")}')
    except urllib.error.HTTPError as e:
        print(f'Telegram 不認得這串 token（HTTP {e.code}）→ 請到 BotFather 重新複製 dutylife_sr_bot 的 token，'
              '在 GitHub Secrets 按 LEVELS_BOT_TOKEN 右邊的鉛筆更新')
        sys.exit(1)


def secrets_json(secret):
    out = {'BOT_TOKEN': bot_token(), 'OWNER_ID': os.environ['OWNER_ID'].strip(), 'WEBHOOK_SECRET': secret}
    key = re.sub(r'\s+', '', os.environ.get('SUMMARY_KEY', '')).strip('"\'')
    if key:
        out['SUMMARY_KEY'] = key          # 電腦上傳籌碼摘要用（個股診斷卡）
    print(json.dumps(out))


def webhook(url, secret):
    token = bot_token()
    body = {'url': url, 'secret_token': secret, 'allowed_updates': ['message', 'callback_query'], 'drop_pending_updates': True}
    req = urllib.request.Request(f'https://api.telegram.org/bot{token}/setWebhook', method='POST',
                                 data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
    import time
    for attempt in range(5):          # 網路偶爾不通：重試，不然 Worker 拿到新密碼、Telegram 還是舊的，機器人會不回話
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                res = json.loads(r.read())
            break
        except urllib.error.HTTPError as e:
            res = {'ok': False, 'description': f'HTTP {e.code}（多半是 LEVELS_BOT_TOKEN 貼錯）'}
            break
        except Exception as e:
            res = {'ok': False, 'description': type(e).__name__}
            time.sleep(5 * (attempt + 1))
    if not res.get('ok'):
        print('Telegram 設定失敗：' + str(res.get('description')))
        sys.exit(1)
    print('Telegram 已經把查詢機器人的訊息接到 Cloudflare')
    cmds = {'commands': [{'command': 'help', 'description': '怎麼查'}]}
    req = urllib.request.Request(f'https://api.telegram.org/bot{token}/setMyCommands', method='POST',
                                 data=json.dumps(cmds).encode(), headers={'Content-Type': 'application/json'})
    try:
        urllib.request.urlopen(req, timeout=30).read()
    except Exception:
        pass


if __name__ == '__main__':
    if sys.argv[1] == 'prepare':
        prepare()
    elif sys.argv[1] == 'webhook':
        webhook(sys.argv[2], sys.argv[3])
    elif sys.argv[1] == 'checkbot':
        checkbot()
    elif sys.argv[1] == 'secrets':
        secrets_json(sys.argv[2])
