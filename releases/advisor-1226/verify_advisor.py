"""Read only evidence. No real Chatwoot client, model or writes."""
import json
from types import SimpleNamespace
from sqlalchemy import text

import verify_ali


def cases(db, original, bundle, ti, service, runtime, consultation):
    from app.reception_v3 import live
    assert not runtime.settings.outbound_enabled
    assert not runtime.settings.chatwoot_write_enabled
    assert db.execute(text('pragma query_only')).scalar_one() == 1
    verify_ali.cases(db, original, bundle, ti, service, runtime, consultation)
    for n in (19806,19839):
        x,d = original(n)
        assert x['event']=='silence_due' and service.post_quote.due(x)
        row = ti._row(x,db)
        ti._run(service,row,bundle,d,db,snapshot=x,rid=-n)
        draft, = [m for m in row.messages if m.get('run_id')==-n]
        before, = d['messages']
        assert (
            ''.join(draft['content'].split())==''.join(before['text'].split()))
        assert '？\n\n' in draft['content'] and '\n\n\n' not in draft['content']
        assert ti._deliver(service,row)==1
        assert not service.state(row).get('post_quote_pending')
        clock = service.state(row).get('interaction_pending')
        if n==19806:
            assert clock and clock['due_at']==service.later(row.virtual_now,900)
            ti._step(service,row,899)
            assert not service.state(row).get('pending_event')
            ti._step(service,row,1)
            assert service.state(row)['pending_event']=='interaction_due'
        else:
            assert not x['state'].get('interaction_round') and not clock
            ti._step(service,row,901)
            assert service.state(row).get('pending_event')!='interaction_due'
        print('PASS',n,'one invite, paragraph break, preserved interaction eligibility',bool(clock),flush=True)

    for created,updated,cid,kind in [(261143,261146,2427,'文字訊息'),
                                     (264064,264078,2451,'IG 貼文分享'),
                                     (264070,264076,2451,'IG 貼文分享')]:
        def event(n):
            return json.loads(db.execute(text('select payload from webhook_events where id=:n'),
                                         {'n':n}).scalar_one())
        a,b=event(created),event(updated)
        assert a['conversation']['id']==b['conversation']['id']==cid and a['id']==b['id']
        assert b['conversation']['channel']=='Channel::Instagram' and not live.ig_deleted(a) and live.ig_deleted(b)
        obj = SimpleNamespace(content=a.get('content'),content_type=a.get('content_type'),
                              content_attributes=a.get('content_attributes'),attachments=a.get('attachments'))
        assert live._ig_description(obj).startswith(kind)
        if cid == 2427:
            for run in (19596,19601):
                snap,decision=original(run)
                row=ti._row(snap,db)
                previous=row.generation
                key='cw-'+str(a['id'])
                assert any(m['id']==key for m in row.messages)
                assert live.ig_block_recalled_send(db,None,row,[b])
                assert row.generation==previous+1 and not live.ig_block_recalled_send(db,None,row,[b])
                assert all(not m.get('content') for m in row.messages if m['id']==key)
                assert not service.state(row).get('pending_event')
                assert not service.state(row).get('interaction_pending')
                ti._step(service,row,901)
                assert not service.state(row).get('pending_event')
        print('PASS IG',cid,created,updated,'structured recall',kind,flush=True)
