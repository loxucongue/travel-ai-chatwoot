"""Unauthenticated preservation checks. Only fixed public routes, never user credentials or writes."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
import time

import httpx


WEB = 'https://ai.luoxuecong.asia'
API = 'https://api.luoxuecong.asia/v1'
VIEWS = ('/', '/login', '/overview', '/conversations', '/handoff', '/products', '/playground',
         '/knowledge', '/advisor-assignment', '/ai-strategy')
PUBLIC = ('/health', '/health/ready')
SCOPED = ('/auth/me', '/conversations', '/handoffs', '/automation/reception-config', '/automation/route-products',
          '/playground/sessions')
ASSET = re.compile(r'/assets/[a-zA-Z0-9_.-]+\.(?:js|css)')


def measure(client, base, path):
    for retry in range(3):
        try:
            response = client.get(base + path, follow_redirects=False, timeout=14)
            if response.status_code not in (502, 503, 504) or retry == 2:
                break
        except httpx.TransportError:
            if retry == 2:
                return {'path': path, 'status': 'unreachable', 'mime': ''}, b''
        time.sleep(retry + 1)
    item = {'path': path, 'status': response.status_code,
            'mime': response.headers.get('content-type', '').split(';')[0].strip().lower()}
    if base == WEB:
        item.update(bytes=len(response.content), sha256=sha256(response.content).hexdigest())
    return item, response.content if base == WEB else b''


def run(assets):
    if not assets or any(not ASSET.fullmatch(k) and k != '/index.html' for k in assets):
        raise ValueError('supply the sanitized server manifest')
    results = []
    with httpx.Client(headers={'User-Agent': 'china2go-deploy-readonly/1.0'}, trust_env=False) as client:
        for path in VIEWS:
            item, html = measure(client, WEB, path)
            references = sorted(set(ASSET.findall(html.decode('utf-8', errors='replace'))))
            item['html_links'] = references
            item['ok'] = (item['status'] == 200 and item['mime'] == 'text/html'
                          and item['sha256'] == assets['/index.html'] and bool(references)
                          and all(k in assets for k in references))
            results.append(item)
        for path in (*PUBLIC, *SCOPED):
            item, _ = measure(client, API, path)
            item['ok'] = (item['mime'] == 'application/json' and
                          (item['status'] == 200 if path in PUBLIC else item['status'] in (401, 403)))
            results.append(item)

        def inspect(path):
            item, _ = measure(client, WEB, path)
            expected = ('text/css',) if path.endswith('.css') else ('application/javascript', 'text/javascript')
            item['ok'] = (item['status'] == 200 and item['mime'] in expected and item['sha256'] == assets[path])
            return item

        with ThreadPoolExecutor(max_workers=2) as threads:
            results.extend(threads.map(inspect, sorted(k for k in assets if k != '/index.html')))
    return {'at': int(time.time()), 'total': len(results), 'failed': [r for r in results if not r['ok']],
            'results': results}


if __name__ == '__main__':
    inventory, target = map(Path, sys.argv[1:])
    if target.exists():
        raise ValueError('new evidence file required')
    result = run(json.loads(inventory.read_text(encoding='utf-8')))
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'total': result['total'], 'failures': len(result['failed']),
                      'examples': result['failed'][:2]}))
    raise SystemExit(2 if result['failed'] else 0)
