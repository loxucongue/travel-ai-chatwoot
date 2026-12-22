"""Read-only replay of the four P1 decisions. Never load a writable session."""
from copy import deepcopy
from types import SimpleNamespace

from campaign import ALI, RULE, OLD_KEY, OLD_TEXT, CAPTIONS, PICTURES, _test_session


def verify_old_daily(db, bundle, service, original, *, production_capture=False):
    from sqlalchemy import text
    from app.reception_v3.material_rules import eligible_rules, rule_digest
    from app.reception_v3.runtime import Decision
    from app.reception_v3.route_understanding import DecisionContractError

    binding = db.execute(text('select id from inbox_bindings where id=6 and tenant_id=1')).scalar_one()
    def binding_for(rid):
        if not production_capture:
            return binding
        return db.execute(text('select b.id from automation_runs r join automation_sessions s '
            'on r.session_id=s.id join inbox_bindings b on b.id=s.inbox_binding_id '
            'where b.tenant_id=1 and r.id=:rid'),{'rid':rid}).scalar_one()
    current = next(r for r in bundle['material_rules'] if r['id'] == RULE)
    result = {}
    ids = [18939, 18940, 19075, 19087]
    if production_capture:
        ids.append(19113)
    for rid in ids:
        x, d = original(rid)
        decision = Decision.model_validate(d).model_dump()
        messages = decision['messages']
        assert x['event'] == 'silence_due' and x['route_variant'] == ALI, rid
        if rid == 19113:
            assert binding_for(rid) == 8 and x['state']['route_checkpoint']=='month_wait'
            assert [m['script_id'] for m in messages]==[RULE,ALI+'_followup_read']
            assert all(not m['material_rule_id'] and not m['asset_keys'] for m in messages)
            assert messages[0]['text'].strip()==CAPTIONS[0]
        else:
            assert not messages[0]['material_rule_id'] and messages[0]['asset_keys'] == [OLD_KEY], rid
            assert messages[0]['text'].strip() == OLD_TEXT, rid
        row = _test_session(binding_for(rid))
        row.virtual_now = x['now']
        row.controls['v3'] = deepcopy(x['state'])
        row.controls['simulation']['last_wall_at'] = row.virtual_now
        row.memory = deepcopy(x.get('profile') or {})
        row.messages = deepcopy(x['messages'])
        run = SimpleNamespace(id=-rid, generation=row.generation, input_snapshot={**x, 'skills': bundle}, trace={})
        # A second, foreign key in a historical decision must not be dropped
        # silently or grant the raw-asset exception.
        unsafe = deepcopy(decision)
        unsafe['messages'][0]['asset_keys'].append('not_approved')
        try:
            service.parts_for(db, row, bundle, unsafe, followup=True)
        except DecisionContractError:
            pass
        else:
            raise AssertionError(f'foreign asset was accepted: {rid}')
        if rid == 18940:
            assert row.memory.get('group_type') == 'private'
            try:
                service.parts_for(db, row, bundle, decision, followup=True)
            except DecisionContractError:
                result[str(rid)] = {'excluded': 'private', 'output_parts': 0}
                continue
            raise AssertionError('private party should not receive public group campaign')
        service.apply_decision(db, row, run, bundle, decision)
        batch = [m for m in row.messages if m.get('run_id') == -rid]
        assert len(batch) == 5 and len({m['plan_id'] for m in batch}) == 1, rid
        assert [m['content'] for m in batch[::2]] == CAPTIONS, rid
        assert [m['asset_key'] for m in batch[1::2]] == PICTURES, rid
        assert all(m['proactive'] and m['material_rule_id'] == RULE and not m.get('interaction_touch')
                   and not m.get('contact_invitation') for m in batch), rid
        for part in batch:
            if rid==19113:
                assert not service.skip_revoked_contact(db, row, part)
            assert part['material_rule_digest'] == rule_digest(current), rid
            assert RULE in {r['id'] for r in eligible_rules(bundle, [], ALI, [], 'silence_due', [], row.memory)}, rid
            assert not service.skip_undecided_delivery(row, part, bundle['silence']), rid
            service.complete_delivery(row, part['id'], 'simulated_delivered')
        assert all(m['status'] == 'simulated_delivered' for m in row.messages if m.get('run_id') == -rid), rid
        assert service.state(row)['route_checkpoint'] == 'daily', rid
        assert RULE not in {r['id'] for r in eligible_rules(bundle, [], ALI, [], 'silence_due',
                                                           row.messages, row.memory)}, rid
        result[str(rid)] = {'from': x['state'].get('route_checkpoint'), 'input_items': len(messages),
                            'output_parts': len(batch), 'themes': 1, 'proactive_runs': 1}
    assert result['19075']['input_items'] >= 2
    x,d = original(18942)
    assert len(d['messages'])==7
    row = _test_session(binding_for(18942))
    row.virtual_now, row.controls['v3'] = x['now'], deepcopy(x['state'])
    row.messages, row.memory = deepcopy(x['messages']), deepcopy(x['profile'])
    assert any(m.get('material_rule_id')==RULE for m in row.messages)
    parts=service.parts_for(db, row, bundle, Decision.model_validate(d).model_dump(), followup=True)[1]
    assert len(parts)==1 and parts[0]['material_rule_id']==ALI+'_followup_read'
    result['18942'] = {'input_items':7,'output_parts':1,'repeated_first':False}
    return {'historical': result, 'foreign_asset_rejected': True, 'no_repeat': True,
            'mode': 'in_memory_replay'}
