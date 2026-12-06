import os,sys,json
from pathlib import Path
HERE=Path(__file__).resolve().parent
OLD=HERE.parents[1]/'backend'
os.chdir('/opt/china2go-ai/backend');sys.path[:0]=[str(Path(os.environ['EVIDENCE_OUT'])/'test-deps'),'/opt/china2go-ai/backend']
os.environ.update(APP_PROFILE='evaluation',OUTBOUND_MODE='disabled',CHATWOOT_WRITE_ENABLED='false',LIVE_SOP_ENABLED='false',DATABASE_URL='sqlite://',RELAY_BASE_URL='',RELAY_API_TOKEN='')
OUT=Path(os.environ['EVIDENCE_OUT']);OUT.mkdir(exist_ok=True,parents=True)
candidate='--candidate' in sys.argv
import app
if candidate:
 app.__path__.insert(0,str(HERE/'payload/backend/app'))
 import app.reception_v3 as package
 package.__path__.insert(0,str(HERE/'payload/backend/app/reception_v3'))
if candidate:
 import shutil
 from app.reception_v3 import skills
 root=OUT/'skills-regression';shutil.copytree('/opt/china2go-ai/backend/app/reception_v3/skills',root,dirs_exist_ok=True)
 shutil.copyfile(HERE/'payload/backend/app/reception_v3/skills/tibet-reception/SKILL.md',root/'tibet-reception/SKILL.md')
 original=skills.SkillRegistry
 class Registry(original):
  def __init__(self,bundle,materials=(),**kwargs):
   kwargs.setdefault('root',root);super().__init__(bundle,materials,**kwargs)
 skills.SkillRegistry=Registry
 skills.service_knowledge=lambda:json.loads((HERE/'payload/data/knowledge/china2go/service-knowledge/service-knowledge.json').read_text())
import pytest
class Report:
 def __init__(self):self.results=[]
 def pytest_runtest_logreport(self,report):
  if report.when=='call' or report.failed:self.results.append({'id':report.nodeid,'outcome':report.outcome,'phase':report.when,'error':str(report.longrepr) if report.failed else ''})
r=Report()
names=['test_reception_v3_skills.py','test_reception_v3.py','test_route_understanding_20261031.py','test_contextual_pause_20261026.py','test_v3_delivery_conflicts.py','test_v3_intake_followup.py','test_visual_reception_20261106.py','test_auto_advisor_followup_20261017.py','test_context_budget_20261126.py']
code=pytest.main(['-q','-o','pythonpath=',*[str(OLD/'tests'/name) for name in names],'--disable-warnings'],plugins=[r])
(OUT/('regression-candidate.json' if candidate else 'regression-baseline.json')).write_text(json.dumps({'exit':int(code),'tests':r.results},ensure_ascii=False),encoding='utf-8')
sys.exit(int(code))
