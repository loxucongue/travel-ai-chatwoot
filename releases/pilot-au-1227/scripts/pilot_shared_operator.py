"""Root-console review and admission of the designated AU canary.

Use the same market preparation, revision checks and release pins as the web
manager. A separate deployment principal is recorded, never a staff account.
Only operator-approved new customers. Nothing is sent by this command.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
import pilot_shared_rollout as roll
from pilot_shared_rollout import (audit, require, read, save, ROOT, BACK, WORK, HOME, EVID, ENV, LIVE, pid)

SCOPE = dict(tenant_id=1, account_id=180474, binding_id=4, inbox_id=150774)
PRODUCTS = ['peach_9d_2027', 'peach_11d_2027']
PAGE = '636314559559607'
NAME = 'China2Go-CITS中國國旅環球'


def market_input(db, inbox):
    from app.reception_pilot import market_release as market, skills
    selection = market.Selection(inbox_binding_id=inbox.id, revision=0,
        market='au_page', locale='en', products=PRODUCTS, channels=[], followup_enabled=False)
    bundle = skills.compile_skills(db)
    plan = market._prepare(inbox, selection, bundle)
    market._recheck(inbox, plan, bundle)
    require(plan['shared_rates']==PRODUCTS and all(p['auto_quote'] for p in plan['preview'])
            and not plan['channels'] and not plan['followup_enabled'] and not plan.get('campaigns'), 'offer')
    return plan


def publish(db, inbox, plan, revision):
    """Atomic first publication. Source and reviewer are the pinned server release."""
    from app import pilot_market
    from app.models import AppSetting, AuditLog, utcnow
    from app.reception_pilot import market_release as market
    require(market._state(db, inbox) == dict(revision=0,active=0,draft=None,latest=0)
            and all(db.get(AppSetting,key) is None for key in pilot_market._keys(inbox)), 'entry_used')
    fence = pilot_market.protect(db, shared=True, **SCOPE)
    operator = 'deployment:' + revision
    stamp = utcnow()
    record = dict(plan, version=1, author_id=operator, reviewer_id=operator, saved_at=stamp, published_at=stamp)
    market._write(db, inbox, dict(active=1, latest=1, draft=None), 0)
    db.add(AppSetting(key=market.settings_key(inbox)+':v:1',value=record))
    db.add(AuditLog(tenant_id=inbox.tenant_id, action='market.publish', resource_type='inbox_binding',
                    resource_id=str(inbox.id), details=dict(revision=1, previous=0, active=1,
                    purpose='shared_new_customers', principal=operator, digest=plan['digest'])))
    db.flush()
    require(pilot_market._record(db,inbox,market._state(db,inbox)) == record, 'release_readback')
    return fence


def inspect_page(db):
    from app.models import ChatwootConnection, InboxBinding
    from app.chatwoot import ReadOnlyChatwootClient
    from app.security import decrypt_secret
    from sqlalchemy import select
    conn=db.scalars(select(ChatwootConnection).where(ChatwootConnection.tenant_id==SCOPE['tenant_id'])).one()
    require(conn.base_url.rstrip('/')=='https://app.chatwoot.com' and conn.status=='connected'
            and conn.account_id==SCOPE['account_id'],'platform')
    client=ReadOnlyChatwootClient(conn.base_url,conn.account_id,decrypt_secret(conn.encrypted_api_token),timeout=10)
    try:
        entries=[b for b in client.list_inboxes()['payload'] if b['channel_type']=='Channel::FacebookPage']
    finally:
        client.close()
    targets=[b for b in entries if b.get('name')==NAME]
    require(len(targets)==1 and targets[0]['id']==SCOPE['inbox_id'] and str(targets[0]['page_id'])==PAGE,
            'page_changed')
    active_ids = db.scalars(select(InboxBinding.chatwoot_inbox_id).where(
        InboxBinding.channel_type=='Channel::FacebookPage',InboxBinding.status=='active',
        InboxBinding.tenant_id==SCOPE['tenant_id'])).all()
    require(sorted(active_ids)==sorted(b['id'] for b in entries),'page_list')
    return dict(account_id=conn.account_id,observed_unix=int(time.time()),
        facebook_inboxes=[dict(inbox_id=b['id'],page_id=str(b['page_id'])) for b in entries])


def binding(db):
    from sqlalchemy import select
    from app import pilot_market, live_reply
    from app.models import Tenant,InboxBinding
    from app.reception_rollout import reception_inbox_allowed, manual_activation_required
    from app.reception_pilot.pilot_config import settings as cfg
    from app.reception_pilot import service
    from app.reception_v3.live import reply_policy
    inbox=pilot_market._binding(db, **SCOPE)
    require(db.scalars(select(InboxBinding.id).where(InboxBinding.chatwoot_inbox_id==SCOPE['inbox_id'])).all()
            == [inbox.id] and inbox.status=='active' and inbox.ai_enabled and inbox.channel_type=='Channel::FacebookPage'
            and inbox.name==NAME and db.get(Tenant,inbox.tenant_id).ai_enabled, 'page_not_enabled')
    require(reception_inbox_allowed(db, SCOPE['inbox_id']) and not manual_activation_required(db,SCOPE['inbox_id'])
            and live_reply.assert_armed(db).get('auto_new_customers_since') and reply_policy(db,inbox.id)[0]['enabled'],
            'live_permissions')
    require(cfg.deepseek_api_key and cfg.deepseek_model in ('deepseek-flash','deepseek-v4-flash')
            and not cfg.gemini_fallback_enabled and not cfg.reception_route_understanding_enabled
            and not cfg.customer_image_vision_enabled,'model')
    return inbox,service.RUN_RELEASE


def dispatch(args, receipt, platform_file, approval, approval_sha):
    from app.db import SessionLocal,engine
    from app import pilot,pilot_control
    from app.models import AuditLog
    from sqlalchemy import text
    require(Path(engine.url.database).samefile(audit.DATABASE),'database')
    with SessionLocal() as db:
        if args.action=='status':
            db.execute(text('PRAGMA query_only=ON'))
            return pilot_control.status(db)
        if args.action in ('stop','drain'):
            current=pilot.read(db)
            require(current and all(current[k]==v for k,v in SCOPE.items())
                    and pilot.execution_matches(pilot.current(current), receipt['probe']['worker_release'])
                    and current['batch']==args.batch,
                    'wrong_batch')
            pilot.close(db,args.batch,drain=args.action=='drain')
            return pilot_control.status(db)
        require('retained_authorization' not in receipt, 'continuous_page_already_configured')
        inbox, release = binding(db)
        require(release==receipt['probe']['worker_release'], 'wrong_release')
        prior=None
        if receipt.get('upgrade_from'):
            import pilot_shared_upgrade as prior
            require(prior.PIN==receipt['upgrade_from'], 'upgrade_parent')
        closed=pilot.read(db)
        if prior:
            prior.reopen(closed,args.batch,args.digest,release,continuous=args.continuous,
                         minutes=args.minutes,limit=args.limit)
            require(all(closed[k]==v for k,v in SCOPE.items()),'closed_scope')
        else:
            require(not closed and not args.continuous,'already_armed')
        platform=inspect_page(db)
        json.dump(platform, platform_file)
        platform_file.flush()
        os.fsync(platform_file.fileno())
        require(audit.page_target(approval,approval_sha,Path(platform_file.name),args.expected)==SCOPE,'page_proof')
        plan=market_input(db,inbox)
        short={k:plan[k] for k in ('digest','market','products','locale','channels','shared_rates','followup_enabled')}
        if args.action=='preview':
            return {'scope':SCOPE,'page_ok':True,'release':release,'selection':short,'active':False,
                    'continuous':args.continuous,'until':None,'remaining':None}
        require(plan['digest']==args.digest and (prior or args.limit in (1,2) and args.minutes==360),'review_digest')
        db.rollback()
        db.execute(text('BEGIN IMMEDIATE'))
        inbox, release=binding(db)
        require(pilot.read(db)==closed and market_input(db,inbox)==plan, 'changed_after_review')
        require(audit.page_target(approval,approval_sha,Path(platform_file.name),args.expected)==SCOPE,'fresh_map')
        if prior:
            from app import pilot_market
            from app.reception_pilot import market_release as market
            record=pilot_market._record(db,inbox,market._state(db,inbox))
            require(record and record['version']==1 and record['digest']==prior.OFFER==plan['digest']
                    and record['products']==PRODUCTS, 'published_selection_changed')
            prior.check_rows(db.connection().connection.driver_connection)
            prior.reopen(closed,args.batch,args.digest,release,continuous=args.continuous,
                         minutes=args.minutes,limit=args.limit)
            fence=closed['approval']
        else:
            fence=publish(db,inbox,plan,args.pin)
        cfg=pilot.start(db,**SCOPE, mode='automatic',limit=args.limit,minutes=args.minutes,
                        continuous=args.continuous,release=release,
                        market=plan['market'],market_version=1,market_digest=plan['digest'])
        if prior:
            require(cfg.continuous and cfg.expires is None and cfg.limit is None and cfg.members==[]
                    and cfg.batch!=closed['batch'] and cfg.approval.model_dump()==closed['approval'],
                    'continuous_or_approval_changed')
        require(cfg.approval.shared and cfg.approval.guard==fence['guard'] and pilot.current(pilot.read(db))==cfg,
                'admission_check')
        db.add(AuditLog(tenant_id=inbox.tenant_id,action='pilot.start',resource_type='inbox_binding',
            resource_id=str(inbox.id),details=dict(batch=cfg.batch,release=release,expires=cfg.expires,
            digest=plan['digest'],limit=cfg.limit,continuous=bool(cfg.continuous),principal='deployment:'+args.pin,shared=True,
            previous_batch=closed['batch'] if prior else None)))
        require(pid(LIVE)==receipt['actual_pid'] and audit.owns_lock(receipt['actual_pid']), 'owner_changed')
        db.commit()
        result=pilot_control.status(db)
        return dict(started=cfg.started,expires=cfg.expires,batch=cfg.batch,release=release,
                    verified=pilot.current(pilot.read(db)) is not None,selection=short,status=result)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['preview','start','status','stop','drain'])
    parser.add_argument('pin')
    parser.add_argument('expected')
    parser.add_argument('--digest')
    parser.add_argument('--batch')
    parser.add_argument('--limit',type=int)
    parser.add_argument('--minutes',type=int)
    parser.add_argument('--continuous',action='store_true')
    args=parser.parse_args()
    if not args.continuous:
        if args.limit is None:
            args.limit=2
        if args.minutes is None:
            args.minutes=360
    os.umask(0o077)
    with (ROOT/'deploy.lock').open('rb') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        receipt=roll.precheck(args.pin,args.expected)
        who=pid(LIVE)
        prior = roll.previous()
        if roll.continuous(prior):
            require(args.action in ('stop', 'drain', 'status'), 'no_readmission')
            roll.check_process(who, True)
            require(audit.owns_lock(who), 'execution_owner')
        if args.action in ('start','preview'):
            roll.verify_others(receipt)
            roll.db_gate()
            roll.check_process(who,args.action=='start' or bool(roll.previous()))
            require(audit.owns_lock(who),'previous_owner')
        receipt['actual_pid']=who
        stamp=str(time.time_ns())
        path=EVID/('map-'+stamp+'.json')
        proof=EVID/('authorization-'+stamp+'.json')
        target=dict(**SCOPE,page_id=PAGE,market='au_page',output_sha=args.expected,incumbent_revision=audit.GUARD_REV)
        save(proof,target)
        digest=roll.sha(proof)
        # Keep evidence under root. Execute application code in an unprivileged
        # child using an inherited pipe. No web session or staff impersonation.
        os.chdir(BACK)
        username=pwd.getpwnam('china2go')
        raw=ENV.read_bytes().strip().split(b'=',1)
        require(raw[0]==b'DEEPSEEK_API_KEY' and b'\n' not in raw[1],'profile')
        with path.open('x') as sink:
            # Page proof descriptors are root-only. After fork the parent
            # checks the staged evidence; the child needs read access to its
            # two short-lived verification documents only.
            import tempfile
            with tempfile.TemporaryDirectory(prefix='pilot-map-',dir='/run') as temp:
                folder=Path(temp)
                auth=folder/'auth.json'
                auth.write_bytes(proof.read_bytes())
                os.chown(auth,username.pw_uid,username.pw_gid)
                os.chown(folder,username.pw_uid,username.pw_gid)
                tempmap=folder/'map.json'
                read_fd, write_fd=os.pipe()
                child=os.fork()
                if child==0:
                    os.close(read_fd)
                    try:
                        os.setgroups([])
                        os.setgid(username.pw_gid)
                        os.setuid(username.pw_uid)
                        os.environ.clear()
                        os.environ.update(LANG='C.UTF-8',PATH='/usr/bin:/bin',HOME=str(ROOT),DEEPSEEK_API_KEY=raw[1].decode())
                        if roll.continuous(prior):
                            os.environ[prior.ENV] = prior.grant()
                        sys.path.insert(0,str(HOME/'runtime/backend'))
                        import contextlib
                        with tempmap.open('x') as out, contextlib.redirect_stdout(sys.stderr):
                            result=dispatch(args,receipt,out,auth,digest)
                        payload={'ok':True,'result':result}
                    except BaseException as exc:
                        import traceback
                        trace=traceback.extract_tb(exc.__traceback__)
                        payload={'ok':False,'type':type(exc).__name__,'where':[(Path(x.filename).name,x.lineno)
                            for x in trace[-5:]], 'reason':str(exc) if type(exc) is ValueError
                            and str(exc).replace('_','').isalnum() and len(str(exc))<=48 else ''}
                    with os.fdopen(write_fd,'w') as channel:
                        json.dump(payload,channel)
                    os._exit(0)
                os.close(write_fd)
                with os.fdopen(read_fd) as channel:
                    payload=json.load(channel)
                require(os.waitpid(child,0)[1]==0,'child_status')
                if tempmap.exists() and tempmap.stat().st_size:
                    require(tempmap.is_file() and not tempmap.is_symlink() and tempmap.stat().st_size<32768,'platform_map')
                    json.dump(read(tempmap),sink)
        payload=audit.observed_status(args.action,receipt,payload)
        save(EVID/('operator-'+args.action+'-'+stamp+'.json'), payload)
        print(json.dumps(payload,ensure_ascii=False))
        raise SystemExit(0 if payload['ok'] else 1)


if __name__=='__main__':
    main()
