// TIDEWISE 支壓查詢機器人（Cloudflare Worker，Telegram webhook）
//
// 打「台積」或「2330」→ 秒回昨天收盤算好的支一／支二／壓一／壓二。
// 數字來自 GitHub 每天收盤後算好的 levels.json（公式跟 TIDEWISE UP 一樣）。
// 盤中多一行：現價、今天最低、有沒有跌破支一又站回。
//
// 只有「主人」（OWNER_ID）和用邀請碼加入的人能查。
// 主人指令：設定邀請碼 xxxx／邀請碼／成員／移除 名字或ID／清除成員／開放診斷／關閉診斷
//
// 個股診斷卡：電腦上的 TIDEWISE UP 每次更新資料後，把每檔的大戶線、千張大戶、法人、借券、▲◆
// 算好傳到 POST /summary（用 SUMMARY_KEY），存在 KV（sum:代號前兩碼）。查股票時接在支壓下面。
// 預設只有主人看得到；主人傳「開放診斷」後，加入的朋友也看得到。
//
// 診斷卡下面有「📊 法人買賣超」按鈕（12/19）：按了傳一張近 20 日外資買賣超＋收盤的圖（QuickChart 畫）
// 和外資／投信／自營的表。資料也是電腦傳上來的摘要（rec.fl）。圖上只有數字，中文都在圖下的說明裡。
//
// 需要的設定（部署時由 GitHub Actions 放進去）：
//   BOT_TOKEN、OWNER_ID、WEBHOOK_SECRET、SUMMARY_KEY（secrets），MEMBERS（KV）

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
// 股票名稱連到 CMoney「籌碼K線」（手機有裝 App 會直接打開，跟 DipHunter 用同一個網址）
const esc = (t) => String(t).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const chipLink = (code, name) => `<a href="https://www.cmoney.tw/finance/${encodeURIComponent(code)}/f00025">${esc(name)}</a>`;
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
// 即時報價：先問證交所 MIS（約 5 秒更新）；不行才用 Yahoo（台股固定晚 20 分鐘，12/10 實測）
const misNum = (x) => { const v = parseFloat(String(x ?? '').split('_')[0]); return v > 0 ? v : null; };
async function quoteMis(code, market) {
  try {
    const ch = `${market === 'TWO' ? 'otc' : 'tse'}_${code}.tw`;
    const url = `https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch=${ch}&json=1&delay=0&_=${Date.now()}`;
    const r = await fetch(url, { headers: { 'User-Agent': UA, Accept: 'application/json',
      Referer: 'https://mis.twse.com.tw/stock/index.jsp' } });
    if (!r.ok) return null;
    const x = ((await r.json()).msgArray || [])[0];
    if (!x || !/^\d{8}$/.test(String(x.d || ''))) return null;
    const price = misNum(x.z) || misNum(x.pz) || misNum(x.b) || misNum(x.a);   // 不用開盤價頂
    const low = misNum(x.l);
    if (!price || !low) return null;
    const d = String(x.d);
    return { price, low, day: `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}`, src: 'mis' };
  } catch (e) {
    return null;
  }
}

// Yahoo 奇摩股市（台灣站）：延遲 0，Cloudflare 也連得到（12/10 實測；證交所 MIS 從 Cloudflare 連不到）
async function quoteYtw(code, market) {
  try {
    const url = `https://tw.stock.yahoo.com/_td-stock/api/resource/StockServices.stockList;symbols=${code}.${market}`;
    const r = await fetch(url, { headers: { 'User-Agent': UA, Accept: 'application/json' } });
    if (!r.ok) return null;
    const x = ((await r.json()) || [])[0];
    if (!x) return null;
    const raw = (k) => { const v = x[k] && typeof x[k] === 'object' ? x[k].raw : x[k]; const n = parseFloat(v); return n > 0 ? n : null; };
    const price = raw('price');
    const low = raw('regularMarketDayLow');
    const t = Date.parse(x.regularMarketTime);
    if (!price || !low || !t) return null;
    return { price, low, day: new Date(t + 8 * 3600 * 1000).toISOString().slice(0, 10), src: 'ytw' };
  } catch (e) {
    return null;
  }
}

