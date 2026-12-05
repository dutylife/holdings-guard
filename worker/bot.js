// TIDEWISE 支壓查詢機器人（Cloudflare Worker，Telegram webhook）
//
// 打「台積」或「2330」→ 秒回昨天收盤算好的支一／支二／壓一／壓二。
// 數字來自 GitHub 每天收盤後算好的 levels.json（公式跟 TIDEWISE UP 一樣）。
// 盤中多一行：現價、今天最低、有沒有跌破支一又站回。
//
// 只有「主人」（OWNER_ID）和用邀請碼加入的人能查。
// 主人指令：設定邀請碼 xxxx／邀請碼／成員／移除 名字或ID／清除成員
//
// 需要的設定（部署時由 GitHub Actions 放進去）：
//   BOT_TOKEN、OWNER_ID、WEBHOOK_SECRET（secrets），MEMBERS（KV）

const TABLE_URL = 'https://raw.githubusercontent.com/dutylife/holdings-guard/table/levels.json';
const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) TIDEWISE-levels/1.0';
const MARKET_NAME = { TW: '上市', TWO: '上櫃' };
const HOLIDAYS = new Set([
  '2026-01-01', '2026-02-12', '2026-02-13', '2026-02-16', '2026-02-17', '2026-02-18', '2026-02-19',
  '2026-02-20', '2026-02-27', '2026-04-03', '2026-04-06', '2026-05-01', '2026-06-19', '2026-09-25',
  '2026-09-28', '2026-10-09', '2026-10-26', '2026-12-25',
  '2027-01-01', '2027-02-02', '2027-02-03', '2027-02-04', '2027-02-05', '2027-02-08', '2027-02-09',
  '2027-02-10', '2027-03-01', '2027-04-05', '2027-04-06', '2027-04-30', '2027-06-09', '2027-09-15',
  '2027-09-28', '2027-10-11', '2027-10-25', '2027-12-24', '2027-12-31',
]);
const MAX_LINES = 10;          // 一則訊息最多查幾檔
const MAX_FAILS = 5;           // 邀請碼打錯幾次就鎖一天

// ───────────── 時間 ─────────────
function twNow() {
  const d = new Date(Date.now() + 8 * 3600 * 1000);
  return { iso: d.toISOString().slice(0, 10), dow: d.getUTCDay(), min: d.getUTCHours() * 60 + d.getUTCMinutes() };
}
function isTradingDay(iso, dow) { return dow >= 1 && dow <= 5 && !HOLIDAYS.has(iso); }
function marketOpen() {
  const t = twNow();
  return isTradingDay(t.iso, t.dow) && t.min >= 9 * 60 && t.min < 13 * 60 + 36;
}

// ───────────── 格式 ─────────────
function fmt(v) {
  if (v === null || v === undefined) return '—';
  const n = Number(v);
  if (Math.abs(n - Math.round(n)) < 1e-6) return Math.round(n).toLocaleString('en-US');
  return n.toLocaleString('en-US', { minimumFractionDigits: 0, maximumFractionDigits: 2 });
}
const md = (iso) => `${Number(iso.slice(5, 7))}/${Number(iso.slice(8, 10))}`;
const norm = (s) => s.replace(/　/g, ' ')
  .replace(/[０-９]/g, (c) => String.fromCharCode(c.charCodeAt(0) - 0xFF10 + 48)).trim();

// ───────────── 支撐壓力表 ─────────────
let TABLE = null;
let TABLE_AT = 0;
async function table() {
  if (TABLE && Date.now() - TABLE_AT < 10 * 60 * 1000) return TABLE;
  try {
    const r = await fetch(TABLE_URL, { cf: { cacheTtl: 300, cacheEverything: true } });
    if (r.ok) {
      const t = await r.json();
      t.byName = new Map();
      for (const [code, row] of Object.entries(t.s || {})) t.byName.set(row[0], code);
      TABLE = t;
      TABLE_AT = Date.now();
    }
  } catch (e) {
    console.log('table fetch failed', e && e.name);
  }
  return TABLE;
}

function find(t, token) {
  const k = token.toUpperCase();
  if (t.s[k]) return [k];
  if (t.byName.has(token)) return [t.byName.get(token)];
  const hits = [];
  for (const [name, code] of t.byName) if (name.includes(token)) hits.push([name, code]);
  // 名稱開頭就對上的排前面，再來名字短的（「聯」→ 聯電、聯發科 會在前面）
  hits.sort((a, b) => (b[0].startsWith(token) - a[0].startsWith(token)) || (a[0].length - b[0].length)
    || a[1].localeCompare(b[1]));
  const out = hits.slice(0, 8).map((h) => h[1]);
  out.more = hits.length - out.length;
  return out;
}

