"""Rebuild three worker overlays from the pinned 1.0 production files."""
import hashlib
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent


def change(src, old, new):
    if src.count(old) != 1:
        raise ValueError(f'Unexpected anchor ({src.count(old)}): {old[:65]}')
    return src.replace(old, new)


def runtime(src):
    src = change(src, "    planning_topic = consultation.planning_answer(context)",
        """    fare_focus = consultation.fare_focus(context)
    planning_topic = '' if fare_focus else consultation.planning_answer(context)""")
    src = change(src, "            focus = reply_focus + _ali_pricing_hint(context, ali_checked)",
        "            focus = reply_focus + _ali_pricing_hint(context, ali_checked) + fare_focus")
    src = change(src, "                error = traveler_documents.reply_error(decision, context)",
        """                if not interaction_task:
                    fare_error = consultation.fare_contract(context, decision, departure_checks, log, prepared_quotes)
                    if fare_error:
                        repair_hint = fare_error
                        log['fare_issue'] = fare_error
                        raise ValueError(fare_error)
                error = traveler_documents.reply_error(decision, context)""")
    src = change(src, "                    if interaction_task:\n                        # Optional outreach",
        """                    if log.get('fare_issue'):
                        # No third attempt and no unverified amount, invitation or stale draft.
                        log.update(status='invalid_quote', error_code=str(exc))
                        return (Decision(action='handoff', handoff_reason='報價內容無法核實，請顧問確認人數、團型和費用。',
                                         reason='fare_requires_review').model_dump(), logs, combine_digests(*hashes))
                    if interaction_task:
                        # Optional outreach""")
    return src


def service(src):
    src = change(src, "        if (full_quote or message.get('is_trip_quote')) and not followup and lead.get('enabled')",
        """        if message.get('script_id') in consultation._FARE_NOTES and not consultation.fare_amounts(text):
            full_quote = False
        if (full_quote or (message.get('is_trip_quote') and consultation.fare_amounts(text))) and not followup and lead.get('enabled')""")
    src = change(src, '    parts = split_parts(parts)\n    plan_id',
        '    parts = _fare_parts(parts) if any(p.get("fare_route") or p.get("fare_lead_route") for p in parts) else split_parts(parts)\n    plan_id')
    src = change(src, "        add(text, [k for k in message['asset_keys'] if k not in automatic_maps],",
        """        if not followup and consultation._fare_identifiers(message) and consultation.fare_lead(text) and not consultation.fare_amounts(text):
            body = (comparison_text(bundle['routes'][scoped_route], message['quote_options'])
                    if message.get('quote_options') else (script or {}).get('text', ''))
            if not consultation.fare_amounts(body):
                raise DecisionContractError('missing_catalog_fare')
            text = text.rstrip() + '\\n' + body
            full_quote = True
        add(text, [k for k in message['asset_keys'] if k not in automatic_maps],""")
    src = change(src, "        if message.get('question_topic'):\n            for part in parts[offset:]:",
        """        amount_route = scoped_route or (row.memory or {}).get('discussion_route')
        if not followup and amount_route:
            for item in parts[offset:]:
                content = item.get('content') or ''
                if consultation.fare_amounts(content) and (full_quote or message.get('is_trip_quote')
                        or consultation._fare_identifiers(message) or '團費' in content or '優惠價' in content
                        or any(a.get('fare_lead_route') == amount_route for a in parts[:offset])):
                    item['fare_route'] = amount_route
                    if consultation.fare_lead(message.get('text')):
                        item['fare_pair'] = True
                elif consultation.fare_amounts(content):
                    item['_possible_fare_route'] = amount_route
                elif consultation.fare_lead(content) and not consultation.fare_amounts(content):
                    item['fare_lead_route'] = amount_route
        if message.get('question_topic'):
            for part in parts[offset:]:""")
    src = change(src, "    reserve_quoted_offers(db, row, bundle, parts)\n    append_plan(row, value, parts, kind, interval, run.id)",
        """    _fare_state(value, row, run, decision, parts)
    reserve_quoted_offers(db, row, bundle, parts)
    append_plan(row, value, parts, kind, interval, run.id)""")
    src = change(src, "    if part.get('plan_id') != value.get('delivery_plan_id'):\n        return",
        """    if part.get('plan_id') != value.get('delivery_plan_id'):
        return
    _fare_receipt(value, row, part, status)""")
    src = change(src, "        value.pop('company_handoff_pending', None)\n        value.pop('post_quote_pending', None)",
        "        value.pop('company_handoff_pending', None)\n        value.pop('pending_fare', None)\n        value.pop('post_quote_pending', None)")
    return src.rstrip() + '\n\n' + (HERE/'receipts.py').read_text('utf8')


def consultation(src):
    return src.rstrip() + '\n\n\n' + (HERE/'guard.py').read_text('utf8')


BASE = {
    'runtime': ('80eb886f61d794f82d8ad8f29b4f5593748166e53ceb3768eb4db7b880b4d1e0', runtime),
    'consultation': ('628cbe4936b55c8adc3168c22e05b841d88ee9c1b655fa2e2f2afe5d50338a63', consultation),
    'service': ('79ca328bf1878b448aed5853a636e34bcc0a301f4faa847256a6a11b85b5307e', service),
}


def build(source, target):
    output = {}
    for name, (expected, patch) in BASE.items():
        path = 'reception_v3/' + name + '.py'
        data = (Path(source)/path).read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise RuntimeError('Baseline mismatch ' + path)
        candidate = patch(data.decode('utf-8')).encode('utf-8')
        compile(candidate, path, 'exec')
        dest = Path(target)/path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(candidate)
        output[path] = hashlib.sha256(candidate).hexdigest()
    return output


if __name__ == '__main__':
    print(json.dumps(build(*sys.argv[1:])))
