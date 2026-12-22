"""Two additive catalog entries for the reviewed Ali follow-up, no file replacements."""
from pathlib import Path
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import sqlite3

HERE = Path(__file__).resolve().parent
DB = Path('/opt/china2go-ai/backend/data/app.db')
ASSETS = (
    ('ali15_kora_map_2d','kora-map.jpg','岡仁波齊兩日精華轉山路線及兩段接駁',
     '2b12dd32497e73e7917c2402b1bf18e8be66cddba4e5a890c6ee814f86a21c45'),
    ('ali15_kora_north_wall','north-wall.png','止熱寺附近看岡仁波齊北壁日照金山',
     'dd46235b07822c08616729009839328b122a69dcf92b779bff839ff4a1b9d397'),
)
KEYS = tuple(a[0] for a in ASSETS)


def inspect():
    for _,name,_,digest in ASSETS:
        data = (HERE/name).read_bytes()
        assert sha256(data).hexdigest()==digest
        assert data.startswith(b'\xff\xd8\xff' if name.endswith('jpg') else b'\x89PNG\r\n\x1a\n')
        assert len(data)<2000000


def register(conn, tmp=False):
    inspect()
    if tmp:
        # no writes to the actual tables when evaluating the release
        for t in ('material_assets','stored_media'):
            conn.execute(f'create temp table {t} as select * from main.{t}')
    assert conn.execute('select id,knowledge_version_id from material_assets where asset_key=?',
                        ('ali15_followup_kora',)).fetchall()==[(180,4)]
    assert conn.execute('select tenant_id from knowledge_versions where id=4').fetchone()==(1,)
    assert conn.execute('select tenant_id,created_by from stored_media where id=186').fetchone()==(1,1)
    assert not conn.execute('select 1 from material_assets where asset_key in (?,?) or file_hash in (?,?)',
                            (*KEYS,ASSETS[0][3],ASSETS[1][3])).fetchone()
    manifest=[]
    for key,name,title,h in ASSETS:
        src=HERE/name
        mime='image/jpeg' if name.endswith('jpg') else 'image/png'
        path=src
        if not tmp:
            folder=DB.parent/'media/ali-kora-20261222'
            folder.mkdir(exist_ok=True,mode=0o755)
            assert not folder.is_symlink() and folder.resolve().parent==DB.parent/'media'
            path=folder/(h+src.suffix)
            if not path.exists():
                with path.open('xb') as f:
                    f.write(src.read_bytes())
                    f.flush()
                    os.fsync(f.fileno())
                path.chmod(0o644)
            assert not path.is_symlink() and sha256(path.read_bytes()).hexdigest()==h
        mid=conn.execute('select max(id)+1 from stored_media').fetchone()[0]
        aid=conn.execute('select max(id)+1 from material_assets').fetchone()[0]
        conn.execute('insert into stored_media(id,tenant_id,original_name,media_type,mime_type,file_size,storage_path,created_by,created_at) values(?,1,?,?,?,?,?,1,?)',
                     (mid,name,'image',mime,path.stat().st_size,str(path),datetime.now(timezone.utc).isoformat()))
        meta=dict(asset_key=key,display_name=title,source_archive='Ali business review 20261222',
                  source_filename=name,sha256=h,byte_size=path.stat().st_size,
                  route_variant='tibet_ali_15d',route_variants=['tibet_ali_15d'],
                  content_group_key='followup_kora',what_it_shows=title,
                  source_ref='China2Go 2026-12-22 / https://china2go.com/kailash-kora-2-days/',
                  stored_media_id=mid,review_state='approved',live_approved=True,content_family='asset:'+key,
                  customer_value='了解轉山路線、接駁及沿途景色',avoid_claims=['不保證天氣、身體適應或日照金山。'])
        conn.execute('insert into material_assets(id,knowledge_version_id,asset_key,source_path,display_name,media_type,usage,file_hash,available,metadata_json) values(?,4,?,?,?,?,?,?,1,?)',
                     (aid,key,str(path),title,'image','followup_kora',h,json.dumps(meta,ensure_ascii=False)))
        manifest.append(dict(key=key,mid=mid,aid=aid,hash=h,mime=mime))
    return manifest


def install(back):
    assert DB.stat().st_ino==784970
    with sqlite3.connect(DB,timeout=10) as conn:
        conn.execute('pragma foreign_keys=on')
        conn.execute('begin immediate')
        records=register(conn)
        (back/'assets.json').write_text(json.dumps(records))
    return records


def deactivate(back):
    # Never drop live references. Disable only rows still matching this release.
    with sqlite3.connect(DB,timeout=10) as conn:
        conn.execute('begin immediate')
        for item in json.loads((back/'assets.json').read_text()):
            row=conn.execute("update material_assets set available=0 where id=? and asset_key=? and file_hash=? and json_extract(metadata_json,'$.stored_media_id')=?",
                             (item['aid'],item['key'],item['hash'],item['mid']))
            assert row.rowcount==1
