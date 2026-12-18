"""Apply the same hooks to the repository and the hash-pinned production variant."""
from pathlib import Path
from hashlib import sha256
HERE = Path(__file__).resolve().parent
BASE = '3d3124ae5c4eaa0dfdf0d80e20be84681d5c5c349bbbea3513581264c3ede80c'
SRC = HERE.parents[1]/'backend/app/reception_v3'


def update(s):
    def replace(old, new):
        nonlocal s
        assert s.count(old)==1, old
        s=s.replace(old,new)
    replace('def begin_intake(row, value, bundle, route):',
            'from app.reception_v3.overview import first_look, overview_group, quote_for_preview\n\n\n'
            'def begin_intake(row, value, bundle, route, *, db=None):')
    replace('            begin_intake(row, value, bundle, route)', '            begin_intake(row, value, bundle, route, db=db)')
    replace("        if begin_intake(row, value, bundle, decision['route_variant'] or row.controls.get('route_variant', '')):",
            "        if begin_intake(row, value, bundle, selected_route, db=db):")
    replace("    append_plan(row, value, [{'content': intake['question']", """    preview = first_look(db, row, bundle, route) if db is not None else []
    append_plan(row, value, preview + [{'content': intake['question']""")
    replace('    automatic_maps = set()', '''    automatic_maps = set()
    # Only a single unambiguous route may move ahead of vehicle / hotel details.
    quoted = [m for m in decision['messages'] if quote_for_preview(m)]
    quote_routes = {message_route(bundle, m, content_route) for m in quoted}
    requested = next(iter(quote_routes)) if len(quote_routes) == 1 else content_route
    intro_key = overview_group(requested, bundle['routes'].get(requested, {}))
    permitted = (not followup and not decision.get('opt_out') and decision.get('action') == 'reply'
                 and (decision.get('route_choice') != 'recommend' or requested == row.controls.get('route_variant'))
                 and not decision.get('reference_introduction_route')
                 and all(m.get('include_itinerary', True) for m in decision['messages']))
    if (intro_key and permitted and len(quote_routes) <= 1
            and (quoted or decision['start_introduction'] or decision.get('route_choice') == 'selected')):
        overview = first_look(db, row, bundle, requested, list(materials.values()))
        parts.extend(overview)
        if quoted:
            automatic_maps.update(a['key'] for a in previews.get(requested, {}).get('assets', [])
                                  if a['already_delivered'])
        for part in overview:
            if part.get('asset_key'):
                automatic_maps.add(part['asset_key'])
                seen_keys.add(part['asset_key'])
            if part.get('content'):
                seen_texts.add(part['content'].strip())''')
    replace("        if full_quote and not followup and message.get('include_itinerary', True):",
            """        if (full_quote and not followup and message.get('include_itinerary', True)
                and (len(quote_routes) > 1 or not overview_group(scoped_route, bundle['routes'].get(scoped_route, {})))):""")
    replace("        for key in sequence or spec['introduction_sequence']:\n            group = seasonal_group(spec['groups'][key], row.memory or {})",
            """        for key in sequence or spec['introduction_sequence']:
            group = seasonal_group(spec['groups'][key], row.memory or {})
            if key == overview_group(route, spec) and group['text'].strip() in seen_texts:
                group = {**group, 'text': ''}""")
    return s


def build(app, dest):
    service=app/'reception_v3/service.py'
    assert sha256(service.read_bytes()).hexdigest()==BASE
    content=update(service.read_text())
    content=content.replace('from app.reception_v3.overview import first_look, overview_group, quote_for_preview',
                            (SRC/'overview.py').read_text())
    compile(content,str(service),'exec')
    dest.write_text(content)
    dest.chmod(0o644)