async function quote(code, market) {
  const live = (await quoteYtw(code, market)) || (await quoteMis(code, market));
  if (live) return live;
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

// 回傳 Telegram HTML（parse_mode: 'HTML'）：名稱是籌碼K線連結，其他文字都跳脫
async function card(t, code, opt = {}) {
  const [name, market, s1, s2, r1, r2, close, asof] = t.s[code];
  const lv = { s1, s2, r1, r2 };
  const head = `🔎 ${esc(code)} ${chipLink(code, name)}（${esc(MARKET_NAME[market] || market)}）`;
  const lines = [];
  const today = twNow().iso;
  const [q, sum] = await Promise.all([quote(code, market),
    opt.diag ? summaryFor(opt.env, code) : Promise.resolve(null)]);
  let live = null;
  if (q && q.day === today && asof < today && q.price) {
    const open = marketOpen();
    live = { price: q.price, open };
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
  if (sum && sum.rec) lines.push(...diagLines(sum.rec, live, asof));
  else if (opt.owner && sum) {
    lines.push('', sum.meta ? `📋 電腦傳上來的資料（${md(sum.meta.asof)}）裡沒有這檔`
      : '📋 還沒收到電腦傳上來的籌碼資料（TIDEWISE UP 設定頁填好上傳密碼，按「立即上傳」）');
  }
  opt.hasFl = !!(sum && sum.rec && Array.isArray(sum.rec.fl) && sum.rec.fl.length);
  return [head, ...lines.map(esc)].join('\n');
}

// ───────────── 個股診斷卡（電腦傳上來的籌碼摘要）─────────────
const CHECK = (b) => (b ? '✅' : '⚪');
function sgn(v, unit = '') {
  if (v === null || v === undefined) return '—';
  const n = Number(v);
  return (n > 0 ? '+' : n < 0 ? '−' : '') + fmt(Math.abs(n)) + unit;
}
const sgnPct = (v) => (v === null || v === undefined ? '—' : sgn(Math.round(v * 10) / 10, '%'));

async function summaryFor(env, code) {
  try {
    const [meta, bucket] = await Promise.all([
      env.MEMBERS.get('sum:meta', { type: 'json', cacheTtl: 60 }),
      env.MEMBERS.get('sum:' + code.slice(0, 2), { type: 'json', cacheTtl: 60 }),
    ]);
    return { meta, rec: bucket ? bucket[code] || null : null };
  } catch (e) {
    console.log('summary read failed', e && e.name);
    return { meta: null, rec: null };
  }
}

// live：{ price, open }（盤中現價或今天收盤）；levelsAsof：支壓表的日期
function diagLines(rec, live, levelsAsof) {
  const ok = String(rec.ok || '00000').split('').map((x) => x === '1');
  const L = ['', `📋 籌碼診斷（依 ${md(rec.d)} 收盤）`];
  const px = live && live.price ? live.price : rec.c;
  const pxWord = live && live.price ? (live.open ? '現價' : '今天收盤') : '收盤';
  if (rec.hc) {
    const d = (px / rec.hc - 1) * 100;
    let trend = '';
    if (rec.hc20) trend = rec.hc > rec.hc20 * 1.005 ? '，往上走' : rec.hc < rec.hc20 * 0.995 ? '，往下走' : '，持平';
    const where = Math.abs(d) < 0.5 ? `貼近大戶線（${d >= 0 ? '+' : '−'}${Math.abs(d).toFixed(1)}%）`
      : `在${d >= 0 ? '上方' : '下方'} ${sgnPct(d)}`;
    L.push(`${CHECK(ok[0])} 大戶線 ${fmt(rec.hc)}${trend}｜${pxWord}${where}`);
  } else {
    L.push('⚪ 大戶線：千張大戶資料不夠，算不出來');
  }
  if (rec.tr) {
    const [d, ratio, w1, w4, streak] = rec.tr;
    L.push(`${CHECK(ok[1])} 千張大戶 ${fmt(ratio)}%｜週 ${sgn(w1)}、4週 ${sgn(w4)}`
      + `${streak >= 2 ? `，連增 ${streak} 週` : ''}（${md(d)} 集保）`);
  } else {
    L.push('⚪ 千張大戶：沒有集保資料');
  }
  if (rec.sb) {
    const [d, bal, chg] = rec.sb;
    L.push(`${CHECK(ok[2])} 借券 ${fmt(bal)} 張｜5日 ${sgnPct(chg)}${ok[2] ? '，空軍撤退' : ''}`
      + `${d !== rec.d ? `（${md(d)}）` : ''}`);
  } else {
    L.push('⚪ 借券：沒有資料');
  }
  const f = rec.f || [];
  L.push(`${CHECK(ok[3])} 法人 今天 ${sgn(f[0])}、3日 ${sgn(f[1])} 張｜5日 外資 ${sgn(f[3])}、投信 ${sgn(f[4])}`);
  const lb = rec.lb;
  L.push(`${CHECK(ok[4])} 近20日有 ▲` + (lb ? `｜上次 ${md(lb[0])}（${lb[1] ? `${lb[1]} 個交易日前` : '當天'}）` : '｜沒有'));
  const n = ok.filter(Boolean).length;
  L.push(`◆ 共振加碼條件 ${n}/5${n === 5 ? '（全部符合）' : ''}`);
  if (rec.sig) {
    const [kind, d, price] = rec.sig;
    L.push(`🔔 買訊：${kind === '◆' ? '◆ 共振加碼' : '▲ 初次買訊'} ${md(d)}（${fmt(price)}）`);
  }
  if (rec.trk && rec.trk[0] !== 'next') {        // v16.2 最近一次 ▲ 之後走到哪一步
    const [st, sd, ed, entry, ret, peak, pd, waited, redD, orD] = rec.trk;
    const tag = st === 'red' ? `🔴 收破支二 ${md(redD)}` : st === 'wait' ? `⏳ ${waited} 天沒創高`
      : st === 'orange' ? `🟠 爆量收黑 ${md(orD)}（回測：先賣一半）` : '🟢 還在走';
    L.push(`📍 ▲ ${md(sd)} 之後：${ed ? `${md(ed)} 進 ${fmt(entry)}，${sgn(ret, '%')}` : ''}`
      + `｜最高 ${fmt(peak)}（${md(pd)}）｜${tag}`);
  } else if (rec.trk) {
    L.push(`📍 ▲ ${md(rec.trk[1])} 剛出：明天才算進場`);
  }
  if (rec.hc && rec.bx) {
    const [lo, up, width, trig] = rec.bx;
    const need = Math.max(trig, rec.hc);
    if (width > 23) L.push(`▲ 整理區 ${fmt(lo)}～${fmt(up)} 寬 ${fmt(width)}%：波動太大，還不算整理`);
    else if (rec.c > trig) L.push(`▲ 已經在整理區（${fmt(lo)}～${fmt(up)}）上面`);
    else if (lb && lb[1] < 4) L.push('▲ 5 個交易日內出過 ▲，先不重複');
    else {
      L.push(`▲ 收盤高於 ${fmt(Math.round(need * 100) / 100)} 會出 ▲`
        + `（整理區 ${fmt(lo)}～${fmt(up)}${need > trig ? '，也要在大戶線上' : ''}）`);
    }
  }
  if (levelsAsof && rec.d < levelsAsof) L.push(`（電腦上的資料停在 ${md(rec.d)}：開電腦按「全部更新」就會更新）`);
  L.push('※ 僅供參考，不是買賣建議。');
  return L;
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
const HELP_DIAG = '\n\n下面的「籌碼診斷」：大戶線、千張大戶、借券、法人、近20日▲，'
  + '✅ 是 ◆ 共振加碼的條件有符合；「收盤高於 X 會出 ▲」是照 TIDEWISE 的買訊公式推算的突破價。'
  + '\n回覆下面的「📊 法人買賣超」按鈕：近 20 日外資買賣超的圖，和外資／投信／自營的表。';
const HELP_OWNER = HELP_MEMBER + HELP_DIAG + '\n\n主人專用：\n設定邀請碼 xxxx　（朋友傳「加入 xxxx」就能用）\n'
  + '邀請碼　看現在的邀請碼\n成員　看誰加入了\n移除 名字或ID\n清除成員\n'
  + '開放診斷／關閉診斷　朋友看不看得到籌碼診斷（預設看不到）';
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
  if (text === '開放診斷' || text === '關閉診斷') {
    const on = text === '開放診斷';
    if (on) await env.MEMBERS.put('diag_open', '1'); else await env.MEMBERS.delete('diag_open');
    await send(on ? '已開放：加入的朋友查股票時也會看到籌碼診斷。' : '已關閉：籌碼診斷只有你看得到。'); return true;
  }
  if (text === '清除成員') {
    const list = await members(env);
    for (const x of list) await env.MEMBERS.delete('m:' + x.id);
    await send(`已清除 ${list.length} 位成員。`); return true;
  }
  return false;
}

async function handle(update, env) {
  if (update.callback_query) return handleCallback(update.callback_query, env);
  const msg = update.message;
  if (!msg || !msg.text || !msg.chat || msg.chat.type !== 'private') return;
  const uid = String((msg.from && msg.from.id) || msg.chat.id);
  const who = [msg.from && msg.from.first_name, msg.from && msg.from.last_name].filter(Boolean).join(' ')
    || (msg.from && msg.from.username) || uid;
  const send = (text) => tg(env, 'sendMessage', { chat_id: msg.chat.id, text, disable_web_page_preview: true });
  const sendHtml = (html) => tg(env, 'sendMessage', { chat_id: msg.chat.id, text: html, parse_mode: 'HTML',
    disable_web_page_preview: true });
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
  const diag = owner || (await env.MEMBERS.get('diag_open')) === '1';
  if (/^\/?(start|help|說明|指令|\?|？)$/i.test(text)) {
    return send(owner ? HELP_OWNER : HELP_MEMBER + (diag ? HELP_DIAG : ''));
  }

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
    else {
      const opt = { env, diag, owner };
      const html = await card(t, hits[0], opt);
      if (opt.hasFl) {
        await tg(env, 'sendMessage', { chat_id: msg.chat.id, text: html, parse_mode: 'HTML', disable_web_page_preview: true,
          reply_markup: { inline_keyboard: [[{ text: '📊 法人買賣超（20 日）', callback_data: 'fl:' + hits[0] }]] } });
      } else await sendHtml(html);
    }
  }
}

// ───────────── 📊 法人買賣超（按鈕）─────────────
const FL_UP = '#E24B4A', FL_DN = '#1D9E75', FL_LINE = '#E08A1E';
// 等寬字裡中文佔兩格：照顯示寬度補空白，表格才會對齊
const dispW = (t) => [...String(t)].reduce((n, ch) => n + (/[\u2E80-\uFFEF]/.test(ch) ? 2 : 1), 0);
const padW = (t, w) => ' '.repeat(Math.max(0, w - dispW(t))) + t;
const mmdd = (s) => `${Number(s.slice(0, 2))}/${s.slice(2)}`;
function lotsTxt(v, minus = '−') {
  if (v === null || v === undefined) return '—';
  const n = Math.round(Number(v));
  return n === 0 ? '0' : (n > 0 ? '+' : minus) + Math.abs(n).toLocaleString('en-US');
}

function flowSummary(fl, k, name) {
  const v = fl.map((r) => r[k]).filter((x) => x !== null && x !== undefined);
  if (!v.length) return `${name}：沒有資料`;
  const last = v[v.length - 1];
  const sign = Math.sign(last);
  let run = 0;
  for (let i = v.length - 1; i >= 0 && sign !== 0 && Math.sign(v[i]) === sign; i--) run++;
  const sum = (a) => a.reduce((x, y) => x + y, 0);
  const head = sign ? `${name}連 ${run} 天${sign > 0 ? '買超' : '賣超'}` : `${name}最近一天沒買沒賣`;
  return `${head}・近 5 日 ${lotsTxt(sum(v.slice(-5)))}・近 ${v.length} 日 ${lotsTxt(sum(v))} 張`;
}

// 說明＋表（Telegram 圖片說明最多 1024 字）
function flowCaption(code, name, rec) {
  const fl = rec.fl;
  const head = [`📊 ${esc(code)} ${esc(name)}　法人買賣超（張）`,
    esc(flowSummary(fl, 1, '外資')), esc(flowSummary(fl, 2, '投信'))];
  // 每欄寬度照最長的數字算，再空一格（華通外資 −14,469 這種五位數也不會黏在一起）
  const heads = ['日期', '外資', '投信', '自營', '收盤'];
  const build = (comma) => {
    const n = (v) => (comma ? lotsTxt(v, '-') : lotsTxt(v, '-').replace(/,/g, ''));
    const cs = [...fl].reverse().slice(0, 10).map((r) => [mmdd(r[0]), n(r[1]), n(r[2]), n(r[3]), fmt(r[4])]);
    const ws = heads.map((h, i) => Math.max(dispW(h), ...cs.map((c) => dispW(c[i]))) + (i ? 1 : 0));
    return [cs, ws];
  };
  let [cells, widths] = build(true);
  if (widths.reduce((a, b) => a + b, 0) > 31) [cells, widths] = build(false);   // 手機一行大約 31 格：太寬就拿掉千分位
  const line = (c) => c.map((x, i) => padW(x, widths[i])).join('');
  const rows = [line(heads), ...cells.map(line)];
  const tail = `紅綠柱＝外資買賣超、橘線＝收盤（資料到 ${md(rec.d)}）`;
  let out = head.join('\n') + `\n<pre>${esc(rows.join('\n'))}</pre>\n` + esc(tail);
  while (out.length > 1000 && rows.length > 4) {      // 保險：太長就少幾天
    rows.pop();
    out = head.join('\n') + `\n<pre>${esc(rows.join('\n'))}</pre>\n` + esc(tail);
  }
  return out;
}

function flowChartConfig(rec) {
  const fl = rec.fl;
  const nets = fl.map((r) => (r[1] === null ? 0 : r[1]));
  return {
    type: 'bar',
    data: {
      labels: fl.map((r) => mmdd(r[0])),
      datasets: [
        { type: 'line', data: fl.map((r) => r[4]), yAxisID: 'p', borderColor: FL_LINE, backgroundColor: 'rgba(0,0,0,0)',
          borderWidth: 3, pointRadius: 3, pointBackgroundColor: FL_LINE, fill: false, lineTension: 0 },
        { type: 'bar', data: nets, yAxisID: 'n', backgroundColor: nets.map((v) => (v >= 0 ? FL_UP : FL_DN)) },
      ],
    },
    options: {
      legend: { display: false },
      layout: { padding: { top: 12, right: 4 } },
      scales: {
        xAxes: [{ gridLines: { display: false }, ticks: { fontSize: 13, maxRotation: 0, autoSkip: true, maxTicksLimit: 6 } }],
        yAxes: [
          { id: 'n', position: 'left', ticks: { fontSize: 13 }, gridLines: { color: '#EEEEEE', zeroLineColor: '#999999' } },
          { id: 'p', position: 'right', ticks: { fontSize: 13, fontColor: FL_LINE }, gridLines: { display: false } },
        ],
      },
    },
  };
}

async function flowChartPng(rec) {
  try {
    const r = await fetch('https://quickchart.io/chart', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ chart: flowChartConfig(rec), width: 720, height: 420, backgroundColor: 'white', format: 'png' }),
    });
    const type = r.headers.get('content-type') || '';
    if (!r.ok || !type.startsWith('image/')) return null;
    return await r.arrayBuffer();
  } catch (e) {
    console.log('quickchart failed', e && e.name);
    return null;
  }
}

