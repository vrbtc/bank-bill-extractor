/**
 * RBANK 可用额度云服务（Cloudflare Worker）
 *
 * 路由：
 *   GET  /            → 表单页（PIN 登录）
 *   POST /pin         → PIN 登录（PIN 存 KV config:pin）
 *   POST /update      → 表单提交更新额度（需 PIN 会话）
 *   GET  /api/limits  → 额度 JSON（公开只读，日历站数据源，CORS 开放）
 *   POST /api/push    → 机器推送（Bearer push_token，RBANK 本地短信链路用）
 *   GET  /health      → 健康检查
 *
 * KV 键：
 *   limits:data   → { updated_at, cards: [{bank,last4,available_limit,total_limit,event_ts,source}] }
 *   config:pin    → 网页 PIN
 *   config:push_token → 机器推送 Bearer token
 */

const PAGE_TPL = `<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>可用额度快速更新</title>
<style>
  :root { --bg:#0f172a; --panel:#1e293b; --border:#334155; --green:#22c55e;
          --muted:#94a3b8; --txt:#e2e8f0; }
  * { box-sizing:border-box; }
  body { background:var(--bg); color:var(--txt); font-family:system-ui,sans-serif;
         margin:0; padding:16px; max-width:560px; margin-inline:auto; }
  h1 { font-size:19px; margin:8px 0 4px; }
  .sub { color:var(--muted); font-size:12px; margin-bottom:14px; }
  .card { background:var(--panel); border:1px solid var(--border); border-radius:12px;
          padding:12px 14px; margin-bottom:10px; }
  .head { display:flex; justify-content:space-between; align-items:baseline; }
  .name { font-weight:700; font-size:14px; }
  .tail { color:var(--muted); font-size:12px; }
  .total { color:var(--muted); font-size:11px; }
  .row { display:flex; gap:8px; margin-top:8px; }
  input[type=number] { flex:1; background:#0b1220; border:1px solid var(--border);
          border-radius:8px; color:var(--txt); padding:10px 12px; font-size:16px; }
  input:focus { outline:none; border-color:var(--green); }
  /* 取消上下调节按钮（用户不需要滑动/点按改数） */
  input[type=number]::-webkit-inner-spin-button,
  input[type=number]::-webkit-outer-spin-button { -webkit-appearance:none; margin:0; }
  input[type=number] { -moz-appearance:textfield; appearance:textfield; }
  .src { font-size:10px; padding:2px 6px; border-radius:6px; white-space:nowrap; }
  .src.sms { background:#14532d; color:#86efac; }
  .src.manual { background:#334155; color:var(--muted); }
  .src.shared { background:#3f2d14; color:#fcd34d; }
  .totalbar { background:var(--panel); border:1px solid var(--border); border-radius:12px;
          padding:12px 14px; margin-bottom:14px; display:flex;
          justify-content:space-between; font-size:14px; }
  .totalbar b { color:var(--green); font-variant-numeric:tabular-nums; }
  button { width:100%; background:var(--green); color:#052e16; font-weight:800;
          border:none; border-radius:10px; padding:14px; font-size:16px; cursor:pointer; }
  .msg { border-radius:10px; padding:10px 14px; margin-bottom:12px; font-size:13px; }
  .ok { background:#14532d; color:#86efac; }
  .warn { background:#7f1d1d; color:#fecaca; }
  .pinbox { text-align:center; margin-top:60px; }
  .pinbox input { width:180px; text-align:center; letter-spacing:6px; }
</style>
</head>
<body>
__BODY__
</body>
</html>`;

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function page(body) {
  return PAGE_TPL.replace('__BODY__', body);
}

function fmtStamp(s) {
  // ISO → 26-11-28 13:14
  const m = String(s || '').match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/);
  return m ? m[1].slice(2) + '-' + m[2] + '-' + m[3] + ' ' + m[4] + ':' + m[5] : '';
}

