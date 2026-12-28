"""Rehearse the actual publisher in memory, isolated from the read-only source and the network."""
import sqlite3
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import guard
from guard import require
import publication
from app import pilot
from app.models import InboxBinding


def clone(db, dest):
    # Read a small projection only. No chat text, transcript attachments,
    # customer names, connections or secrets are copied to the test database.
    require(db.execute('pragma query_only').fetchone()[0]==1,'source_not_readonly')
    require(dest.execute('pragma database_list').fetchall()==[(0,'main','')],'clone_not_in_memory')
    dest.execute('pragma temp_store=memory')
    sessions = "environment='live' and engine_version='pilot3'"
    tables = {
        'app_settings': "key glob 'pilot*' or key glob 'market:*' or key glob '*market_release*' "
                        "or key in ('reception_pilot_batch','route_reception_config')",
        'inbox_bindings': 'id=4',
        'automation_sessions': sessions,
        'audit_logs': "tenant_id=1 and resource_type='inbox_binding' and resource_id='4' "
                      "and action in ('market.publish','market.rollback')",
    }
    for table, predicate in tables.items():
        ddl=db.execute("select sql from sqlite_master where type='table' and name=?", (table,)).fetchone()[0]
        require(ddl.startswith(('CREATE TABLE '+table,'CREATE TABLE "'+table+'"')), 'schema_mismatch')
        dest.execute(ddl)
        columns=[f[1] for f in db.execute('pragma table_info('+table+')')]
        fields=[{'messages':"'[]'",'memory':"'{}'"}.get(c,'"'+c+'"') for c in columns]
        rows=db.execute('select '+','.join(fields)+' from '+table+' where '+predicate)
        dest.executemany('insert into '+table+' values ('+','.join('?' for c in columns)+')',rows)
    ids='select conversation_state_id from automation_sessions where '+sessions
    for table,columns,condition in (
        ('conversation_states','id,ai_engine_version,ai_engine_release_id,inbox_binding_id,tenant_id,'
            'chatwoot_conversation_id,team_id,contact_id','id in ('+ids+')'),
        ('contacts','id,tenant_id,chatwoot_contact_id',
            'id in (select contact_id from conversation_states where id in ('+ids+'))'),
        ('handoff_tasks','conversation_state_id,claimed_at','conversation_state_id in ('+ids+')'),
        ('automation_runs','id,session_id,status','session_id in (select id from automation_sessions where '+sessions+')'),
        ('outbound_messages','conversation_state_id,status','conversation_state_id in ('+ids+')'),
    ):
        dest.execute('create table '+table+' ('+columns+')')
        dest.executemany('insert into '+table+' values ('+','.join('?' for c in columns.split(','))+')',
                         db.execute('select '+columns+' from '+table+' where '+condition))
    dest.commit()


def run(db, pin, revision, before, plan):
    copy=sqlite3.connect(':memory:')
    try:
        clone(db,copy)
        memory=create_engine('sqlite://', creator=lambda:copy, hide_parameters=True)
        try:
            with Session(memory) as target:
                conn=target.connection().connection.driver_connection
                require(conn is copy and conn is not db, 'unsafe_target')
                n=guard.check_rows(conn,expected=before)
                old=pilot.read(target)
                count=publication.apply(target,target.get(InboxBinding,4),old,revision,plan,pin)
                require(n==count==guard.check_rows(conn,expected=revision), 'partial_rehearsal')
                target.rollback()
                require(guard.check_rows(conn,expected=before)==n,'rehearsal_rollback')
            return count
        finally:
            memory.dispose()
    finally:
        copy.close()
