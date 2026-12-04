#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""可用额度手动更新网页服务（update_limits_server.py）

背景：大部分银行短信拿不到可用额度，需要手动更新。
用法：浏览器访问 http://localhost:8899（手机同一 WiFi 用局域网 IP），
  填写数值提交 → 更新 card_state.json → 自动推送日历站 limits.json。

实现：
- 标准库 http.server，无新依赖；端口 8899（config.json 可改 limits_web_port）
- 可选 PIN：config.json 配 limits_web_pin 后，未登录需输 PIN（局域网防护）
- 只接受本机/局域网简单提交；额度数据本就是公开站同级别信息
- 提交后同步调用 push_limits_to_planner.push_limits(reason='manual-web')，
  推送失败不影响本地状态保存（页面会提示）

运行：py -3.11 update_limits_server.py（配合计划任务 RBANK_LimitsWeb 常驻）
"""
import json
import os
import sys
import html
import threading
import datetime
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

CARD_STATE_PATH = os.path.join(BASE_DIR, 'card_state.json')
CARDS_YAML_PATH = os.path.join(BASE_DIR, 'cards.yaml')

BJ_TZ = datetime.timezone(datetime.timedelta(hours=8))

# 简易会话：PIN 登录后发 token，内存保存（重启即失效，重新输 PIN）
VALID_TOKENS = set()


def now_iso():
    return datetime.datetime.now(BJ_TZ).isoformat(timespec='seconds')


def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            pass
    return default


def save_json(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_cards_config():
    """cards.yaml → [{bank,last4,total_limit,share_with,card_id}, ...]（按登记顺序）。"""
    if not os.path.exists(CARDS_YAML_PATH):
        return []
    try:
        import yaml
        ydoc = yaml.safe_load(open(CARDS_YAML_PATH, 'r', encoding='utf-8')) or {}
        return ydoc.get('cards', [])
    except Exception as e:
        print('WARN: cards.yaml 解析失败:', e)
        return []


def get_config():
    return load_json(os.path.join(BASE_DIR, 'config.json'), {})


PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>可用额度快速更新</title>
<style>
  :root { --bg:#0f172a; --panel:#1e293b; --border:#334155; --green:#22c55e;
          --muted:#94a3b8; --txt:#e2e8f0; --red:#ef4444; }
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
  .row { display:flex; gap:8px; margin-top:8px; align-items:center; }
  input[type=number] { flex:1; background:#0b1220; border:1px solid var(--border);
          border-radius:8px; color:var(--txt); padding:10px 12px; font-size:16px; }
  input:focus { outline:none; border-color:var(--green); }
  .src { font-size:10px; padding:2px 6px; border-radius:6px; white-space:nowrap; }
  .src.sms { background:#14532d; color:#86efac; }
  .src.manual { background:#334155; color:var(--muted); }
  .src.share { background:#3f2d14; color:#fcd34d; }
  .totalbar { background:var(--panel); border:1px solid var(--border); border-radius:12px;
          padding:12px 14px; margin-bottom:14px; display:flex;
          justify-content:space-between; font-size:14px; }
  .totalbar b { color:var(--green); font-variant-numeric:tabular-nums; }
  button { width:100%; background:var(--green); color:#052e16; font-weight:800;
          border:none; border-radius:10px; padding:14px; font-size:16px; cursor:pointer; }
  button:active { opacity:.85; }
  .msg { border-radius:10px; padding:10px 14px; margin-bottom:12px; font-size:13px; }
  .ok { background:#14532d; color:#86efac; }
  .warn { background:#7f1d1d; color:#fecaca; }
  .pin { text-align:center; margin-top:60px; }
  .pin input { width:180px; text-align:center; letter-spacing:6px; }
</style>
</head>
<body>
{body}
</body>
</html>"""


