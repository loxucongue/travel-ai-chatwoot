"""Build the scoped worker changes from the verified fd6285ae runtime view."""
from pathlib import Path
import hashlib
import json
import sys

import ali
import ig

HERE = Path(__file__).resolve().parent


def service(src):
    src = ig.guard_service(src)
    for old,new in [
        ('def append_plan(row, value, parts, kind, interval, run_id=None):',
         'def append_plan(row, value, parts, kind, interval, run_id=None, *, paragraphs=False):'),
        ('    for index, part in enumerate(parts):\n        messages.append({**part,',
         '    for index, part in enumerate(parts):\n        if paragraphs and kind == "reply":\n            part = _paragraph_part(part)\n        messages.append({**part,'),
        ('    append_plan(row, value, parts, kind, interval, run.id)',
         """    append_plan(row, value, parts, kind, interval, run.id,
                paragraphs=run.input_snapshot.get('event') != 'silence_due' or post_quote_review)""")
    ]:
        if src.count(old) != 1:
            raise ValueError('unexpected service anchor ' + old[:50])
        src = src.replace(old,new)
    return src.rstrip() + '\n\n\n' + (HERE/'layout.py').read_text('utf8')


FILES = {
    'reception_v3/service.py':'74fc4c2c8924a88ad3fba1cae8ebe41ba727b70b06e5fcf728aa5bccf5c6d81f',
    'reception_v3/runtime.py':'7622beb43f12ea2042ec39e13e13cb7df7845b73c6bf8a80646a0498a68e19ad',
    'live_reply.py':'0c17f02a983b8de3635a234ca140cc11ffabae268224443d722124bb0fef7cbd',
    'webhook_recovery.py':'8d2076fa6df690de361aa90368a4d332558d0a26d54e06797eb6e8dcfb4b95bf',
    'reception_v3/live.py':'b400651f42f4ce7a584f2d6bf2180f86b5e02ae163638cfb3eca79c461ad3312',
    'notification_dispatch.py':'5167234dd4f06968747c193485cccc2835df036c52ba48e1f0041f935c52c44b'
}


def build(source,target):
    transforms = {**ig.PATCHES,'reception_v3/service.py':service,'reception_v3/runtime.py':ali.patch_runtime}
    assert transforms.keys() == FILES.keys()
    output = {}
    for key, expected in FILES.items():
        data = (Path(source)/key).read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError('baseline mismatch '+key)
        candidate = transforms[key](data.decode('utf8')).encode('utf8')
        compile(candidate, key, 'exec')
        dest = Path(target)/key
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(candidate)
        output[key] = hashlib.sha256(candidate).hexdigest()
    return output


if __name__ == '__main__':
    print(json.dumps(build(*sys.argv[1:]),sort_keys=True))
