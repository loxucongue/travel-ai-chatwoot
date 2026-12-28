"""Probe the candidate worker against one read-only live snapshot. No model or sends."""
from copy import deepcopy
import json
from pathlib import Path
import sys
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
ROUTE = 'jiangnan_micro_5d'
TW = {128853, 142196, 152413, 152400, 151638}
NOW = '2026-12-28T08:20:16+00:00'


def catalog(db):
    from sqlalchemy import select
    from app.models import InboxBinding
    from app.reception_config import get_reception_configuration
    from app.reception_v3 import jiangnan, skills

    previous = set(get_reception_configuration(db)['routing']['enabled_route_variants'])
    assert len(previous) == 10 and ROUTE not in previous, 'previous_routes'
    bundle = skills.compile_skills(db)
    assert set(bundle['routes']) == previous | {ROUTE}, 'catalog'
    daily = {ROUTE + '_' + k for k in bundle['routes'][ROUTE]['followup_policy']['daily_sequence']}
    assert daily, 'empty_sequence'
    bindings = {b.id: b.chatwoot_inbox_id for b in db.scalars(
        select(InboxBinding).where(InboxBinding.tenant_id == 1))}
    assert TW | {150774, 150781} <= set(bindings.values()), 'binding_inventory'
    assert bindings[6] == 152413, 'instagram_binding'
    for binding, inbox in [*bindings.items(), (None, None)]:
        row = SimpleNamespace(environment='live', inbox_binding_id=binding)
        scoped = jiangnan.scope(db, row, deepcopy(bundle))
        expected = previous | {ROUTE} if inbox in TW else previous
        assert set(scoped['routes']) == set(scoped['routing']['enabled_route_variants']) == expected, 'scope'
        rules = [r for r in scoped['material_rules'] if r['id'].startswith(ROUTE + '_')]
        assert {r['id'] for r in rules} == (daily if inbox in TW else set()), 'scope_rules'
        assert all(r['route_variants'] == [ROUTE] and r['enabled'] for r in rules), 'daily_rules'
    return jiangnan.scope(db, SimpleNamespace(environment='live', inbox_binding_id=6), bundle)


def row_for(messages, route='', **profile):
    return SimpleNamespace(memory=profile, controls={'route_variant': route, 'v3': {}},
                           messages=messages, virtual_now=NOW, conversation_state_id=None,
                           environment='live', inbox_binding_id=6)


