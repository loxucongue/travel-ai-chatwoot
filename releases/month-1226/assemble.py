"""Reproducible worker-only overlays, pinned to the 9e2cbb0f production view."""
from pathlib import Path
import hashlib
import json
import sys

HERE = Path(__file__).resolve().parent


def change(src, old, new):
    if src.count(old) != 1:
        raise ValueError(f'unexpected anchor count for {old[:60]}')
    return src.replace(old, new)


def extend(src, name):
    return src.rstrip() + '\n\n\n' + (HERE/name).read_text('utf8')


def service(src):
    src = change(src, '    _fare_state(value, row, run, decision, parts)\n    reserve_quoted_offers',
        """    _fare_state(value, row, run, decision, parts)
    _add_month_highlight(row, value, run, bundle, decision, parts)
    reserve_quoted_offers""")
    src = change(src, "    returned = followup_response(row.messages)",
        "    _cancel_unsent_highlight(row, value)\n    returned = followup_response(row.messages)")
    src = change(src, "        quote_time = row.virtual_now\n        if part.get('ali_quoted_tail'):",
        """        quote_time = row.virtual_now
        if part.get('month_highlight'):
            quote_time = next((m['confirmed_at'] for m in reversed(row.messages)
                               if m.get('plan_id') == part.get('plan_id') and not m.get('month_highlight')
                               and m.get('confirmed_at') and m.get('status') in post_quote.DELIVERED), quote_time)
        if part.get('ali_quoted_tail'):""")
    return extend(src,'delivery.py')


def interaction(src):
    src = change(src, '+ conversation_focus(context) + focus + _interaction_format()',
        '+ conversation_focus(context) + focus + _month_focus(context) + _interaction_format()')
    src = change(src,"            + _interaction_scope(context) + _interaction_format()",
        "            + _interaction_scope(context) + _month_focus(context) + _interaction_format()")
    src = change(src, "    if _recent_party_reply(context) and part.get('question_topic')",
        """    repeated = _month_repeat_error(context, part)
    if repeated:
        return repeated
    if _recent_party_reply(context) and part.get('question_topic')""")
    return extend(src,'wake.py')


BASE = {
    'service': ('4402ceae411e2577d313e27a2a174ad4a855cacad9211ed5172f38ce69c371af', service),
    'interaction_followup': ('de0b5d6658c32711695168fac63f46b55069e04734fce7904c590867164822f9', interaction),
    'consultation': ('23dd5e1f434f29d3627f7e70a6f18d68e685cf9e428f9fe1729afcb83227d485',
                     lambda src: extend(src,'months.py'))
}


def build(source, target):
    output = {}
    for name,(expected, patch) in BASE.items():
        key = 'reception_v3/' + name + '.py'
        data = (Path(source)/key).read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError('baseline mismatch '+key)
        candidate = patch(data.decode('utf8')).encode('utf8')
        compile(candidate, key, 'exec')
        dest = Path(target)/key
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(candidate)
        output[key] = hashlib.sha256(candidate).hexdigest()
    return output


if __name__ == '__main__':
    print(json.dumps(build(*sys.argv[1:])))
