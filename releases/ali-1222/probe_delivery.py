"""Run inside the release's isolated network namespace only. All writes go to :memory:."""
from contextlib import ExitStack
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session
from app.db import Base
from app.models import (ChatwootConnection, ConversationState, InboxBinding, Tenant,
                        MaterialAsset, StoredMedia, KnowledgeVersion, OutboundMessage, utcnow)
from app.automation_models import AutomationSession
from app.reception_v3 import live, service, skills, runtime
from app import conversation_labels, outgoing_identity, webhook_recovery
from campaign import ALI, RULE, CAPTIONS, PICTURES, PICTURE_HASHES, _test_session


def check(source, scenario):
    assert source.execute(text('pragma query_only')).scalar_one() == 1
    bundle = skills.compile_skills(source)
    mem = create_engine('sqlite://')
    Base.metadata.create_all(mem)
    with Session(mem, expire_on_commit=False) as db, ExitStack() as stack:
        def clone(record):
            db.add(type(record)(**{k: deepcopy(v) for k,v in vars(record).items() if not k.startswith('_')}))
        for a in source.scalars(select(MaterialAsset).where(MaterialAsset.asset_key.in_(PICTURES))).all():
            clone(a)
            clone(source.get(StoredMedia, a.metadata_json['stored_media_id']))
        clone(source.get(KnowledgeVersion, 4))
        now = utcnow()
        controls = _test_session(1).controls
        controls['simulation']['last_wall_at'] = now
        row = AutomationSession(id=1,owner_id=1,inbox_binding_id=1,conversation_state_id=1,mode='journey',
              environment='live',engine_version='v3',generation=1, virtual_now=now,controls=controls,
              messages=[],memory={})
        conv = ConversationState(id=1,tenant_id=1,inbox_binding_id=1,chatwoot_conversation_id=42,
                 status='open',labels=['ai','已開口'],ai_mode='enabled',ai_label_present=True,
                 effective_ai_state='AI_ACTIVE',last_customer_message_at=now)
        db.add_all([Tenant(id=1),InboxBinding(id=1,tenant_id=1,chatwoot_inbox_id=152400,
                 channel_type='Channel::FacebookPage',name='test'),row,conv,
                 ChatwootConnection(tenant_id=1,account_id=1234,connection_key='isolated')])
        db.commit()
        events=[]
        def emit(cid, body, path=None, mime=None):
            assert cid==42
            assert path is None or mime in ('image/jpeg','image/png')
            events.append(sha256(Path(path).read_bytes()).hexdigest() if path else body)
            return {'id': 100+len(events)}
        client=SimpleNamespace(close=lambda:None,get_conversation=lambda cid:{'can_reply':True},
            get_conversation_labels=lambda cid:['ai','已開口'],create_attachment_message=emit,create_text_message=emit)
        for mod,name,fn in (
            (live,'client_for',lambda connection:client), (live,'permitted',lambda *a,**kw:True),
            (skills,'compile_skills',lambda db:deepcopy(bundle)),(outgoing_identity,'pending',lambda *a:False),
            (conversation_labels,'sync_ready',lambda *a:True),(webhook_recovery,'before_send',lambda *a:True)):
            stack.enter_context(patch.object(mod,name,fn))
        d=runtime.Decision(route_variant=ALI,followup_checkpoint='daily',
                           messages=[{'material_rule_id':RULE}]).model_dump()
        route,parts=service.parts_for(db,row,bundle,d,followup=True)
        assert route==ALI and len(parts)==5
        state=service.state(row)
        service.append_plan(row,state,parts,'reply',3,run_id=1)
        service.save(row,state)
        row.messages=[{**m,'proactive':True} for m in row.messages]
        db.commit()
        for i in range(6):
            if i==1 and scenario=='revoked':
                asset=db.scalar(select(MaterialAsset).where(MaterialAsset.asset_key==PICTURES[1]))
                asset.available=False
            if i==2 and scenario=='manual':
                row.controls={**row.controls,'human':True}
            row.virtual_now=service.later(now,60*(i+1))
            db.commit()
            live.deliver_one(db,row)
        expected=[CAPTIONS[0], PICTURE_HASHES[PICTURES[0]], CAPTIONS[1], PICTURE_HASHES[PICTURES[1]], CAPTIONS[2]]
        n={'normal':5,'revoked':1,'manual':2}[scenario]
        assert events==expected[:n], (scenario,len(events),[m.get('status') for m in row.messages])
        out=db.scalars(select(OutboundMessage)).all()
        assert len({m.idempotency_key for m in out})==len(out)==n
        assert all(m.status=='submitted' for m in out)
        assert not any(m.get('status')=='draft' for m in row.messages)
        print('PASS synthetic Chatwoot client',scenario,n,'unique submissions',flush=True)


if __name__=='__main__':
    with Session(create_engine('sqlite:///file:/opt/china2go-ai/backend/data/app.db?mode=ro&uri=true')) as source:
        source.execute(text('pragma query_only=1'))
        for scenario in ('normal','revoked','manual'):
            check(source,scenario)
