"""Mirror a durable failed image receipt to one stopped session, with no network calls.

The caller supplies the reviewed identities and a private evidence writer. A run
must prove the transport ended, both receipt records agree and the conversation
is stopped. Never unblocks, retries, claims, re-enables, or edits outbound data.
"""
import hashlib
import json


def require(value, why):
    if not value:
        raise ValueError(why)


def read(db, query, params):
    results = db.execute(query, params).fetchall()
    require(len(results) == 1, 'unverified_identity')
    return tuple(results[0])


def check(db, ref):
    require(db.in_transaction, 'snapshot_required')
    require(not db.execute("select name from sqlite_master where type='trigger' "
                           "and tbl_name='automation_sessions'").fetchone(), 'session_trigger')
    raw, rev, generation, cid, inbox = read(db, """
        select s.messages,s.revision,s.generation,c.id,c.inbox_binding_id
        from automation_sessions s join conversation_states c on s.conversation_state_id=c.id
        where s.id=:session and c.id=:state and c.chatwoot_conversation_id=:chat
        and c.tenant_id=:tenant and s.inbox_binding_id=c.inbox_binding_id
        and s.environment='live' and s.engine_version='v3' and c.ai_engine_version='v3'
        and s.mode='journey' and c.effective_ai_state='CHANNEL_BLOCKED'
        and s.due_at is null and json_extract(s.controls,'$.simulation.status')='stopped'
        and json_extract(s.controls,'$.v3.pending_event') is null
        and json_extract(s.controls,'$.v3.delivery_due_at') is null
        and json_extract(s.controls,'$.v3.delivery_kind') is null
    """, ref)
    require((rev,generation,cid,inbox)==(ref['revision'],ref['generation'],ref['state'],ref['inbox']), 'changed_session')
    require(not db.execute("""select 1 from automation_runs where session_id=:session
        and status in ('running','leased','pending','processing','queued','claimed')""",ref).fetchone(), 'active_run')
    read(db, """select id from automation_runs where id=:run and session_id=:session
        and status='completed' and completed_at is not null""", ref)
    read(db, """select id from handoff_tasks where id=:task and conversation_state_id=:state
        and status='pending' and claimed_at is null and reason_code='channel_send_failed'""",ref)
    messages=json.loads(raw)
    require(isinstance(messages,list) and len(messages)==ref['length'], 'changed_history')
    last=messages[-1]
    require([m for m in messages if m.get('status') in ('draft','submitting','sending')]==[last] and
            sum(m.get('id')==ref['part'] for m in messages)==1 and
            all(last.get(k)==v for k,v in dict(status='submitting',content_type='image',direction='outgoing',
                id=ref['part'],media_id=ref['media'],run_id=ref['run'],plan_id=ref['plan']).items())
            and not last.get('private') and not last.get('chatwoot_message_id'), 'not_single_stale_image')
    key,=read(db, """select idempotency_key from outbound_messages
        where id=:outbound and source_id=:session and conversation_state_id=:state and source_type='ai'
        and media_id=:media and content_type='image' and chatwoot_message_id=:receipt
        and status='failed' and error_code='channel_send_failed'
        and unixepoch(submitted_at) < unixepoch()-300""",ref)
    require(key==f"live-v3:{ref['session']}:{ref['part']}", 'wrong_dispatch')
    read(db, """select chatwoot_message_id from message_events where conversation_state_id=:state
         and chatwoot_message_id=:receipt and status='failed' and private=0 and direction='outgoing'
         and attribution='ai'""",ref)
    require(not db.execute("""select 1 from message_events where conversation_state_id=:state
         and chatwoot_message_id>:receipt and private=0""",ref).fetchone(), 'newer_public_message')
    messages[-1]={**last,'status':'failed','chatwoot_message_id':ref['receipt']}
    after=json.dumps(messages,ensure_ascii=False,separators=(',',':'))
    return raw,after


def sync(db, ref, save, *, expected, owner):
    require(not db.in_transaction and db.total_changes==0, 'fresh_connection_required')
    changes=db.total_changes
    db.execute('BEGIN IMMEDIATE')
    try:
        before,after=check(db,ref)
        require(hashlib.sha256(before.encode()).hexdigest()==expected,'reviewed_snapshot_changed')
        owner()
        save(dict(ref=ref, before=before, after=after))
        count=db.execute("""update automation_sessions set messages=?,revision=revision+1
            where id=? and revision=? and messages=?""",(after,ref['session'],ref['revision'],before)).rowcount
        require(count==1 and db.total_changes==changes+1,'unexpected_writes')
        value=read(db,"select messages,revision from automation_sessions where id=:session",ref)
        require(value==(after,ref['revision']+1),'verify_update')
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return dict(count=1,status='failed',revision=ref['revision']+1,
                digest=hashlib.sha256(after.encode()).hexdigest())
