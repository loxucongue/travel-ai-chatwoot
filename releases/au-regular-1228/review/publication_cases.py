"""Synthetic worker market transition, including errors and retained human ownership."""
from copy import deepcopy
from hashlib import sha256
import json

import pytest
from sqlalchemy import select

from app import pilot, pilot_market
from app.models import AuditLog, InboxBinding, OutboundMessage
from app.reception_pilot import market_release as market, skills, service
from test_combined import lane, channel, incoming, start
from test_pilot_market import protect
from test_pilot_six_route_cases import PRODUCTS, A
import publication as pub


def prepare(db, inbox, count):
    plan = market._prepare(inbox, market.Selection(inbox_binding_id=inbox.id, revision=0, market='au_page',
                           locale='en', products=PRODUCTS[:count], channels=[]), skills.compile_skills(db))
    return pub.preview(db, inbox, PRODUCTS[:count], PRODUCTS[:2], plan['digest'])


def accept(monkeypatch, cfg, actual):
    digest = sha256(json.dumps({k:v for k,v in cfg.items() if k!='status'},
        ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    monkeypatch.setenv(pilot.EXECUTION_ENV, cfg['release']+':'+actual+':'+digest)


@pytest.mark.parametrize('failure', ['ok', 'stale', 'abort', 'foreign'])
def test_publication(lane, monkeypatch, failure):
    db = lane
    from app.config import settings
    from app.reception_pilot import runtime
    for target in (settings, runtime.settings):
        monkeypatch.setattr(target,'live_sop_conversation_ids','26,27')
    client = channel(monkeypatch)
    protect(db, shared=True)
    inbox = db.get(InboxBinding, 1)
    v1 = prepare(db,inbox,2)
    v2 = prepare(db,inbox,6)
    # Production published v1 directly, without an intermediate draft.
    from app.models import AppSetting, utcnow
    market._write(db, inbox, dict(active=1,latest=1,draft=None), 0)
    record = dict(v1, version=1, author_id='deployment:prior', reviewer_id='deployment:prior',
                  saved_at=utcnow(), published_at=utcnow())
    db.add(AppSetting(key=market.settings_key(inbox)+':v:1',value=record))
    db.commit()
    approved = dict(market='au_page',market_version=1,market_digest=v1['digest'])
    start(db, **approved, mode='automatic', continuous=True, minutes=None, limit=None)
    row = incoming(db)
    other = incoming(db,102,cid=27)
    other.controls = {**other.controls,'human':True,'pilot_retired':'human_reply',
                      'simulation':{**other.controls['simulation'],'status':'stopped'}}
    db.commit()
    raw = pilot.read(db)
    assert raw['approval']['digest']==v1['digest']
    before = [(r.generation,deepcopy(r.messages),deepcopy(r.memory),r.controls.get('human')) for r in (row,other)]
    newer=pub.planned_batch(raw,2,v2['digest'])
    monkeypatch.setattr(service,'RUN_RELEASE','reception-v3-1111111111111111')
    accept(monkeypatch,newer,service.RUN_RELEASE)
    if failure!='ok':
        if failure=='stale':
            monkeypatch.setenv(pilot.EXECUTION_ENV,'invalid')
        elif failure=='foreign':
            other.controls = {**other.controls, pilot.PIN:dict(other.controls[pilot.PIN],batch='another')}
            db.flush()
        with pytest.raises(RuntimeError):
            n=pub.apply(db,inbox,raw,2,v2,'a'*40)
            if failure=='abort':
                assert n==2
                raise RuntimeError('failure_before_commit')
        db.rollback()
        assert market._state(db,inbox)['active']==1 and pilot.read(db)==raw
        with pytest.raises(market.ReleaseError):
            market._version(db,inbox,2)
    else:
        assert pub.apply(db,inbox,raw,2,v2,'a'*40)==2
        db.commit()
        db.expire_all()
        assert pilot.valid(db,row,service.RUN_RELEASE) and not pilot.valid(db,other,service.RUN_RELEASE)
        assert pilot.read(db)==newer and market._state(db,inbox)['active']==2
        assert market._version(db,inbox,1)['digest']==v1['digest']
        row.controls = {**row.controls, 'route_variant':A}
        db.commit()
        # A user message received since the switch must survive a rollback.
        row.messages = row.messages + [dict(id='new-input',content='New question',direction='incoming')]
        db.commit()
        before[0][1].append(row.messages[-1])
        back=pub.planned_batch(newer,3,v1['digest'])
        monkeypatch.setattr(service,'RUN_RELEASE','reception-v3-2222222222222222')
        accept(monkeypatch,back,service.RUN_RELEASE)
        assert pub.apply(db,inbox,newer,3,v1,'a'*40)==2
        db.commit()
        db.expire_all()
        assert market._state(db,inbox)==dict(active=1,latest=2,revision=3,draft=None)
        assert market._version(db,inbox,2)['digest']==v2['digest']
        assert pilot.read(db)==back and pilot_market.authorized(db,inbox,pilot.current(back),row)
        assert not row.controls['route_variant'] and row.controls['_au_prior_discussion']==A
        assert other.controls['pilot_retired']=='human_reply'
    assert before==[(r.generation,r.messages,r.memory,r.controls.get('human')) for r in (row,other)]
    assert not db.scalar(select(OutboundMessage.id))
    client.create_text_message.assert_not_called()