def render_form(msg='', warn=''):
    cfg = get_config()
    cards_cfg = load_cards_config()
    state = load_json(CARD_STATE_PATH, {}).get('cards', {})

    total_avail, total_limit = 0, 0
    rows = []
    for i, c in enumerate(cards_cfg):
        key = f"{c.get('bank', '')}|{str(c.get('last4') or '')}"
        st = state.get(key, {})
        avail = st.get('available_limit')
        tl = c.get('total_limit')
        src = st.get('source') or ('—' if avail is None else '?')
        ts = (st.get('event_ts') or '')[:16].replace('T', ' ')
        share = bool(c.get('share_with'))
        cls = 'share' if share else ('sms' if src == 'sms' else 'manual')
        src_label = ('附卡·共享' if share else
                     ('短信实时' if src == 'sms' else ('手动' if src == 'manual' else '无数据')))
        disabled = ' disabled' if share else ''
        val = '' if avail is None else (int(avail) if float(avail).is_integer() else avail)
        if not share and avail is not None:
            total_avail += float(avail)
        if not share and isinstance(tl, (int, float)) and tl:
            total_limit += tl
        rows.append(f"""
  <div class="card">
    <div class="head">
      <div><span class="name">{html.escape(c.get('bank', ''))}</span>
           <span class="tail">****{html.escape(str(c.get('last4') or ''))}</span></div>
      <div><span class="src {cls}">{src_label}</span></div>
    </div>
    <div class="total">总额度 {tl if tl else '—'}{(' · 更新 ' + html.escape(ts)) if ts else ''}</div>
    <div class="row">
      <input type="number" step="0.01" inputmode="decimal"
             name="avail_{i}" value="{val}" placeholder="可用额度"{disabled}>
    </div>
    <input type="hidden" name="key_{i}" value="{html.escape(key)}">
  </div>""")

    usage = (100 - total_avail / total_limit * 100) if total_limit else 0
    body = f"""
  <h1>💳 可用额度快速更新</h1>
  <div class="sub">填写后点提交 → 自动更新状态并同步到现金流日历（无需其他操作）</div>
  {f'<div class="msg ok">{html.escape(msg)}</div>' if msg else ''}
  {f'<div class="msg warn">{html.escape(warn)}</div>' if warn else ''}
  <div class="totalbar">
    <span>合计可用 <b id="sumAvail">¥{total_avail:,.0f}</b></span>
    <span>总 ¥{total_limit:,.0f} · 已用 <b style="color:var(--txt)">{usage:.1f}%</b></span>
  </div>
  <form method="POST" action="/update">
    {''.join(rows)}
    <button type="submit">✅ 提交并同步日历</button>
  </form>
  <div class="sub" style="margin-top:12px">
    空白 = 不修改该卡。附卡与主卡共享额度，无需填写。
  </div>
  <script>
    document.querySelectorAll('input[type=number]').forEach(el => {{
      el.addEventListener('input', recalc);
    }});
    function recalc() {{
      // 仅前端展示用，合计以服务端保存为准
    }}
  </script>"""
    # CSS 花括号与 str.format 冲突，改用占位符替换
    return PAGE.replace('{body}', body)


