
def _fare_parts(parts):
    """Keep each explicit lead and its amount together, including interrupted plans."""
    merged = []
    for p in parts:
        i = len(merged)-1
        while i >= 0 and merged[i].get('asset_key') and not merged[i].get('content'):
            i -= 1
        if (p.get('fare_route') and i >= 0 and merged[i].get('fare_lead_route') == p['fare_route']
                and not merged[i].get('asset_key') and not merged[i].get('contact_invitation')):
            previous = merged.pop(i)
            p = {**p, 'content': previous['content'].rstrip() + '\n' + p['content'], 'fare_pair':True}
        merged.append(p)
    output = []
    for p in merged:
        if p.get('fare_lead_route'):
            raise DecisionContractError('fare_lead_missing_amount')
        if p.get('fare_pair') and len(p.get('content') or '') <= 900:
            output.append(p)
        else:
            for chunk in split_parts([p]):
                if chunk.get('fare_route') and not consultation.fare_amounts(chunk.get('content')):
                    chunk.pop('fare_route', None)
                    chunk.pop('fare_request_id', None)
                output.append(chunk)
    return output


def _fare_state(value, row, run, decision, parts):
    possible = [p.pop('_possible_fare_route', None) for p in parts]
    if run.input_snapshot.get('event') not in ('customer_message', 'introduction_completed'):
        return
    route = consultation.fare_route(run.input_snapshot, decision)
    if value.get('opt_out') or value.get('handoff') or decision.get('opt_out'):
        value.pop('pending_fare', None)
        return
    previous = value.get('pending_fare') or {}
    logs = (run.trace or {}).get('logs') or []
    evidence = next((l for l in reversed(logs) if l.get('fare_request') and
                     l.get('status') == 'completed'), {})
    req = evidence.get('fare_request')
    if previous and (previous['route'] != route or not req):
        value.pop('pending_fare', None)
    if not req or req['route'] != route:
        return
    value['pending_fare'] = dict(req)
    for p, candidate_route in zip(parts, possible):
        if candidate_route == route and evidence.get('fare_offer_route') == route:
            p['fare_route'] = route
        if p.get('fare_route') == route:
            p['fare_request_id'] = req['request_id']


def _fare_receipt(value, row, part, status):
    pending = value.get('pending_fare')
    if not pending or not part.get('fare_route') or status not in consultation.DELIVERED:
        return
    if (pending['route'] != part['fare_route'] or part.get('fare_request_id') != pending['request_id']
            or not consultation.fare_amounts(part.get('content'))):
        return
    if any(m.get('plan_id') == part['plan_id'] and m.get('fare_request_id') == pending['request_id']
           and m.get('fare_route') and m.get('status') not in consultation.DELIVERED for m in row.messages):
        return
    value.pop('pending_fare', None)
