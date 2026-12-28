"""Offline worker acceptance. Set JIANGNAN_BACKEND to a verified assembled backend."""
import gc
import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
BACK = Path(os.environ['JIANGNAN_BACKEND']).resolve()
sys.path[:0] = [str(BACK), str(HERE)]
os.environ.update(APP_PROFILE='evaluation', DATABASE_URL='sqlite://', OUTBOUND_MODE='disabled',
                  CHATWOOT_WRITE_ENABLED='false', LIVE_SOP_ENABLED='false',
                  DEEPSEEK_API_KEY='', GEMINI_API_KEY='')
import media
import verify
from app import models
from app.reception_v3.jiangnan import pause_this_round


@pytest.mark.parametrize('text,pause', [
    ('只是先看看 暫無出遊的打算', True), ('目前没有旅行计划', True),
    ('还没订好时间', False), ('先看看上海，五月或六月', False),
    ('兩個人，暫無確切日期', False),
])
def test_pause_current_evidence(text, pause):
    row = SimpleNamespace(messages=[dict(direction='incoming', id='original', content=text)])
    d = dict(need_evidence=[dict(topic='departure', status='undecided', message_id='original', quote=text)])
    assert pause_this_round(row, d) is pause
    row.messages.append(dict(direction='incoming', id='back', content='五月兩位多少錢？'))
    assert not pause_this_round(row, d)
    assert pause_this_round(row, dict(stop_followup=True))


def test_probes_and_media_roundtrip(tmp_path, monkeypatch):
    assert (BACK/'app/reception_v3/jiangnan.py').read_bytes() == (HERE/'jiangnan.py').read_bytes()
    monkeypatch.setattr(media, 'DB', tmp_path.resolve()/'app.db')
    (tmp_path/'media').mkdir()
    db = sqlite3.connect(media.DB)
    for cls in (models.MaterialAsset, models.KnowledgeVersion, models.StoredMedia, models.InboxBinding,
                models.AppSetting, models.MessageEvent, models.ConversationState):
        table = cls.__table__
        columns = ', '.join('"'+c.name+'" '+str(c.type)+(' primary key' if c.primary_key else '')
                            for c in table.columns)
        db.execute('create table "'+table.name+'" ('+columns+')')
    db.execute('create table chatwoot_connections (id integer,account_id integer)')
    db.execute('insert into chatwoot_connections values (1,180474)')
    db.execute("insert into knowledge_versions (id,tenant_id,version_key,status) values(4,1,?,'active')",
               (media.VERSION,))
    db.execute('insert into stored_media (id,tenant_id,created_by) values(186,1,1)')
    from app.route_packages import ROUTE_PACKAGES
    routes = sorted(set(ROUTE_PACKAGES) - {media.ROUTE})
    db.execute('insert into app_settings (key,value) values(?,?)', (
        'route_reception_config', json.dumps(dict(routing=dict(enabled_route_variants=routes)))))
    for i, num in enumerate([128853, 1234, 142196, 150774, 150781, 152413, 152400, 151638], 1):
        db.execute('insert into inbox_bindings(id,tenant_id,chatwoot_inbox_id) values(?,1,?)', (i, num))
    db.execute('insert into conversation_states (id,tenant_id,chatwoot_conversation_id,inbox_binding_id) '
               'values (1,1,2501,6)')
    question = '我想了解上海/蘇州/杭州5天的微包團'
    for i, msg in enumerate(['Shared post', question, question, 'Shared post'], 1):
        db.execute("insert into message_events (id,conversation_state_id,content,direction,private) "
                   "values (?,1,?,'incoming',0)", (i, msg))
    db.commit()

    def local(write=False):
        assert media.DB.parent == tmp_path.resolve()
        conn = sqlite3.connect(media.DB.as_uri()+('?mode=rw' if write else '?mode=ro'), uri=True)
        media.validate(conn)
        return conn

    monkeypatch.setattr(media, 'connection', local)
    for phase in ['preflight', 'installed', 'active']:
        monkeypatch.setattr(sys, 'argv', ['verify.py', str(BACK), phase])
        verify.main()
        if phase == 'preflight':
            original = media.install(tmp_path)
            assert len(original) == 54 and media.install(tmp_path) == original
            media.verify()
    media.deactivate(tmp_path)
    assert db.execute("select count(*) from material_assets where available=1").fetchone()[0] == 0
    assert db.execute("select count(*) from stored_media").fetchone()[0] == 55
    # Retrying a rolled back release must reuse the original rows by identity.
    from hashlib import sha256
    retry = tmp_path/'retry'
    retry.mkdir()
    monkeypatch.setattr(media, 'RETIRED', tmp_path.resolve())
    monkeypatch.setattr(media, 'RETIRED_HASH', sha256((tmp_path/'assets.json').read_bytes()).hexdigest())
    (tmp_path/'progress.json').write_text(json.dumps({'status':'rolled_back','commit':media.RETIRED_PIN}))
    db.execute('update material_assets set available=1 where id=?', (original[0]['aid'],))
    db.commit()
    with pytest.raises(ValueError, match='retired_conflict'):
        media.install(retry)
    db.execute('update material_assets set available=0 where id=?', (original[0]['aid'],))
    db.commit()
    monkeypatch.setattr(sys, 'argv', ['verify.py', str(BACK), 'preflight'])
    verify.main()
    assert media.install(retry) == original
    media.verify()
    assert db.execute("select count(*) from stored_media").fetchone()[0] == 55
    media.deactivate(retry)
    assert db.execute("select count(*) from material_assets where available=1").fetchone()[0] == 0
    db.close()
    gc.collect()
