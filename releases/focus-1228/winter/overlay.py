"""Install the winter recommendation check on the pinned 1.0 application."""
from pathlib import Path
import shutil


_BEFORE = "            log.update(script_ids=[key for m in decision['messages']"
_CHECK = """            issue = None
            if (context.get('event') == 'customer_message' and decision.get('start_introduction')
                    and decision['action'] != 'handoff' and month_check
                    and month_check['route'] == target and (target or '').startswith('tibet_')
                    and month_check['result'].get('status') == 'unavailable'
                    and month_check['result'].get('reason_code') == 'season_closed'):
                issue = ('已核對本線在客人所問時段未開放。取消本線開場，interrupt=true，不續排原介紹。'
                         '先回應客人的時間，若有同時段適用的替代線路，依資料承接。')
            if not issue and offered and context.get('event') in ('customer_message', 'introduction_completed'):
                from app.reception_v3 import winter_offer
                if reply_route(decision, context.get('profile', {})) == winter_offer.ROUTE:
                    target = winter_offer.ROUTE
                    issue = winter_offer.review(context, latest, window, date_evidence, departure_checks, decision)
            if issue:
                log.update(status='quote_rejected', validation_error=issue)
                messages.extend([{'role': 'assistant', 'content': message.get('content') or '',
                                  'reasoning_content': message.get('reasoning_content', '')},
                                 {'role': 'user', 'content': '尚未發送。' + issue +
                                  ' 保留客人的時段和原問題，不代客換線或改日期。無合適推薦時用 unchanged，'
                                  '不要自行報價或把待核對說成已開團。'}])
                continue
"""


def apply(app: Path):
    folder = app / 'reception_v3'
    runtime = folder / 'runtime.py'
    module = folder / 'winter_offer.py'
    raw = runtime.read_bytes()
    if raw.count(_BEFORE.encode()) != 1 or module.exists() or b'winter_offer.review(' in raw:
        raise RuntimeError('winter recommendation installation target mismatch')
    patched = raw.replace(_BEFORE.encode(), (_CHECK + _BEFORE).encode())
    compile(patched, str(runtime), 'exec')
    shutil.copyfile(Path(__file__).with_name(module.name), module)
    runtime.write_bytes(patched)