// ───────────── 即時報價（Yahoo）─────────────
async function quote(code, market) {
  try {
    const url = `https://query1.finance.yahoo.com/v8/finance/chart/${code}.${market}?range=1d&interval=1m`;
    const r = await fetch(url, { headers: { 'User-Agent': UA, Accept: 'application/json' } });
    if (!r.ok) return null;
    const res = (((await r.json()).chart || {}).result || [])[0];
    if (!res) return null;
    const meta = res.meta || {};
    const q = ((res.indicators || {}).quote || [{}])[0] || {};
    const lows = (q.low || []).filter((x) => x !== null && x > 0);
    const closes = (q.close || []).filter((x) => x !== null && x > 0);
    const price = meta.regularMarketPrice || (closes.length ? closes[closes.length - 1] : null);
    let low = meta.regularMarketDayLow || null;
    if (lows.length) low = Math.min(...lows, ...(low ? [low] : []));
    const day = meta.regularMarketTime
      ? new Date(meta.regularMarketTime * 1000 + 8 * 3600 * 1000).toISOString().slice(0, 10) : null;
    return { price, low, day };
  } catch (e) {
    return null;
  }
}

// 跟守門員（guard.py status_line）同一套判斷
function statusLine(lv, q) {
  const { s1, s2, r1, r2 } = lv;
  const { low, price: p } = q;
  if (!low || !p) return null;
  if (s1 !== null && low < s1) {
    if (p >= s1) return '✅ 今天曾跌破支一，現價已站回支一上面 → 支一有撐';
    if (s2 !== null && low < s2) return p >= s2 ? '↩️ 今天跌破支二後拉回，但還在支一下面' : '🔴 現價在支二下面';
    return '🟡 現價在支一下面（還在支二上面）';
  }
  if (r2 !== null && p > r2) return '📈 現價站上壓二';
  if (r1 !== null && p > r1) return '📈 現價站上壓一';
  return '今天還沒碰到支一';
}

async function card(t, code) {
  const [name, market, s1, s2, r1, r2, close, asof] = t.s[code];
  const lv = { s1, s2, r1, r2 };
  const lines = [`🔎 ${code} ${name}（${MARKET_NAME[market] || market}）`];
  const today = twNow().iso;
  const q = await quote(code, market);
  if (q && q.day === today && asof < today && q.price) {
    const open = marketOpen();
    lines.push(`${open ? '現價' : '今天收盤'} ${fmt(q.price)}　今天最低 ${fmt(q.low)}`);
    lines.push(`支一 ${fmt(s1)}　支二 ${fmt(s2)}`);
    lines.push(`壓一 ${fmt(r1)}　壓二 ${fmt(r2)}（依 ${md(asof)} 收盤）`);
    const st = statusLine(lv, q);
    if (st) lines.push(st);
  } else {
    lines.push(`收盤價 ${fmt(q && q.price ? q.price : close)}`);
    lines.push(`支一 ${fmt(s1)}　支二 ${fmt(s2)}`);
    lines.push(`壓一 ${fmt(r1)}　壓二 ${fmt(r2)}（依 ${md(asof)} 收盤）`);
  }
  return lines.join('\n');
}

// ───────────── Telegram ─────────────
async function tg(env, method, body) {
  try {
    const r = await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/${method}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    return r.ok;
  } catch (e) {
    console.log('telegram failed', method);    // 不印網址：裡面有 token
    return false;
  }
}

const HELP_MEMBER = '打股票代號或名稱就好，例如：\n2330\n台積\n\n'
  + '一則訊息可以打好幾行，一次查好幾檔（最多 10 檔）。\n'
  + '數字是用前一個交易日收盤算的支一／支二／壓一／壓二；'
  + '盤中會多一行：今天有沒有跌破支一又站回。\n※ 僅供參考，不是買賣建議。';
const HELP_OWNER = HELP_MEMBER + '\n\n主人專用：\n設定邀請碼 xxxx　（朋友傳「加入 xxxx」就能用）\n'
  + '邀請碼　看現在的邀請碼\n成員　看誰加入了\n移除 名字或ID\n清除成員';
const STRANGER = '這是私人的支撐壓力查詢機器人。\n有邀請碼的話，傳「加入 邀請碼」。';

async function members(env) {
  const out = [];
  let cursor;
  do {
    const page = await env.MEMBERS.list({ prefix: 'm:', cursor });
    for (const k of page.keys) {
      const v = JSON.parse((await env.MEMBERS.get(k.name)) || '{}');
      out.push({ id: k.name.slice(2), name: v.name || '', at: v.at || '' });
    }
    cursor = page.list_complete ? null : page.cursor;
  } while (cursor);
  return out;
}

