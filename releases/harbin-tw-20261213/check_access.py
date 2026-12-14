import sys,json,hashlib,os,pwd
from pathlib import Path
assert pwd.getpwuid(os.getuid()).pw_name=='china2go'
p=Path(__file__).parent
os.chdir('/opt/china2go-ai/backend')
sys.path.insert(0,os.getcwd())
from app.route_packages import ROUTE_PACKAGES
from app.reception_v3.skills import SkillRegistry
r="harbin_tw_9d"
assert r in ROUTE_PACKAGES and len(ROUTE_PACKAGES)==10
assert SkillRegistry({"routes":{r:{}}}).route_skill(r)=="harbin-tw-9d"
for a in json.loads((p/'asset-manifest.json').read_text()):
    if a["available"]:
        path=Path('data/uploads/harbin-tw-20261214')/(a['sha256']+'.jpg')
        assert hashlib.sha256(path.read_bytes()).hexdigest()==a['sha256']
print('service identity verified')
