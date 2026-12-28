"""Only add verified TW materials. A rollback retires rows and keeps all message references."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3

ROOT = Path(__file__).resolve().parent/'product'
DB = Path('/opt/china2go-ai/backend/data/app.db')
ROUTE = 'jiangnan_micro_5d'
VERSION = 'china2go-peach-two-products-20260829-v1'
SOURCE = 'China2Go-TW-jiangnan-20261228'
ASSETS = json.loads((ROOT/'assets.json').read_bytes())
RETIRED_PIN = '0a9a3cc82333286ab7345e7a3d27087b63a4aead'
RETIRED = DB.parents[2]/'backups'/('jiangnan-'+RETIRED_PIN[:12])
RETIRED_HASH = '4217fd9393ea5a20d4371a9f1f0d47ed24ff9b8fb349143faedb38311bcb7d32'


def check(v, msg):
    if not v:
        raise ValueError(msg)


def inspect():
    unique = set()
    for a in ASSETS:
        file = ROOT/a['file']
        check(file.resolve().parent == ROOT/'images' and not file.is_symlink(), 'invalid_asset_path')
        data = file.read_bytes()
        check(len(data) == a['byte_size'] < 2000000 and data.startswith(b'\xff\xd8\xff')
              and sha256(data).hexdigest()==a['sha256'], 'changed_asset')
        check(a['key'].startswith('jn5_') and a['key'] not in unique, 'duplicate_key')
        unique.add(a['key'])
    check(len(unique)==len({a['sha256'] for a in ASSETS})==54 and 'jn5_sh_1' in unique, 'wrong_set')
    used = {k for g in json.loads((ROOT/'route-package.json').read_bytes())['content_groups'].values()
            for k in g.get('asset_keys',[])}
    check(used <= unique, 'missing_image')


def validate(db):
    check(tuple(db.execute('select tenant_id, version_key,status from knowledge_versions where id=4').fetchone()) ==
          (1,VERSION,'active'), 'wrong_catalog')
    check(tuple(db.execute('select tenant_id,created_by from stored_media where id=186').fetchone())==(1,1),
          'wrong_owner')
    check(tuple(db.execute('select account_id from chatwoot_connections where id=1').fetchone())==(180474,),
          'wrong_account')


def records(db, active=True):
    rows = []
    for a in ASSETS:
        match = db.execute('select id,source_path,file_hash,metadata_json,available,knowledge_version_id '
                           'from material_assets where asset_key=?',(a['key'],)).fetchall()
        if not match:
            continue
        check(len(match)==1, 'catalog_collision')
        aid, path, digest, meta, available, version = match[0]
        meta=json.loads(meta)
        mid=meta['stored_media_id']
        obj = db.execute('select storage_path,file_size,mime_type,tenant_id from stored_media where id=?',(mid,)).fetchone()
        check(obj and tuple(obj)==(path,a['byte_size'],'image/jpeg',1) and digest==a['sha256']
              and version==4 and meta['source_archive']==SOURCE and meta['route_variants']==[ROUTE]
              and meta['content_group_key']==a['content_group_key']
              and Path(path).resolve()==DB.parent/'media'/SOURCE/(digest+'.jpg')
              and not Path(path).is_symlink() and sha256(Path(path).read_bytes()).hexdigest()==digest,
              'asset_record_changed')
        if active:
            check(available and meta['live_approved'] and meta['review_state']=='approved','not_approved')
        rows.append(dict(aid=aid,mid=mid,key=a['key'],sha256=digest))
    return rows


def add(db, folder):
    rows=[]
    for a in ASSETS:
        key=a['key']
        path=folder/(a['sha256']+'.jpg')
        check(not db.execute('select 1 from material_assets where asset_key=? or file_hash=?',
                             (key,a['sha256'])).fetchone(),'asset_collision')
        mid=db.execute('insert into stored_media(tenant_id,original_name,media_type,mime_type,file_size,storage_path,created_by,created_at) '
                       'values(1,?,?,?,?,?,1,?)',(path.name,'image','image/jpeg',a['byte_size'],str(path),
                        datetime.now(timezone.utc).isoformat())).lastrowid
        group=a['content_group_key']
        meta=dict(stored_media_id=mid,asset_key=key,display_name=a['title'],sha256=a['sha256'],byte_size=a['byte_size'],
                  source_archive=SOURCE, source_filename=a['source_filename'],route_variant=ROUTE,route_variants=[ROUTE],
                  content_group_key=group,content_family='asset:'+key,review_state='approved',live_approved=True,
                  what_it_shows=a['title'],avoid_claims=['景色、天氣、房型依實際安排。'])
        aid=db.execute('insert into material_assets(knowledge_version_id,asset_key,source_path,display_name,media_type,usage,file_hash,available,metadata_json) '
                       'values(4,?,?,?,?,?,?,1,?)',(key,str(path),a['title'],'image',group,a['sha256'],json.dumps(meta,ensure_ascii=False))).lastrowid
        rows.append(dict(aid=aid,mid=mid,key=key,sha256=a['sha256']))
    return rows


def connection(write=False):
    check(DB.stat().st_ino==784970 and not DB.is_symlink(),'unexpected_db')
    db=sqlite3.connect(DB.as_uri()+('?mode=rw' if write else '?mode=ro'),uri=True,timeout=10)
    db.execute('pragma foreign_keys=on')
    validate(db)
    return db


def retired_records(db):
    """Only the intact, retired registration from our own aborted handoff may be reused."""
    rows = records(db, False)
    if not rows:
        return []
    journal = RETIRED/'assets.json'
    check(RETIRED.resolve()==RETIRED and RETIRED.is_dir() and not journal.is_symlink(), 'retired_origin')
    status = json.loads((RETIRED/'progress.json').read_bytes())
    data = journal.read_bytes()
    check(status['status']=='rolled_back' and status['commit']==RETIRED_PIN and
          sha256(data).hexdigest()==RETIRED_HASH and len(rows)==54 and json.loads(data)==rows,
          'retired_manifest')
    for row in rows:
        matches = db.execute('select id,available,metadata_json from material_assets where file_hash=?',
                             (row['sha256'],)).fetchall()
        check(len(matches)==1 and matches[0][0]==row['aid'] and matches[0][1]==0,'retired_conflict')
        meta = json.loads(matches[0][2])
        check(meta.get('review_state')=='approved' and meta.get('live_approved') is True, 'retired_review')
    return rows


def install(back):
    inspect()
    folder=DB.parent/'media'/SOURCE
    check(folder.resolve()==folder and folder.parent.is_dir(),'media_dir')
    folder.mkdir(exist_ok=True)
    folder.chmod(0o755)
    for a in ASSETS:
        path=folder/(a['sha256']+'.jpg')
        if not path.exists():
            with path.open('xb') as file:
                file.write((ROOT/a['file']).read_bytes())
                file.flush()
                os.fsync(file.fileno())
        check(not path.is_symlink() and sha256(path.read_bytes()).hexdigest()==a['sha256'],'disk_hash')
        path.chmod(0o644)
    journal=Path(back)/'assets.json'
    with connection(True) as db:
        db.execute('begin immediate')
        if journal.is_file():
            prior=records(db)
            check(len(prior)==54 and json.loads(journal.read_bytes())==prior,'already_installed')
            return prior
        rows=retired_records(db)
        if rows:
            for row in rows:
                check(db.execute('update material_assets set available=1 where id=? and asset_key=? '
                                 'and file_hash=? and available=0',
                                 (row['aid'], row['key'], row['sha256'])).rowcount==1,'changed_row')
        else:
            rows=add(db,folder)
        with journal.open('x',encoding='utf8') as fp:
            json.dump(rows,fp)
            fp.flush()
            os.fsync(fp.fileno())
    return rows


def verify():
    inspect()
    with connection() as db:
        check(len(records(db))==54,'missing_live_assets')


def deactivate(back):
    journal=Path(back)/'assets.json'
    if not journal.is_file():
        return
    with connection(True) as db:
        db.execute('begin immediate')
        current=records(db,False)
        if not current:
            return
        check(current==json.loads(journal.read_bytes()), 'manual_change_before_rollback')
        for item in current:
            db.execute('update material_assets set available=0 where id=? and asset_key=? and file_hash=?',
                       (item['aid'],item['key'],item['sha256']))