async function ownerCommand(env, text, send) {
  let m = text.match(/^設定邀請碼\s+(\S{4,32})$/);
  if (m) {
    await env.MEMBERS.put('invite', m[1]);
    await send(`邀請碼改成：${m[1]}\n朋友傳「加入 ${m[1]}」就能用。已經加入的人不受影響。`); return true;
  }
  if (text === '邀請碼') {
    const code = await env.MEMBERS.get('invite');
    await send(code ? `現在的邀請碼：${code}` : '還沒設定邀請碼。傳「設定邀請碼 xxxx」（4～32 個字）。'); return true;
  }
  if (text === '成員') {
    const list = await members(env);
    await send(list.length ? `目前 ${list.length} 人：\n` + list.map((x) => `${x.name}（${x.id}）`).join('\n')
      : '目前還沒有人加入。'); return true;
  }
  m = text.match(/^移除\s+(.+)$/);
  if (m) {
    const key = m[1].trim();
    const hit = (await members(env)).filter((x) => x.id === key || x.name === key);
    for (const x of hit) await env.MEMBERS.delete('m:' + x.id);
    await send(hit.length ? `已移除：${hit.map((x) => x.name || x.id).join('、')}` : `成員裡找不到「${key}」`); return true;
  }
  if (text === '清除成員') {
    const list = await members(env);
    for (const x of list) await env.MEMBERS.delete('m:' + x.id);
    await send(`已清除 ${list.length} 位成員。`); return true;
  }
  return false;
}

async function handle(update, env) {
  const msg = update.message;
  if (!msg || !msg.text || !msg.chat || msg.chat.type !== 'private') return;
  const uid = String((msg.from && msg.from.id) || msg.chat.id);
  const who = [msg.from && msg.from.first_name, msg.from && msg.from.last_name].filter(Boolean).join(' ')
    || (msg.from && msg.from.username) || uid;
  const send = (text) => tg(env, 'sendMessage', { chat_id: msg.chat.id, text, disable_web_page_preview: true });
  const text = norm(msg.text);
  const owner = uid === String(env.OWNER_ID).trim();
  const member = owner || !!(await env.MEMBERS.get('m:' + uid));

  // 加入
  const join = text.match(/^\/?(加入|join)\s*(\S*)$/i);
  if (join && !owner) {
    if (member) return send('你已經可以用了。\n\n' + HELP_MEMBER);
    const fails = Number((await env.MEMBERS.get('f:' + uid)) || 0);
    if (fails >= MAX_FAILS) return send('邀請碼錯太多次，明天再試。');
    const invite = await env.MEMBERS.get('invite');
    if (invite && join[2] === invite) {
      await env.MEMBERS.put('m:' + uid, JSON.stringify({ name: who, at: twNow().iso }));
      await env.MEMBERS.delete('f:' + uid);
      await tg(env, 'sendMessage', { chat_id: env.OWNER_ID, text: `👤 ${who} 用邀請碼加入了查詢機器人（ID ${uid}）` });
      return send('加入成功 ✅\n\n' + HELP_MEMBER);
    }
    await env.MEMBERS.put('f:' + uid, String(fails + 1), { expirationTtl: 86400 });
    return send('邀請碼不對。');
  }
  if (!member) return send(STRANGER);
  if (owner && (await ownerCommand(env, text, send))) return;
  if (/^\/?(start|help|說明|指令|\?|？)$/i.test(text)) return send(owner ? HELP_OWNER : HELP_MEMBER);

  const t = await table();
  if (!t) return send('支撐壓力表暫時讀不到，等一下再試。');
  const tokens = text.split('\n').map((x) => x.replace(/^查(詢)?\s*/, '').trim()).filter(Boolean).slice(0, MAX_LINES);
  for (const token of tokens) {
    const hits = find(t, token);
    if (!hits.length) await send(`找不到「${token}」。請打股票代號或名稱，例如 2330 或 台積。`);
    else if (hits.length > 1) {
      await send('有好幾檔符合，請改打代號：\n' + hits.map((c) => `${c} ${t.s[c][0]}`).join('\n')
        + (hits.more ? `\n……還有 ${hits.more} 檔，名字打完整一點會更準` : ''));
    }
    else await send(await card(t, hits[0]));
  }
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (request.method !== 'POST' || url.pathname !== '/telegram') {
      return new Response('TIDEWISE levels bot', { status: 200 });
    }
    if (request.headers.get('X-Telegram-Bot-Api-Secret-Token') !== env.WEBHOOK_SECRET) {
      return new Response('forbidden', { status: 403 });
    }
    let update;
    try { update = await request.json(); } catch (e) { return new Response('bad request', { status: 400 }); }
    ctx.waitUntil(handle(update, env).catch((e) => console.log('handle error', e && e.name)));
    return new Response('ok');
  },
};

export { handle, statusLine, fmt, find, twNow, card };