async function handleCallback(cq, env) {
  const uid = String((cq.from && cq.from.id) || '');
  const chat = cq.message && cq.message.chat && cq.message.chat.id;
  const answer = (text) => tg(env, 'answerCallbackQuery', { callback_query_id: cq.id, ...(text ? { text } : {}) });
  const m = String(cq.data || '').match(/^fl:([0-9A-Z]{4,6})$/);
  if (!m || !chat) return answer();
  const owner = uid === String(env.OWNER_ID).trim();
  const member = owner || !!(await env.MEMBERS.get('m:' + uid));
  const diag = owner || (member && (await env.MEMBERS.get('diag_open')) === '1');
  if (!diag) return answer('沒有權限看這個');
  await answer('畫圖中…');
  const code = m[1];
  const sum = await summaryFor(env, code);
  const rec = sum && sum.rec;
  if (!rec || !Array.isArray(rec.fl) || !rec.fl.length) {
    return tg(env, 'sendMessage', { chat_id: chat, text: `${code}：電腦還沒傳上法人買賣超資料（開電腦按「全部更新」）` });
  }
  const t = await table();
  const name = (t && t.s[code] && t.s[code][0]) || rec.n || '';
  const caption = flowCaption(code, name, rec);
  const png = await flowChartPng(rec);
  if (png) {
    const fd = new FormData();
    fd.append('chat_id', String(chat));
    fd.append('caption', caption);
    fd.append('parse_mode', 'HTML');
    fd.append('photo', new Blob([png], { type: 'image/png' }), `flow_${code}.png`);
    try {
      const r = await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/sendPhoto`, { method: 'POST', body: fd });
      if (r.ok) return true;
    } catch (e) {
      console.log('telegram failed', 'sendPhoto');
    }
  }
  return tg(env, 'sendMessage', { chat_id: chat, text: caption + (png ? '' : '\n（圖暫時畫不出來，先看表）'),
    parse_mode: 'HTML', disable_web_page_preview: true });
}

// ───────────── 電腦上傳摘要：POST /summary（Authorization: Bearer SUMMARY_KEY）─────────────
// 內容是好幾行「分組\t{json}」（分組＝代號前兩碼，或 meta）；只寫 KV、不解析，所以很省 CPU。
// 內容只有「ping」＝測試密碼。
const jsonRes = (obj, status = 200) => new Response(JSON.stringify(obj), {
  status, headers: { 'Content-Type': 'application/json; charset=utf-8' } });

function sameSecret(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string' || !b) return false;
  let diff = a.length === b.length ? 0 : 1;
  for (let i = 0; i < b.length; i++) diff |= (i < a.length ? a.charCodeAt(i) : 0) ^ b.charCodeAt(i);
  return diff === 0;
}

async function summaryUpload(request, env) {
  if (!env.SUMMARY_KEY) return jsonRes({ ok: false, error: 'SUMMARY_KEY not set' }, 503);
  const key = (request.headers.get('Authorization') || '').replace(/^Bearer\s+/i, '').trim();
  if (!sameSecret(key, String(env.SUMMARY_KEY).trim())) return jsonRes({ ok: false, error: 'bad key' }, 401);
  const body = await request.text();
  if (body.length > 4000000) return jsonRes({ ok: false, error: 'too big' }, 413);
  if (body.trim() === 'ping') return jsonRes({ ok: true });
  const items = [];
  for (const line of body.split('\n')) {
    if (!line.trim()) continue;
    const tab = line.indexOf('\t');
    const k = tab > 0 ? line.slice(0, tab) : '';
    const v = line.slice(tab + 1).trim();
    if (!/^(meta|[0-9A-Z]{2})$/.test(k) || !v.startsWith('{') || !v.endsWith('}')) {
      return jsonRes({ ok: false, error: 'bad line' }, 400);
    }
    items.push([k, v]);
  }
  if (!items.length || items.length > 40) return jsonRes({ ok: false, error: 'need 1-40 lines' }, 400);
  for (const [k, v] of items) await env.MEMBERS.put('sum:' + k, v);
  return jsonRes({ ok: true, n: items.length });
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (request.method === 'POST' && url.pathname === '/summary') {
      try { return await summaryUpload(request, env); } catch (e) {
        console.log('summary upload error', e && e.name);
        return jsonRes({ ok: false, error: 'server error' }, 500);
      }
    }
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

export { handle, statusLine, fmt, find, twNow, card, diagLines, sameSecret, quote, flowCaption, flowChartConfig,
  flowSummary, handleCallback };
