import sys,os,sqlite3,json
from pathlib import Path
from types import SimpleNamespace as Obj
root=Path('/opt/china2go-ai/backend')
os.chdir(root)
sys.path.insert(0,str(root))
import app
app.__path__.insert(0,str(Path(sys.argv[1]).resolve()))
from app.contact_close import added_after
d=sqlite3.connect('file:data/app.db?mode=ro',uri=True)
d.row_factory=sqlite3.Row
hits=[]
for row in d.execute("""select h.id,h.created_at,c.chatwoot_conversation_id,c.labels,w.id wid,w.payload,w.event,
(select min(n.created_at) from notifications n where n.event_type='handoff.overdue' and n.conversation_id=c.chatwoot_conversation_id and n.created_at>=h.created_at) overdue
from handoff_tasks h join conversation_states c on h.conversation_state_id=c.id
join bi_events b on b.conversation_state_id=c.id and b.kind='added' and b.source='label_observed' and b.occurred_at>=h.created_at
join webhook_events w on w.id=json_extract(b.evidence,'$.webhook_id')
where h.status='pending' and h.claimed_at is null and h.reason_code in ('contact','contact_image') and h.created_at>='2026-12-08T08:28:00+00:00'"""):
 v=dict(row)
 for key in ('labels','payload'):v[key]=json.loads(v[key])
 x=Obj(**v)
 if added_after(x,x,x):
  hits.append([x.id,x.chatwoot_conversation_id,x.wid, next(y['updated_at']['current_value'] for y in x.payload['changed_attributes'] if 'updated_at' in y) < (x.overdue or '')])
print(json.dumps(hits))