function renderForm(doc, msg, warn) {
  const cards = (doc && doc.cards) || [];
  let totalAvail = 0, totalLimit = 0;
  const rows = cards.map((c, i) => {
    const share = c.share_with || false;
    const src = c.source || '';
    const hasVal = c.available_limit != null;
    const cls = share ? 'shared' : (src === 'sms' ? 'sms' : 'manual');
    const ts = fmtStamp(c.event_ts);
    // 渠道+时间前置：短信更新 26-11-28 13:14 / 手动更新 …
    let label;
    if (share) {
      label = '附卡·共享额度';
    } else if (src === 'sms') {
      label = '短信更新' + (ts ? ' ' + ts : '');
    } else if (src === 'manual' || src === 'shared') {
      label = '手动更新' + (ts ? ' ' + ts : '');
    } else {
      label = '待登记';
    }
    const val = hasVal ? c.available_limit : '';
    if (!share && hasVal) totalAvail += Number(c.available_limit);
    if (!share && c.total_limit) totalLimit += Number(c.total_limit);
    return `
  <div class="card">
    <div class="head">
      <div><span class="name">${esc(c.bank)}</span>
           <span class="tail">****${esc(c.last4)}</span></div>
      <span class="src ${cls}">${esc(label)}</span>
    </div>
    <div class="total">可用额度：${hasVal ? '¥' + Number(c.available_limit).toLocaleString('zh-CN') : '—'}
      <span style="margin-left:10px">总额度：${c.total_limit ? '¥' + Number(c.total_limit).toLocaleString('zh-CN') : '—'}</span></div>
    <div class="row">
      <input type="number" step="0.01" inputmode="decimal" name="avail_${i}"
             value="" placeholder="${share ? '与主卡共享' : (hasVal ? '留空保持 ' + Number(c.available_limit).toLocaleString('zh-CN') : '填写可用额度')}"${share ? ' disabled' : ''}>
    </div>
    <input type="hidden" name="key_${i}" value="${esc(c.key || '')}">
  </div>`;
  }).join('');

  const usage = totalLimit ? (100 - totalAvail / totalLimit * 100) : 0;
  return page(`
  <h1>💳 可用额度快速更新</h1>
  <div class="sub">默认全部留空 = 不做任何修改。只填你要改的卡，提交后即时生效。</div>
  ${msg ? `<div class="msg ok">${esc(msg)}</div>` : ''}
  ${warn ? `<div class="msg warn">${esc(warn)}</div>` : ''}
  <div class="totalbar">
    <span>合计可用 <b>¥${totalAvail.toLocaleString('zh-CN', { maximumFractionDigits: 0 })}</b></span>
    <span>总 ¥${totalLimit.toLocaleString('zh-CN', { maximumFractionDigits: 0 })} · 已用 <b style="color:var(--txt)">${usage.toFixed(1)}%</b></span>
  </div>
  <form method="POST" action="/update">
    ${rows}
    <button type="submit">✅ 提交并同步日历</button>
  </form>
  <div class="sub" style="margin-top:12px">填过的卡显示新数据和新时间；没填的卡保持原数据原时间不变。附卡与主卡共享额度，无需填写。</div>`);
}

function renderPin(err) {
  return page(`
  <div class="pinbox">
    <h1>🔒 输入访问码</h1>
    ${err ? `<div class="msg warn">${esc(err)}</div>` : ''}
    <form method="POST" action="/pin">
      <input type="password" name="pin" placeholder="PIN" autocomplete="off">
      <p><button type="submit">进入</button></p>
    </form>
  </div>`);
}

