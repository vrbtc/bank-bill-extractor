# -*- coding: utf-8 -*-
"""Worker 部署（可重复使用）。读取 config.json + cloudflare-worker/worker.js。"""
import json
import urllib.request

BASE = r'D:\RTRAECODE\RBANK'
cfg = json.load(open(BASE + r'\config.json', encoding='utf-8'))
acct = cfg['cf_account_id']
tok = cfg['cf_api_token']
ns_id = cfg['cf_kv_namespace_id']

with open(BASE + r'\cloudflare-worker\worker.js', 'rb') as f:
    code = f.read()

metadata = {
    'main_module': 'worker.js',
    'compatibility_date': '2024-12-01',
    'bindings': [
        {'type': 'kv_namespace', 'name': 'LIMITS', 'namespace_id': ns_id},
        {'type': 'plain_text', 'name': 'PIN', 'text': cfg['limits_web_pin']},
        {'type': 'plain_text', 'name': 'PUSH_TOKEN', 'text': cfg['worker_push_token']},
    ],
}
boundary = 'rbank-deploy-boundary-4d8f'
mp = []
mp.append(f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"; filename="metadata.json"\r\nContent-Type: application/json\r\n\r\n'.encode())
mp.append(json.dumps(metadata).encode() + b'\r\n')
mp.append(f'--{boundary}\r\nContent-Disposition: form-data; name="worker.js"; filename="worker.js"\r\nContent-Type: application/javascript+module\r\n\r\n'.encode())
mp.append(code + b'\r\n')
mp.append(f'--{boundary}--\r\n'.encode())
body = b''.join(mp)

req = urllib.request.Request(
    f'https://api.cloudflare.com/client/v4/accounts/{acct}/workers/scripts/rbank-limits',
    data=body, method='PUT',
    headers={'Authorization': 'Bearer ' + tok,
             'Content-Type': f'multipart/form-data; boundary={boundary}'})
r = json.loads(urllib.request.urlopen(req, timeout=60).read().decode())
print('worker deploy:', r.get('success'))
