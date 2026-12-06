"""Build candidate from captured production, never overwrite unrelated repo work."""
from pathlib import Path
import shutil,json
HERE=Path(__file__).resolve().parent
BASE=Path('E:/ai_code/travel_ai_Chatwoot/output/consultation-20261206/baseline')
names=['backend/app/reception_v3/service.py','backend/app/reception_v3/runtime.py','backend/app/reception_v3/skills.py','backend/app/reception_v3/skills/tibet-reception/SKILL.md','backend/app/engagement_rules.py','data/knowledge/china2go/service-knowledge/service-knowledge.json']
for name in names:
 for folder in ('baseline','payload'):
  p=HERE/folder/name;p.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(BASE/name,p)
def edit(name,old,new):
 p=HERE/'payload'/name;s=p.read_text(encoding='utf8');assert old in s,(name,old);p.write_text(s.replace(old,new),encoding='utf8',newline='\n')
sk='backend/app/reception_v3/skills.py'
edit(sk,"'lead_capture': config['lead_capture'],", "'interaction_followup': deepcopy(service.get('interaction_followup', {})),\n              'lead_capture': config['lead_capture'],")
p=HERE/'payload/data/knowledge/china2go/service-knowledge/service-knowledge.json'
d=json.loads(p.read_text(encoding='utf8'))
d['interaction_followup']={'enabled':True,'minutes':15,'inbox_ids':[142196,128859,128853,150774,152413,152400,151638],'revision':'20261206-1'}
for f in d['facts']:
 if f['id']=='service.medical_support':
  f['text']='我們沒有安排隨車醫生，這點會先跟客人說清楚。我們不以醫療保障的名義推銷針劑或療程；旅途中若有就醫需要，會協助聯絡正規醫院或診所。此項僅在客人詢問隨團醫生或醫療服務時說明；個人身體能否出行交由醫師評估，不主動展開此項。'
  f['source_ref']='2026-12-06 業務確認：自身服務說明，不對其他服務作概括法律定性'
for s in d['fixed_answers']:
 if s['id']=='tour_doctor_service':
  s['answer_text']='我們沒有安排隨車醫生，這點先跟您說清楚。我們不以醫療保障的名義推銷針劑或療程；旅途中若有就醫需要，會協助聯絡正規醫院或診所。'
  s['positive_examples']=['有醫生隨團嗎','有隨車醫師嗎','有安排醫生檢查嗎']
p.write_text(json.dumps(d,ensure_ascii=False,indent=2)+'\n',encoding='utf8',newline='\n')
