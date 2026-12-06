import json
from pathlib import Path
p=Path(__file__).parent/'payload/data/knowledge/china2go/service-knowledge/service-knowledge.json'
d=json.loads(p.read_text(encoding='utf8'))
new=[{'id':'service.peach_photography','text':'桃花9日、11日：藏服旅拍可自費在八廓街選店，導遊可提供建議，在自由活動時間安排。團費沒有包含藏服寫真；本線贈送項目為旱地拔蔥拍攝影片。','source_ref':'2026-11-21及2026-11-29業務更正：旅拍與贈送影片區分'},
 {'id':'service.potala_guidance','text':'本公司西藏行程若包含布達拉宮入內參觀，由本團導遊親自講解。此項只說明本團服務，不推斷其他旅行社是否提供講解。','source_ref':'2026-11-29 業務回饋1319：布達拉宮入內與導遊親自講解'}]
d['facts']=[f for f in d['facts'] if f['id'] not in {n['id'] for n in new}]+new
p.write_text(json.dumps(d,ensure_ascii=False,indent=2)+'\n',encoding='utf8',newline='\n')
