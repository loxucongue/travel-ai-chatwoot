"""Short-lived lock holder. No long BI scans during a deployment."""
from pathlib import Path
import sys,os,hashlib
sys.path.insert(0,str(Path(__file__).resolve().parent.parent/'context-budget-20261126'))
sys.path.insert(0,os.getcwd())
from app import live_reply_worker as worker
from app.reception_v3 import service
import worker_bootstrap
assert hashlib.sha256(Path(service.__file__).read_bytes()).hexdigest()==sys.argv.pop()
worker.reporting_tick=lambda standalone=False: None
worker_bootstrap.main()