const jsonHeaders = {
  'Content-Type': 'application/json; charset=utf-8',
  'Access-Control-Allow-Origin': '*',  // 日历站跨域只读
  'Cache-Control': 'no-store',
};

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const kv = env.LIMITS;
    const cookie = request.headers.get('Cookie') || '';
    const authed = cookie.includes('rbank_ok=1');
    // PIN 与推送 token 用脚本绑定（部署即生效，避开 KV 边缘缓存延迟）
    const expectedPin = String(env.PIN || '').trim();
    const expectedPushToken = String(env.PUSH_TOKEN || '').trim();

    try {
      if (url.pathname === '/health') {
        return new Response('ok', { headers: { 'Content-Type': 'text/plain' } });
      }

      // 公开只读 API（日历站数据源）
      if (url.pathname === '/api/limits') {
        const doc = await kv.get('limits:data', 'json');
        return new Response(JSON.stringify(doc || { cards: [] }), { headers: jsonHeaders });
      }

      // 机器推送：Bearer token
      if (url.pathname === '/api/push') {
        const token = (request.headers.get('Authorization') || '').replace(/^Bearer\s+/i, '');
        if (!expectedPushToken || token !== expectedPushToken) {
          return new Response(JSON.stringify({ error: 'unauthorized' }), { status: 401, headers: jsonHeaders });
        }
        const body = await request.json();
        if (!body || !Array.isArray(body.cards)) {
          return new Response(JSON.stringify({ error: 'bad payload' }), { status: 400, headers: jsonHeaders });
        }
        await kv.put('limits:data', JSON.stringify(body));
        return new Response(JSON.stringify({ ok: true, updated_at: body.updated_at }), { headers: jsonHeaders });
      }

      // PIN 登录
      if (url.pathname === '/pin' && request.method === 'POST') {
        const form = await request.formData();
        const pin = (form.get('pin') || '').trim();
        if (expectedPin && pin === expectedPin) {
          return new Response(null, {
            status: 303,
            headers: { 'Set-Cookie': 'rbank_ok=1; HttpOnly; Secure; Max-Age=7776000; Path=/', 'Location': '/' },
          });
        }
        return new Response(renderPin('PIN 不正确'), { headers: { 'Content-Type': 'text/html; charset=utf-8' } });
      }

      // 表单提交
      if (url.pathname === '/update' && request.method === 'POST') {
        if (!authed) return new Response(renderPin(), { headers: { 'Content-Type': 'text/html; charset=utf-8' } });
        const form = await request.formData();
        const doc = (await kv.get('limits:data', 'json')) || { cards: [] };
        let updated = 0;
        for (let i = 0; i < doc.cards.length; i++) {
          const raw = (form.get('avail_' + i) || '').trim();
          if (!raw) continue;
          const val = parseFloat(raw);
          if (isNaN(val)) continue;
          const card = doc.cards[i];
          const old = card.available_limit;
          if (old != null && Math.abs(Number(old) - val) < 0.005) continue; // 等值不覆盖
          card.available_limit = val;
          card.source = 'manual';
          card.event_ts = new Date(Date.now() + 8 * 3600 * 1000)
            .toISOString().slice(0, 19) + '+08:00';
          updated++;
        }
        if (updated > 0) {
          doc.updated_at = new Date(Date.now() + 8 * 3600 * 1000)
            .toISOString().slice(0, 19).replace('T', ' ') + ' +08:00';
          await kv.put('limits:data', JSON.stringify(doc));
        }
        const msg = updated > 0
          ? `已更新 ${updated} 张卡，云端即时生效。`
          : '没有填写任何数值，未做修改。';
        return new Response(renderForm(doc, msg), { headers: { 'Content-Type': 'text/html; charset=utf-8' } });
      }

      // 首页
      if (url.pathname === '/' && request.method === 'GET') {
        if (!authed) return new Response(renderPin(), { headers: { 'Content-Type': 'text/html; charset=utf-8' } });
        const doc = await kv.get('limits:data', 'json');
        return new Response(renderForm(doc), { headers: { 'Content-Type': 'text/html; charset=utf-8' } });
      }

      return new Response('not found', { status: 404, headers: { 'Content-Type': 'text/plain' } });
    } catch (e) {
      return new Response(JSON.stringify({ error: String(e) }), { status: 500, headers: jsonHeaders });
    }
  },
};
