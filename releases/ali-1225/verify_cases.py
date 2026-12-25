"""1.0 production preflight. Read-only historical input, in-memory delivery only."""
from copy import deepcopy
import json

from sqlalchemy import text


def cases(db, original, bundle, ti, service, runtime, consultation):
    assert db.execute(text('pragma query_only')).scalar_one() == 1
    assert not runtime.settings.outbound_enabled and not runtime.settings.chatwoot_write_enabled
    ali = 'tibet_ali_15d'

    def saved(n):
        x, old = original(n)
        trace = json.loads(db.execute(text('select trace from automation_runs where id=:id'), {'id': n}).scalar_one())
        head = trace['logs'][0]
        assert head['node'] == 'route_understanding' and head['status'] == 'completed'
        x['skills'] = bundle
        x['route_understanding'] = head['interpretation']
        return x, old, trace

    x, old, trace = saved(19552)
    before = deepcopy(x['profile'])
    assert before.get('candidate_departure_window') == '6~9月'
    view = consultation.verified_date_context(x)
    assert 'candidate_departure_window' not in view['profile'] and x['profile'] == before
    assert consultation._ali_answer_error(deepcopy(old), view)
    assert consultation.validation_error(deepcopy(old), view)
    scope = consultation.answer_scope(view)
    assert '第7、8天' in scope and '2027年5～10月，每月10號' in scope
    assert '52公里' not in consultation.ali_advice(view)
    concise = runtime.Decision(messages=[
        dict(text='全程15天，第7、8天安排兩天精華轉山。'),
        dict(text='2027年5～10月，每月10號出發，實際名額需再確認。')
    ], followup_checkpoint='month_wait').model_dump()
    assert not consultation.validation_error(deepcopy(concise), view)
    row = ti._row(x, db)
    start = len(row.messages)
    ti._run(service, row, bundle, concise, db=db, snapshot=x, trace=trace, rid=-19552)
    drafts = row.messages[start:]
    assert [p.get('content_type') for p in drafts] == ['text', 'image', 'text']
    assert not any(p.get('proactive') or p.get('material_rule_id') for p in drafts)
    picture = drafts[1]
    assert picture['kora_answer_map'] and picture['asset_key'] == 'ali15_kora_map_2d'
    assert picture['media_id'] == 353
    assert not service.skip_revoked_contact(db, row, picture)
    ti._deliver(service, row)
    assert all(p.get('status') == 'simulated_delivered' for p in row.messages[start:])
    review = deepcopy(x)
    review.update(messages=row.messages, material_rules=deepcopy(bundle['material_rules']))
    service._ali_skip_used_map(review)
    assert not any(r['id'] == 'tibet_ali_15d_followup_kora' for r in review['material_rules'])
    assert any(r['id'] == 'tibet_ali_15d_followup_kora' for r in bundle['material_rules'])
    print('PASS 2398 ad provenance, short duration + calendar, approved asset 353 once, later rotation', flush=True)

    x, old, _ = saved(19561)
    view = consultation.verified_date_context(x)
    assert 'candidate_departure_window' not in view['profile']
    assert consultation._ali_answer_error(old, view)
    assert consultation.validation_error(deepcopy(old), view)
    print('PASS 2398 handoff retains contact without attributing the ad date', flush=True)

    x, old, trace = saved(19530)
    advice = consultation.reply_focus(x)
    assert all(k in advice for k in ('常規拼團', '4位', '包團', '阿里環線15天', '文布南村', '先不索取'))
    assert x['route_variant'] == 'tibet_essence_8d'
    assert any(m.get('purpose') == 'contact_invitation' or 'LINE' in m.get('text','') for m in old['messages'])
    answer = runtime.Decision(messages=[dict(text=(
        '從四川走318進藏目前沒有常規拼團，4位以上可以討論包團。'
        '喜歡沿途看風景的話，您也可以看看阿里環線15天，沿途有高原湖泊，還會走進文布南村。'
    ))]).model_dump()
    assert not consultation.validation_error(deepcopy(answer), x)
    row = ti._row(x, db)
    start = len(row.messages)
    ti._run(service, row, bundle, answer, db=db, snapshot=x, trace=trace, rid=-19530)
    ti._deliver(service, row)
    assert row.controls['route_variant'] != ali and row.messages[start:]
    assert all(p['status'] == 'simulated_delivered' and p['content_type'] == 'text'
               and not p.get('contact_invitation') for p in row.messages[start:])
    print('PASS 2395 full 318, charter discussion, comparison preserves selected route', flush=True)
