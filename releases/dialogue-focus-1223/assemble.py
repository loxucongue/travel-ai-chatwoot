"""Create two overlay files against the verified recovery-1223 worker only."""
from hashlib import sha256
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
BASE = json.loads((HERE.parent / 'recovery-1223' / 'manifest.json').read_bytes())


def replace(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f'Unexpected source for {old!r}')
    return text.replace(old, new)


def consultation(text):
    text = replace(text, "    candidate = normalize(text or '')",
                   "    if _ali_ad_title(text, routes):\n        return True\n    candidate = normalize(text or '')")
    text = replace(text, "    if wrap_up:\n        selector = ali_intake(context)",
                   """    if wrap_up or (context.get('event') == 'customer_message' and context.get('route_variant') == _ALI
                   and _ALI in (context.get('state', {}).get('completed_introductions') or [])
                   and _ALI in context.get('skills', {}).get('routes', {})):
        selector = ali_intake(context)""")
    text = replace(text, '不想轉山可先詢問是否想看全覽10天。', '')
    text = replace(text, '    error = party_contract(decision, context) or ali_claim_error(decision, context)',
                   """    error = (party_contract(decision, context) or ali_claim_error(decision, context)
             or _unlisted_split_error(decision, context))""")
    text = replace(text, '比較玩法時從客人沒說清的體驗問一件事，例如想連走幾天，還是景點間穿插健行？',
                   '比較玩法時先了解客人想看的風景或想怎麼走，別預設想徒步。')
    return text.rstrip() + '\n\n\n' + (HERE / 'focus.py.inc').read_text('utf8')


def runtime(text):
    text = replace(text, '    output_guidance = _output_guidance(context, current)',
                   """    output_guidance = _output_guidance(context, current)
    reply_focus = consultation.reply_focus(context)""")
    anchor = '            request_messages = request_messages + messages[task_message_count:]'
    return replace(text, anchor, """            # Keep the current request visible after a large skill/tool result.
            # A rejected draft and its correction must stay together at the end.
            tail = messages[task_message_count:]
            if reply_focus:
                at = len(tail) if not tail or tail[-1]['role'] == 'tool' else 0
                tail.insert(at, {'role': 'system', 'content': reply_focus})
            request_messages = request_messages + tail""")


def build(source, target):
    if source.resolve() == target.resolve():
        raise ValueError('A separate output directory is required')
    files = {}
    for patch in (consultation, runtime):
        name = f'reception_v3/{patch.__name__}.py'
        raw = (source / name).read_bytes()
        if sha256(raw).hexdigest() != BASE[name]:
            raise ValueError(f'Worker source changed: {name}')
        candidate = patch(raw.decode('utf8')).encode('utf8')
        compile(candidate, name, 'exec')
        files[name] = candidate
    for name, candidate in files.items():
        dest = target / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(candidate)
    return {name: sha256(data).hexdigest() for name, data in files.items()}


if __name__ == '__main__':
    print(json.dumps(build(*(Path(p) for p in sys.argv[1:])), sort_keys=True))
