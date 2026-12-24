"""Rebuild the two dialogue overlays and the Ali follow-up on the pinned live worker."""
import importlib.util
import json
from hashlib import sha256
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
DIALOGUE = HERE.parent / 'dialogue-focus-1223'
BASE = {k: v for k, v in json.loads((HERE.parent / 'recovery-1223' / 'manifest.json').read_bytes()).items()
        if k in ('reception_v3/consultation.py', 'reception_v3/runtime.py')}
BASE['reception_v3/interaction_followup.py'] = '6feda68a0c0f4cc4f67147542a7ad0e3ed1977c5e96186b4ab26314a9507399a'


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build(source, target):
    if source.resolve() == target.resolve():
        raise ValueError('Separate output required')
    prior = module('dialogue', DIALOGUE / 'assemble.py')
    expected = json.loads((DIALOGUE / 'manifest.json').read_bytes())
    files = {}
    for name, pin in BASE.items():
        raw = (source / name).read_bytes()
        if sha256(raw).hexdigest() != pin:
            raise ValueError('Unverified base: ' + name)
        if name in expected:
            raw = getattr(prior, Path(name).stem)(raw.decode('utf8')).encode('utf8')
            if sha256(raw).hexdigest() != expected[name]:
                raise ValueError('Dialogue mismatch: ' + name)
        files[name] = raw.decode('utf8')
    module('follow', HERE / 'follow.py').patch(files)
    key = 'reception_v3/runtime.py'
    code = files[key]
    replace = prior.replace
    code = replace(code, '    departure_checks = {}', '''    departure_checks = {}
    ali_checked = {}''')
    code = replace(code, "        departure_checks[month_check['route']] = month_check",
                   """        departure_checks[month_check['route']] = month_check
        _ali_collect(ali_checked, month_check)""")
    code = replace(code, "                                'party_size': party_size, 'group_type': group_type, 'result': result}",
                   """                                'party_size': party_size, 'group_type': group_type, 'result': result}
                            _ali_collect(ali_checked, departure_checks[args['route']])""")
    code = replace(code, '            if reply_focus:\n                at = ',
                   """            focus = reply_focus + _ali_pricing_hint(context, ali_checked)
            if focus:
                at = """)
    code = replace(code, "tail.insert(at, {'role': 'system', 'content': reply_focus})",
                   "tail.insert(at, {'role': 'system', 'content': focus})")
    code = replace(code, '                error = traveler_documents.reply_error(decision, context)',
                   """                try:
                    _ali_resolve_quotes(decision, context, ali_checked)
                except ValueError:
                    repair_hint = '保留其他答覆。阿里報價請按本輪核價資料選擇指定引用，金額由系統生成。'
                    raise
                error = traveler_documents.reply_error(decision, context)""")
    files[key] = code.rstrip() + '\n\n\n' + (HERE / 'ali_quote.py.inc').read_text('utf8')
    for name, code in files.items():
        compile(code, name, 'exec')
    for name, code in files.items():
        dest = target / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_bytes(code.encode('utf8'))
    return {k: sha256(v.encode('utf8')).hexdigest() for k, v in files.items()}


if __name__ == '__main__':
    print(json.dumps(build(*(Path(p) for p in sys.argv[1:])), sort_keys=True))