def render_pin(err=''):
    body = f"""
  <div class="pin">
    <h1>🔒 输入访问码</h1>
    {f'<div class="msg warn">{html.escape(err)}</div>' if err else ''}
    <form method="POST" action="/pin">
      <input type="password" name="pin" placeholder="PIN" autocomplete="off">
      <p><button type="submit">进入</button></p>
    </form>
  </div>"""
    return PAGE.replace('{body}', body)


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, content, ctype='text/html; charset=utf-8'):
        data = content.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self):
        pin = str(get_config().get('limits_web_pin') or '').strip()
        if not pin:
            return True  # 未配置 PIN → 开放（仅本机/可信局域网使用）
        cookie = self.headers.get('Cookie', '')
        token = ''
        for part in cookie.split(';'):
            if part.strip().startswith('rbank_token='):
                token = part.strip().split('=', 1)[1]
        return token in VALID_TOKENS

    def do_GET(self):
        if self.path.startswith('/health'):
            return self._send(200, 'ok', 'text/plain')
        if not self._authorized():
            return self._send(200, render_pin())
        return self._send(200, render_form())

    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        form = parse_qs(self.rfile.read(length).decode('utf-8'))

        if self.path.startswith('/pin'):
            pin = str(get_config().get('limits_web_pin') or '').strip()
            given = (form.get('pin') or [''])[0].strip()
            if pin and given == pin:
                token = secrets.token_urlsafe(24)
                VALID_TOKENS.add(token)
                self.send_response(303)
                self.send_header('Set-Cookie', f'rbank_token={token}; HttpOnly')
                self.send_header('Location', '/')
                self.end_headers()
            else:
                self._send(200, render_pin('PIN 不正确'))
            return

        if self.path.startswith('/update'):
            if not self._authorized():
                return self._send(200, render_pin())
            self._handle_update(form)
            return
        self._send(404, 'not found', 'text/plain')

    def _handle_update(self, form):
        cfg = get_config()
        cards_cfg = load_cards_config()
        doc = load_json(CARD_STATE_PATH, {'cards': {}})
        doc.setdefault('cards', {})
        state = doc['cards']

        updated, skipped = [], []
        for i, c in enumerate(cards_cfg):
            key = f"{c.get('bank', '')}|{str(c.get('last4') or '')}"
            raw = (form.get(f'avail_{i}') or [''])[0].strip()
            if not raw:
                continue
            try:
                val = round(float(raw), 2)
            except ValueError:
                skipped.append(key)
                continue
            old = state.get(key, {}).get('available_limit')
            if old is not None and abs(float(old) - val) < 0.005:
                continue  # 等值提交不覆盖，保留 sms/manual 来源标记
            st = state.setdefault(key, {
                'bank': c.get('bank', ''), 'last4': str(c.get('last4') or ''),
                'registered': True,
            })
            st['available_limit'] = val
            st['source'] = 'manual'
            st['confidence'] = 'high'
            st['event_ts'] = now_iso()
            st['note'] = '网页手动更新（短信到达后自动覆盖）'
            updated.append((key, old, val))

        # 附卡：同步主卡额度变化（8437 与 8940 共享）
        for c in cards_cfg:
            share = c.get('share_with')
            if not share:
                continue
            main_key = f"{c.get('bank', '')}|{str(c.get('last4') or '')}"
            main_card = next((x for x in cards_cfg
                              if x.get('card_id') == share), None)
            if main_card:
                mk = f"{main_card.get('bank', '')}|{str(main_card.get('last4') or '')}"
                if mk in state and state[mk].get('available_limit') is not None:
                    state.setdefault(main_key, {'bank': c.get('bank', ''),
                                                'last4': str(c.get('last4') or ''),
                                                'registered': True})
                    state[main_key]['available_limit'] = state[mk]['available_limit']
                    state[main_key]['event_ts'] = state[mk]['event_ts']
                    state[main_key]['source'] = 'shared'
                    state[main_key]['confidence'] = 'medium'

        if updated:
            doc['updated_at'] = now_iso()
            save_json(CARD_STATE_PATH, doc)

        # 同步推送日历（同步调用，失败仅提示不回滚本地状态）
        push_note = ''
        if updated:
            try:
                from push_limits_to_planner import push_limits
                result = push_limits(reason='manual-web')
                if result == 'pushed':
                    push_note = '日历已同步 ✅'
                elif result == 'skipped':
                    push_note = '日历已是最新（内容未变化）'
                elif result == 'local':
                    push_note = '（本地模式，未推送）'
                else:
                    push_note = '日历推送未执行（见服务日志）'
            except Exception as e:
                push_note = f'日历推送失败：{type(e).__name__}（本地状态已保存）'
            print(f'[WEB] 更新 {len(updated)} 卡: '
                  + ', '.join(f'{k}={v}' for k, _, v in updated)
                  + f' | {push_note}')

        msg = ''
        if updated:
            lines = []
            for key, old, val in updated:
                arrow = f'{old} → {val}' if old is not None else str(val)
                lines.append(f'{html.escape(key.replace("|", " "))}：{arrow}')
            msg = f'已更新 {len(updated)} 张卡（{"；".join(lines)}）。{push_note}'
        else:
            msg = '没有填写任何数值，未做修改。'
        if skipped:
            msg += f' 跳过非法输入：{"、".join(skipped)}'
        return self._send(200, render_form(msg=msg))


def main():
    cfg = get_config()
    port = int(cfg.get('limits_web_port') or 8899)
    srv = ThreadingHTTPServer(('0.0.0.0', port), Handler)
    print(f'[WEB] 可用额度更新页: http://localhost:{port}  ({now_iso()})')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
