import os,sys,tempfile,shutil,json
from pathlib import Path
P=Path(__file__).resolve().parent
root=Path('/opt/china2go-ai')
sys.path.insert(0,str(root/'backend'))
os.environ.update(APP_PROFILE='evaluation',DATABASE_URL='sqlite://',OUTBOUND_MODE='disabled',CHATWOOT_WRITE_ENABLED='false')
import app
app.__path__.insert(0,str(P/'payload/backend/app'))
from app import route_packages as rp
from app.reception_config import ReceptionConfiguration
R='harbin_tw_9d'
with tempfile.TemporaryDirectory() as tmp:
    rp.RUNTIME_PACKAGE_ROOT=Path(tmp)
    for f in (root/'backend/data/route-packages').glob('*/route-package.json'):
        if f.parent.name!=R:
            (Path(tmp)/f.parent.name).mkdir()
            shutil.copy(f,Path(tmp)/f.parent.name/f.name)
    rp.reload_route_packages()
    assert len(rp.ROUTE_PACKAGES)==9
    (Path(tmp)/R).mkdir()
    shutil.copy(P/'route-package.json',Path(tmp)/R/'route-package.json')
    assert R not in rp.ROUTE_PACKAGES
    ReceptionConfiguration.model_validate({'routing':{'enabled_route_variants':[*rp.ROUTE_PACKAGES,R]}})
    assert R in rp.ROUTE_PACKAGES
    try: ReceptionConfiguration.model_validate({'routing':{'enabled_route_variants':['invalid_route']}})
    except ValueError as e: assert 'unsupported_route_variants' in str(e)
    else: raise AssertionError
print('registry passed')
