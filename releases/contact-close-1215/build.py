from pathlib import Path
import hashlib,sys,shutil
here=Path(__file__).resolve().parent
hashes={'live_reply':'ab81761bae0264a29cb5f556b14d5ffab371e5f549003bb1c9f91bdd639b2116',
        'notification_dispatch':'032c4014b40d3eb1051f86e4cba2ee62be8a5c8e6ce920c6d23fae7f70f99ed3',
        'advisor_assignment':'94fa26a31888e13f6d3cb2ca91d9f8404c9c2c5b91269ce3f1a91e5dd0883754'}
def build(app,out):
    out.mkdir(exist_ok=True,parents=True)
    shutil.copyfile(here/'contact_close.py',out/'contact_close.py')
    for name,h in hashes.items():
        path=app/(name+'.py')
        assert hashlib.sha256(path.read_bytes()).hexdigest()==h,name
        s=path.read_text(encoding='utf8')
        if name=='live_reply':
            anchor='        remote_removed(db, state, context.get(\'previous_labels\', []))'
            assert s.count(anchor)==1
            s=s.replace(anchor,anchor+'\n        from app.contact_close import observe\n        observe(db,state,event)')
        if name=='notification_dispatch':
            a=s.index('            task = db.scalar(select(HandoffTask)')
            b=s.index('                delivery.status',a)
            s=s[:a]+"""            from app.contact_close import due
            key = re.match(r'handoff:(\\d+)\\b',notification.body or '')
            if not due(db,conversation,key.group(1) if key else '',utcnow()):
"""+s[b:]
            a=s.index('            body = f"handoff:')
            s=s[:a]+"""            from app.contact_close import close
            if close(db,conversation,task):
                continue
"""+s[a:]
        if name=='advisor_assignment':
            a=s.index("        if record.event_type == 'handoff.overdue' and not db.scalar")
            b=s.index('            record.status, record.error',a)
            s=s[:a]+"""        from app.contact_close import due
        if record.event_type == 'handoff.overdue' and not due(db,conversation,record.event_key.partition(':')[2],now):
"""+s[b:]
        compile(s,str(path),'exec')
        (out/path.name).write_bytes(s.encode())
if __name__=='__main__':
    build(Path(sys.argv[1]),Path(sys.argv[2]))
