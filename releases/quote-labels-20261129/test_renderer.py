import os,sys,sqlite3,json,copy
from pathlib import Path
HERE=Path(__file__).resolve().parent
os.chdir('/opt/china2go-ai/backend');sys.path.insert(0,os.getcwd())
import app.reception_v3 as package
package.__path__.insert(0,str(HERE/'payload/backend/app/reception_v3'))
from app.reception_v3.party_quotes import comparison_text
with sqlite3.connect('file:data/app.db?mode=ro',uri=True) as db:
 spec=json.loads(db.execute('select input_snapshot from automation_runs where id=12116').fetchone()[0])['skills']['routes']['peach_11d_2027']
checks=[]
for ids in [['price_shared_4','price_private_4'],['price_private_4','price_shared_4']]:
 text=comparison_text(spec,ids);lines=text.splitlines()
 assert any('拼團' in l and '12,580' in l for l in lines)
 assert any('獨立成團' in l and '12,980' in l for l in lines)
 assert text.count('包含：')==1 and text.count('不含：')==1
 checks.append('mixed group order '+str(ids))
equal=copy.deepcopy(spec)
for s in equal['scripts']:
 if s['id']=='price_private_4':s['price_cny']=12580
text=comparison_text(equal,['price_shared_4','price_private_4'])
assert text.count('12,580')==2;checks.append('equal price keeps distinct groups')
text=comparison_text(spec,['price_shared_4','price_shared_5'])
assert '4位／5位' in text and text.count('12,580')==1;checks.append('same group equal tier merges')
different=copy.deepcopy(spec);different['party_pricing']['private_template']+='\n獨團條件'
for s in different['scripts']:
 if s['id']=='price_private_4':s['answer_text']+='\n獨團條件'
text=comparison_text(different,['price_shared_4','price_private_4'])
assert '獨團條件' in text and text.count('包含：')==2;checks.append('different conditions retained')
print(json.dumps({'checks':checks,'passed':len(checks)}))