def fares(db, bundle):
    from app.reception_v3 import consultation, jiangnan_fares, service
    from app.reception_v3.message_references import validate_references
    from app.reception_v3.runtime import Decision

    tables = {'price_2_3': 6680, 'price_4_5': 6480, 'price_6_7': 6280}
    for count in range(1, 9):
        row = row_for([dict(id='question', content='上海蘇杭5天費用多少？', direction='incoming')],
                      ROUTE, party_size=count)
        ctx = dict(skills=bundle, event='customer_message', now=NOW, state={}, route_variant=ROUTE,
                   profile=row.memory, messages=row.messages)
        valid = {}
        for key in tables:
            decision = Decision(route_variant=ROUTE, messages=[dict(script_id=key, include_itinerary=False)]).model_dump()
            if not jiangnan_fares.offer_error(ctx, decision):
                valid[key] = decision
        if count in (1, 8):
            assert not valid, 'out_of_range'
            continue
        expected = tuple(tables)[(count - 2) // 2]
        assert set(valid) == {expected}, 'tier'
        decision = valid[expected]
        validate_references(decision, bundle, ROUTE)
        assert not consultation.fare_contract(ctx, decision, {}, {}), 'fare_contract'
        route, parts = service.parts_for(db, row, bundle, decision)
        rendered = '\n'.join(part.get('content') or '' for part in parts)
        assert route == ROUTE and consultation.fare_amounts(rendered) == {tables[expected]}, 'rendered_fare'
        assert all(word in rendered for word in (
            '非假期參考價', '人民幣', '2人一間', '包含：', '不含：', '春節', '五一', '十一')), 'fare_details'
        for exception in ('children', 'holiday'):
            ctx['profile'] = dict(row.memory, jiangnan_fare_exception=exception)
            assert jiangnan_fares.offer_error(ctx, decision), 'fare_exception'
    return tables


def poster(db, bundle, records):
    from app.reception_v3 import service
    from app.reception_v3.runtime import Decision

    assets = {item['key']: item for item in service.candidate_materials(db, 1)
              if item['key'].startswith('jn5_')}
    assert len(assets) == len(records) == 54, 'installed_materials'
    for rec in records:
        item = assets[rec['key']]
        assert item['media_hash'] == rec['sha256'] and item['media_id'] == rec['mid'], 'material_link'
        assert item['routes'] == [ROUTE] and item['content_type'] == 'image', 'material_scope'
    rows = db.connection().exec_driver_sql(
        'SELECT m.id,m.content FROM message_events m JOIN conversation_states c ON c.id=m.conversation_state_id '
        'WHERE c.tenant_id=1 AND c.chatwoot_conversation_id=2501 AND c.inbox_binding_id=6 '
        "AND m.direction='incoming' AND m.private=0 ORDER BY m.id LIMIT 4").all()
    request = '我想了解上海/蘇州/杭州5天的微包團'
    assert [text.strip() for _, text in rows] == ['Shared post', request, request, 'Shared post'], 'source_2501'
    row = row_for([dict(id=str(mid), content=text, direction='incoming') for mid, text in rows])
    # Fixed selected-route decision, deliberately no asset key. Exercise the actual planner.
    decision = Decision(route_variant=ROUTE, route_choice='selected',
                        messages=[dict(text='這條是上海蘇杭＋烏鎮5天微包團，這次預計幾位同行呢？')]).model_dump()
    route, parts = service.parts_for(db, row, bundle, decision)
    images = [part for part in parts if part.get('asset_key')]
    assert route == ROUTE and [part['asset_key'] for part in images] == ['jn5_sh_1'], 'first_poster'
    assert all(images[0][k] == assets['jn5_sh_1'][k] for k in ('media_id', 'media_hash')), 'poster_link'
    row.messages.extend(dict(p, direction='outgoing', status='read') for p in parts)
    row.controls['route_variant'] = ROUTE
    route, again = service.parts_for(db, row, bundle, decision)
    assert route == ROUTE and not any(p.get('asset_key') for p in again), 'duplicate_poster'
    from app.reception_v3 import jiangnan
    other = row_for([])
    other.inbox_binding_id = 4
    scoped = jiangnan.scope(db, other, deepcopy(bundle))
    unselected = Decision(messages=[dict(asset_keys=['jn5_sh_1'])]).model_dump()
    try:
        service.parts_for(db, other, scoped, unselected)
    except service.DecisionContractError as exc:
        assert 'message_asset_route_mismatch' in str(exc)
    else:
        raise AssertionError('cross_inbox_asset')
    return 'jn5_sh_1'


def run(db, phase):
    import media

    raw = db.connection().connection.driver_connection
    media.validate(raw)
    records = media.retired_records(raw) if phase == 'preflight' else media.records(raw)
    if phase == 'preflight' and not records:
        for item in media.ASSETS:
            assert not raw.execute('SELECT 1 FROM material_assets WHERE file_hash=?',
                                   (item['sha256'],)).fetchone(), 'hash_collision'
    bundle = catalog(db)
    report = dict(phase=phase, routes=len(bundle['routes']), tw_inboxes=len(TW),
                  assets=0 if phase=='preflight' else len(records), fares=fares(db, bundle))
    if phase=='preflight':
        report['retired'] = len(records)
    if phase != 'preflight':
        report['planner_2501'] = poster(db, bundle, records)
    return report


def main():
    if not __debug__:
        raise RuntimeError('assertions_disabled')
    backend, phase = Path(sys.argv[1]), sys.argv[2]
    assert phase in ('preflight', 'installed', 'active')
    sys.path[:0] = [str(backend), str(HERE)]
    import media
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from app.reception_v3 import jiangnan

    assert Path(media.__file__).resolve() == HERE / 'media.py'
    assert Path(jiangnan.__file__).resolve() == backend / 'app/reception_v3/jiangnan.py'
    media.inspect()
    engine = create_engine('sqlite://', creator=media.connection)
    with Session(engine, autoflush=False) as db:
        connection = db.connection()
        connection.exec_driver_sql('PRAGMA query_only=ON')
        connection.exec_driver_sql('BEGIN')
        report = run(db, phase)
        db.rollback()
    print(json.dumps(dict(ok=True, **report)))


if __name__ == '__main__':
    main()
